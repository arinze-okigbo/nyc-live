"""weather.gov adapter: one ``WeatherReport`` per NYC observation station.

No key, but the ``User-Agent`` set by ``nyc_live.http.make_client`` is mandatory.
Flow per default location (Central Park, LaGuardia, JFK):

1. ``GET /points/{lat},{lon}`` -> ``properties.observationStations`` (URL) and
   ``properties.forecast`` (URL). Station ids are looked up, never assumed.
2. ``GET <observationStations>`` -> the in-NYC-bbox station nearest the lookup
   point (see ``select_station``; ``features[0]`` is not trusted). A 200 with an
   empty ``features`` list is a real, transient upstream state (captured
   2026-12-17), so it is re-requested up to ``STATIONS_EMPTY_RETRIES`` times
   before the location fails.
3. ``GET /stations/{id}/observations/latest``, ``GET <forecast>``,
   ``GET /alerts/active?point={lat},{lon}`` and ``GET <forecastHourly>``
   concurrently.

Units are converted to the contract (C, km/h, Pa, m, mm). weather.gov returns
``null`` values often; they stay ``None``, never filled.

Active alerts (``/alerts/active``) are a GeoJSON FeatureCollection; an empty
``features`` array is the normal, common case (no advisory/warning right now)
and produces an empty ``WeatherReport.alerts`` list, not an error. A genuine
HTTP/parse failure of the alerts endpoint fails the whole per-location report
the same way an observation or forecast failure does -- it is fetched inside
the same ``asyncio.gather`` and is not special-cased to swallow errors.

The hourly forecast (``properties.forecastHourly`` from ``/points``, contracts
0.2.0 ``WeatherReport.hourly``) is the one deliberate exception: the contract
says a failed hourly call leaves that station's ``hourly == []`` while the rest
of the report still ships. Any HTTP or parse failure of the hourly endpoint (or
a ``/points`` body without a ``forecastHourly`` URL) is logged at WARNING and
isolated to that list. The next ``HOURLY_PERIODS`` periods that have not yet
ended are kept, soonest first; the period in progress counts as not ended.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import httpx
from pydantic import ValidationError

from nyc_live.config import Settings
from nyc_live.contracts import (
    DEFAULT_TTL,
    ErrorKind,
    FeedName,
    FeedUnavailable,
    Snapshot,
    WeatherAlert,
    WeatherAlertSeverity,
    WeatherForecastPeriod,
    WeatherHourlyPeriod,
    WeatherObservation,
    WeatherReport,
    now_utc,
)
from nyc_live.geo import haversine_m, in_nyc_bbox
from nyc_live.http import RateLimiter, get_with_retry

log = logging.getLogger(__name__)

FEED = FeedName.WEATHER


@dataclass(frozen=True)
class Location:
    name: str
    lat: float
    lon: float


DEFAULT_LOCATIONS: tuple[Location, ...] = (
    Location("Central Park", 40.7789, -73.9692),
    Location("LaGuardia", 40.7769, -73.8740),
    Location("JFK", 40.6413, -73.7781),
)
"""Lookup points, not station ids. The station is chosen from what /points links to."""

STATIONS_EMPTY_RETRIES = 2
"""Extra GETs of the stations list when weather.gov answers 200 with ``features: []``.

Observed live on 2026-12-17: ``/gridpoints/OKX/43,38/stations`` returned an empty
list twice (once in a 60-request poll over four gridpoints, once in an ad-hoc probe;
``cache-control: max-age=795``) while neighbouring requests returned 40 stations. Without a retry the location silently drops out of the
snapshot for that refresh -- the likely cause of the earlier "Central Park produced
nothing" report."""


HOURLY_PERIODS = 24
"""How many hourly periods go into ``WeatherReport.hourly`` (NWS publishes ~156)."""

# ---------------------------------------------------------------------------
# Unit conversion
# ---------------------------------------------------------------------------

_IDENTITY: Callable[[float], float] = lambda x: x  # noqa: E731

_CONVERSIONS: dict[str, dict[str, Callable[[float], float]]] = {
    "temperature_c": {
        "degC": _IDENTITY,
        "degF": lambda f: (f - 32.0) * 5.0 / 9.0,
        "K": lambda k: k - 273.15,
    },
    "speed_kmh": {
        "km_h-1": _IDENTITY,
        "m_s-1": lambda v: v * 3.6,
        "mi_h-1": lambda v: v * 1.609344,
        "kn": lambda v: v * 1.852,
    },
    "pressure_pa": {
        "Pa": _IDENTITY,
        "hPa": lambda v: v * 100.0,
        "kPa": lambda v: v * 1000.0,
        "mbar": lambda v: v * 100.0,
    },
    "length_m": {
        "m": _IDENTITY,
        "km": lambda v: v * 1000.0,
        "mi": lambda v: v * 1609.344,
        "ft": lambda v: v * 0.3048,
    },
    "length_mm": {
        "mm": _IDENTITY,
        "m": lambda v: v * 1000.0,
        "in": lambda v: v * 25.4,
    },
    "percent": {"percent": _IDENTITY},
    "angle_deg": {"degree_(angle)": _IDENTITY, "deg": _IDENTITY},
}


def _strip_unit(unit_code: str) -> str:
    # "wmoUnit:degC" / "unit:degC" / "nwsUnit:s" -> "degC"
    return unit_code.split(":", 1)[1] if ":" in unit_code else unit_code


def convert_quantity(quantity: object, target: str) -> float | None:
    """Convert a weather.gov ``{"unitCode", "value"}`` object into the contract unit.

    ``None`` / missing / null value -> ``None`` (never filled). Unknown unit -> ValueError.
    """
    if quantity is None:
        return None
    if not isinstance(quantity, Mapping):
        raise ValueError(f"expected a quantity object for {target}, got {type(quantity).__name__}")
    value = quantity.get("value")
    if value is None:
        return None
    if not isinstance(value, int | float) or isinstance(value, bool):
        raise ValueError(f"non-numeric value for {target}: {value!r}")
    unit_code = quantity.get("unitCode")
    if not isinstance(unit_code, str):
        raise ValueError(f"missing unitCode for {target}")
    table = _CONVERSIONS[target]
    unit = _strip_unit(unit_code)
    try:
        convert = table[unit]
    except KeyError:
        raise ValueError(f"unknown unit {unit_code!r} for {target}") from None
    return round(convert(float(value)), 3)


def forecast_temperature_c(temperature: object, unit: object) -> float | None:
    """Forecast periods carry a bare number plus ``temperatureUnit`` ("F" or "C")."""
    if temperature is None:
        return None
    if not isinstance(temperature, int | float) or isinstance(temperature, bool):
        raise ValueError(f"non-numeric forecast temperature: {temperature!r}")
    if unit == "F":
        return round((float(temperature) - 32.0) * 5.0 / 9.0, 1)
    if unit == "C":
        return float(temperature)
    raise ValueError(f"unknown forecast temperatureUnit {unit!r}")


_WIND_SPEED_RE = re.compile(
    r"^\s*(?P<lo>\d+(?:\.\d+)?)(?:\s+to\s+(?P<hi>\d+(?:\.\d+)?))?\s*(?P<unit>mph|km/h|kt)\s*$",
    re.IGNORECASE,
)
_WIND_STRING_TO_KMH: dict[str, float] = {"mph": 1.609344, "km/h": 1.0, "kt": 1.852}


def parse_wind_speed_kmh(raw: object) -> float | None:
    """Parse an NWS forecast wind string ("3 mph", "5 to 10 mph") into km/h.

    A range is reported as its UPPER bound: "5 to 10 mph" -> 16.093 km/h. That is
    the honest single number for "how windy might it get"; the lower bound would
    understate it. Anything that is not ``<number>[ to <number>] <unit>`` with a
    known unit (mph, km/h, kt) -- including null, "", or a unitless number --
    returns None rather than a guessed value.
    """
    if not isinstance(raw, str):
        return None
    match = _WIND_SPEED_RE.match(raw)
    if match is None:
        return None
    value = float(match.group("hi") or match.group("lo"))
    factor = _WIND_STRING_TO_KMH[match.group("unit").lower()]
    return round(value * factor, 3)


def _parse_iso(raw: object, field: str) -> datetime:
    if not isinstance(raw, str):
        raise ValueError(f"{field}: expected ISO timestamp string, got {type(raw).__name__}")
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        raise ValueError(f"{field}: timestamp {raw!r} has no offset")
    return parsed


def _props(body: object, what: str) -> dict[str, Any]:
    if not isinstance(body, Mapping) or not isinstance(body.get("properties"), Mapping):
        raise ValueError(f"{what}: body has no `properties` object")
    return dict(body["properties"])


# ---------------------------------------------------------------------------
# Parsers (pure; raise ValueError on shape problems)
# ---------------------------------------------------------------------------


def parse_observation(body: object) -> WeatherObservation:
    p = _props(body, "observation")
    text = p.get("textDescription")
    return WeatherObservation(
        observed_at=_parse_iso(p.get("timestamp"), "observation.timestamp"),
        text=str(text) if text else None,
        temperature_c=convert_quantity(p.get("temperature"), "temperature_c"),
        dewpoint_c=convert_quantity(p.get("dewpoint"), "temperature_c"),
        humidity_pct=convert_quantity(p.get("relativeHumidity"), "percent"),
        wind_speed_kmh=convert_quantity(p.get("windSpeed"), "speed_kmh"),
        wind_gust_kmh=convert_quantity(p.get("windGust"), "speed_kmh"),
        wind_direction_deg=convert_quantity(p.get("windDirection"), "angle_deg"),
        pressure_pa=convert_quantity(p.get("barometricPressure"), "pressure_pa"),
        visibility_m=convert_quantity(p.get("visibility"), "length_m"),
        precip_last_hour_mm=convert_quantity(p.get("precipitationLastHour"), "length_mm"),
    )


def parse_forecast(body: object) -> list[WeatherForecastPeriod]:
    p = _props(body, "forecast")
    periods = p.get("periods")
    if not isinstance(periods, list):
        raise ValueError("forecast: `properties.periods` is not a list")
    out: list[WeatherForecastPeriod] = []
    for raw in periods:
        if not isinstance(raw, Mapping):
            raise ValueError("forecast: period is not an object")
        pop = raw.get("probabilityOfPrecipitation")
        wind = raw.get("windSpeed")
        out.append(
            WeatherForecastPeriod(
                name=str(raw.get("name") or ""),
                start=_parse_iso(raw.get("startTime"), "forecast.startTime"),
                end=_parse_iso(raw.get("endTime"), "forecast.endTime"),
                is_daytime=bool(raw.get("isDaytime")),
                temperature_c=forecast_temperature_c(
                    raw.get("temperature"), raw.get("temperatureUnit")
                ),
                short_forecast=str(raw.get("shortForecast") or ""),
                precip_probability_pct=convert_quantity(pop, "percent") if pop else None,
                wind_speed=str(wind) if wind else None,
            )
        )
    return out


def parse_hourly(
    body: object, now: datetime, limit: int = HOURLY_PERIODS
) -> list[WeatherHourlyPeriod]:
    """Map an NWS ``/forecast/hourly`` body to the next ``limit`` periods, soonest first.

    Periods whose ``endTime`` is at or before ``now`` have already ended and are
    skipped (NWS keeps serving them until the next regeneration). Upstream nulls
    stay None; an unknown unit or a malformed period raises ValueError.
    """
    p = _props(body, "hourly")
    periods = p.get("periods")
    if not isinstance(periods, list):
        raise ValueError("hourly: `properties.periods` is not a list")
    parsed: list[WeatherHourlyPeriod] = []
    skipped = 0
    for raw in periods:
        if not isinstance(raw, Mapping):
            raise ValueError("hourly: period is not an object")
        end = _parse_iso(raw.get("endTime"), "hourly.endTime")
        if end <= now:
            skipped += 1
            continue
        direction = raw.get("windDirection")
        parsed.append(
            WeatherHourlyPeriod(
                start=_parse_iso(raw.get("startTime"), "hourly.startTime"),
                end=end,
                is_daytime=bool(raw.get("isDaytime")),
                temperature_c=forecast_temperature_c(
                    raw.get("temperature"), raw.get("temperatureUnit")
                ),
                short_forecast=str(raw.get("shortForecast") or ""),
                precip_probability_pct=convert_quantity(
                    raw.get("probabilityOfPrecipitation"), "percent"
                ),
                dewpoint_c=convert_quantity(raw.get("dewpoint"), "temperature_c"),
                humidity_pct=convert_quantity(raw.get("relativeHumidity"), "percent"),
                wind_speed_kmh=parse_wind_speed_kmh(raw.get("windSpeed")),
                wind_direction=str(direction) if direction else None,
            )
        )
    if skipped:
        log.debug("weather: skipped %d ended hourly periods", skipped)
    parsed.sort(key=lambda period: period.start)
    return parsed[:limit]


def _alert_severity(raw: object) -> WeatherAlertSeverity:
    """Map NWS's ``severity`` string onto the contract enum.

    NWS's own CAP profile guarantees this field is always one of Extreme /
    Severe / Moderate / Minor / Unknown -- ``WeatherAlertSeverity.UNKNOWN`` is
    one of *their* defined values, not a bucket we invented. So an
    unrecognized string here means the upstream sent something outside its
    own published spec, not that we're missing data. Rather than lose an
    otherwise-valid observation + forecast (and every *other* active alert)
    over one alert's one surprising field, we log loudly and fall back to the
    real "Unknown" member. This is narrower than this file's other parsers:
    ``convert_quantity``/``forecast_temperature_c`` still raise on an unknown
    *unit*, because guessing there would silently fabricate a wrong number --
    there is no such risk in recording "severity unrecognized" honestly.
    """
    try:
        return WeatherAlertSeverity(raw)
    except ValueError:
        log.warning("weather: unrecognized alert severity %r; recording as Unknown", raw)
        return WeatherAlertSeverity.UNKNOWN


def parse_alerts(body: object) -> list[WeatherAlert]:
    if not isinstance(body, Mapping):
        raise ValueError("alerts: body is not an object")
    features = body.get("features")
    if not isinstance(features, list):
        raise ValueError("alerts: `features` is not a list")
    out: list[WeatherAlert] = []
    for raw in features:
        if not isinstance(raw, Mapping):
            raise ValueError("alerts: feature is not an object")
        props = raw.get("properties")
        if not isinstance(props, Mapping):
            raise ValueError("alerts: feature has no `properties` object")
        alert_id = props.get("id")
        if not isinstance(alert_id, str) or not alert_id:
            raise ValueError("alerts: feature has no `id`")
        event = props.get("event")
        if not isinstance(event, str) or not event:
            raise ValueError(f"alerts: feature {alert_id!r} has no `event`")
        headline = props.get("headline")
        urgency = props.get("urgency")
        area_desc = props.get("areaDesc")
        expires = props.get("expires")
        out.append(
            WeatherAlert(
                id=alert_id,
                event=event,
                headline=str(headline) if headline else None,
                severity=_alert_severity(props.get("severity")),
                urgency=str(urgency) if urgency else None,
                area_desc=str(area_desc) if area_desc else None,
                effective=_parse_iso(props.get("effective"), f"alerts[{alert_id}].effective"),
                expires=_parse_iso(expires, f"alerts[{alert_id}].expires") if expires else None,
            )
        )
    return out


@dataclass(frozen=True)
class _Station:
    id: str
    name: str
    lat: float
    lon: float


def _parse_station_feature(feature: object) -> _Station:
    if not isinstance(feature, Mapping):
        raise ValueError("stations: feature is not an object")
    props = feature.get("properties")
    geom = feature.get("geometry")
    if not isinstance(props, Mapping) or not isinstance(geom, Mapping):
        raise ValueError("stations: feature lacks properties/geometry")
    coords = geom.get("coordinates")
    if not isinstance(coords, list) or len(coords) < 2:
        raise ValueError("stations: feature has no [lon, lat] coordinates")
    station_id = props.get("stationIdentifier")
    if not isinstance(station_id, str) or not station_id:
        raise ValueError("stations: feature has no stationIdentifier")
    return _Station(
        id=station_id,
        name=str(props.get("name") or station_id),
        lat=float(coords[1]),
        lon=float(coords[0]),
    )


def _first_station_id(features: list[object]) -> str | None:
    """``stationIdentifier`` of the first-listed feature, or None if it is malformed.

    Only used for the "chose X over first-listed Y" log line, so a malformed first
    feature (e.g. ``"properties": null``) must yield None here, never raise: the
    selection loop has already skipped it. Review finding 4967569564.
    """
    try:
        return _parse_station_feature(features[0]).id
    except (ValueError, TypeError, IndexError):
        return None


def station_features(body: object) -> list[object]:
    """The ``features`` list of an ``observationStations`` collection (may be empty)."""
    if not isinstance(body, Mapping):
        raise ValueError("stations: body is not an object")
    features = body.get("features")
    if not isinstance(features, list):
        raise ValueError("stations: `features` is not a list")
    return features


def select_station(body: object, lat: float, lon: float) -> _Station:
    """Pick the in-NYC-bbox station nearest to the lookup point ``(lat, lon)``.

    weather.gov lists a gridpoint's stations roughly nearest-first, but the first
    feature is not guaranteed to be either inside NYC or the closest one to *our*
    lookup point: Westchester gridpoints list KHPN (White Plains, outside the bbox)
    first, and Staten Island gridpoints list KEWR (Newark -- which is *inside* the
    padded bbox) first. So rather than trusting ``features[0]``, every well-formed
    feature is considered, out-of-bbox ones are dropped, and the nearest remaining
    one by great-circle distance wins (ties keep upstream order). Malformed
    features are skipped and logged; if none is usable this raises ``ValueError``.
    """
    features = station_features(body)
    if not features:
        raise ValueError("stations: `features` is empty")
    candidates: list[_Station] = []
    malformed = 0
    outside: list[str] = []
    for feature in features:
        try:
            station = _parse_station_feature(feature)
        except (ValueError, TypeError):
            malformed += 1
            continue
        if in_nyc_bbox(station.lat, station.lon):
            candidates.append(station)
        else:
            outside.append(station.id)
    if malformed:
        log.warning("weather: skipped %d malformed station features", malformed)
    if not candidates:
        if outside:
            raise ValueError(
                f"stations: every station ({', '.join(outside[:5])}) is outside the NYC bbox"
            )
        raise ValueError("stations: no well-formed station feature")
    chosen = min(candidates, key=lambda st: haversine_m(lat, lon, st.lat, st.lon))
    first_id = _first_station_id(features)
    if chosen.id != first_id:
        log.info(
            "weather: chose %s (nearest in-bbox) over first-listed %s for (%.4f, %.4f)",
            chosen.id,
            first_id,
            lat,
            lon,
        )
    return chosen


# ---------------------------------------------------------------------------
# Adapter
# ---------------------------------------------------------------------------


class WeatherAdapter:
    name: FeedName = FEED
    backoff_s: float = 0.5

    def __init__(self, client: httpx.AsyncClient, settings: Settings) -> None:
        self._client = client
        self._settings = settings
        self.ttl: timedelta = DEFAULT_TTL[self.name]
        self.locations: tuple[Location, ...] = DEFAULT_LOCATIONS
        self._limiter = RateLimiter(self.ttl)

    def is_configured(self) -> bool:
        return True

    @property
    def base(self) -> str:
        return self._settings.weather_base.rstrip("/")

    @property
    def source_url(self) -> str:
        return f"{self.base}/points/{{lat}},{{lon}}"

    async def fetch(self) -> Snapshot[WeatherReport]:
        await self._limiter.wait(self.name.value)
        try:
            return await self._fetch_once()
        except BaseException:
            # A failed attempt must not hold the cadence floor against the next try:
            # otherwise the second refresh after any failure sleeps the whole 300 s TTL
            # inside the caller's refresh lock. This covers every exit from _fetch_once,
            # including the all-stations-failed path (which raises after three GETs) and
            # cancellation.
            self._limiter.forget(self.name.value)
            raise

    async def _fetch_once(self) -> Snapshot[WeatherReport]:
        started = time.perf_counter()
        fetched_at = now_utc()
        results = await asyncio.gather(
            *(self._report_for(loc) for loc in self.locations), return_exceptions=True
        )
        reports: list[WeatherReport] = []
        errors: list[FeedUnavailable] = []
        seen: set[str] = set()
        for loc, result in zip(self.locations, results, strict=True):
            if isinstance(result, WeatherReport):
                if result.station_id in seen:
                    log.info(
                        "weather: %s resolved to duplicate station %s", loc.name, result.station_id
                    )
                    continue
                seen.add(result.station_id)
                reports.append(result)
            elif isinstance(result, FeedUnavailable):
                log.warning("weather: skipping %s: %s", loc.name, result.message)
                errors.append(result)
            elif isinstance(result, BaseException):
                # gather() only hands back exceptions raised inside _report_for; anything
                # not already wrapped is a programming error, surface it loudly.
                raise result
        if not reports:
            first = errors[0] if errors else None
            raise FeedUnavailable(
                self.name,
                "no weather station could be fetched: "
                + "; ".join(
                    f"{loc.name}: {err.message}"
                    for loc, err in zip(self.locations, errors, strict=False)
                ),
                kind=first.kind if first else ErrorKind.INTERNAL,
                url=first.url if first else self.source_url,
                upstream_status=first.upstream_status if first else None,
                retry_after_s=first.retry_after_s if first else None,
            )
        latest = max(r.observation.observed_at for r in reports)
        return Snapshot[WeatherReport](
            feed=self.name,
            fetched_at=fetched_at,
            stale_after=fetched_at + self.ttl,
            source_url=self.source_url,
            records=reports,
            upstream_generated_at=latest,
            latency_ms=round((time.perf_counter() - started) * 1000, 1),
        )

    # -- per-location pipeline ------------------------------------------------

    async def _get_json(self, url: str) -> Any:
        resp = await get_with_retry(
            self._client,
            url,
            feed=self.name,
            retries=self._settings.http_retries,
            headers={"Accept": "application/geo+json"},
            backoff_s=self.backoff_s,
        )
        try:
            return resp.json()
        except ValueError as exc:
            raise FeedUnavailable(
                self.name,
                f"non-JSON body from {url}: {exc}",
                kind=ErrorKind.UPSTREAM_PARSE,
                url=url,
                upstream_status=resp.status_code,
            ) from exc

    async def _get_stations(self, url: str) -> Any:
        """GET the stations list, re-requesting a transient empty ``features`` list."""
        body = await self._get_json(url)
        for attempt in range(1, STATIONS_EMPTY_RETRIES + 1):
            if station_features(body):
                break
            log.warning(
                "weather: %s returned an empty station list; retry %d/%d",
                url,
                attempt,
                STATIONS_EMPTY_RETRIES,
            )
            if self.backoff_s:
                await asyncio.sleep(self.backoff_s * attempt)
            body = await self._get_json(url)
        return body

    async def _hourly_for(self, loc: Location, url: object) -> list[WeatherHourlyPeriod]:
        """The hourly forecast for one location, or ``[]`` (logged) if it cannot be had.

        Failure is isolated on purpose (contracts 0.2.0, ``WeatherReport.hourly``):
        the observation, 12 h forecast and alerts are real and still ship.
        """
        if not isinstance(url, str) or not url:
            log.warning("weather: %s: /points gave no forecastHourly URL; hourly=[]", loc.name)
            return []
        try:
            return parse_hourly(await self._get_json(url), now_utc())
        except FeedUnavailable as exc:
            log.warning(
                "weather: %s: hourly forecast unavailable (%s): %s; hourly=[]",
                loc.name,
                exc.kind.value,
                exc.message,
            )
        except (ValidationError, ValueError, TypeError, KeyError) as exc:
            log.warning(
                "weather: %s: hourly forecast unparseable from %s: %s; hourly=[]",
                loc.name,
                url,
                exc,
            )
        return []

    async def _report_for(self, loc: Location) -> WeatherReport:
        points_url = f"{self.base}/points/{loc.lat:.4f},{loc.lon:.4f}"
        try:
            points = _props(await self._get_json(points_url), "points")
            stations_url = points.get("observationStations")
            forecast_url = points.get("forecast")
            if not isinstance(stations_url, str) or not isinstance(forecast_url, str):
                raise ValueError("points: missing observationStations / forecast URLs")
            station = select_station(await self._get_stations(stations_url), loc.lat, loc.lon)
            obs_url = f"{self.base}/stations/{station.id}/observations/latest"
            alerts_url = f"{self.base}/alerts/active?point={loc.lat:.4f},{loc.lon:.4f}"
            hourly_url = points.get("forecastHourly")
            obs_body, forecast_body, alerts_body, hourly = await asyncio.gather(
                self._get_json(obs_url),
                self._get_json(forecast_url),
                self._get_json(alerts_url),
                self._hourly_for(loc, hourly_url),
            )
            return WeatherReport(
                lat=station.lat,
                lon=station.lon,
                station_id=station.id,
                station_name=station.name,
                observation=parse_observation(obs_body),
                forecast=parse_forecast(forecast_body),
                alerts=parse_alerts(alerts_body),
                hourly=hourly,
            )
        except FeedUnavailable:
            raise
        except (ValidationError, ValueError, TypeError, KeyError) as exc:
            raise FeedUnavailable(
                self.name,
                f"{loc.name}: {exc}",
                kind=ErrorKind.UPSTREAM_PARSE,
                url=points_url,
            ) from exc


__all__ = [
    "DEFAULT_LOCATIONS",
    "HOURLY_PERIODS",
    "STATIONS_EMPTY_RETRIES",
    "Location",
    "WeatherAdapter",
    "convert_quantity",
    "forecast_temperature_c",
    "parse_alerts",
    "parse_forecast",
    "parse_hourly",
    "parse_observation",
    "parse_wind_speed_kmh",
    "select_station",
    "station_features",
]

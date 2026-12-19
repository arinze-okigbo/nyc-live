"""Runtime settings. All secrets come from env / .env; nothing is hardcoded."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    user_agent: str = Field(
        default="nyc-live/0.1 (https://github.com/arinze-okigbo/nyc-live)",
        alias="NYC_LIVE_USER_AGENT",
        description="weather.gov rejects requests without a descriptive User-Agent.",
    )
    data_dir: Path = Field(default=Path("./data"), alias="NYC_LIVE_DATA_DIR")
    duckdb_path: Path = Field(default=Path("./data/nyc_live.duckdb"), alias="NYC_LIVE_DUCKDB_PATH")
    http_timeout_s: float = Field(default=15.0, alias="NYC_LIVE_HTTP_TIMEOUT_S")
    http_retries: int = Field(default=2, alias="NYC_LIVE_HTTP_RETRIES", ge=0, le=5)

    socrata_app_token: str | None = Field(default=None, alias="SOCRATA_APP_TOKEN")
    mta_bus_time_api_key: str | None = Field(default=None, alias="MTA_BUS_TIME_API_KEY")
    ny511_api_key: str | None = Field(default=None, alias="NY511_API_KEY")

    # upstream base URLs (verified in the brief; override only for tests)
    dot_cameras_base: str = Field(
        default="https://webcams.nyctmc.org/api/cameras", alias="NYC_LIVE_DOT_CAMERAS_BASE"
    )
    mta_gtfs_base: str = Field(
        default="https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds",
        alias="NYC_LIVE_MTA_GTFS_BASE",
    )
    mta_static_gtfs_url: str = Field(
        default="https://rrgtfsfeeds.s3.amazonaws.com/gtfs_subway.zip",
        alias="NYC_LIVE_MTA_STATIC_GTFS_URL",
        description=(
            "Static GTFS zip for subway stops. Overridable like every other upstream so "
            "mta_subway_stops can be redirected or killed by env; the legacy web.mta.info "
            "URL now returns 403 from MTA."
        ),
    )
    citibike_gbfs_root: str = Field(
        default="https://gbfs.citibikenyc.com/gbfs/gbfs.json", alias="NYC_LIVE_CITIBIKE_GBFS_ROOT"
    )
    # --- contracts 0.2.0 upstreams (all verified live 2026-12-17) ---
    # LIRR / Metro-North realtime and alerts live under mta_gtfs_base as the slugs
    # lirr%2Fgtfs-lirr, mnr%2Fgtfs-mnr, camsys%2Flirr-alerts, camsys%2Fmnr-alerts.
    lirr_static_gtfs_url: str = Field(
        default="https://rrgtfsfeeds.s3.amazonaws.com/gtfslirr.zip",
        alias="NYC_LIVE_LIRR_STATIC_GTFS_URL",
        description="LIRR static GTFS (stops, routes, trips) for joining realtime to names.",
    )
    mnr_static_gtfs_url: str = Field(
        default="https://rrgtfsfeeds.s3.amazonaws.com/gtfsmnr.zip",
        alias="NYC_LIVE_MNR_STATIC_GTFS_URL",
        description="Metro-North static GTFS (stops, routes, trips).",
    )
    nyc_ferry_gtfs_rt_base: str = Field(
        default="https://nycferry.connexionz.net/rtt/public/utility/gtfsrealtime.aspx",
        alias="NYC_LIVE_NYC_FERRY_GTFS_RT_BASE",
        description="NYC Ferry GTFS-rt; append /tripupdate or /vehicleposition.",
    )
    nyc_ferry_static_gtfs_url: str = Field(
        default="https://nycferry.connexionz.net/rtt/public/resource/gtfs.zip",
        alias="NYC_LIVE_NYC_FERRY_STATIC_GTFS_URL",
    )
    ny511_events_url: str = Field(
        default="https://511ny.org/api/getevents",
        alias="NYC_LIVE_NY511_EVENTS_URL",
        description=(
            "511NY traffic events. Key-gated on NY511_API_KEY since 511ny.org was "
            "replatformed (~2026-12-09); the legacy default now serves the web app, and the "
            "adapter fails loud on that HTML. Set this to the feed URL in NYSDOT's developer "
            "documentation once access is granted (https://511ny.org/help/24)."
        ),
    )
    air_quality_base: str = Field(
        default="https://air-quality-api.open-meteo.com/v1/air-quality",
        alias="NYC_LIVE_AIR_QUALITY_BASE",
    )
    socrata_base: str = Field(
        default="https://data.cityofnewyork.us", alias="NYC_LIVE_SOCRATA_BASE"
    )
    weather_base: str = Field(default="https://api.weather.gov", alias="NYC_LIVE_WEATHER_BASE")
    mta_bus_time_base: str = Field(
        default="https://bustime.mta.info/api/siri",
        alias="NYC_LIVE_MTA_BUS_TIME_BASE",
        description=(
            "MTA Bus Time SIRI base. The bus feed is a deferred, key-gated stub, but its "
            "URL is configurable like every other upstream so it cannot repeat the "
            "import-time binding that made mta_subway_stops unredirectable."
        ),
    )

    live_tests: bool = Field(default=False, alias="NYC_LIVE_TESTS")

    density_spool_dir_override: Path | None = Field(
        default=None,
        alias="NYC_LIVE_DENSITY_SPOOL_DIR",
        description=(
            "Where lock-free density samples are spooled as Parquet (the in-dashboard "
            "sampler writes here; every reader unions it with `density_samples`). "
            "Defaults to $NYC_LIVE_DATA_DIR/density_spool."
        ),
    )

    metric_spool_dir_override: Path | None = Field(
        default=None,
        alias="NYC_LIVE_METRIC_SPOOL_DIR",
        description=(
            "Where lock-free metric samples are spooled as Parquet (the in-dashboard metric "
            "sampler writes here; baseline and history readers union it with "
            "`metric_samples`). Defaults to $NYC_LIVE_DATA_DIR/metric_spool."
        ),
    )

    @model_validator(mode="after")
    def _duckdb_follows_data_dir(self) -> Settings:
        """Unless NYC_LIVE_DUCKDB_PATH is set, the warehouse lives in NYC_LIVE_DATA_DIR.

        Setting only NYC_LIVE_DATA_DIR used to leave the DuckDB file at ./data, so two
        processes started from different directories read different warehouses.
        """
        if "duckdb_path" not in self.model_fields_set:
            self.duckdb_path = self.data_dir / "nyc_live.duckdb"
        return self

    @property
    def archive_dir(self) -> Path:
        return self.data_dir / "archive"

    @property
    def density_spool_dir(self) -> Path:
        return self.density_spool_dir_override or self.data_dir / "density_spool"

    @property
    def metric_spool_dir(self) -> Path:
        return self.metric_spool_dir_override or self.data_dir / "metric_spool"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()

# Recording the commuter-rail fixtures (LIRR, Metro-North, alerts)

Recorded **2026-12-17 19:16 UTC** (14:16 ET, Thursday) by the feed-transit lane, from the
repo root's network, keyless, with the adapters' User-Agent. Every fixture is a trimmed copy
of a real response: whole protobuf entities and byte-identical CSV lines only. Nothing was
hand-written or edited. Tests never contact the network.

## 1. Download

```bash
UA='nyc-live/0.1 (https://github.com/arinze-okigbo/nyc-live)'
B='https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds'
REC=$(mktemp -d)
for s in lirr%2Fgtfs-lirr mnr%2Fgtfs-mnr camsys%2Flirr-alerts camsys%2Fmnr-alerts; do
  curl -fsS -H "User-Agent: $UA" "$B/$s" -o "$REC/$(echo $s | sed 's/%2F/__/').pb"
done
F='https://nycferry.connexionz.net/rtt/public/utility/gtfsrealtime.aspx'
curl -fsS -H "User-Agent: $UA" "$F/tripupdate"      -o "$REC/ferry_tripupdate.pb"
curl -fsS -H "User-Agent: $UA" "$F/vehicleposition" -o "$REC/ferry_vehicleposition.pb"
curl -fsS -H "User-Agent: $UA" https://rrgtfsfeeds.s3.amazonaws.com/gtfslirr.zip -o "$REC/static_rrgtfsfeeds_gtfslirr.zip"
curl -fsS -H "User-Agent: $UA" https://rrgtfsfeeds.s3.amazonaws.com/gtfsmnr.zip  -o "$REC/static_rrgtfsfeeds_gtfsmnr.zip"
curl -fsS -H "User-Agent: $UA" https://nycferry.connexionz.net/rtt/public/resource/gtfs.zip -o "$REC/static_nycferry_gtfs.zip"
```

`%2F` is sent verbatim, exactly like the NYCT slugs (see `../RECORD.md`).

What came back (HTTP 200 for all):

| Response | Bytes | Header timestamp | Entities |
|---|---|---|---|
| `lirr%2Fgtfs-lirr` | 74,916 | 1797534971 (19:16:11 UTC) | 141 trip_update + 62 vehicle |
| `mnr%2Fgtfs-mnr` | 178,691 | 1797534963 (19:16:03 UTC) | 304, each with BOTH trip_update and vehicle |
| `camsys%2Flirr-alerts` | 7,252 | 1797518438 (14:40:38 UTC, 4.6 h old) | 8 alerts |
| `camsys%2Fmnr-alerts` | 13,464 | 1797527395 (17:09:55 UTC, 2.1 h old) | 13 alerts |
| `gtfslirr.zip` | 1,723,833 | Last-Modified Wed, 16 Dec 2026 17:01:54 GMT | |
| `gtfsmnr.zip` | 2,914,039 | Last-Modified Thu, 17 Dec 2026 13:35:29 GMT | |

## 2. Trim

Run the script below as `uv run python -I trim.py "$REC" .` (it writes both this directory
and `../ferry/`). What it keeps:

* `lirr-gtfs-lirr.pb`: the `_T`/`_V` entities of five trips, chosen to cover every rule:
  * `GO203_26_452_2971_METS`: position inside NYC, delay on every stop.
  * `GO203_26_8`: serves an NYC stop, position near Montauk (inside the metro sanity box, outside NYC). Stop `102` is a `NO_DATA` update with no times and no delay.
  * `GO203_26_1752`: NYC stops, with two `NO_DATA` stops.
  * `GO203_26_93` and `GO203_26_74`: no stop inside the NYC bbox, so the adapter drops them. `_74` is a trip update only.
* `lirr-gtfs-lirr-header-only.pb`: the same response with every entity removed (the zero-trips fault case).
* `mnr-gtfs-mnr.pb`: five whole entities:
  * train `1244`: no position, no status, no delay.
  * `1332`: delay published, position in the metro box.
  * `1336`: position inside NYC.
  * `1734`: New Canaan branch, no NYC stop, so it is dropped.
  * `5163`: train number absent from static `trips.txt`.
* `lirr-alerts.pb`, `mnr-alerts.pb`: the complete responses, untrimmed.
* `gtfslirr_trimmed.zip`: `stops.txt`, `routes.txt`, `trips.txt` cut to the rows the trimmed LIRR realtime references (stops by stop_id, trips by trip_id, routes by route_id).
* `gtfsmnr_trimmed.zip`: the same, except trips are selected by `(route_id, trip_short_name)` = (realtime route_id, train number). This is because MNR realtime trip_ids are not static trip_ids (0 of 304 matched).

SHA-256 of the untrimmed recordings, for anyone re-deriving the fixtures:

```
c90c029055e1bd61e4d8cc9544b48fb9878016811cf6f914134a5aa13d1485a3  camsys__lirr-alerts.pb
e6d3a736c225c213ecbe7c9a1954a8b845c88dd34c0e4b8245d4bfb995164903  camsys__mnr-alerts.pb
a59954cb826883b61abe2242d03ed737509401b0d32eed09940c24484d633c44  ferry_tripupdate.pb
8ee216404ddb6d6f7ee7f076e09fc6dc4107e70536028c49f74c782d6b4af591  ferry_vehicleposition.pb
810e8fa89ed8ec5af264e952d8167451e837a6b290c6ae475d84e5f0e0a3655d  lirr__gtfs-lirr.pb
3d12c51c72856bfb77c604676c853bb5115f57b8c50172c3633bddc2117b8002  mnr__gtfs-mnr.pb
6abc2d56b6b389b1ced2c4982e722abdf032b10de4181237da0647f49d3705e5  static_nycferry_gtfs.zip
e7e12591d6c0c4347c36171289c11ab7f48a646ade1756e7fcb652c28a9bc3e6  static_rrgtfsfeeds_gtfslirr.zip
07fd77be7944903696b49b3ea21ec2e897395cf1d137cdf75454b8a36f623117  static_rrgtfsfeeds_gtfsmnr.zip
```

### trim.py

```python
"""Trim recorded LIRR / MNR / NYC Ferry responses into test fixtures.

Usage: python -I trim.py <recordings_dir> <repo_root>
Keeps whole protobuf entities and whole, byte-identical CSV lines. Never edits values.
"""

import csv
import io
import sys
import zipfile
from pathlib import Path

from google.transit import gtfs_realtime_pb2 as g

REC = Path(sys.argv[1])
ROOT = Path(sys.argv[2])
RAIL = ROOT / "tests/fixtures/transit/rail"
FERRY = ROOT / "tests/fixtures/transit/ferry"
RAIL.mkdir(parents=True, exist_ok=True)
FERRY.mkdir(parents=True, exist_ok=True)

LIRR_TRIPS = {
    "GO203_26_452_2971_METS",
    "GO203_26_8",
    "GO203_26_1752",
    "GO203_26_93",
    "GO203_26_74",
}
MNR_ENTITY_IDS = {"1244", "1332", "1336", "1734", "5163"}


def load(path: Path) -> g.FeedMessage:
    m = g.FeedMessage()
    m.ParseFromString(path.read_bytes())
    return m


def keep(m: g.FeedMessage, pred) -> g.FeedMessage:
    kept = [e for e in m.entity if pred(e)]
    out = g.FeedMessage()
    out.CopyFrom(m)
    del out.entity[:]
    out.entity.extend(kept)
    return out


def trip_id(e) -> str:
    return e.trip_update.trip.trip_id if e.HasField("trip_update") else e.vehicle.trip.trip_id


def filter_csv(src: zipfile.ZipFile, name: str, pred) -> bytes:
    """Header line plus every original line whose parsed row satisfies pred, byte-for-byte."""
    raw = src.read(name)
    text = raw.decode("utf-8-sig")
    bom = raw.startswith(b"\xef\xbb\xbf")
    lines = text.splitlines(keepends=True)
    header = next(csv.reader([lines[0]]))
    out = [lines[0]]
    for line in lines[1:]:
        if not line.strip():
            continue
        row = dict(zip(header, next(csv.reader([line])), strict=False))
        if pred(row):
            out.append(line)
    body = "".join(out).encode("utf-8")
    return (b"\xef\xbb\xbf" + body) if bom else body


def write_zip(dst: Path, members: dict[str, bytes]) -> None:
    with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as z:
        for name, data in members.items():
            z.writestr(name, data)


def referenced(m: g.FeedMessage) -> tuple[set[str], set[str], set[str], set[str]]:
    stops, trips, routes, vehicles = set(), set(), set(), set()
    for e in m.entity:
        if e.HasField("trip_update"):
            tu = e.trip_update
            trips.add(tu.trip.trip_id)
            if tu.trip.route_id:
                routes.add(tu.trip.route_id)
            stops.update(s.stop_id for s in tu.stop_time_update if s.stop_id)
            if tu.vehicle.id:
                vehicles.add(tu.vehicle.id)
        if e.HasField("vehicle"):
            vp = e.vehicle
            if vp.trip.trip_id:
                trips.add(vp.trip.trip_id)
            if vp.stop_id:
                stops.add(vp.stop_id)
            if vp.vehicle.id:
                vehicles.add(vp.vehicle.id)
    return stops, trips, routes, vehicles


# --- LIRR ---------------------------------------------------------------------------
lirr = keep(load(REC / "lirr__gtfs-lirr.pb"), lambda e: trip_id(e) in LIRR_TRIPS)
(RAIL / "lirr-gtfs-lirr.pb").write_bytes(lirr.SerializeToString())
(RAIL / "lirr-gtfs-lirr-header-only.pb").write_bytes(
    keep(load(REC / "lirr__gtfs-lirr.pb"), lambda e: False).SerializeToString()
)
stops, trips, routes, _ = referenced(lirr)
z = zipfile.ZipFile(REC / "static_rrgtfsfeeds_gtfslirr.zip")
lirr_trips_csv = filter_csv(z, "trips.txt", lambda r: r["trip_id"] in trips)
routes |= {r["route_id"] for r in csv.DictReader(io.StringIO(lirr_trips_csv.decode("utf-8-sig")))}
write_zip(
    RAIL / "gtfslirr_trimmed.zip",
    {
        "stops.txt": filter_csv(z, "stops.txt", lambda r: r["stop_id"] in stops),
        "routes.txt": filter_csv(z, "routes.txt", lambda r: r["route_id"] in routes),
        "trips.txt": lirr_trips_csv,
    },
)

# --- MNR (TU + VP share one entity; the VP trip_id / vehicle id is the train number) --
mnr = keep(load(REC / "mnr__gtfs-mnr.pb"), lambda e: e.id in MNR_ENTITY_IDS)
(RAIL / "mnr-gtfs-mnr.pb").write_bytes(mnr.SerializeToString())
stops, _trips, routes, vehicles = referenced(mnr)
z = zipfile.ZipFile(REC / "static_rrgtfsfeeds_gtfsmnr.zip")
mnr_pairs = {
    (e.trip_update.trip.route_id, e.vehicle.vehicle.id) for e in mnr.entity if e.HasField("vehicle")
}
write_zip(
    RAIL / "gtfsmnr_trimmed.zip",
    {
        "stops.txt": filter_csv(z, "stops.txt", lambda r: r["stop_id"] in stops),
        "routes.txt": filter_csv(z, "routes.txt", lambda r: r["route_id"] in routes),
        "trips.txt": filter_csv(
            z, "trips.txt", lambda r: (r["route_id"], r["trip_short_name"]) in mnr_pairs
        ),
    },
)

# --- alerts: whole responses --------------------------------------------------------
for name in ("lirr-alerts", "mnr-alerts"):
    (RAIL / f"{name}.pb").write_bytes((REC / f"camsys__{name}.pb").read_bytes())

# --- NYC Ferry: whole realtime responses (24 TU / 18 VP) -------------------------------
tu = load(REC / "ferry_tripupdate.pb")
vp = load(REC / "ferry_vehicleposition.pb")
(FERRY / "tripupdate.pb").write_bytes((REC / "ferry_tripupdate.pb").read_bytes())
(FERRY / "vehicleposition.pb").write_bytes((REC / "ferry_vehicleposition.pb").read_bytes())
(FERRY / "tripupdate-header-only.pb").write_bytes(keep(tu, lambda e: False).SerializeToString())
(FERRY / "vehicleposition-header-only.pb").write_bytes(
    keep(vp, lambda e: False).SerializeToString()
)
s1, t1, _, _ = referenced(tu)
s2, t2, _, _ = referenced(vp)
stops, trips = s1 | s2, t1 | t2
z = zipfile.ZipFile(REC / "static_nycferry_gtfs.zip")
ferry_trips_csv = filter_csv(z, "trips.txt", lambda r: r["trip_id"] in trips)
routes = {r["route_id"] for r in csv.DictReader(io.StringIO(ferry_trips_csv.decode("utf-8-sig")))}
write_zip(
    FERRY / "nycferry_gtfs_trimmed.zip",
    {
        "stops.txt": filter_csv(z, "stops.txt", lambda r: r["stop_id"] in stops),
        "routes.txt": filter_csv(z, "routes.txt", lambda r: r["route_id"] in routes),
        "trips.txt": ferry_trips_csv,
        "calendar.txt": z.read("calendar.txt"),
        "calendar_dates.txt": z.read("calendar_dates.txt"),
        "stop_times.txt": filter_csv(z, "stop_times.txt", lambda r: r["trip_id"] in trips),
    },
)

for p in sorted([*RAIL.iterdir(), *FERRY.iterdir()]):
    print(p.relative_to(ROOT), p.stat().st_size)
```

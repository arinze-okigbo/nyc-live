# Recording the NYC Ferry fixtures

Recorded **2026-12-17 19:16 UTC** (14:16 ET, Thursday) together with the rail fixtures.
Download commands and the trim script are in `../rail/RECORD.md` (one script writes both
directories). Every fixture is a real response or a trim of one, never hand-written.

| Response | Bytes | Header timestamp | Contents |
|---|---|---|---|
| `.../gtfsrealtime.aspx/tripupdate` | 1,339 | 1797534969 (19:16:09 UTC) | 24 trip updates, every `route_id` empty, no `delay` |
| `.../gtfsrealtime.aspx/vehicleposition` | 937 | 1797534969 | 18 vehicles, all with position; 5 with empty `trip_id` |
| `.../resource/gtfs.zip` | 84,566 | feed_info `feed_version` 20261217 | full static bundle |

Files:

* `tripupdate.pb`, `vehicleposition.pb`: the complete responses, untrimmed (byte-identical, so their SHA-256 matches the recordings listed in `../rail/RECORD.md`).
* `tripupdate-header-only.pb`, `vehicleposition-header-only.pb`: the same responses with every entity removed and the real header kept. They drive the empty-feed rule in two cases:
  * at the recorded time, the schedule has these trips under way, so the adapter raises;
  * at 03:00 ET, nothing is scheduled, so an empty snapshot is returned.
* `nycferry_gtfs_trimmed.zip`: from the real bundle, `stops.txt`, `routes.txt` and `trips.txt` cut to the rows the realtime references. `stop_times.txt` is cut to those trips' rows, and `calendar.txt` and `calendar_dates.txt` are kept whole. The last three exist only for the empty-feed rule, which checks the schedule.

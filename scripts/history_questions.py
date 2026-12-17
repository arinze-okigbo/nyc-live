"""Answer historical questions from the local warehouse alone (no upstream fetch).

    uv run python scripts/history_questions.py            # Q1 + Q2 (Socrata backfill)
    uv run python scripts/history_questions.py --run      # also Q3 (collection run)

Prints each answer with its sample counts and provenance. Exits 1 if any answer is
Missing, so a "pass" here means the warehouse really held the data.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import timedelta
from typing import Any

from nyc_live.config import get_settings
from nyc_live.contracts import now_utc
from nyc_live.services.registry import build_services, open_store_for_reader
from nyc_live.services.semantic.history import history_query
from nyc_live.services.semantic.types import Missing, SemanticAnswer
from nyc_live.services.semantic.unusual import is_it_unusual

BOROUGHS = ("BRONX", "BROOKLYN", "MANHATTAN", "QUEENS", "STATEN ISLAND")


def _first_section(ans: SemanticAnswer) -> Any:
    return next(iter(ans.sections.values()))


def _show(title: str, ans: SemanticAnswer) -> bool:
    sec = _first_section(ans)
    ok = not isinstance(sec, Missing)
    print(f"\n## {title}\n" + "\n".join(ans.summary))
    for key, s in ans.sections.items():
        if isinstance(s, Missing):
            print(f"  {key}: MISSING {s.reason}: {s.message}")
    return ok


def _series_line(ans: SemanticAnswer) -> str:
    sec = _first_section(ans)
    if isinstance(sec, Missing):
        return f"MISSING {sec.reason}"
    d = sec.data
    stamp = (lambda t: t[11:16] + "Z") if d["bucket"] == "hour" else (lambda t: t[:10])
    pts = ", ".join(f"{stamp(p['ts'])}={p['value']:.0f}" for p in d["series"])
    n = sum(p["n_samples"] for p in d["series"])
    return f"{d['scope_id']}: {pts}  (buckets={d['row_count']}, samples={n})"


async def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", action="store_true", help="also answer Q3 from the collection run")
    args = ap.parse_args(argv)
    settings = get_settings()
    store = open_store_for_reader(settings)
    if store is None:
        print("no warehouse at", settings.duckdb_path)
        return 1
    services = build_services(settings, store=store)
    ok = True
    try:
        end = now_utc()
        start = end - timedelta(days=8)
        print("# Q1. How many 311 requests did each borough file per day over the last week?")
        for b in BOROUGHS:
            a = history_query(
                services, metric="nyc311.requests", scope_type="borough", scope_id=b,
                start=start, end=end, bucket="day", agg="sum",
            )  # fmt: skip
            ok &= not isinstance(_first_section(a), Missing)
            print(" ", _series_line(a))

        print("\n# Q2. Was the latest complete crash day unusual for its weekday?")
        latest = store.execute(
            "SELECT max(ts) FROM metric_samples WHERE metric = 'collisions.crashes' "
            "AND scope_type = 'city'"
        )[0][0]
        if latest is None:
            print("  no collisions.crashes rows")
            ok = False
        else:
            a = await is_it_unusual(services, metric="collisions.crashes", at=latest)
            ok &= _show(f"collisions.crashes on {latest.date()}", a)
            for key, s in a.sections.items():
                if not isinstance(s, Missing) and key.endswith("city:nyc"):
                    print("  city detail:", json.dumps(s.data, default=str))

        if args.run:
            print("\n# Q3. Citi Bike and subway alerts hour by hour over the collection run")
            for metric in ("citibike.bikes_available", "subway.alerts_active"):
                a = history_query(
                    services, metric=metric, start=end - timedelta(hours=3), end=end,
                    bucket="hour", agg="avg",
                )  # fmt: skip
                ok &= not isinstance(_first_section(a), Missing)
                print(f"  {metric}:", _series_line(a))
    finally:
        await services.aclose()
        store.close()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))

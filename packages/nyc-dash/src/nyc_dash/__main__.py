"""`nyc-dash` console script: serve the dashboard with uvicorn.

nyc-dash                      # http://127.0.0.1:8080
nyc-dash --host 0.0.0.0 --port 9000
nyc-dash --reload             # auto-reload on source / static changes
nyc-dash record-demo --out DIR   # record the live envelopes for demo mode
nyc-dash --demo [DIR]         # replay a recorded snapshot, no network (default: bundled)
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

import uvicorn

from nyc_dash import demo as demo_mod
from nyc_dash.app import create_app
from nyc_live import services as svc_api

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8080
APP_IMPORT_STRING = "nyc_dash.app:app"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nyc-dash",
        description="Serve the nyc-live dashboard (FastAPI + MapLibre GL / deck.gl).",
    )
    parser.add_argument(
        "--host", default=DEFAULT_HOST, help=f"bind address (default {DEFAULT_HOST})"
    )
    parser.add_argument(
        "--port", type=int, default=DEFAULT_PORT, help=f"bind port (default {DEFAULT_PORT})"
    )
    parser.add_argument(
        "--reload",
        action="store_true",
        help="reload on changes to the package source and static assets (development)",
    )
    parser.add_argument(
        "--log-level",
        default="info",
        choices=["critical", "error", "warning", "info", "debug", "trace"],
        help="uvicorn log level (default info)",
    )
    parser.add_argument(
        "--demo",
        nargs="?",
        const=str(demo_mod.DEFAULT_DEMO_DIR),
        default=None,
        metavar="DIR",
        help="serve a recorded snapshot instead of live feeds (default: the bundled one)",
    )
    return parser


def build_record_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nyc-dash record-demo",
        description="Record the current live envelopes as a demo snapshot.",
    )
    parser.add_argument("--out", type=Path, required=True, help="directory to write into")
    return parser


def record_demo(out: Path) -> dict[str, object]:
    async def run() -> dict[str, object]:
        svc = svc_api.build_services()
        try:
            return await demo_mod.record(svc, out)
        finally:
            await svc.aclose()

    return asyncio.run(run())


def main(argv: list[str] | None = None) -> None:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["record-demo"]:
        out = build_record_parser().parse_args(argv[1:]).out
        manifest = record_demo(out)
        feeds = manifest["feeds"]
        assert isinstance(feeds, dict)
        print(f"recorded {len(feeds)} feeds to {out} at {manifest['recorded_at']}")
        return
    args = build_parser().parse_args(argv)
    if args.demo is not None:
        if args.reload:
            raise SystemExit("--demo and --reload cannot be combined")
        try:
            demo_app = create_app(demo=args.demo)
        except FileNotFoundError as exc:
            raise SystemExit(str(exc)) from exc
        print(f"nyc-dash DEMO serving {args.demo} on http://{args.host}:{args.port}")
        uvicorn.run(demo_app, host=args.host, port=args.port, log_level=args.log_level)
        return
    print(f"nyc-dash serving on http://{args.host}:{args.port} (API docs at /docs)")
    uvicorn.run(
        APP_IMPORT_STRING,
        host=args.host,
        port=args.port,
        reload=args.reload,
        reload_dirs=[str(Path(__file__).parent)] if args.reload else None,
        log_level=args.log_level,
    )


if __name__ == "__main__":
    main()

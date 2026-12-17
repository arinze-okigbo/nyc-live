"""`nyc-mcp` console script: stdio transport by default, `--http` optional.

stdout is the MCP wire on stdio, so all logging goes to stderr.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from pathlib import Path

import uvicorn

from nyc_live.config import get_settings
from nyc_mcp import __version__
from nyc_mcp.http_guard import (
    DEFAULT_BURST,
    build_http_app,
    is_loopback,
    parse_rate_limit,
    parse_tokens,
    tool_timeout_from_env,
)
from nyc_mcp.server import create_server

log = logging.getLogger("nyc_mcp")

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="nyc-mcp",
        description=(
            "MCP server for NYC live civic data (cameras, subway, Citi Bike, 311, weather, "
            "DuckDB warehouse). Speaks stdio by default; use --http for Streamable HTTP."
        ),
        epilog=(
            "HTTP auth: NYC_MCP_TOKENS (comma-separated) or --token-file; required when --host is\n"
            "not loopback. NYC_MCP_RATE_LIMIT (default 60/min, burst 20) is per token;\n"
            "NYC_MCP_TOOL_TIMEOUT_S (default 30) bounds each tool call.\n\n"
            "Register with Claude Code:\n"
            "  claude mcp add nyc-live -- uv run --directory <repo> nyc-mcp\n"
            "Reads NYC_LIVE_* / *_API_KEY settings from the environment or .env "
            "(see .env.example). The DuckDB file at NYC_LIVE_DUCKDB_PATH is opened read-only "
            "when it exists and created with the schema when it does not."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--version", action="version", version=f"nyc-mcp {__version__}")
    p.add_argument("--http", action="store_true", help="serve Streamable HTTP instead of stdio")
    p.add_argument(
        "--host", default=DEFAULT_HOST, help=f"bind host for --http (default {DEFAULT_HOST})"
    )
    p.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"bind port for --http (default {DEFAULT_PORT})",
    )
    p.add_argument("--path", default="/mcp", help="URL path for --http (default /mcp)")
    p.add_argument(
        "--token-file",
        type=Path,
        default=None,
        help="file of bearer tokens for --http, one per line (adds to NYC_MCP_TOKENS)",
    )
    p.add_argument(
        "--log-level",
        default="INFO",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        help="log level for stderr (default INFO)",
    )
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.http:
        try:
            tokens = parse_tokens(os.environ.get("NYC_MCP_TOKENS"), args.token_file)
            rate = parse_rate_limit(os.environ.get("NYC_MCP_RATE_LIMIT"))
            timeout = tool_timeout_from_env()
        except (OSError, ValueError) as e:
            print(f"nyc-mcp: {e}", file=sys.stderr)
            raise SystemExit(2) from None
        if not tokens and not is_loopback(args.host):
            print(
                f"nyc-mcp: refusing to serve --http on non-loopback host {args.host!r} with no "
                "bearer token. Set NYC_MCP_TOKENS or pass --token-file.",
                file=sys.stderr,
            )
            raise SystemExit(2)
        if not tokens:
            log.warning("serving --http on loopback with NO authentication (no tokens configured)")
        server = create_server(settings=get_settings(), tool_timeout_s=timeout)
        app = build_http_app(
            server,
            path=args.path,
            tokens=tokens,
            version=__version__,
            rate_per_s=rate,
            burst=DEFAULT_BURST,
        )
        uvicorn.run(
            app, host=args.host, port=args.port, log_level=args.log_level.lower(), lifespan="on"
        )
        return
    server = create_server(settings=get_settings(), tool_timeout_s=tool_timeout_from_env())
    server.run(transport="stdio", show_banner=False, log_level=args.log_level.lower())


if __name__ == "__main__":
    main()

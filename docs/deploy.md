# Deploying nyc-live

Status: **built and run in the development environment on 2026-12-18**, with Docker 29.9.3
and Compose v5.7.1. Details are in `docs/verification.md`.

- Image: 700 MB. Runs as uid 10001, and torch is not installed.
- `nyc-mcp --http` in the container:
  - `/healthz` returns 200.
  - `/mcp` returns 401 without a token and 200 with one.
  - Claude Code over HTTP shows `√ Connected`.
  - The token never appears in the logs.
- `nyc-dash` in the container served fresh live data.
- Compose: `init` exited 0, `mcp` reported `healthy`, `dash` served on 8080, and the
  `collect` profile's `nyc-collect once` wrote rows to the volume.
- The sandbox build added the proxy CA in a scratch copy of the Dockerfile, as its header
  explains. On a normal network the file builds as is.
- No memory or CPU figure on a small VPS has been measured.

What the image contains: `nyc-live` (the shared library), `nyc-mcp`, `nyc-dash` and
`nyc-collect`. It does not contain `nyc-vision`, torch or ultralytics. The vision pipeline is
not deployable from this page.

## What each service needs

| Service | Command | Port | Needs | Store access |
|---|---|---|---|---|
| `init` | `nyc-collect status` | none | `/data` volume | creates `/data/nyc_live.duckdb` with the schema if absent, then exits |
| `mcp` | `nyc-mcp --http --host 0.0.0.0 --port 8000` | 8000 | `NYC_MCP_TOKENS` (required by the compose file) | read-only when the file exists |
| `dash` | `nyc-dash --host 0.0.0.0 --port 8080` | 8080 | nothing | read-only when the file exists |
| `collect` (profile `collect`) | `nyc-collect run --duration 1h --interval 5m` | none | `/data` volume | read-write, holds the write lock |

Optional environment, passed through from `.env`: `NYC_LIVE_USER_AGENT` (weather.gov rejects
requests without a descriptive one; set a real contact address), `SOCRATA_APP_TOKEN`,
`MTA_BUS_TIME_API_KEY`, `NY511_API_KEY`. The two key-gated feeds report `not_configured` when
their key is empty. Keys come from the environment only; see `docs/security.md`.

The DuckDB file defaults to `$NYC_LIVE_DATA_DIR/nyc_live.duckdb` (commit `012c784`), so setting
`NYC_LIVE_DATA_DIR` alone is enough. The image and compose file still set both to `/data`, which
is harmless.

## The DuckDB lock, and why collect is a profile

`docs/warehouse.md`, "Locking":

> DuckDB allows one writer process. While `nyc-collect run` is going, the MCP server and
> the dashboard can't open the file from another process, so they report `no_store`.
> Run collection between sessions, or point the readers at a copy.

Camera density does not go through that lock. The dashboard's sampler writes Parquet parts
under `/data/density_spool`, and every reader (dashboard and MCP, both read-only) unions them
with the `density_samples` table, so density works while both readers hold the file.

Two consequences for compose:

1. The reader policy in `src/nyc_live/services/registry.py::open_store_for_reader` opens the
   file read-only if it exists, and read-write if it does not. On an empty volume the first
   reader would therefore take the write lock and keep it. The `init` service creates the file
   first so both readers open it read-only.
2. A reader that already has the file open read-only will, as far as DuckDB's cross-process
   locking goes, block a writer from opening it. This direction is not stated in the repo
   docs and has not been tested here. The safe sequence is to stop the readers before
   collecting:

```sh
docker compose -f deploy/compose.yaml stop mcp dash
docker compose -f deploy/compose.yaml run --rm collect                       # 1 h by default
docker compose -f deploy/compose.yaml run --rm collect nyc-collect backfill --weeks 10
docker compose -f deploy/compose.yaml start mcp dash
```

While collect runs, no one can query. If you need continuous service plus collection, run the
readers against a copy of the file, which this repo does not automate.

`nyc-collect backfill` and `retention` also need the write lock. The subcommands and flags are
from `packages/nyc-collect/src/nyc_collect/cli.py`.

## A small VPS (1 vCPU, 1 GB)

Measured 2026-12-18 with `docker stats`: the dash container, with the camera density sampler
running (24 cameras every 30 s for the test), used 111 MiB. The sampler loads YOLO11n on ONNX
Runtime, not torch; locally it added about 130 MB to the process (90 MB with its memory arena
off, which is how it ships) and held flat over 7 ticks. The image is 755 MB. The MCP server
has not been measured on its own. Add swap and watch `docker stats` on the first day. Set
`NYC_DASH_DENSITY=off` to drop the sampler if memory is tight.

1. Install Docker Engine and the compose plugin. Open ports 80 and 443 only. The compose file
   binds 8000 and 8080 to `127.0.0.1`, so they are reachable only through the reverse proxy.
2. Clone the repo and create the env file:

   ```sh
   git clone https://github.com/arinze-okigbo/nyc-live && cd nyc-live
   cp .env.example .env
   ```

3. Generate a token and put it in `.env` as `NYC_MCP_TOKENS`:

   ```sh
   python -c "import secrets;print(secrets.token_urlsafe(32))"
   ```

   `NYC_MCP_TOKENS` takes one token or a comma-separated list (`--token-file` takes one per
   line); see `docs/security.md`.
   Set `NYC_LIVE_USER_AGENT` in `.env` too. Never commit `.env`; `.gitignore` and
   `.dockerignore` both exclude it.

4. Build and start:

   ```sh
   docker compose -f deploy/compose.yaml up -d --build
   docker compose -f deploy/compose.yaml ps
   ```

5. Check it from the host:

   ```sh
   curl -s http://127.0.0.1:8000/healthz
   curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8080/
   ```

## TLS with Caddy

Caddy gets and renews certificates itself. Point a DNS A record at the VPS, then in
`/etc/caddy/Caddyfile` (untested here):

```caddyfile
nyc-mcp.example.com {
    reverse_proxy 127.0.0.1:8000 {
        flush_interval -1
    }
}

# The dashboard has no login of its own. Do not publish it without one.
nyc-dash.example.com {
    basic_auth {
        # generate the hash with: caddy hash-password
        viewer <paste-bcrypt-hash-here>
    }
    reverse_proxy 127.0.0.1:8080 {
        flush_interval -1
    }
}
```

`flush_interval -1` stops Caddy buffering streamed responses (Streamable HTTP and the
dashboard's server-sent events). `basic_auth` is the Caddy 2.8+ directive name; older
versions spell it `basicauth`. The MCP endpoint is then `https://nyc-mcp.example.com/mcp`;
client setup is in `docs/clients.md`.

## Backups

Everything stateful is in the `nyc-data` volume mounted at `/data`: the DuckDB file, and
Parquet archives under `/data/archive/<table>/<YYYY-MM-DD>.parquet` (`docs/warehouse.md`).
Back it up with the writer stopped, so the file and its `.wal` are consistent:

```sh
docker compose -f deploy/compose.yaml stop mcp dash
docker run --rm -v deploy_nyc-data:/data -v "$PWD":/backup alpine \
  tar czf /backup/nyc-data-$(date +%F).tgz -C /data .
docker compose -f deploy/compose.yaml start mcp dash
```

The volume name is `<compose project>_nyc-data`. Compose names the project after the folder
of the compose file (`deploy`), so it should be `deploy_nyc-data`; confirm with
`docker volume ls`. Untested. Restore by extracting the archive into an empty volume before `up`.

Warehouse history can also be rebuilt in part: `nyc-collect backfill` refills 311 and
collisions from Socrata, but live collection windows and Citi Bike or subway samples cannot
be re-fetched.

## Updating

```sh
git pull
docker compose -f deploy/compose.yaml up -d --build
```

Read `CHANGELOG.md` first.

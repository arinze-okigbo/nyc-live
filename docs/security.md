# Security

This page records what was checked, what was not, and how the controls work. The first
security pass (Phase 6) was written in a session with no shell. In the Phase 8 truth pass
(2026-12-17) the `git grep` secret scan and the `pip-audit` run below were repeated with a
shell and gave the same results. `gitleaks` has still not been run. Gaps are stated per
section.

## Secret scan

Run with `git grep` over every tracked file (repeated 2026-12-17 in the Phase 8 pass: no
matches for either pattern set below), and earlier with `git log -p --all -S` over the history
(not repeated in Phase 8): no matches for either pattern set below. An earlier ripgrep pass over the
working tree, excluding `.git`, `.venv` and `uv.lock`, also found nothing:

| Pattern | Result |
|---|---|
| `(api[_-]?key\|token\|secret)\s*[:=]\s*["'][A-Za-z0-9]{16,}` (case-insensitive) | No matches |
| `AKIA[0-9A-Z]{16}`, `ghp_[A-Za-z0-9]{30,}`, `sk-[A-Za-z0-9]{20,}`, `xox[bp]-...`, PEM `BEGIN ... PRIVATE KEY` | No matches |

Limits of that evidence: `.env` is git-ignored and was never committed, so it was not
scanned. `gitleaks` is not installed here and was not run. To repeat the scan:

```sh
git grep -nE '(api[_-]?key|token|secret)\s*[:=]\s*["'"'"'][A-Za-z0-9]{16,}'
gitleaks detect --source . --log-opts="--all"     # if installed
```

`.env.example` holds empty values only (`SOCRATA_APP_TOKEN=`, `MTA_BUS_TIME_API_KEY=`,
`NY511_API_KEY=`).

## Dependency audit

Run on 2026-12-17 against `uv.lock` with `pip-audit` 2.10.1. The first pass found known
advisories in authlib, certifi, dnspython, fastmcp, filelock, joserfc, opentelemetry-api,
pillow, pyjwt, setuptools and urllib3. All were upgraded in the lock
(`uv lock -P <pkg> ...`). The mcp, vision and services tests (457) pass on the new lock.
The second pass printed **`No known vulnerabilities found`**, and a re-run on 2026-12-17 in the
Phase 8 pass (pip-audit 2.10.1, 823 lines of exported requirements) printed it again. torch and torchvision come
from the PyTorch CPU index, so `pip-audit` can't audit them. They are used only by
`nyc-vision`, which the Docker image excludes. To repeat:

```sh
uv export --frozen --no-dev --all-packages --no-emit-workspace > /tmp/requirements.txt
uvx pip-audit -r /tmp/requirements.txt --no-deps
```

Here, behind a TLS-intercepting proxy, `uvx --system-certs pip-audit ... --disable-pip` was needed.
The Docker image installs from `uv.lock` with `--frozen`, so it gets exactly what the audit
sees. It excludes `nyc-vision`, so torch and ultralytics are outside the deployed surface.

## How keys flow

Keys exist only as environment variables, read in `src/nyc_live/config.py::Settings`:
`SOCRATA_APP_TOKEN`, `MTA_BUS_TIME_API_KEY`, `NY511_API_KEY`. `Settings` also reads `.env`
from the working directory. `.env` is in `.gitignore` and `.dockerignore`; `.env.example` is
the only checked-in reference and has no values. Both key-gated upstreams take the key as a
`?key=` query parameter (`docs/upgrade-log.md`, 2026-12-17), so it can appear in a URL: do not
log full upstream request URLs at DEBUG on a shared host.

The compose file passes keys from the host environment into the containers and bakes none
into the image. A deployed server's own bearer tokens (below) are separate from the upstream
keys.

## HTTP authentication

stdio needs no authentication: the client starts the process and owns its pipes.
`nyc-mcp --http` is a network service and is configured by environment:

* `NYC_MCP_TOKENS`: the bearer tokens the server accepts, comma-separated. `--token-file`
  adds tokens from a file, one per line, with `#` comments. Clients send
  `Authorization: Bearer <token>`. Generate one with
  `python -c "import secrets;print(secrets.token_urlsafe(32))"`. `deploy/compose.yaml`
  refuses to start `mcp` when it is unset. A request without a valid token gets 401 with
  `WWW-Authenticate: Bearer realm="nyc-mcp"`; token values are never logged.
* The server refuses to start on a non-loopback `--host` with no token.
* `NYC_MCP_RATE_LIMIT`: per token, written like `60/min` (units `sec`, `min`, `hour`; default
  60/min with a burst of 20). Over the limit is 429 with `Retry-After`. A bad value is a startup
  error.
* Request bodies over 1 MiB get 413.
* `NYC_MCP_TOOL_TIMEOUT_S` (default 30): a tool call that runs longer fails with an error naming
  the tool. This applies to stdio as well.
* `GET /healthz`: liveness, no token needed. The compose healthcheck relies on it.

The code is `packages/nyc-mcp/src/nyc_mcp/http_guard.py`; its tests are
`tests/mcp/test_http_auth.py`. The Claude Code HTTP form was run with a valid token
(`Connected`) and with a wrong one (HTTP 401); see `docs/clients.md`. Always put the server
behind TLS (`docs/deploy.md`, Caddy), since a bearer token sent over plain HTTP is readable on
the wire. The dashboard has no authentication of its own.

## Input validation

Tools take typed arguments declared in `packages/nyc-mcp/src/nyc_mcp/server.py` and
`semantic_tools.py`, so FastMCP validates them against a JSON schema before any service code
runs. Enumerated arguments are enums in that schema.

* Invalid enum values never reach the semantic layer:
  `tests/mcp/test_semantic_tools.py::test_invalid_literal_arguments_are_rejected_before_the_semantic_layer`
  (bad `mode`, `bucket`, `agg`, `scope_type`; asserts the recorder saw zero calls).
* The enums are in the published schema:
  `test_literal_inputs_are_enums_in_the_schema`.
* Invalid arguments are tool errors, not envelopes:
  `tests/integration/test_phase2_mcp_stdio.py::test_invalid_arguments_are_tool_errors_not_envelopes`.
* The service layer re-validates: `tests/services/test_semantic_history.py::test_invalid_inputs_raise_value_error`
  (`src/nyc_live/services/semantic/history.py` rejects unknown metric, scope type, bucket,
  aggregate, an empty or over-long `scope_id`, an out-of-range `limit`, and an over-long span).

### `history_query` accepts no SQL

* Its schema has exactly `metric, scope_type, scope_id, start, end, bucket, agg, limit` and
  none of `sql`, `query`, `statement`, `where`, `filter`, `expression`, `table`, `select`:
  `tests/mcp/test_semantic_tools.py::test_history_query_schema_has_no_sql_like_parameter`.
* In `src/nyc_live/services/semantic/history.py`, `bucket` and `agg` select a fragment from a
  fixed dictionary after being checked against its keys, and the remaining values (`metric`,
  scope, time range, `limit`) are bound as `?` parameters. No caller-supplied text is
  concatenated into the statement.

## `query_warehouse` (deprecated, read-only)

The tool is deprecated in favour of `history_query` and carries a `deprecation` key
(`packages/nyc-mcp/src/nyc_mcp/server.py`). It still takes raw SQL, so its guard is the part
to review. The implementation is `Store.query_readonly` in `src/nyc_live/store.py`, called
through `src/nyc_live/services/warehouse.py`. In order, it:

1. Strips comments and replaces string literals with a sentinel, then runs every check on
   that masked copy, so a keyword or `;` inside a quoted value is data.
2. Rejects more than one statement.
3. Requires the statement to start with `SELECT` or `WITH`.
4. Rejects a forbidden-keyword list (`insert`, `update`, `delete`, `drop`, `alter`,
   `create`, `attach`, `detach`, `copy`, `export`, `import`, `install`, `load`, `pragma`,
   `set`, `call`, `truncate`, `vacuum`, `merge`, `replace`).
5. Requires every `FROM` or `JOIN` target to be a plain table name in
   `WAREHOUSE_READ_ONLY_TABLES` (`src/nyc_live/contracts.py`) or a CTE the query defines. A
   quoted path or table function (`read_csv(...)`, `glob(...)`, `'file.csv'`) is rejected,
   because DuckDB would otherwise read it from disk.
6. Wraps the query in `SELECT * FROM (...) LIMIT max_rows + 1`.

Separately, a reader opens the DuckDB file read-only when it exists
(`src/nyc_live/services/registry.py::open_store_for_reader`), so a write that got past the
guard would still fail at the database. The exception is a fresh volume, where the first
reader opens read-write once to create the schema; `deploy/compose.yaml` avoids that with its
`init` service.

Tests that show it:

* `tests/services/test_warehouse.py::test_dml_and_unknown_tables_are_internal_errors`
* `tests/mcp/test_server.py::test_query_warehouse_rejects_dml`
* `tests/integration/test_seams.py::test_warehouse_refuses_to_read_files_and_table_functions`
* `tests/integration/test_seams.py::test_warehouse_still_blocks_writes_multi_statements_and_unknown_tables`
* `tests/integration/test_phase2_mcp_stdio.py::test_query_warehouse_rejects_writes` and
  `::test_query_warehouse_rejects_reads_outside_the_allow_list`

A keyword blacklist plus regex parsing is not a SQL parser. Treat the allow-list and the
read-only open as the real controls, and remove the tool at the version its deprecation
notice names.

## Privacy

Camera frames are never written to disk; only counts and box statistics are stored. See
`docs/privacy.md`. The MCP tool `get_camera_frame` returns a public DOT image on request and
retains nothing.

## Container

`deploy/Dockerfile` runs as a non-root user (uid 10001) and writes only to `/data`. The
compose file binds published ports to `127.0.0.1`. None of it has been built or run here;
see `docs/deploy.md`.

## Reporting

No security contact or disclosure policy is defined yet. Add one (a `SECURITY.md` with an
address) before publishing the package or the registry entry.

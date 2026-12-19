# Built and run on 2026-12-18 with Docker 29.9.3 and Compose v5.7.1 (`docs/verification.md`).
# The development sandbox sits behind a TLS-intercepting proxy, so that build used a scratch
# copy of this file. The copy adds three lines after `FROM` to trust the proxy CA
# (`COPY --from=ca ...`, `ENV SSL_CERT_FILE=... UV_NATIVE_TLS=1`) and was built with
# `--build-context ca=<CA dir>`. Nothing else was changed. On a normal network, build this
# file as is.
#
# Build from the repository root:
#   docker build -f deploy/Dockerfile -t nyc-live .
#
# Installs nyc-mcp, nyc-dash and nyc-collect (plus the shared nyc-live library). nyc-vision,
# and with it torch and ultralytics, is deliberately not installed.

FROM python:3.12-slim

# Pin this to a released uv tag before relying on the image (for example ghcr.io/astral-sh/uv:0.9).
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

ENV UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Two install layers, so a code-only deploy does not reinstall every dependency.
# On the 1 GB e2-micro a full install (onnxruntime, numpy, duckdb, ...) took the VM down for
# about 12 minutes per deploy while the old container still served (docs/upgrade-log.md,
# 2026-12-19). Layer 1 depends only on the lockfile and the package manifests; layer 2 is
# the source and installs only the workspace packages themselves.

# Layer 1: third-party dependencies. Every workspace member's pyproject.toml must be present
# for uv to resolve the workspace (nyc-vision included, though it is never installed).
COPY pyproject.toml uv.lock README.md ./
COPY packages/nyc-mcp/pyproject.toml packages/nyc-mcp/
COPY packages/nyc-dash/pyproject.toml packages/nyc-dash/
COPY packages/nyc-collect/pyproject.toml packages/nyc-collect/
COPY packages/nyc-vision/pyproject.toml packages/nyc-vision/
# --package installs one member and its dependencies; --inexact stops each sync removing
# what the previous one installed, so the three runs accumulate into one environment.
RUN uv sync --frozen --no-dev --no-install-workspace --package nyc-mcp \
 && uv sync --frozen --no-dev --no-install-workspace --inexact --package nyc-dash \
 && uv sync --frozen --no-dev --no-install-workspace --inexact --package nyc-collect

# Layer 2: the code, then the workspace packages only (dependencies are already present).
COPY src ./src
COPY packages ./packages
# YOLO11n ONNX for the in-dashboard density sampler (no torch); see models/README.md.
COPY models ./models
RUN uv sync --frozen --no-dev --inexact --package nyc-mcp \
 && uv sync --frozen --no-dev --inexact --package nyc-dash \
 && uv sync --frozen --no-dev --inexact --package nyc-collect

ENV PATH="/app/.venv/bin:$PATH" \
    NYC_LIVE_DATA_DIR=/data \
    NYC_LIVE_DUCKDB_PATH=/data/nyc_live.duckdb

RUN useradd --system --uid 10001 --no-create-home nyc \
 && mkdir /data \
 && chown nyc:nyc /data

USER nyc
VOLUME /data
EXPOSE 8000 8080

# nyc-mcp over Streamable HTTP at http://<host>:8000/mcp. Set NYC_MCP_TOKENS (see docs/security.md).
CMD ["nyc-mcp", "--http", "--host", "0.0.0.0", "--port", "8000"]

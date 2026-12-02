# MACH catalog — combined REST + MCP server for Render (baked-DB variant).
#
# The pre-built DuckDB is downloaded into the image at build time from a published
# release asset (not committed to git), so a cold start is just "wake and serve" —
# no harvest on boot. The catalogue is refreshed by the harvest publishing a new
# validated asset and redeploying the image. MACH_DB is the asset URL (an ARG so
# it is pinned per build and easy to point at a staging asset).
FROM python:3.12-slim

# The published, validated DuckDB asset. Defaults to the latest release asset on
# the public render-deploy repo; the harvest publishes it only after passing the
# row-count + schema validation gate (see .github/workflows/harvest.yml).
ARG MACH_DB_URL="https://github.com/FORSE-H/mach-render-deploy/releases/latest/download/mach.duckdb"

COPY --from=ghcr.io/astral-sh/uv:0.5.11 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    MACH_DB_PATH=/app/data/mach.duckdb \
    FASTEMBED_CACHE_PATH=/app/.fastembed_cache \
    PORT=10000

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project

COPY core ./core
COPY adapters ./adapters
COPY edges ./edges

RUN uv sync --frozen --no-dev

# Pre-download the embedding model at build time (needed for /search at runtime).
RUN uv run python -c "from fastembed import TextEmbedding; TextEmbedding(model_name='sentence-transformers/all-MiniLM-L6-v2')"

# Download the pre-built, validated catalogue into the image — no boot-time
# harvest, and no 17MB binary committed to git. Uses Python (already in the
# image; python:3.12-slim has no curl/wget) so no extra apt layer. Fails the
# build if the download is missing or empty, so a broken asset never ships.
RUN mkdir -p data && MACH_DB_URL="${MACH_DB_URL}" python -c "\
import os, sys, urllib.request; \
url = os.environ['MACH_DB_URL']; \
print('Downloading DuckDB asset:', url); \
urllib.request.urlretrieve(url, 'data/mach.duckdb'); \
n = os.path.getsize('data/mach.duckdb'); \
print('DuckDB downloaded:', n, 'bytes'); \
sys.exit('ERROR: downloaded DuckDB is empty' if n == 0 else 0)"

EXPOSE 10000
CMD uv run uvicorn edges.server:app --host 0.0.0.0 --port ${PORT:-10000}

# One image, two roles: `web` (default) or `worker` (once the queue lands).
FROM python:3.12-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY fedisport ./fedisport
COPY README.md ./
RUN uv sync --frozen --no-dev

# Map assets and the pmtiles CLI, pinned and checksum-verified (see the script)
FROM python:3.12-slim AS mapassets
COPY scripts/fetch_map_assets.py /fetch.py
RUN python -I /fetch.py /vendor /bin-out

FROM python:3.12-slim
COPY --from=mapassets /bin-out/pmtiles /usr/local/bin/pmtiles
RUN useradd --system --uid 10001 --home /app fedisport && mkdir -p /data/uploads /data/tiles \
    && chown fedisport /data/uploads /data/tiles
WORKDIR /app
COPY --from=build --chown=fedisport /app /app
COPY --from=mapassets /vendor /app/fedisport/web/static/vendor
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
USER fedisport
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz').status==200 else 1)"
CMD ["uvicorn", "fedisport.web.app:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]

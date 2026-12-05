FROM python:3.12-slim
RUN apt-get update -q && apt-get install -y -q --no-install-recommends tesseract-ocr tesseract-ocr-eng \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY indiacode_mcp ./indiacode_mcp
RUN uv sync --frozen --no-dev
# Mount a volume at /data so the cache survives restarts and redeploys.
ENV PORT=8000 MCP_TRANSPORT=http INDIACODE_CACHE_DIR=/data/cache
VOLUME ["/data"]
EXPOSE 8000
CMD ["uv", "run", "--no-sync", "indiacode-mcp"]

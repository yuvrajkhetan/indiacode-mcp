FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY indiacode_mcp ./indiacode_mcp
RUN uv sync --frozen --no-dev
ENV PORT=8000 MCP_TRANSPORT=http
EXPOSE 8000
CMD ["uv", "run", "--no-sync", "indiacode-mcp"]

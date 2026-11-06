FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /bin/uv
WORKDIR /app
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
COPY pyproject.toml uv.lock README.md ./
COPY src/ src/
RUN uv sync --frozen --no-dev
EXPOSE 8080
ENV LIVE_LAB_HOST=0.0.0.0 LIVE_LAB_PORT=8080
CMD ["/app/.venv/bin/live-lab"]

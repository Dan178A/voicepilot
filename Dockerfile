FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev

COPY voicepilot/ ./voicepilot/

EXPOSE 8000

CMD ["sh", "-c", "uv run --no-dev uvicorn voicepilot.main:app --host 0.0.0.0 --port ${PORT:-8000}"]

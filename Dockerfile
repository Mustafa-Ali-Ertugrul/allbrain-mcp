FROM python:3.12.7-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    ALLBRAIN_ALLOWED_PROJECT_ROOTS=/app

WORKDIR /app

RUN apt-get update \
    && apt-get install --yes --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /uvx /usr/local/bin/

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY packages/allbrain-sdk/ ./packages/allbrain-sdk/
COPY src ./src

RUN uv sync --frozen --no-dev --no-editable

RUN useradd --create-home --uid 10001 allbrain \
    && chown -R allbrain:allbrain /app

USER allbrain

CMD ["uv", "run", "--no-sync", "allbrain", "start", "--project", "/app", "--agent", "glama", "--tool-profile", "core"]

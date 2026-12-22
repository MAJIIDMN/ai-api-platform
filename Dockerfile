# One image for every service; the command picks which one runs.
FROM python:3.12-slim

COPY --from=ghcr.io/astral-sh/uv:0.14.0 /uv /usr/local/bin/uv
# git: gatewaykit is installed from a tagged repository.
RUN apt-get update && apt-get install -y --no-install-recommends git && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --frozen --no-dev --extra postgres --no-install-project
COPY src ./src
COPY configs ./configs
RUN uv sync --frozen --no-dev --extra postgres

RUN useradd --system app
USER app
ENV PATH=/app/.venv/bin:$PATH
ENTRYPOINT ["apiplatform", "serve"]
CMD ["all", "--host", "0.0.0.0", "--port", "8080"]

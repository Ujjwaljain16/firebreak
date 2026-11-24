# One image recipe for every gym service: docker build --build-arg SERVICE=<name> gym/
FROM python:3.13-slim@sha256:1b5c0692836eae9b028cc352d7146872f36939aa1fb0de24d3ef6df307b956c9

COPY --from=ghcr.io/astral-sh/uv:0.11.7@sha256:240fb85ab0f263ef12f492d8476aa3a2e4e1e333f7d67fbdd923d00a506a516a /uv /bin/uv

ARG SERVICE
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1

WORKDIR /gym
COPY . .
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --package "gym-${SERVICE}"

RUN useradd --system --uid 10001 gym
USER gym

WORKDIR /gym/services/${SERVICE}
EXPOSE 8000
CMD ["/gym/.venv/bin/opentelemetry-instrument", "/gym/.venv/bin/uvicorn", "app:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

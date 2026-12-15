# Builds with both Docker and Podman (`docker build .` / `podman build .`).
# Base images are fully qualified so Podman does not need short-name resolution.
FROM docker.io/library/python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.8 /uv /usr/local/bin/uv
WORKDIR /src
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN uv venv /opt/venv && VIRTUAL_ENV=/opt/venv uv pip install --no-cache ".[redis]"

FROM docker.io/library/python:3.13-slim
LABEL org.opencontainers.image.title="libsubstack" \
      org.opencontainers.image.description="An alternative, JavaScript-free Substack front end" \
      org.opencontainers.image.licenses="GPL-3.0-or-later" \
      org.opencontainers.image.source="https://codeberg.org/erenkaplan/libsubstack"
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    LIBSUBSTACK_SERVER_HOST=0.0.0.0 LIBSUBSTACK_SERVER_PORT=8080 \
    LIBSUBSTACK_CONFIG=/config/config.toml
COPY --from=build /opt/venv /opt/venv
RUN useradd --system --uid 10001 --no-create-home libsubstack && mkdir /config && chown libsubstack /config
USER 10001
EXPOSE 8080
# Docker uses this directly; Podman only with `--format docker` (compose.yaml and the
# Quadlet file define the same check, so it works either way).
HEALTHCHECK --interval=30s --timeout=3s --start-period=5s CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2)"]
CMD ["libsubstack"]

# syntax=docker/dockerfile:1

FROM ghcr.io/astral-sh/uv:python3.13-bookworm-slim AS builder

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_NATIVE_TLS=1

WORKDIR /app

# Optional corporate proxy roots: drop *.pem / *.crt files into ./certs.
COPY certs/ /tmp/extra-certs/
RUN mkdir -p /usr/local/share/ca-certificates/extra \
    && for f in /tmp/extra-certs/*.pem /tmp/extra-certs/*.crt; do \
        [ -e "$f" ] || continue; \
        cp "$f" "/usr/local/share/ca-certificates/extra/$(basename "$f" | sed 's/\.\(pem\|crt\)$//').crt"; \
    done \
    && update-ca-certificates
ENV SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt \
    REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt

COPY pyproject.toml uv.lock README.md ./
RUN uv sync --locked --no-install-project --no-dev

COPY src ./src
RUN uv sync --locked --no-dev --no-editable


FROM python:3.13-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH" \
    MEMORY_DB_PATH=/data/memory.db \
    MEMORY_BIND_HOST=0.0.0.0 \
    MEMORY_PORT=8765 \
    SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt

COPY certs/ /tmp/extra-certs/
RUN mkdir -p /usr/local/share/ca-certificates/extra \
    && for f in /tmp/extra-certs/*.pem /tmp/extra-certs/*.crt; do \
        [ -e "$f" ] || continue; \
        cp "$f" "/usr/local/share/ca-certificates/extra/$(basename "$f" | sed 's/\.\(pem\|crt\)$//').crt"; \
    done \
    && update-ca-certificates \
    && rm -rf /tmp/extra-certs

RUN groupadd --system --gid 1000 memory \
    && useradd --system --uid 1000 --gid memory --create-home --home-dir /app memory \
    && mkdir -p /data \
    && chown -R memory:memory /data

WORKDIR /app
COPY --from=builder --chown=memory:memory /app/.venv /app/.venv
COPY --chown=memory:memory src /app/src

USER memory

EXPOSE 8765
VOLUME ["/data"]

HEALTHCHECK --interval=15s --timeout=5s --start-period=10s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=4).status == 200 else 1)"

CMD ["python", "-m", "aimemory"]

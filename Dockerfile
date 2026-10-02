FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       ca-certificates libglib2.0-0 libzbar0 tesseract-ocr tesseract-ocr-chi-sim tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md requirements.lock ./
COPY src ./src
COPY alembic.ini ./
COPY migrations ./migrations
RUN pip install --no-cache-dir pip==26.2.1 setuptools==84.0.0 wheel==0.48.0 \
    && pip install --no-cache-dir -r requirements.lock \
    && pip install --no-build-isolation --no-deps .

RUN useradd --create-home --uid 10001 relay \
    && mkdir -p /data/accounts /data/backups /data/logo-templates /data/relay-snapshots /tmp/telegram-relay \
    && chown -R relay:relay /app /data /tmp/telegram-relay

USER relay
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["sh", "-c", "alembic upgrade head && python -m relay.main"]

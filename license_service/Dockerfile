# Trove license/metering service image.
# Build context is the REPO ROOT (see docker-compose.yml) so the package copies cleanly.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# curl is used by the container healthcheck hitting /healthz.
RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*

# Install runtime deps first for better layer caching.
COPY license_service/requirements.txt ./license_service/requirements.txt
RUN pip install -r license_service/requirements.txt

# App code (the service is self-contained; it does not import trove_license).
COPY license_service/ ./license_service/

# Run as non-root.
RUN useradd --create-home --uid 10001 trove \
    && chmod +x license_service/entrypoint.sh
USER trove

EXPOSE 8900

# entrypoint runs `alembic upgrade head` then launches uvicorn.
ENTRYPOINT ["license_service/entrypoint.sh"]

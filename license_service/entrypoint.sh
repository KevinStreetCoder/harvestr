#!/usr/bin/env sh
# Apply migrations, then serve. `alembic upgrade head` is idempotent, so this is
# safe to run on every container start / restart.
set -eu

echo "[entrypoint] applying migrations..."
cd /app/license_service
alembic upgrade head

echo "[entrypoint] starting uvicorn..."
cd /app
exec uvicorn --factory license_service.app:create_app \
    --host 0.0.0.0 \
    --port "${PORT:-8900}" \
    --workers "${WEB_CONCURRENCY:-2}"

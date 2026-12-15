#!/usr/bin/env sh
# Apply migrations, then serve. Safe to run on every boot: alembic is idempotent.
set -eu

echo "applying database migrations"
alembic upgrade head

echo "starting api on port ${PORT:-8000}"
exec uvicorn app.main:app \
  --host 0.0.0.0 \
  --port "${PORT:-8000}" \
  --proxy-headers \
  --forwarded-allow-ips="*"

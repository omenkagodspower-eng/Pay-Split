#!/usr/bin/env sh
# Apply migrations, then serve. Safe to run on every boot: alembic is idempotent.
set -eu

# Refuse a migration target that is not the database this process will serve. This
# runs first because a failed identity check after migrating is too late: the wrong
# schema has already been changed.
echo "verifying the database target"
python -m app.db.target_guard

echo "applying database migrations"
alembic upgrade head

# Prove the migrations landed on the database this process will serve from.
# A failure here exits non-zero, so Uvicorn never starts.
echo "verifying the database identity"
python -m app.db.migration_identity

echo "starting api on port ${PORT:-8000}"
exec uvicorn app.main:app \
  --host 0.0.0.0 \
  --port "${PORT:-8000}" \
  --proxy-headers \
  --forwarded-allow-ips="*"

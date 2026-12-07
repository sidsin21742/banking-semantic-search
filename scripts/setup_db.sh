#!/usr/bin/env bash
# One command to (re)build the whole database from scratch:
#   ./scripts/setup_db.sh
# Starts Postgres+pgvector in Docker, generates the seed CSVs, creates the schema,
# loads the data and runs the integrity/security checks. Safe to re-run: it wipes
# and rebuilds the `public` schema each time.
set -euo pipefail
cd "$(dirname "$0")/.."

[ -f .env ] && set -a && . ./.env && set +a
APP_DB_PASSWORD="${APP_DB_PASSWORD:-app_password_dev}"

echo "==> Starting Postgres (pgvector) in Docker"
docker compose up -d --wait db

echo "==> Generating seed data"
python3 seed/generate.py

PSQL=(docker compose exec -T -w /work db psql -U postgres -d bank -X -q)

echo "==> Creating schema"
"${PSQL[@]}" -v app_password="$APP_DB_PASSWORD" -f db/schema.sql

echo "==> Loading data"
"${PSQL[@]}" -f db/load.sql

echo "==> Running checks"
"${PSQL[@]}" -t -f db/checks.sql 2>&1 | sed 's/^psql:[^ ]* NOTICE: */ /' | grep -v '^\s*$'

echo
echo "Done. Connect with:"
echo "  app (RLS applies):  postgresql://app_user:${APP_DB_PASSWORD}@localhost:${DB_PORT:-5433}/bank"
echo "  superuser:          postgresql://postgres:${POSTGRES_PASSWORD:-postgres}@localhost:${DB_PORT:-5433}/bank"

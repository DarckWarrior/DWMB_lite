#!/usr/bin/env bash
# Восстановление БД и медиафайлов DWMB lite из архива backup.sh.
# Использование: ./scripts/restore.sh backups/db_YYYYmmdd_HHMMSS.dump backups/media_YYYYmmdd_HHMMSS.tar.gz
# Останавливает web/worker на время восстановления БД и запускает их обратно.
set -euo pipefail

cd "$(dirname "$0")/.."

if [ "$#" -lt 1 ]; then
  echo "Использование: $0 <db.dump> [media.tar.gz]" >&2
  exit 1
fi

DB_FILE="$1"
MEDIA_FILE="${2:-}"

if [ ! -f "$DB_FILE" ]; then
  echo "Файл дампа не найден: $DB_FILE" >&2
  exit 1
fi
if [ -n "$MEDIA_FILE" ] && [ ! -f "$MEDIA_FILE" ]; then
  echo "Файл архива медиа не найден: $MEDIA_FILE" >&2
  exit 1
fi

echo "Останавливаю web и worker…"
docker compose stop web worker

echo "Восстанавливаю PostgreSQL из $DB_FILE…"
docker compose exec -T db sh -c \
  'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner' < "$DB_FILE"

if [ -n "$MEDIA_FILE" ]; then
  echo "Восстанавливаю медиафайлы из $MEDIA_FILE…"
  docker compose run --rm -T --no-deps --entrypoint tar worker -xzf - -C /data/media < "$MEDIA_FILE"
fi

echo "Запускаю web и worker…"
docker compose start web worker

echo "Готово. Проверьте: curl -sS http://127.0.0.1:${APP_PORT:-8000}/healthz"

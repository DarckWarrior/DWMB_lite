#!/usr/bin/env bash
# Резервное копирование БД и медиафайлов DWMB v0.2 из работающего Docker Compose.
# Использование: ./scripts/backup.sh   (каталог можно переопределить BACKUP_DIR=...)
set -euo pipefail

cd "$(dirname "$0")/.."
BACKUP_DIR="${BACKUP_DIR:-backups}"
STAMP="$(date +%Y%m%d_%H%M%S)"
DB_FILE="$BACKUP_DIR/db_${STAMP}.dump"
MEDIA_FILE="$BACKUP_DIR/media_${STAMP}.tar.gz"

mkdir -p "$BACKUP_DIR"

echo "Дамп PostgreSQL → $DB_FILE"
docker compose exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom' > "$DB_FILE"

echo "Архив медиа → $MEDIA_FILE"
docker compose run --rm -T --no-deps --entrypoint tar worker -czf - -C /data/media . > "$MEDIA_FILE"

echo "Готово:"
ls -lh "$DB_FILE" "$MEDIA_FILE"
echo "Восстановление: ./scripts/restore.sh $DB_FILE $MEDIA_FILE"

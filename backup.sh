#!/usr/bin/env bash
# Резервная копия questions.db с ротацией за 14 дней
set -euo pipefail
umask 077

DB_PATH="${DB_PATH:-/home/vergis/anon-bot/questions.db}"
BACKUP_DIR="${BACKUP_DIR:-/home/vergis/anon-bot/backups}"
KEEP_DAYS=14

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

if [ ! -f "$DB_PATH" ]; then
    echo "[$(date -Iseconds)] БД не найдена: $DB_PATH" >&2
    exit 1
fi

STAMP=$(date +%Y-%m-%d_%H-%M-%S)
OUT="$BACKUP_DIR/questions_${STAMP}.db"

# .backup — атомарный способ, безопасен при работающем боте
sqlite3 "$DB_PATH" ".backup '$OUT'"

# Сжимаем
gzip -f "$OUT"

# Удаляем старые бэкапы
find "$BACKUP_DIR" -type f -name 'questions_*.db.gz' -mtime +"$KEEP_DAYS" -delete

echo "[$(date -Iseconds)] Бэкап готов: ${OUT}.gz"

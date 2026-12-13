#!/usr/bin/env bash
set -euo pipefail

DB_PATH="/opt/dnsbp-terminal/data/radar.db"
BACKUP_DIR="/opt/dnsbp-backups"
STAMP="$(date -u +%Y%m%d_%H%M%S)"
OUT_DB="${BACKUP_DIR}/radar_${STAMP}.db"

mkdir -p "${BACKUP_DIR}"
if [[ -f "${DB_PATH}" ]]; then
    sqlite3 "${DB_PATH}" ".timeout 5000" ".backup '${OUT_DB}'"
    gzip -f "${OUT_DB}"
    # Keep 14 days of daily backups
    find "${BACKUP_DIR}" -type f -name "radar_*.db.gz" -mtime +14 -delete
    echo "[$(date -u +%FT%TZ)] Backup OK: ${OUT_DB}.gz"
fi

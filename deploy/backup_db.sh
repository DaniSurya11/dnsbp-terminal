#!/usr/bin/env bash
set -euo pipefail
umask 077

DB_PATH="${DNSBP_DB_PATH:-/opt/dnsbp-terminal/data/radar.db}"
BACKUP_DIR="${DNSBP_BACKUP_DIR:-/opt/dnsbp-backups}"
STAMP="$(date -u +%Y%m%d_%H%M%S)"
OUT_DB="${BACKUP_DIR}/radar_${STAMP}.db"
OUT_GZ="${OUT_DB}.gz"
BACKUP_VERIFIED=0

cleanup() {
    rm -f "${OUT_DB}"
    if [[ "${BACKUP_VERIFIED}" -ne 1 ]]; then
        rm -f "${OUT_GZ}"
    fi
}
trap cleanup EXIT

if [[ ! -f "${DB_PATH}" ]]; then
    echo "[$(date -u +%FT%TZ)] ERROR: DB tidak ditemukan di ${DB_PATH}" >&2
    exit 1
fi

mkdir -p "${BACKUP_DIR}"
chmod 700 "${BACKUP_DIR}"

sqlite3 "${DB_PATH}" ".timeout 15000" ".backup '${OUT_DB}'"
# Defense-in-depth (F-22): ensure backup archive never retains plaintext secrets in SQLite settings
sqlite3 "${OUT_DB}" "UPDATE settings SET value='\"\"' WHERE key IN ('solana_rpc_url','telegram_bot_token','discord_webhook_url');"
REM_SEC="$(sqlite3 "${OUT_DB}" "SELECT COUNT(*) FROM settings WHERE key IN ('solana_rpc_url','telegram_bot_token','discord_webhook_url') AND value != '\"\"' AND value != '';")"
if [[ "${REM_SEC}" != "0" ]]; then
    echo "[$(date -u +%FT%TZ)] ERROR: Plaintext secret masih tersisa di backup (${REM_SEC})" >&2
    exit 1
fi
QC="$(sqlite3 "${OUT_DB}" "PRAGMA quick_check;")"
if [[ "${QC}" != "ok" ]]; then
    echo "[$(date -u +%FT%TZ)] ERROR: PRAGMA quick_check gagal (${QC})" >&2
    exit 1
fi

gzip -f "${OUT_DB}"
chmod 600 "${OUT_GZ}"
gzip -t "${OUT_GZ}"
BACKUP_VERIFIED=1

# Prune old backups ONLY after new backup passes integrity & gzip verification
find "${BACKUP_DIR}" -maxdepth 1 -type f -name "radar_*.db.gz" -mtime +14 -delete
echo "[$(date -u +%FT%TZ)] Backup OK (verified): ${OUT_GZ}"

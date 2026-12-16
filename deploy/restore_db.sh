#!/usr/bin/env bash
set -euo pipefail
umask 077

# Verified SQLite restore script from gzipped backup (stops service cleanly, verifies PRAGMA quick_check, fixes owner, restarts)
BACKUP_GZ="${1:-}"
APP_DIR="${DNSBP_APP_DIR:-/opt/dnsbp-terminal}"
DB_PATH="${APP_DIR}/data/radar.db"

if [[ -z "${BACKUP_GZ}" || ! -f "${BACKUP_GZ}" ]]; then
    echo "Penggunaan: $0 /opt/dnsbp-backups/radar_YYYYMMDD_HHMMSS.db.gz" >&2
    exit 1
fi

RUN_USER="${DNSBP_RUN_USER:-}"
if [[ -z "${RUN_USER}" ]]; then
    if [[ -d "${APP_DIR}/data" ]]; then
        RUN_USER="$(stat -c '%U' "${APP_DIR}/data")"
    else
        RUN_USER="$(stat -c '%U' "${APP_DIR}")"
    fi
fi

sudo_sys() {
    if [[ "$(id -u)" -eq 0 ]]; then
        "$@"
    else
        sudo "$@"
    fi
}

TMP_DB="$(mktemp /tmp/dnsbp_restore_XXXXXX.db)"
trap 'rm -f "${TMP_DB}"' EXIT

gzip -t "${BACKUP_GZ}"
gzip -dc "${BACKUP_GZ}" > "${TMP_DB}"
QC="$(sqlite3 "${TMP_DB}" "PRAGMA quick_check;")"
if [[ "${QC}" != "ok" ]]; then
    echo "ERROR: Backup DB rusak (PRAGMA quick_check=${QC})" >&2
    exit 1
fi

echo "[1/3] Menghentikan dnsbp-terminal..."
sudo_sys systemctl stop dnsbp-terminal

echo "[2/3] Menyimpan safety copy & mengganti ${DB_PATH} (owner=${RUN_USER})..."
mkdir -p "${APP_DIR}/data"
if [[ -f "${DB_PATH}" ]]; then
    cp -a "${DB_PATH}" "${DB_PATH}.pre_restore_$(date -u +%Y%m%d_%H%M%S)"
fi
rm -f "${DB_PATH}-wal" "${DB_PATH}-shm"
cp "${TMP_DB}" "${DB_PATH}"
if [[ "$(id -u)" -eq 0 ]]; then
    chown "${RUN_USER}:${RUN_USER}" "${APP_DIR}/data" "${DB_PATH}"
elif [[ "$(id -un)" != "${RUN_USER}" ]]; then
    sudo chown "${RUN_USER}:${RUN_USER}" "${DB_PATH}"
fi
chmod 750 "${APP_DIR}/data"
chmod 640 "${DB_PATH}"

echo "[3/3] Menyalakan kembali dnsbp-terminal & verifikasi /healthz (maks 15 detik)..."
sudo_sys systemctl start dnsbp-terminal
for _ in $(seq 1 15); do
    if systemctl is-active --quiet dnsbp-terminal && curl -fsS http://127.0.0.1:8787/healthz >/dev/null 2>&1; then
        curl -fsS http://127.0.0.1:8787/healthz
        echo ""
        echo "RESTORE DB SUKSES!"
        exit 0
    fi
    sleep 1
done
echo "ERROR: Service gagal sehat setelah restore DB!" >&2
exit 1

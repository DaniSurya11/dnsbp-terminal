#!/usr/bin/env bash
set -euo pipefail
umask 077

# Verified SQLite restore script from gzipped backup:
# checkpoints WAL into safety copy, verifies PRAGMA quick_check, fixes owner/perms, restarts & verifies /healthz.
BACKUP_GZ="${1:-}"
APP_DIR="${DNSBP_APP_DIR:-/opt/dnsbp-terminal}"
DB_PATH="${APP_DIR}/data/radar.db"

if [[ -z "${BACKUP_GZ}" ]]; then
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

run_as_app() {
    if [[ "$(id -un)" == "${RUN_USER}" ]]; then
        "$@"
    else
        sudo -u "${RUN_USER}" "$@"
    fi
}

sudo_sys() {
    if [[ "$(id -u)" -eq 0 ]]; then
        "$@"
    else
        sudo "$@"
    fi
}

# Verify source backup accessibility (readable either directly or via RUN_USER)
READ_VIA_APP=0
if [[ -f "${BACKUP_GZ}" && -r "${BACKUP_GZ}" ]]; then
    READ_VIA_APP=0
elif run_as_app test -f "${BACKUP_GZ}"; then
    READ_VIA_APP=1
else
    echo "ERROR: File backup tidak ditemukan atau tidak terbaca: ${BACKUP_GZ}" >&2
    exit 1
fi

TMP_DB="$(mktemp /tmp/dnsbp_restore_XXXXXX.db)"
trap 'rm -f "${TMP_DB}"' EXIT

if [[ "${READ_VIA_APP}" -eq 1 ]]; then
    run_as_app gzip -t "${BACKUP_GZ}"
    run_as_app gzip -dc "${BACKUP_GZ}" > "${TMP_DB}"
else
    gzip -t "${BACKUP_GZ}"
    gzip -dc "${BACKUP_GZ}" > "${TMP_DB}"
fi

QC="$(sqlite3 "${TMP_DB}" "PRAGMA quick_check;")"
if [[ "${QC}" != "ok" ]]; then
    echo "ERROR: Backup DB rusak (PRAGMA quick_check=${QC})" >&2
    exit 1
fi

echo "[1/3] Menghentikan dnsbp-terminal..."
sudo_sys systemctl stop dnsbp-terminal

echo "[2/3] Menyimpan safety copy (termasuk frame WAL) & mengganti ${DB_PATH} (owner=${RUN_USER})..."
run_as_app mkdir -p "${APP_DIR}/data"
if run_as_app test -f "${DB_PATH}"; then
    SAFETY_DB="${DB_PATH}.pre_restore_$(date -u +%Y%m%d_%H%M%S)"
    # Try SQLite online .backup first to preserve WAL frames; fall back to raw copy if live DB is corrupted!
    if run_as_app sqlite3 "${DB_PATH}" ".timeout 15000" ".backup '${SAFETY_DB}'"; then
        run_as_app chmod 640 "${SAFETY_DB}"
    else
        echo "PERINGATAN: sqlite3 .backup gagal (DB live kemungkinan korup) — fallback raw copy ke ${SAFETY_DB}..." >&2
        run_as_app rm -f "${SAFETY_DB}"
        run_as_app cp -a "${DB_PATH}" "${SAFETY_DB}"
        if run_as_app test -f "${DB_PATH}-wal"; then
            run_as_app cp -a "${DB_PATH}-wal" "${SAFETY_DB}-wal"
        fi
        if run_as_app test -f "${DB_PATH}-shm"; then
            run_as_app cp -a "${DB_PATH}-shm" "${SAFETY_DB}-shm"
        fi
        run_as_app chmod 640 "${SAFETY_DB}"
    fi
fi
run_as_app rm -f "${DB_PATH}-wal" "${DB_PATH}-shm"
sudo_sys install -o "${RUN_USER}" -g "${RUN_USER}" -m 640 "${TMP_DB}" "${DB_PATH}"
sudo_sys chmod 750 "${APP_DIR}/data"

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

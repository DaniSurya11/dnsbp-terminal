#!/usr/bin/env bash
set -euo pipefail
umask 077

# Verified SQLite restore script from gzipped backup:
# checkpoints WAL into safety copy, verifies PRAGMA quick_check, fixes owner/perms, restarts & verifies /healthz.
BACKUP_GZ=""
SCRUB_SECRETS=0
for arg in "$@"; do
    case "${arg}" in
        --scrub-secrets)
            SCRUB_SECRETS=1
            ;;
        -h|--help)
            echo "Penggunaan: $0 [--scrub-secrets] /opt/dnsbp-backups/radar_YYYYMMDD_HHMMSS.db.gz"
            exit 0
            ;;
        *)
            if [[ -z "${BACKUP_GZ}" ]]; then
                BACKUP_GZ="${arg}"
            else
                echo "ERROR: Argumen tidak dikenal: ${arg}" >&2
                exit 1
            fi
            ;;
    esac
done
APP_DIR="${DNSBP_APP_DIR:-/opt/dnsbp-terminal}"
DB_PATH="${APP_DIR}/data/radar.db"

if [[ -z "${BACKUP_GZ}" ]]; then
    echo "Penggunaan: $0 [--scrub-secrets] /opt/dnsbp-backups/radar_YYYYMMDD_HHMMSS.db.gz" >&2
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

RUN_GROUP="$(id -gn "${RUN_USER}")"
TMP_DB="$(mktemp /tmp/dnsbp_restore_XXXXXX.db)"
STAGE_DB=""
SAFETY_DB=""
SERVICE_STOPPED=0
RESTORE_OK=0

cleanup() {
    rm -f "${TMP_DB}"
    if [[ -n "${STAGE_DB}" ]]; then
        sudo_sys rm -f "${STAGE_DB}" 2>/dev/null || true
    fi
    if [[ "${SERVICE_STOPPED}" -eq 1 && "${RESTORE_OK}" -ne 1 ]]; then
        echo "PERINGATAN: Restore gagal setelah service dihentikan — mencoba memulihkan safety copy..." >&2
        if [[ -n "${SAFETY_DB}" ]] && run_as_app test -f "${SAFETY_DB}"; then
            sudo_sys systemctl stop dnsbp-terminal 2>/dev/null || true
            local rev_stage="${APP_DIR}/data/.radar.db.revert.$$"
            if run_as_app cp -a "${SAFETY_DB}" "${rev_stage}" && run_as_app mv -f "${rev_stage}" "${DB_PATH}"; then
                run_as_app rm -f "${DB_PATH}-wal" "${DB_PATH}-shm"
                if run_as_app test -f "${SAFETY_DB}-wal"; then
                    run_as_app cp -a "${SAFETY_DB}-wal" "${DB_PATH}-wal" || true
                fi
                if run_as_app test -f "${SAFETY_DB}-shm"; then
                    run_as_app cp -a "${SAFETY_DB}-shm" "${DB_PATH}-shm" || true
                fi
                echo "Safety copy ${SAFETY_DB} dipulihkan kembali ke ${DB_PATH}." >&2
            else
                run_as_app rm -f "${rev_stage}" 2>/dev/null || true
                echo "ERROR: Gagal memulihkan safety copy ${SAFETY_DB}!" >&2
            fi
        fi
        sudo_sys systemctl start dnsbp-terminal 2>/dev/null || true
    fi
}
trap cleanup EXIT

if [[ "${READ_VIA_APP}" -eq 1 ]]; then
    run_as_app gzip -t "${BACKUP_GZ}"
    run_as_app gzip -dc "${BACKUP_GZ}" > "${TMP_DB}"
else
    gzip -t "${BACKUP_GZ}"
    gzip -dc "${BACKUP_GZ}" > "${TMP_DB}"
fi

if [[ ! -s "${TMP_DB}" ]]; then
    echo "ERROR: File backup kosong (0 byte) — restore dibatalkan." >&2
    exit 1
fi

QC="$(sqlite3 "${TMP_DB}" "PRAGMA quick_check;")"
if [[ "${QC}" != "ok" ]]; then
    echo "ERROR: Backup DB rusak (PRAGMA quick_check=${QC})" >&2
    exit 1
fi

TBL_CNT="$(sqlite3 "${TMP_DB}" "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN ('audits','paper_trades','settings');")"
if [[ "${TBL_CNT}" != "3" ]]; then
    echo "ERROR: Skema backup DB tidak lengkap (tabel inti=${TBL_CNT}/3) — restore dibatalkan." >&2
    exit 1
fi

PLAINTEXT_SECRETS="$(sqlite3 "${TMP_DB}" "SELECT COUNT(*) FROM settings WHERE key IN ('solana_rpc_url','telegram_bot_token','discord_webhook_url') AND value != '\"\"' AND value != '';")"
if [[ "${PLAINTEXT_SECRETS}" != "0" ]]; then
    if [[ "${SCRUB_SECRETS}" -eq 1 ]]; then
        echo "[F-22] Men-scrub ${PLAINTEXT_SECRETS} plaintext secret pada ${TMP_DB} sebelum restore..."
        sqlite3 "${TMP_DB}" "UPDATE settings SET value='\"\"' WHERE key IN ('solana_rpc_url','telegram_bot_token','discord_webhook_url');"
        LEFT_AFTER="$(sqlite3 "${TMP_DB}" "SELECT COUNT(*) FROM settings WHERE key IN ('solana_rpc_url','telegram_bot_token','discord_webhook_url') AND value != '\"\"' AND value != '';")"
        if [[ "${LEFT_AFTER}" != "0" ]]; then
            echo "ERROR: Scrub secret gagal (${LEFT_AFTER} tersisa) — restore dibatalkan." >&2
            exit 1
        fi
    else
        echo "ERROR: Backup mengandung ${PLAINTEXT_SECRETS} plaintext secret! Jalankan ulang dengan flag --scrub-secrets (secret aktif disuplai /etc/dnsbp-terminal.env)." >&2
        exit 1
    fi
fi

echo "[1/3] Menghentikan dnsbp-terminal..."
sudo_sys systemctl stop dnsbp-terminal
SERVICE_STOPPED=1

echo "[2/3] Menyimpan safety copy (termasuk frame WAL) & mengganti ${DB_PATH} (owner=${RUN_USER}:${RUN_GROUP})..."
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
# Stage into same directory and swap atomically BEFORE deleting -wal/-shm sidecars
STAGE_DB="${APP_DIR}/data/.radar.db.restore_stage.$$"
sudo_sys install -o "${RUN_USER}" -g "${RUN_GROUP}" -m 640 "${TMP_DB}" "${STAGE_DB}"
sudo_sys mv -f "${STAGE_DB}" "${DB_PATH}"
STAGE_DB=""
run_as_app rm -f "${DB_PATH}-wal" "${DB_PATH}-shm"
sudo_sys chmod 750 "${APP_DIR}/data"

echo "[3/3] Menyalakan kembali dnsbp-terminal & verifikasi /healthz (maks 15 detik)..."
sudo_sys systemctl start dnsbp-terminal
for _ in $(seq 1 15); do
    if systemctl is-active --quiet dnsbp-terminal && HBODY="$(curl -fsS --connect-timeout 3 --max-time 5 http://127.0.0.1:8787/healthz 2>/dev/null)"; then
        RESTORE_OK=1
        echo "${HBODY}"
        echo "RESTORE DB SUKSES!"
        exit 0
    fi
    sleep 1
done
echo "ERROR: Service gagal sehat setelah restore DB!" >&2
exit 1

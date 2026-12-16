#!/usr/bin/env bash
set -euo pipefail

# Safe reproducible deployment with pre-deploy backup, non-root execution, test gate, /healthz check & real rollback
# Usage:
#   ./deploy/deploy.sh               (in-place verify/restart of already-synced files; rolls back to prior verified snapshot if /healthz fails)
#   ./deploy/deploy.sh --pull        (snapshots current working code FIRST, runs git pull --ff-only, verifies, restarts, auto-rollbacks on failure)
#   ./deploy/deploy.sh --from <dir>  (snapshots current working code FIRST, copies staged code from <dir>, verifies, restarts, auto-rollbacks on failure)
APP_DIR="${DNSBP_APP_DIR:-/opt/dnsbp-terminal}"
BACKUP_DIR="${DNSBP_BACKUP_DIR:-/opt/dnsbp-backups}"
MODE="inplace"
SRC_DIR=""

if [[ "${1:-}" == "--pull" ]]; then
    MODE="pull"
elif [[ "${1:-}" == "--from" ]]; then
    MODE="from"
    SRC_DIR="${2:-}"
    if [[ -z "${SRC_DIR}" || ! -d "${SRC_DIR}" ]]; then
        echo "ERROR: --from memerlukan direktori sumber yang valid." >&2
        exit 1
    fi
elif [[ -n "${1:-}" ]]; then
    echo "Penggunaan: $0 [--pull | --from <dir>]" >&2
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

cd "${APP_DIR}"
PREV_GOOD="$(readlink -f "${BACKUP_DIR}/code_latest_prev.tar.gz" 2>/dev/null || true)"
ROLLBACK_TAR=""

echo "[1/5] Pre-deploy SQLite online backup (user=${RUN_USER})..."
if [[ -x /usr/local/bin/dnsbp-backup.sh ]]; then
    run_as_app /usr/local/bin/dnsbp-backup.sh
fi

if [[ "${MODE}" != "inplace" ]]; then
    RELEASE_BAK="${BACKUP_DIR}/code_pre_deploy_$(date -u +%Y%m%d_%H%M%S).tar.gz"
    echo "[2/5] Snapshot kode LAMA sebelum update (${RELEASE_BAK})..."
    run_as_app bash -c 'umask 077; mkdir -p "$1"; tar -czf "$2" --exclude="data" --exclude="__pycache__" --exclude=".git" -C "$3" .' _ "${BACKUP_DIR}" "${RELEASE_BAK}" "${APP_DIR}"
    ROLLBACK_TAR="${RELEASE_BAK}"

    echo "[2b/5] Menerapkan kode baru (mode=${MODE})..."
    if [[ "${MODE}" == "pull" ]]; then
        run_as_app git -C "${APP_DIR}" pull --ff-only
    else
        run_as_app bash -c 'tar -cf - --exclude="data" --exclude="__pycache__" --exclude=".git" -C "$1" . | tar -xf - -C "$2"' _ "${SRC_DIR}" "${APP_DIR}"
    fi
else
    echo "[2/5] Mode in-place: mempertahankan snapshot known-good sebelumnya (${PREV_GOOD:-none})..."
    ROLLBACK_TAR="${PREV_GOOD}"
fi

echo "[3/5] Jalankan automated checks & test suite (user=${RUN_USER})..."
if ! run_as_app env PYTHONDONTWRITEBYTECODE=1 python3 "${APP_DIR}/scripts/check.py"; then
    echo "ERROR: scripts/check.py gagal!" >&2
    if [[ "${MODE}" != "inplace" && -n "${ROLLBACK_TAR}" && -f "${ROLLBACK_TAR}" ]]; then
        echo "Memulihkan kode sebelum restart..." >&2
        run_as_app tar -xzf "${ROLLBACK_TAR}" -C "${APP_DIR}"
    fi
    exit 1
fi

echo "[4/5] Restart service dnsbp-terminal..."
sudo_sys systemctl restart dnsbp-terminal

echo "[5/5] Verifikasi /healthz (maks 15 detik)..."
for _ in $(seq 1 15); do
    if systemctl is-active --quiet dnsbp-terminal && curl -fsS http://127.0.0.1:8787/healthz >/dev/null 2>&1; then
        curl -fsS http://127.0.0.1:8787/healthz
        echo ""
        VERIFIED_BAK="${BACKUP_DIR}/code_verified_$(date -u +%Y%m%d_%H%M%S).tar.gz"
        run_as_app bash -c 'umask 077; mkdir -p "$1"; tar -czf "$2" --exclude="data" --exclude="__pycache__" --exclude=".git" -C "$3" .; ln -sfn "$2" "$1/code_latest_prev.tar.gz"' _ "${BACKUP_DIR}" "${VERIFIED_BAK}" "${APP_DIR}"
        echo "DEPLOY VERIFIED OK! (known-good snapshot: ${VERIFIED_BAK})"
        exit 0
    fi
    sleep 1
done

echo "ERROR: /healthz gagal — menjalankan rollback otomatis!" >&2
if [[ -n "${ROLLBACK_TAR}" && -f "${ROLLBACK_TAR}" ]]; then
    "${APP_DIR}/deploy/rollback.sh" "${ROLLBACK_TAR}"
else
    echo "ERROR: Tidak ada snapshot known-good sebelumnya untuk auto-rollback!" >&2
fi
exit 1

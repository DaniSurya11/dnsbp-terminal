#!/usr/bin/env bash
set -euo pipefail

# Safe reproducible deployment with pre-deploy backup, non-root execution, test gate, /healthz check & real rollback
# Usage:
#   ./deploy/deploy.sh               (in-place verify/restart of already-synced files; rolls back to prior verified snapshot if /healthz fails)
#   ./deploy/deploy.sh --pull        (records git HEAD + snapshots current code FIRST, runs git pull --ff-only, verifies, restarts, auto-rollbacks cleanly via git reset on failure)
#   ./deploy/deploy.sh --from <dir>  (snapshots current code FIRST, copies staged code from <dir>, verifies, restarts, auto-rollbacks on failure)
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
    SRC_DIR="$(cd "${SRC_DIR}" && pwd)"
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

wait_healthz() {
    local body=""
    for _ in $(seq 1 15); do
        if systemctl is-active --quiet dnsbp-terminal && body="$(curl -fsS --connect-timeout 3 --max-time 5 http://127.0.0.1:8787/healthz 2>/dev/null)"; then
            echo "${body}"
            return 0
        fi
        sleep 1
    done
    return 1
}

rollback_code() {
    if [[ "${MODE}" == "pull" && -n "${PREV_GIT_SHA}" ]]; then
        echo "Rollback Git bersih ke ${PREV_GIT_SHA} (user=${RUN_USER})..." >&2
        if run_as_app git -C "${APP_DIR}" reset --hard "${PREV_GIT_SHA}" \
            && run_as_app git -C "${APP_DIR}" clean -fd --exclude=data; then
            return 0
        fi
        echo "PERINGATAN: Rollback Git gagal — mencoba fallback tarball ${ROLLBACK_TAR:-none}..." >&2
    fi
    if [[ -n "${ROLLBACK_TAR}" ]] && run_as_app test -f "${ROLLBACK_TAR}"; then
        echo "Rollback tarball dari ${ROLLBACK_TAR} (user=${RUN_USER})..." >&2
        if run_as_app tar -xzf "${ROLLBACK_TAR}" -C "${APP_DIR}"; then
            return 0
        fi
        echo "ERROR: Rollback tarball dari ${ROLLBACK_TAR} gagal!" >&2
        return 1
    fi
    echo "ERROR: Tidak ada snapshot known-good sebelumnya untuk auto-rollback!" >&2
    return 1
}

cd "${APP_DIR}"
PREV_VERIFIED="$(run_as_app readlink -e "${BACKUP_DIR}/code_latest_verified.tar.gz" 2>/dev/null || true)"
if [[ -z "${PREV_VERIFIED}" ]]; then
    # Backward-compat with older deployments that only wrote code_latest_prev.tar.gz
    PREV_VERIFIED="$(run_as_app readlink -e "${BACKUP_DIR}/code_latest_prev.tar.gz" 2>/dev/null || true)"
fi
PREV_GIT_SHA=""
ROLLBACK_TAR=""

echo "[1/5] Pre-deploy SQLite online backup (user=${RUN_USER})..."
if [[ -x /usr/local/bin/dnsbp-backup.sh ]]; then
    run_as_app /usr/local/bin/dnsbp-backup.sh
fi

if [[ "${MODE}" != "inplace" ]]; then
    RELEASE_BAK="${BACKUP_DIR}/code_pre_deploy_$(date -u +%Y%m%d_%H%M%S).tar.gz"
    echo "[2/5] Snapshot kode LAMA sebelum update (${RELEASE_BAK})..."
    run_as_app bash -c 'set -euo pipefail; umask 077; mkdir -p "$1"; tar -czf "$2" --exclude="data" --exclude="__pycache__" --exclude=".git" -C "$3" .' _ "${BACKUP_DIR}" "${RELEASE_BAK}" "${APP_DIR}"
    ROLLBACK_TAR="${RELEASE_BAK}"

    echo "[2b/5] Menerapkan kode baru (mode=${MODE})..."
    if [[ "${MODE}" == "pull" ]]; then
        PREV_GIT_SHA="$(run_as_app git -C "${APP_DIR}" rev-parse HEAD)"
        run_as_app git -C "${APP_DIR}" pull --ff-only
    else
        run_as_app bash -c 'set -euo pipefail; tar -cf - --exclude="data" --exclude="__pycache__" --exclude=".git" -C "$1" . | tar -xf - -C "$2"' _ "${SRC_DIR}" "${APP_DIR}"
    fi
else
    echo "[2/5] Mode in-place: mempertahankan snapshot known-good sebelumnya (${PREV_VERIFIED:-none})..."
    ROLLBACK_TAR="${PREV_VERIFIED}"
fi

echo "[3/5] Jalankan automated checks & test suite (user=${RUN_USER})..."
if ! run_as_app env PYTHONDONTWRITEBYTECODE=1 python3 "${APP_DIR}/scripts/check.py"; then
    echo "ERROR: scripts/check.py gagal!" >&2
    if [[ "${MODE}" != "inplace" ]]; then
        rollback_code || true
    fi
    exit 1
fi

echo "[4/5] Restart service dnsbp-terminal..."
sudo_sys systemctl restart dnsbp-terminal

echo "[5/5] Verifikasi /healthz (maks 15 detik)..."
if wait_healthz; then
    VERIFIED_BAK="${BACKUP_DIR}/code_verified_$(date -u +%Y%m%d_%H%M%S).tar.gz"
    run_as_app bash -c '
        set -euo pipefail
        umask 077
        mkdir -p "$1"
        tar -czf "$2" --exclude="data" --exclude="__pycache__" --exclude=".git" -C "$3" .
        PREV_REAL="$(readlink -e "$4" 2>/dev/null || true)"
        ln -sfn "$2" "$1/code_latest_verified.tar.gz"
        if [[ -n "${PREV_REAL}" && -f "${PREV_REAL}" && "${PREV_REAL}" != "$2" ]]; then
            ln -sfn "${PREV_REAL}" "$1/code_latest_prev.tar.gz"
        fi
        KEEP_VERIFIED="$(readlink -e "$1/code_latest_verified.tar.gz" 2>/dev/null || true)"
        KEEP_PREV="$(readlink -e "$1/code_latest_prev.tar.gz" 2>/dev/null || true)"
        # Retain newest 5 code snapshots (always preserving verified & rollback symlink targets)
        for pat in "code_verified_*.tar.gz" "code_pre_deploy_*.tar.gz"; do
            mapfile -t old_files < <(find "$1" -maxdepth 1 -type f -name "${pat}" -printf "%T@ %p\n" | sort -rn | tail -n +6 | cut -d" " -f2-)
            for f in "${old_files[@]}"; do
                if [[ -n "${f}" && "${f}" != "$2" && "${f}" != "${KEEP_VERIFIED}" && "${f}" != "${KEEP_PREV}" ]]; then
                    rm -f "${f}"
                fi
            done
        done
    ' _ "${BACKUP_DIR}" "${VERIFIED_BAK}" "${APP_DIR}" "${ROLLBACK_TAR}"
    echo "DEPLOY VERIFIED OK! (known-good snapshot: ${VERIFIED_BAK})"
    exit 0
fi

echo "ERROR: /healthz gagal — menjalankan rollback otomatis!" >&2
if rollback_code; then
    sudo_sys systemctl restart dnsbp-terminal
    if wait_healthz; then
        echo "AUTO-ROLLBACK BERHASIL!" >&2
    else
        echo "ERROR: Service tetap gagal setelah auto-rollback!" >&2
    fi
fi
exit 1

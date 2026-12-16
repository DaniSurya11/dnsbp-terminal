#!/usr/bin/env bash
set -euo pipefail

APP_DIR="${DNSBP_APP_DIR:-/opt/dnsbp-terminal}"
BACKUP_DIR="${DNSBP_BACKUP_DIR:-/opt/dnsbp-backups}"
TARBALL="${1:-${BACKUP_DIR}/code_latest_prev.tar.gz}"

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

if ! run_as_app test -f "${TARBALL}"; then
    echo "ERROR: Snapshot rollback tidak ditemukan: ${TARBALL}" >&2
    exit 1
fi

echo "[1/3] Memulihkan kode dari ${TARBALL} (user=${RUN_USER})..."
run_as_app tar -xzf "${TARBALL}" -C "${APP_DIR}"

echo "[2/3] Restart service dnsbp-terminal..."
sudo_sys systemctl restart dnsbp-terminal

echo "[3/3] Verifikasi /healthz..."
for _ in $(seq 1 15); do
    if systemctl is-active --quiet dnsbp-terminal && curl -fsS http://127.0.0.1:8787/healthz >/dev/null 2>&1; then
        RESOLVED_TAR="$(run_as_app readlink -f "${TARBALL}" 2>/dev/null || echo "${TARBALL}")"
        if [[ -n "${RESOLVED_TAR}" ]] && run_as_app test -f "${RESOLVED_TAR}"; then
            run_as_app ln -sfn "${RESOLVED_TAR}" "${BACKUP_DIR}/code_latest_verified.tar.gz"
        fi
        curl -fsS http://127.0.0.1:8787/healthz
        echo ""
        echo "ROLLBACK BERHASIL!"
        exit 0
    fi
    sleep 1
done
echo "ERROR: Service tetap gagal setelah rollback!" >&2
exit 1

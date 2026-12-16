#!/usr/bin/env bash
set -euo pipefail

# Idempotent, hardened VPS installer for DNSBP Terminal V4.3.4 (Ubuntu 24.04 / 26.04 LTS)
APP_DIR="/opt/dnsbp-terminal"
GMGN_CLI_VERSION="${GMGN_CLI_VERSION:-1.7.4}"
RUN_USER="${DNSBP_RUN_USER:-${SUDO_USER:-dnsbp}}"
DOMAIN="${DNSBP_DOMAIN:-}"
DUCK_TOKEN="${DUCKDNS_TOKEN:-}"
AUTH_USER="${DNSBP_AUTH_USER:-admin}"
AUTH_PASS="${DNSBP_AUTH_PASS:-}"
SSH_PORT="${DNSBP_SSH_PORT:-22}"

if [[ "$(id -u)" -ne 0 ]]; then
    echo "Harap jalankan sebagai root / sudo." >&2
    exit 1
fi
if [[ -z "${DOMAIN}" || -z "${AUTH_PASS}" ]]; then
    echo "DNSBP_DOMAIN dan DNSBP_AUTH_PASS wajib diisi." >&2
    exit 1
fi
if [[ "${RUN_USER}" == "root" ]]; then
    echo "Menolak menjalankan service sebagai root! Set DNSBP_RUN_USER ke user non-root (mis. dnsbp)." >&2
    exit 1
fi
if ! [[ "${RUN_USER}" =~ ^[a-z_][a-z0-9_-]{0,31}$ ]]; then
    echo "DNSBP_RUN_USER tidak valid: ${RUN_USER}" >&2
    exit 1
fi
if ! [[ "${DOMAIN}" =~ ^[A-Za-z0-9.-]+$ ]] || [[ "${DOMAIN}" == *".."* ]]; then
    echo "DNSBP_DOMAIN tidak valid: ${DOMAIN}" >&2
    exit 1
fi
if [[ -n "${DUCK_TOKEN}" ]] && ! [[ "${DUCK_TOKEN}" =~ ^[A-Za-z0-9-]{8,128}$ ]]; then
    echo "DUCKDNS_TOKEN tidak valid." >&2
    exit 1
fi
if ! [[ "${SSH_PORT}" =~ ^[0-9]{1,5}$ ]]; then
    echo "DNSBP_SSH_PORT tidak valid: ${SSH_PORT}" >&2
    exit 1
fi
if [[ "${AUTH_USER}" == *$'\n'* || "${AUTH_PASS}" == *$'\n'* ]]; then
    echo "AUTH_USER / AUTH_PASS tidak boleh mengandung newline." >&2
    exit 1
fi
for req in "${APP_DIR}/server.py" "${APP_DIR}/deploy/dnsbp-terminal.service" "${APP_DIR}/deploy/Caddyfile.template" "${APP_DIR}/deploy/backup_db.sh"; do
    if [[ ! -f "${req}" ]]; then
        echo "File wajib tidak ditemukan: ${req}" >&2
        exit 1
    fi
done

if ! id -u "${RUN_USER}" >/dev/null 2>&1; then
    useradd --system --create-home --shell /usr/sbin/nologin "${RUN_USER}"
fi

export DEBIAN_FRONTEND=noninteractive
export NODE_OPTIONS="--no-network-family-autoselection --dns-result-order=ipv4first"
# Prefer IPv4 system-wide on IPv4-only VPS networks (prevents Node/npm/Python IPv6 ETIMEDOUT!)
if [[ -f /etc/gai.conf ]] && ! grep -q '^precedence ::ffff:0:0/96  100' /etc/gai.conf; then
    echo 'precedence ::ffff:0:0/96  100' >> /etc/gai.conf
fi

echo "[1/7] Update apt & install paket dasar (python3, sqlite3, ufw, curl, jq, logrotate)..."
apt-get update -y
apt-get install -y python3 sqlite3 curl ufw ca-certificates gnupg jq logrotate

if ! command -v node >/dev/null 2>&1 || [[ "$(node -v | tr -d 'v' | cut -d. -f1)" -lt 18 ]]; then
    apt-get install -y nodejs npm
fi

echo "[2/7] Install / verifikasi gmgn-cli@${GMGN_CLI_VERSION} (pinned)..."
npm install -g "gmgn-cli@${GMGN_CLI_VERSION}"
command -v gmgn-cli >/dev/null 2>&1

echo "[3/7] Install Caddy (HTTPS otomatis Let's Encrypt)..."
if ! command -v caddy >/dev/null 2>&1; then
    apt-get install -y debian-keyring debian-archive-keyring apt-transport-https
    if curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg --yes \
        && curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' -o /etc/apt/sources.list.d/caddy-stable.list; then
        apt-get update -y
    fi
    apt-get install -y caddy
fi

echo "[4/7] Setup kepemilikan folder & kredensial Basic Auth (fail-closed)..."
mkdir -p "${APP_DIR}/data" /opt/dnsbp-backups
chown -R "${RUN_USER}:${RUN_USER}" "${APP_DIR}" /opt/dnsbp-backups
chmod 750 "${APP_DIR}/data"
chmod 700 /opt/dnsbp-backups
for dbf in "${APP_DIR}/data/radar.db" "${APP_DIR}/data/radar.db-wal" "${APP_DIR}/data/radar.db-shm"; do
    if [[ -f "${dbf}" ]]; then
        chmod 640 "${dbf}"
    fi
done

esc_env() {
    local s="$1"
    s="${s//\\/\\\\}"
    s="${s//\"/\\\"}"
    printf '"%s"' "${s}"
}

(
    umask 077
    printf 'DNSBP_AUTH_USER=%s\nDNSBP_AUTH_PASS=%s\n' "$(esc_env "${AUTH_USER}")" "$(esc_env "${AUTH_PASS}")" > /etc/dnsbp-terminal.env
    chmod 600 /etc/dnsbp-terminal.env
    chown "${RUN_USER}:${RUN_USER}" /etc/dnsbp-terminal.env
)

echo "[5/7] Pasang systemd service + Daily Backup Cron (berjalan sebagai ${RUN_USER}, bukan root)..."
sed "s|__RUN_USER__|${RUN_USER}|g" "${APP_DIR}/deploy/dnsbp-terminal.service" > /etc/systemd/system/dnsbp-terminal.service
chmod 644 /etc/systemd/system/dnsbp-terminal.service

install -m 755 "${APP_DIR}/deploy/backup_db.sh" /usr/local/bin/dnsbp-backup.sh
touch /var/log/dnsbp-backup.log
chown "${RUN_USER}:${RUN_USER}" /var/log/dnsbp-backup.log
chmod 640 /var/log/dnsbp-backup.log

cat > /etc/cron.d/dnsbp-backup <<EOF
SHELL=/bin/bash
PATH=/usr/local/bin:/usr/bin:/bin
15 20 * * * ${RUN_USER} /usr/local/bin/dnsbp-backup.sh >> /var/log/dnsbp-backup.log 2>&1
EOF
chmod 644 /etc/cron.d/dnsbp-backup

cat > /etc/logrotate.d/dnsbp-backup <<EOF
/var/log/dnsbp-backup.log {
    weekly
    rotate 8
    compress
    missingok
    notifempty
    create 0640 ${RUN_USER} ${RUN_USER}
}
EOF
chmod 644 /etc/logrotate.d/dnsbp-backup

if [[ "${DOMAIN}" == *.duckdns.org && -n "${DUCK_TOKEN}" ]]; then
    DUCK_SUB="${DOMAIN%.duckdns.org}"
    (
        umask 077
        printf 'url = "https://www.duckdns.org/update?domains=%s&token=%s&ip="\n' "${DUCK_SUB}" "${DUCK_TOKEN}" > /etc/duckdns-curl.cfg
        chmod 600 /etc/duckdns-curl.cfg
    )
    cat > /usr/local/bin/duckdns-update.sh <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
curl -fsS --max-time 10 -K /etc/duckdns-curl.cfg >/dev/null || true
EOF
    chmod 700 /usr/local/bin/duckdns-update.sh
    /usr/local/bin/duckdns-update.sh
    cat > /etc/cron.d/duckdns-dnsbp <<'EOF'
*/5 * * * * root /usr/local/bin/duckdns-update.sh >/dev/null 2>&1
EOF
    chmod 644 /etc/cron.d/duckdns-dnsbp
fi

echo "[6/7] Konfigurasi Firewall UFW & Caddy HTTPS (${DOMAIN})..."
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
ufw allow "${SSH_PORT}/tcp" >/dev/null
ufw allow 80/tcp >/dev/null
ufw allow 443/tcp >/dev/null
ufw deny 8787/tcp >/dev/null || true
ufw --force enable >/dev/null

sed "s|__DOMAIN__|${DOMAIN}|g" "${APP_DIR}/deploy/Caddyfile.template" > /etc/caddy/Caddyfile
chmod 644 /etc/caddy/Caddyfile
caddy validate --config /etc/caddy/Caddyfile

echo "[7/7] Jalankan systemd & Caddy + Tes /healthz..."
systemctl daemon-reload
systemctl enable dnsbp-terminal
systemctl restart dnsbp-terminal
systemctl enable caddy
systemctl reload caddy || systemctl restart caddy

HEALTH_OK=0
HBODY=""
for _ in $(seq 1 15); do
    if systemctl is-active --quiet dnsbp-terminal && HBODY="$(curl -fsS --connect-timeout 3 --max-time 5 http://127.0.0.1:8787/healthz 2>/dev/null)"; then
        HEALTH_OK=1
        break
    fi
    sleep 1
done
if [[ "${HEALTH_OK}" -ne 1 ]]; then
    echo "ERROR: dnsbp-terminal gagal lolos /healthz setelah 15 detik!" >&2
    journalctl -u dnsbp-terminal -n 30 --no-pager >&2 || true
    exit 1
fi
echo "${HBODY}"
echo "DEPLOY SUKSES! URL Dashboard: https://${DOMAIN} (Health check: https://${DOMAIN}/healthz)"

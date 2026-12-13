#!/usr/bin/env bash
set -euo pipefail

# Idempotent VPS installer for DNSBP Terminal V4.2 (Ubuntu 24.04 / 26.04 LTS)
APP_DIR="/opt/dnsbp-terminal"
RUN_USER="${DNSBP_RUN_USER:-${SUDO_USER:-$(whoami)}}"
DOMAIN="${DNSBP_DOMAIN:-}"
DUCK_TOKEN="${DUCKDNS_TOKEN:-}"
AUTH_USER="${DNSBP_AUTH_USER:-admin}"
AUTH_PASS="${DNSBP_AUTH_PASS:-}"

if [[ "$(id -u)" -ne 0 ]]; then
    echo "Harap jalankan sebagai root / sudo." >&2
    exit 1
fi
if [[ -z "${DOMAIN}" || -z "${AUTH_PASS}" ]]; then
    echo "DNSBP_DOMAIN dan DNSBP_AUTH_PASS wajib diisi." >&2
    exit 1
fi

export DEBIAN_FRONTEND=noninteractive
export NODE_OPTIONS="--no-network-family-autoselection --dns-result-order=ipv4first"
# Prefer IPv4 system-wide on IPv4-only VPS networks (prevents Node/npm/Python IPv6 ETIMEDOUT!)
if [[ -f /etc/gai.conf ]] && ! grep -q '^precedence ::ffff:0:0/96  100' /etc/gai.conf; then
    echo 'precedence ::ffff:0:0/96  100' >> /etc/gai.conf
fi
echo "[1/7] Update apt & install paket dasar (python3, sqlite3, ufw, curl, nodejs, npm)..."
apt-get update -y
apt-get install -y python3 sqlite3 curl ufw ca-certificates gnupg jq nodejs npm

if ! command -v node >/dev/null 2>&1 || [[ "$(node -v | tr -d 'v' | cut -d. -f1)" -lt 18 ]]; then
    curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
    apt-get install -y nodejs
fi

echo "[2/7] Install / verifikasi gmgn-cli..."
npm install -g gmgn-cli
command -v gmgn-cli >/dev/null 2>&1

echo "[3/7] Install Caddy (HTTPS otomatis Let's Encrypt)..."
if ! command -v caddy >/dev/null 2>&1; then
    apt-get install -y debian-keyring debian-archive-keyring apt-transport-https
    if curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg --yes \
        && curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null; then
        apt-get update -y
    fi
    apt-get install -y caddy
fi

echo "[4/7] Setup kepemilikan folder & kredensial Basic Auth..."
mkdir -p "${APP_DIR}/data" /opt/dnsbp-backups
chown -R "${RUN_USER}:${RUN_USER}" "${APP_DIR}" /opt/dnsbp-backups
chmod 750 "${APP_DIR}/data"
if [[ -f "${APP_DIR}/data/radar.db" ]]; then
    chmod 640 "${APP_DIR}/data/radar.db"
fi

umask 077
printf 'DNSBP_AUTH_USER=%s\nDNSBP_AUTH_PASS=%s\n' "${AUTH_USER}" "${AUTH_PASS}" > /etc/dnsbp-terminal.env
chmod 600 /etc/dnsbp-terminal.env
chown "${RUN_USER}:${RUN_USER}" /etc/dnsbp-terminal.env

echo "[5/7] Pasang systemd service + Daily Backup Cron..."
sed "s|__RUN_USER__|${RUN_USER}|g" "${APP_DIR}/deploy/dnsbp-terminal.service" > /etc/systemd/system/dnsbp-terminal.service
chmod 644 /etc/systemd/system/dnsbp-terminal.service

install -m 755 "${APP_DIR}/deploy/backup_db.sh" /usr/local/bin/dnsbp-backup.sh
cat > /etc/cron.d/dnsbp-backup <<EOF
SHELL=/bin/bash
PATH=/usr/local/bin:/usr/bin:/bin
15 20 * * * root /usr/local/bin/dnsbp-backup.sh >> /var/log/dnsbp-backup.log 2>&1
EOF
chmod 644 /etc/cron.d/dnsbp-backup

if [[ "${DOMAIN}" == *.duckdns.org && -n "${DUCK_TOKEN}" ]]; then
    DUCK_SUB="${DOMAIN%.duckdns.org}"
    cat > /usr/local/bin/duckdns-update.sh <<EOF
#!/usr/bin/env bash
curl -fsS --max-time 10 "https://www.duckdns.org/update?domains=${DUCK_SUB}&token=${DUCK_TOKEN}&ip=" >/dev/null || true
EOF
    chmod 700 /usr/local/bin/duckdns-update.sh
    /usr/local/bin/duckdns-update.sh
    sleep 5
    cat > /etc/cron.d/duckdns-dnsbp <<EOF
*/5 * * * * root /usr/local/bin/duckdns-update.sh >/dev/null 2>&1
EOF
    chmod 644 /etc/cron.d/duckdns-dnsbp
fi

echo "[6/7] Konfigurasi Firewall UFW & Caddy HTTPS (${DOMAIN})..."
ufw default deny incoming >/dev/null
ufw default allow outgoing >/dev/null
ufw allow 22/tcp >/dev/null
ufw allow 80/tcp >/dev/null
ufw allow 443/tcp >/dev/null
ufw deny 8787/tcp >/dev/null || true
ufw --force enable >/dev/null

sed "s|__DOMAIN__|${DOMAIN}|g" "${APP_DIR}/deploy/Caddyfile.template" > /etc/caddy/Caddyfile
caddy validate --config /etc/caddy/Caddyfile

echo "[7/7] Jalankan systemd & Caddy + Tes /healthz..."
systemctl daemon-reload
systemctl enable --now dnsbp-terminal
systemctl restart dnsbp-terminal
systemctl enable --now caddy
systemctl reload caddy || systemctl restart caddy

sleep 3
systemctl is-active --quiet dnsbp-terminal
curl -fsS http://127.0.0.1:8787/healthz
echo ""
echo "DEPLOY SUKSES! URL Dashboard: https://${DOMAIN} (Health check UptimeRobot: https://${DOMAIN}/healthz)"

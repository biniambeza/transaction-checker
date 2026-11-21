#!/usr/bin/env bash
# Runs ON the Ubuntu server (as root, via deploy.ps1). Safe to run again for updates:
# it replaces the code but never overwrites the live database or photos.
set -euo pipefail

APP=/opt/transaction-checker
SRC=${1:-/tmp/tc-upload}
SERVICE=transaction-checker
export DEBIAN_FRONTEND=noninteractive

echo "==> Installing system packages (Python, Tesseract text reader, SQLite)"
apt-get update -q
apt-get install -y -q python3 python3-venv python3-pip tesseract-ocr sqlite3 curl ca-certificates

if ! command -v cloudflared >/dev/null 2>&1; then
    echo "==> Installing cloudflared (gives the dashboard its https link)"
    arch=$(dpkg --print-architecture)
    curl -fsSL -o /tmp/cloudflared.deb \
        "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-${arch}.deb"
    dpkg -i /tmp/cloudflared.deb
fi

if ! id -u bot >/dev/null 2>&1; then
    echo "==> Creating the 'bot' user that runs the service"
    useradd --system --create-home --home-dir /home/bot --shell /usr/sbin/nologin bot
fi

echo "==> Copying the bot code to $APP"
systemctl stop "$SERVICE" 2>/dev/null || true
mkdir -p "$APP"
tar -xzf "$SRC/app.tar.gz" -C "$APP"
if [ -f "$SRC/data.tar.gz" ]; then
    if [ -f "$APP/data/payments.db" ]; then
        echo "    Server already has a database - keeping it (your PC's data was NOT copied)."
    else
        echo "    First install - copying your database and photos from the PC."
        tar -xzf "$SRC/data.tar.gz" -C "$APP"
    fi
fi
mkdir -p "$APP/data"
chown -R bot:bot "$APP"
chmod 600 "$APP/.env"

echo "==> Installing Python packages (a few minutes the first time)"
[ -x "$APP/.venv/bin/python" ] || sudo -u bot python3 -m venv "$APP/.venv"
sudo -u bot "$APP/.venv/bin/pip" install -q --upgrade pip
sudo -u bot "$APP/.venv/bin/pip" install -q -r "$APP/requirements.txt"

echo "==> Installing the hidden browser for bank receipt links"
"$APP/.venv/bin/python" -m playwright install-deps chromium
sudo -u bot "$APP/.venv/bin/python" -m playwright install chromium

echo "==> Setting the bot up to run all the time (starts on boot, restarts if it crashes)"
cat > /etc/systemd/system/$SERVICE.service <<EOF
[Unit]
Description=Transaction Checker Telegram bot
After=network-online.target
Wants=network-online.target

[Service]
User=bot
WorkingDirectory=$APP
# Dashboard only reachable through the cloudflared tunnel, not directly from the internet.
Environment=WEB_HOST=127.0.0.1
Environment=PYTHONUNBUFFERED=1
ExecStart=$APP/.venv/bin/python main.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

echo "==> Daily database backup at 03:00 (keeps 14 days in $APP/backups)"
cat > /etc/cron.d/$SERVICE-backup <<EOF
0 3 * * * bot mkdir -p $APP/backups && sqlite3 $APP/data/payments.db ".backup '$APP/backups/payments-\$(date +\%F).db'" && find $APP/backups -name 'payments-*.db' -mtime +14 -delete
EOF

systemctl daemon-reload
systemctl enable "$SERVICE" >/dev/null
systemctl restart "$SERVICE"

echo "==> Waiting for the bot to start..."
for _ in $(seq 1 30); do
    if journalctl -u "$SERVICE" --since "-2min" --no-pager | grep -q "is running"; then break; fi
    sleep 2
done
journalctl -u "$SERVICE" -n 25 --no-pager
echo
if systemctl is-active --quiet "$SERVICE"; then
    echo "DONE: the bot is running on the server."
else
    echo "PROBLEM: the bot is not running. Copy the text above and send it to Claude."
    exit 1
fi

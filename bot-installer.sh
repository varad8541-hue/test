#!/bin/bash
set -e

if [ "$EUID" -ne 0 ]; then
    echo "Run this installer as root."
    exit 1
fi

echo "[1/7] Updating system packages..."
apt update
apt upgrade -y

echo "[2/7] Installing required packages..."
apt install -y python3 python3-pip python3-venv git nano curl

echo "[3/7] Installing Python dependencies..."
mkdir -p /root/test
cd /root/test
python3 -m venv /root/test/venv
/root/test/venv/bin/pip install --upgrade pip
/root/test/venv/bin/pip install discord.py python-dotenv PyNaCl davey

echo "[4/7] Select container engine:"
echo "1) Incus"
echo "2) LXD (Snap)"
echo "3) Skip"
read -rp "Choice [1-3]: " ENGINE

case "$ENGINE" in
    1)
        apt install -y incus
        systemctl enable --now incus
        ;;
    2)
        apt install -y snapd
        if snap install lxd; then
            echo "Configure LXD storage and networking with: lxd init"
        else
            echo "LXD Snap installation failed; installing Incus from Debian packages instead."
            apt install -y incus || {
                echo "Could not install Incus fallback. Update snapd or select Incus on a supported system."
                exit 1
            }
            systemctl enable --now incus
        fi
        ;;
    3)
        echo "Skipping container engine installation."
        ;;
    *)
        echo "Invalid choice."
        exit 1
        ;;
esac

echo "[5/7] Checking bot files..."
if [ ! -f /root/test/bot.py ]; then
    echo "bot.py was not found in /root/test. Upload it and run this installer again."
    exit 1
fi

echo "[6/7] Configure bot credentials."
read -rsp "Discord bot token: " DISCORD_TOKEN
printf '\n'
if [ -z "$DISCORD_TOKEN" ]; then
    echo "A Discord bot token is required."
    exit 1
fi
read -rsp "Discord webhook URL (optional, press Enter to skip): " WEBHOOK_URL
printf '\n'
export DISCORD_TOKEN WEBHOOK_URL
python3 - <<'PY'
import os
from dotenv import set_key

path = "/root/test/.env"
set_key(path, "DISCORD_TOKEN", os.environ["DISCORD_TOKEN"], quote_mode="always")
set_key(path, "WEBHOOK_URL", os.environ["WEBHOOK_URL"], quote_mode="always")
os.chmod(path, 0o600)
PY
unset DISCORD_TOKEN WEBHOOK_URL

echo "[7/7] Installing and starting systemd service..."
cat > /etc/systemd/system/bot.service <<'EOF'
[Unit]
Description=VPS Discord Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=root
WorkingDirectory=/root/test
ExecStart=/root/test/venv/bin/python /root/test/bot.py
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable bot
systemctl restart bot

echo "Installation completed."
echo "Status:  systemctl status bot"
echo "Logs:    journalctl -u bot -f"
echo "Stop:    systemctl stop bot"
echo "Restart: systemctl restart bot"

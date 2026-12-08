#!/bin/bash
set -e

if [ "$EUID" -ne 0 ]; then
    echo "Run this installer as root."
    exit 1
fi

echo "[1/8] Updating system packages..."
apt update
apt upgrade -y

echo "[2/8] Installing required packages..."
apt install -y python3 python3-pip python3-venv git nano curl

echo "[3/8] Installing Python dependencies..."
mkdir -p /root/test
cd /root/test
python3 -m venv /root/test/venv
/root/test/venv/bin/pip install --upgrade pip
/root/test/venv/bin/pip install discord.py python-dotenv PyNaCl davey requests

install_incus() {
    if [ -r /etc/os-release ]; then
        . /etc/os-release
    fi

    if [ "${ID:-}" = "debian" ] && [ "${VERSION_CODENAME:-}" = "bookworm" ]; then
        apt install -y ca-certificates curl gnupg
        local key_file
        key_file=$(mktemp)
        curl -fsSL https://pkgs.zabbly.com/key.asc -o "$key_file"
        local fingerprint
        fingerprint=$(gpg --show-keys --with-colons "$key_file" | awk -F: '$1 == "fpr" {print toupper($10); exit}')
        if [ "$fingerprint" != "4EFC590696CB15B87C73A3AD82CC8797C838DCFD" ]; then
            rm -f "$key_file"
            echo "Incus repository signing-key fingerprint did not match."
            return 1
        fi

        install -d -m 0755 /etc/apt/keyrings
        install -m 0644 "$key_file" /etc/apt/keyrings/zabbly.asc
        rm -f "$key_file"
        cat > /etc/apt/sources.list.d/zabbly-incus-lts-7.0.sources <<EOF
Types: deb
URIs: https://pkgs.zabbly.com/incus/lts-7.0
Suites: ${VERSION_CODENAME}
Components: main
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/zabbly.asc
EOF
        apt-get update
        apt-get install -y incus
    else
        apt install -y incus
    fi

    systemctl enable --now incus

    storage_pool=$(/root/test/venv/bin/python -c 'from dotenv import dotenv_values; print(dotenv_values("/root/test/.env").get("DEFAULT_STORAGE_POOL") or "default")')
    if ! incus storage show "$storage_pool" >/dev/null 2>&1; then
        echo "Creating Incus storage pool: $storage_pool"
        incus storage create "$storage_pool" dir
    fi
}

echo "[4/8] Creating and configuring /root/test/.env..."
/root/test/venv/bin/python - <<'PY'
from dotenv import dotenv_values, set_key
import os

path = "/root/test/.env"
defaults = {
    "BOT_NAME": "PapiaGamerz VMS",
    "PREFIX": "!",
    "YOUR_SERVER_IP": "",
    "MAIN_ADMIN_ID": "1210291131301101618",
    "VPS_USER_ROLE_ID": "1210291131301101618",
    "DEFAULT_STORAGE_POOL": "default",
    "HOST_MOTD": "",
    "BOT_VERSION": "8.0-PRO",
    "BOT_DEVELOPER": "PapiaGamerz",
    "BOT_THUMBNAIL_URL": "https://i.imgur.com/Tv3clt0.jpeg",
    "BOT_ICON_URL": "https://i.imgur.com/Tv3clt0.jpeg",
    "DEFAULT_VPS_EXPIRATION_DAYS": "30",
    "EXPIRATION_WARNING_DAYS": "1",
    "DEPLOY_ROLE_ID": "0",
    "DEPLOY_RAM": "16",
    "DEPLOY_CPU": "3",
    "DEPLOY_DISK": "80",
    "VPS_DEPLOY_LIMIT": "2",
    "DEPLOY_LIMIT": "2",
    "DEPLOY_SLOT": "0",
    "CRYPTO_CPU_THRESHOLD": "70",
    "CRYPTO_RAM_THRESHOLD": "70",
    "WEBHOOK_URL": "",
}
current = dotenv_values(path)
for key, value in defaults.items():
    if key not in current:
        set_key(path, key, value, quote_mode="always")
os.chmod(path, 0o600)
print("Created defaults for all supported settings; existing .env values were left unchanged.")
PY

if ! /root/test/venv/bin/python -c 'from dotenv import dotenv_values; import sys; sys.exit(0 if dotenv_values("/root/test/.env").get("DISCORD_TOKEN") else 1)'; then
    read -rsp "Discord bot token: " DISCORD_TOKEN
    printf '\n'
    if [ -z "$DISCORD_TOKEN" ]; then
        echo "A Discord bot token is required."
        exit 1
    fi
    export DISCORD_TOKEN
    /root/test/venv/bin/python - <<'PY'
import os
from dotenv import set_key
set_key("/root/test/.env", "DISCORD_TOKEN", os.environ["DISCORD_TOKEN"], quote_mode="always")
os.chmod("/root/test/.env", 0o600)
PY
    unset DISCORD_TOKEN
fi

read -rsp "Discord webhook URL (optional; leave blank to keep current): " WEBHOOK_URL
printf '\n'
if [ -n "$WEBHOOK_URL" ]; then
    export WEBHOOK_URL
    /root/test/venv/bin/python - <<'PY'
import os
from dotenv import set_key
set_key("/root/test/.env", "WEBHOOK_URL", os.environ["WEBHOOK_URL"], quote_mode="always")
os.chmod("/root/test/.env", 0o600)
PY
    unset WEBHOOK_URL
fi

echo "Edit any additional settings in /root/test/.env now."
nano /root/test/.env

echo "[5/8] Select container engine:"
echo "1) Incus"
echo "2) LXD (Snap)"
echo "3) Skip"
read -rp "Choice [1-3]: " ENGINE

case "$ENGINE" in
    1)
        install_incus || exit 1
        ;;
    2)
        apt install -y snapd
        if snap install lxd; then
            echo "Configure LXD storage and networking with: lxd init"
        else
            echo "LXD Snap installation failed; installing Incus from Debian packages instead."
            install_incus || {
                echo "Could not install Incus fallback. Check the apt output and Debian release."
                exit 1
            }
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

echo "[6/8] Checking bot files..."
if [ ! -f /root/test/bot.py ]; then
    echo "bot.py was not found in /root/test. Upload it and run this installer again."
    exit 1
fi

echo "[8/8] Installing and starting systemd service..."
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

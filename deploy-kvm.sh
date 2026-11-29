#!/bin/bash
#
# deploy-kvm.sh — Deploy the KVM VPS Discord bot on a Debian host
# Run as root on the target Debian 13 machine.
#
set -euo pipefail

BOT_DIR="/root/test"
VENV="$BOT_DIR/venv"

echo "==> Updating system"
apt update && apt upgrade -y

echo "==> Installing Python, Git, and KVM/libvirt stack"
apt install -y python3 python3-pip python3-venv git nano curl \
  qemu-kvm libvirt-daemon-system libvirt-clients virtinst \
  cloud-image-utils iptables openssh-client openssh-server

echo "==> Enabling libvirtd and default NAT network"
systemctl enable --now libvirtd 2>/dev/null || systemctl enable --now libvirtd.service 2>/dev/null || true
virsh net-autostart default 2>/dev/null || true
virsh net-start default 2>/dev/null || true

echo "==> Preparing bot directory"
mkdir -p "$BOT_DIR"
cd "$BOT_DIR"

echo "==> Creating Python venv and installing deps"
python3 -m venv "$VENV"
"$VENV/bin/pip" install --upgrade pip
"$VENV/bin/pip" install discord.py python-dotenv PyNaCl requests

echo "==> Configure .env (edit this file with your token and admin IDs)"
if [ ! -f "$BOT_DIR/.env" ]; then
  cp "$BOT_DIR/env" "$BOT_DIR/.env" 2>/dev/null || true
  nano "$BOT_DIR/.env" || echo "Please edit $BOT_DIR/.env manually"
fi

echo "==> Installing systemd service"
cat > /etc/systemd/system/bot.service <<'EOF'
[Unit]
Description=KVM VPS Discord Bot
After=network-online.target libvirtd.service
Wants=network-online.target libvirtd.service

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

echo ""
echo "==> Deployment complete."
echo "   Check status:  systemctl status bot"
echo "   View logs:     journalctl -u bot -f"
echo "   List VMs:      virsh list --all"
echo "   Edit config:   nano /root/test/.env"

#!/bin/bash

# ============================================================
#       KVM / QEMU + LIBVIRT VPS BOT INSTALLER (V8)
#                    MADE BY EVILSAAD
# ============================================================

clear

RED='\033[0;31m'
GREEN='\033[0;32m'
CYAN='\033[0;36m'
YELLOW='\033[1;33m'
PURPLE='\033[0;35m'
NC='\033[0m'

echo -e "${CYAN}"
cat << "EOF"

███████╗██╗   ██╗██╗██╗     ███████╗ █████╗  █████╗ ██████╗
██╔════╝██║   ██║██║██║     ██╔════╝██╔══██╗██╔══██╗██╔══██╗
█████╗  ██║   ██║██║██║     ███████╗███████║███████║██║  ██║
██╔══╝  ╚██╗ ██╔╝██║██║     ╚════██║██╔══██║██╔══██║██║  ██║
███████╗ ╚████╔╝ ██║███████╗███████║██║  ██║██║  ██║██████╔╝
╚══════╝  ╚═══╝  ╚═╝╚══════╝╚══════╝╚═╝  ╚═╝╚═╝  ╚═╝╚═════╝

          VPS HOSTING BOT V8 INSTALLER

             KVM | QEMU | LIBVIRT SUPPORTED

                  MADE BY EVILSAAD

EOF
echo -e "${NC}"

echo -e "${PURPLE}============================================${NC}"
echo -e "${GREEN}       VPS BOT AUTOMATIC INSTALLER${NC}"
echo -e "${PURPLE}============================================${NC}"

# ROOT CHECK
if [ "$EUID" -ne 0 ]; then
    echo -e "${RED}Please run this installer as root!${NC}"
    exit 1
fi

# UPDATE SYSTEM
echo -e "${YELLOW}[1/7] Updating system...${NC}"
apt update && apt upgrade -y || exit 1

# INSTALL PYTHON AND GIT
echo -e "${YELLOW}[2/7] Installing Python and Git...${NC}"
apt install -y python3 python3-pip python3-venv git nano curl || exit 1

# INSTALL PYTHON ENVIRONMENT
echo -e "${YELLOW}[3/7] Installing Python dependencies...${NC}"

mkdir -p /root/test
cd /root/test || exit 1

python3 -m venv /root/test/venv || exit 1
/root/test/venv/bin/pip install --upgrade pip || exit 1
/root/test/venv/bin/pip install discord.py python-dotenv PyNaCl requests || exit 1

# INSTALL KVM / LIBVIRT STACK
echo -e "${YELLOW}[4/7] Installing KVM / libvirt / virt-install...${NC}"
apt install -y qemu-kvm libvirt-daemon-system libvirt-clients virtinst cloud-image-utils iptables openssh-client openssh-server || exit 1
systemctl enable --now libvirtd 2>/dev/null || systemctl enable --now libvirtd.service 2>/dev/null || true

# Ensure the libvirt default NAT network is active (VMs get DHCP IPs here)
virsh net-autostart default 2>/dev/null || true
virsh net-start default 2>/dev/null || true
echo -e "${GREEN}[OK] libvirt default NAT network started.${NC}"

# BOT FILE CHECK
echo -e "${YELLOW}[5/7] Checking bot files...${NC}"

if [ ! -f /root/test/bot.py ]; then
    echo -e "${RED}bot.py not found in /root/test/${NC}"
    echo "Upload your bot.py to /root/test/ and run this installer again."
    exit 1
fi

# ENV FILE
echo -e "${YELLOW}[6/7] Configuring .env...${NC}"

if [ ! -f /root/test/.env ]; then
    touch /root/test/.env
    echo -e "${YELLOW}Edit /root/test/.env now. Add your bot configuration.${NC}"
    nano /root/test/.env
fi

# SYSTEMD SERVICE
echo -e "${YELLOW}[7/7] Creating systemd service...${NC}"

cat > /etc/systemd/system/bot.service <<'EOF'
[Unit]
Description=EVILSAAD VPS Discord Bot V8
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

# ENABLE BOT
systemctl daemon-reload
systemctl enable bot
systemctl restart bot

echo -e "${GREEN}"
echo "============================================"
echo "       INSTALLATION COMPLETED!"
echo "============================================"
echo -e "${NC}"

echo -e "${CYAN}Bot Commands:${NC}"
echo "Start   : systemctl start bot"
echo "Stop    : systemctl stop bot"
echo "Restart : systemctl restart bot"
echo "Status  : systemctl status bot"
echo "Logs    : journalctl -u bot -f"

echo ""
echo -e "${GREEN}MADE BY EVILSAAD${NC}"

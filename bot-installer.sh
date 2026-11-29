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

# Enable host IP forwarding and NAT masquerading for VM internet access
echo -e "${YELLOW}[*] Configuring host networking for VM internet access...${NC}"
sysctl -w net.ipv4.ip_forward=1 2>/dev/null || true
echo "net.ipv4.ip_forward=1" >> /etc/sysctl.conf 2>/dev/null || true
iptables -t nat -A POSTROUTING -s 192.168.122.0/24 ! -d 192.168.122.0/24 -j MASQUERADE 2>/dev/null || true
iptables -A FORWARD -o virbr0 -i 192.168.122.0/24 -j ACCEPT 2>/dev/null || true
iptables -A FORWARD -i virbr0 -o eth0 -j ACCEPT 2>/dev/null || true
echo -e "${GREEN}[OK] Host networking configured for VM internet access.${NC}"

# BOT FILE CHECK
echo -e "${YELLOW}[5/7] Checking bot files...${NC}"

if [ ! -f /root/test/bot.py ]; then
    echo -e "${RED}bot.py not found in /root/test/${NC}"
    echo "Upload your bot.py to /root/test/ and run this installer again."
    exit 1
fi

# ENV FILE (interactive)
echo -e "${YELLOW}[6/7] Configuring .env...${NC}"
echo ""

read -rp "Discord Bot Token: " DISCORD_TOKEN
read -rp "Bot Name [SKYYY VPS - KVM]: " BOT_NAME
BOT_NAME=${BOT_NAME:-SKYYY VPS - KVM}
read -rp "Command Prefix [!]: " PREFIX
PREFIX=${PREFIX:-!}
read -rp "Host IP [127.0.0.1]: " YOUR_SERVER_IP
YOUR_SERVER_IP=${YOUR_SERVER_IP:-127.0.0.1}
read -rp "Main Admin Discord ID: " MAIN_ADMIN_ID
read -rp "VPS User Role ID [SET_USER_ROLE]: " VPS_USER_ROLE_ID
VPS_USER_ROLE_ID=${VPS_USER_ROLE_ID:-SET_USER_ROLE}
read -rp "Deploy Role ID [SET_USER_ROLE]: " DEPLOY_ROLE_ID
DEPLOY_ROLE_ID=${DEPLOY_ROLE_ID:-SET_USER_ROLE}
read -rp "Deploy RAM in GB [2]: " DEPLOY_RAM
DEPLOY_RAM=${DEPLOY_RAM:-2}
read -rp "Deploy CPU cores [2]: " DEPLOY_CPU
DEPLOY_CPU=${DEPLOY_CPU:-2}
read -rp "Deploy Disk in GB [20]: " DEPLOY_DISK
DEPLOY_DISK=${DEPLOY_DISK:-20}
read -rp "VPS Deploy Limit per user [2]: " VPS_DEPLOY_LIMIT
VPS_DEPLOY_LIMIT=${VPS_DEPLOY_LIMIT:-2}
read -rp "Global Deploy Slot Cap [50]: " DEPLOY_SLOT
DEPLOY_SLOT=${DEPLOY_SLOT:-50}

cat > /root/test/.env <<EOF
# ========================================================================
#                              KVM VPS BOT (V8)
# ========================================================================

DISCORD_TOKEN=${DISCORD_TOKEN}
BOT_NAME=${BOT_NAME}
PREFIX=${PREFIX}
YOUR_SERVER_IP=${YOUR_SERVER_IP}
MAIN_ADMIN_ID=${MAIN_ADMIN_ID}
VPS_USER_ROLE_ID=${VPS_USER_ROLE_ID}
DEFAULT_STORAGE_POOL=default
BOT_VERSION=KVM-1.0
BOT_DEVELOPER=COOLBOY69
BOT_THUMBNAIL_URL=https://cdn.discordapp.com/attachments/1562007172861136957/1576261350349344991/91e4c8e855c098b819ceb26befa11b46.webp?ex=6b0c4747&is=6b0af5c7&hm=e9afa6ddb3c527d4b0c78a8b9a89254827534e2b08f5503b781670d99c5b55e2&
BOT_ICON_URL=https://cdn.discordapp.com/attachments/1562007172861136957/1576261350349344991/91e4c8e855c098b819ceb26befa11b46.webp?ex=6b0c4747&is=6b0af5c7&hm=e9afa6ddb3c527d4b0c78a8b9a89254827534e2b08f5503b781670d99c5b55e2&
DEFAULT_VPS_EXPIRATION_DAYS=30
EXPIRATION_WARNING_DAYS=1

DEPLOY_ROLE_ID=${DEPLOY_ROLE_ID}
DEPLOY_RAM=${DEPLOY_RAM}
DEPLOY_CPU=${DEPLOY_CPU}
DEPLOY_DISK=${DEPLOY_DISK}
DEPLOY_SLOT=${DEPLOY_SLOT}
VPS_DEPLOY_LIMIT=${VPS_DEPLOY_LIMIT}
EOF
echo -e "${GREEN}[OK] .env written.${NC}"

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

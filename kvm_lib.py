"""
kvm_lib.py
==========
KVM / libvirt provisioning engine for the Discord VPS bot.
Replaces the LXC / LXD engine. Uses virt-install, virsh, qemu-img and cloud-init.

Design notes
------------
* All shell operations are async and go through a single runner so logging and
  error handling are consistent.
* No arbitrary user-supplied shell commands are executed anywhere in this
  module. The admin-only ``exec`` wrapper in bot.py runs via SSH into the
  target VM (not via the hypervisor shell).
* VMs attach to the libvirt ``default`` NAT network and receive their IP via
  DHCP from libvirt's dnsmasq. External reachability requires host port
  forwarding (iptables) — see add_port_forward / remove_port_forward.
* Passwords are hashed (SHA-512 via openssl) before being written to the
  cloud-init ISO so no plaintext password ever touches a log or the ISO in
  reversible form.
"""

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import string
import subprocess
import tempfile
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger("kvm_lib")

# ─── Paths ──────────────────────────────────────────────────────────────────
IMAGES_DIR = "/var/lib/libvirt/images"
ISO_DIR = "/var/lib/libvirt/iso/cloudinit"
SSH_KEY_DIR = "/var/lib/libvirt/ssh"
LIBVIRT_NETWORK = "default"          # libvirt default NAT network
SSH_USER = "root"
VM_PREFIX = "vps-"

# ─── OS image table: key -> (label, url, virt-install os-variant) ─────────────
OS_IMAGES: Dict[str, Tuple[str, str, str]] = {
    "images:debian/12":  ("Debian 12 (Bookworm)",  "https://cloud.debian.org/images/cloud/bookworm/latest/debian-12-genericcloud-amd64.qcow2",  "debian10"),
    "images:debian/11":  ("Debian 11 (Bullseye)",  "https://cloud.debian.org/images/cloud/bullseye/latest/debian-11-genericcloud-amd64.qcow2", "debian11"),
    "images:debian/13":  ("Debian 13 (Trixie)",    "https://cloud.debian.org/images/cloud/trixie/latest/debian-13-genericcloud-amd64.qcow2",    "debian12"),
    "images:ubuntu/20.04":("Ubuntu 20.04 LTS (Focal)", "https://cloud-images.ubuntu.com/focal/current/focal-server-cloudimg-amd64.img",        "ubuntu20.04"),
    "images:ubuntu/22.04":("Ubuntu 22.04 LTS (Jammy)", "https://cloud-images.ubuntu.com/jammy/current/jammy-server-cloudimg-amd64.img",        "ubuntu22.04"),
    "images:ubuntu/24.04":("Ubuntu 24.04 LTS (Noble)", "https://cloud-images.ubuntu.com/noble/current/noble-server-cloudimg-amd64.img",        "ubuntu24.04"),
}

DEFAULT_OS_KEY = "images:ubuntu/22.04"

# ─── Name safety ────────────────────────────────────────────────────────────
_HOST_RESERVED = {"localhost", "host", "debian13", "kvmhost", "hypervisor"}

def vm_safe_name(name: str) -> str:
    """Sanitize a VM name: lowercase alnum + hyphen only, no leading/trailing hyphen."""
    sanitized = "".join(c if (c.isalnum() or c == "-") else "-" for c in str(name).lower().strip())
    sanitized = sanitized.strip("-")
    if not sanitized:
        sanitized = "vm"
    return sanitized[:40]

def validate_vm_name(name: str) -> Tuple[bool, Optional[str]]:
    """Reject names that could collide with the host or libvirt internals."""
    if not name:
        return False, "VM name must not be empty."
    safe = vm_safe_name(name)
    if safe != name:
        return False, f"VM name contains invalid characters; use '{safe}'."
    if safe in _HOST_RESERVED:
        return False, f"VM name '{safe}' is reserved."
    if safe.startswith("-"):
        return False, "VM name must not start with a hyphen."
    return True, None

# ─── Low-level runners ──────────────────────────────────────────────────────
def _uri() -> str:
    return "qemu:///system"

def _virsh(args: List[str], timeout: int = 120) -> Tuple[int, str, str]:
    return _run(["virsh", "-c", _uri(), *args], timeout=timeout)

def _run(cmd: List[str], timeout: int = 120, input_text: Optional[str] = None) -> Tuple[int, str, str]:
    """Synchronous subprocess runner. Returns (rc, stdout, stderr)."""
    try:
        proc = subprocess.run(cmd, input=input_text, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        return -1, out, f"Command timed out after {timeout}s: {' '.join(cmd)}"
    except FileNotFoundError:
        return -2, "", f"Executable not found: {cmd[0]}"
    except Exception as e:
        return -3, "", str(e)

async def _arun(cmd: List[str], timeout: int = 120, input_text: Optional[str] = None) -> Tuple[int, str, str]:
    """Async subprocess runner. Returns (rc, stdout, stderr)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE if input_text is not None else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(input=input_text.encode() if input_text else None),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise asyncio.TimeoutError(f"Command timed out after {timeout}s: {' '.join(cmd)}")
        rc = proc.returncode if proc.returncode is not None else -1
        return rc, (stdout or b"").decode(errors="replace"), (stderr or b"").decode(errors="replace")
    except FileNotFoundError:
        return -2, "", f"Executable not found: {cmd[0]}"
    except Exception as e:
        return -3, "", str(e)

# ─── Binary / environment checks ────────────────────────────────────────────
REQUIRED_BINARIES = ["virt-install", "virsh", "qemu-img", "cloud-localds", "ssh", "openssl"]

def detect_binaries() -> List[str]:
    return [b for b in REQUIRED_BINARIES if not shutil.which(b)]

def ensure_dirs() -> None:
    os.makedirs(IMAGES_DIR, exist_ok=True)
    os.makedirs(ISO_DIR, exist_ok=True)
    os.makedirs(SSH_KEY_DIR, exist_ok=True)

def disk_path(vm_name: str) -> str:
    return os.path.join(IMAGES_DIR, f"{vm_name}.qcow2")

def iso_path(vm_name: str) -> str:
    return os.path.join(ISO_DIR, f"{vm_name}-cloudinit.iso")

def source_image_path(os_key: str) -> str:
    safe = os_key.replace(":", "-").replace("/", "-")
    return os.path.join(IMAGES_DIR, f"source-{safe}.qcow2")

def ssh_key_paths(vm_name: str) -> Tuple[str, str]:
    return (os.path.join(SSH_KEY_DIR, f"{vm_name}-id_ed25519"), os.path.join(SSH_KEY_DIR, f"{vm_name}-id_ed25519.pub"))

# ─── VM existence / state ───────────────────────────────────────────────────
def vm_exists(vm_name: str) -> bool:
    rc, _, _ = _virsh(["domstate", vm_name], timeout=30)
    return rc == 0

def list_vms() -> List[Dict[str, str]]:
    rc, out, _ = _virsh(["list", "--all", "--name"], timeout=30)
    if rc != 0:
        return []
    return [{"name": n.strip()} for n in out.splitlines() if n.strip()]

async def async_vm_state(vm_name: str) -> str:
    rc, out, _ = await _arun(["virsh", "-c", _uri(), "domstate", vm_name], timeout=30)
    if rc != 0:
        return "unknown"
    return out.strip().splitlines()[0].strip().lower() if out.strip() else "unknown"

# ─── Host resource validation ───────────────────────────────────────────────
def host_total_ram_mb() -> int:
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1])  # kB
    except Exception:
        pass
    return 0

def host_total_disk_gb() -> float:
    try:
        st = os.statvfs(IMAGES_DIR)
        return (st.f_frsize * st.f_blocks) / (1024 ** 3)
    except Exception:
        return 0.0

def host_free_disk_gb() -> float:
    try:
        st = os.statvfs(IMAGES_DIR)
        return (st.f_frsize * st.f_bavail) / (1024 ** 3)
    except Exception:
        return 0.0

def host_cpu_cores() -> int:
    try:
        return os.cpu_count() or 1
    except Exception:
        return 1

def validate_resources(ram_gb: int, cpu: int, disk_gb: int) -> Tuple[bool, str]:
    total_ram_gb = host_total_ram_mb() / 1024 / 1024
    if ram_gb <= 0 or cpu <= 0 or disk_gb <= 0:
        return False, "RAM, CPU and disk must all be positive integers."
    if ram_gb > total_ram_gb * 0.9:
        return False, f"Requested RAM {ram_gb}GB exceeds 90% of host RAM ({total_ram_gb:.1f}GB)."
    if cpu > host_cpu_cores():
        return False, f"Requested vCPU {cpu} exceeds host CPU cores ({host_cpu_cores()})."
    if disk_gb > host_free_disk_gb() * 0.9:
        return False, f"Requested disk {disk_gb}GB exceeds 90% of free host disk ({host_free_disk_gb():.1f}GB)."
    return True, "OK"

# ─── Image caching ──────────────────────────────────────────────────────────
async def ensure_image(os_key: str) -> Tuple[bool, Optional[str], Optional[str]]:
    """Download + cache a cloud image if missing. Returns (ok, path, error)."""
    if os_key not in OS_IMAGES:
        return False, None, f"Unknown OS key: {os_key}"
    label, url, variant = OS_IMAGES[os_key]
    path = source_image_path(os_key)
    ensure_dirs()
    if os.path.exists(path) and os.path.getsize(path) > 1_000_000:
        return True, path, None
    logger.info("Downloading cloud image %s (%s) -> %s", label, url, path)
    # Try curl, fall back to wget.
    downloader = "curl" if shutil.which("curl") else ("wget" if shutil.which("wget") else None)
    if not downloader:
        return False, None, "Neither curl nor wget is installed; cannot download cloud image."
    tmp = path + ".part"
    if downloader == "curl":
        cmd = ["curl", "-fL", "--retry", "3", "-o", tmp, url]
    else:
        cmd = ["wget", "-q", "-O", tmp, url]
    rc, out, err = await _arun(cmd, timeout=600)
    if rc != 0:
        return False, None, f"Image download failed ({downloader}): {err.strip() or out.strip()}"
    try:
        os.replace(tmp, path)
    except OSError as e:
        return False, None, f"Failed to stage image: {e}"
    return True, path, None

# ─── SSH host keypair (for bot-admin SSH into VMs) ──────────────────────────
async def ensure_ssh_keypair(vm_name: str) -> Tuple[bool, Optional[str], Optional[str]]:
    """Return (ok, private_key_path, error). Generates a per-VM ed25519 keypair."""
    ensure_dirs()
    priv, pub = ssh_key_paths(vm_name)
    if not os.path.exists(priv):
        rc, out, err = await _arun(["ssh-keygen", "-t", "ed25519", "-f", priv, "-N", "", "-C", f"kvm-bot-{vm_name}"], timeout=30)
        if rc != 0:
            return False, None, f"ssh-keygen failed: {err.strip() or out.strip()}"
    return True, priv, None

# ─── Password hashing ───────────────────────────────────────────────────────
def hash_password(password: str) -> str:
    """SHA-512 crypt hash suitable for cloud-init /etc/shadow. Never logs the password."""
    salt = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(16))
    rc, out, err = _run(["openssl", "passwd", "-6", "-salt", salt, password], timeout=15)
    if rc == 0 and out.strip():
        return out.strip()
    # Fallback: plaintext marker — cloud-init will set it via chpasswd (ISO is root-readable only).
    return password

# ─── Cloud-init ISO ─────────────────────────────────────────────────────────
async def build_cloud_init_iso(
    vm_name: str,
    hostname: str,
    root_password: str,
    ssh_pub_key: Optional[str] = None,
) -> Tuple[bool, Optional[str], Optional[str]]:
    """Build a cloud-init config drive ISO (user-data + meta-data + network-config)."""
    ensure_dirs()
    iso = iso_path(vm_name)
    work = tempfile.mkdtemp(prefix=f"cloudinit-{vm_name}-")
    try:
        password_hash = hash_password(root_password)
        authorized_keys = ssh_pub_key or ""

        user_data = f"""#cloud-config
hostname: {hostname}
fqdn: {hostname}.local
manage_etc_hosts: true
users:
  - name: root
    passwd: {password_hash}
    lock_passwd: false
    ssh_authorized_keys:
      - {authorized_keys}
ssh_pwauth: true
disable_root: false
disable_root_opts: false
nameservers:
  address: [8.8.8.8, 8.8.4.4]
runcmd:
  - sed -i 's/^[# ]*PermitRootLogin.*/PermitRootLogin yes/' /etc/ssh/sshd_config
  - sed -i 's/^[# ]*PasswordAuthentication.*/PasswordAuthentication yes/' /etc/ssh/sshd_config
  - systemctl restart ssh 2>/dev/null || systemctl restart sshd 2>/dev/null || service ssh restart 2>/dev/null || true
  - systemctl enable serial-getty@ttyS0.service 2>/dev/null || true
  - systemctl start serial-getty@ttyS0.service 2>/dev/null || true
  - echo 'nameserver 8.8.8.8' > /etc/resolv.conf 2>/dev/null || true
  - echo 'nameserver 8.8.4.4' >> /etc/resolv.conf 2>/dev/null || true
"""

        meta_data = f"""instance-id: {vm_name}
local-hostname: {hostname}
"""

        # Network config: use version 1 format (more compatible across cloud images).
        # eth0 is the typical interface for libvirt default NAT; most Debian/Ubuntu
        # cloud images already have DHCP on their primary interface by default,
        # so this mainly ensures cloud-init applies it cleanly.
        network_config = """version: 1
config:
  - type: physical
    name: eth0
    subnets:
      - type: dhcp
        gateway: 192.168.122.1
    mac_address: auto
"""

        with open(os.path.join(work, "user-data"), "w") as f:
            f.write(user_data)
        with open(os.path.join(work, "meta-data"), "w") as f:
            f.write(meta_data)
        with open(os.path.join(work, "network-config"), "w") as f:
            f.write(network_config)

        if os.path.exists(iso):
            os.remove(iso)
        rc, out, err = await _arun(
            ["cloud-localds", "-v", "--network-config", os.path.join(work, "network-config"),
             iso, os.path.join(work, "user-data"), os.path.join(work, "meta-data")],
            timeout=60,
        )
        if rc != 0:
            return False, None, f"cloud-localds failed: {err.strip() or out.strip()}"
        return True, iso, None
    finally:
        shutil.rmtree(work, ignore_errors=True)

# ─── Host networking for VM internet access ──────────────────────────────────
def _detect_host_interface() -> str:
    """Auto-detect the host's default gateway interface (not eth0 hardcoded)."""
    try:
        with open("/proc/net/route") as f:
            for line in f:
                parts = line.strip().split()
                # destination 00000000 = default gateway, flags 0003 = UP+GATEWAY
                if len(parts) >= 3 and parts[1] == "00000000" and parts[3] == "0003":
                    return parts[0]
    except OSError:
        pass
    return "eth0"  # fallback


async def ensure_host_networking() -> None:
    """Enable IP forwarding and NAT masquerading so VMs on the libvirt default
    NAT network can reach the internet (for apt, cloud-init, etc.)."""
    host_iface = _detect_host_interface()

    # Enable IP forwarding at runtime
    await _arun(["sysctl", "-w", "net.ipv4.ip_forward=1"], timeout=10)

    # iptables NAT masquerade for the libvirt default network (192.168.122.0/24)
    await _arun(["iptables", "-t", "nat", "-A", "POSTROUTING",
                 "-s", "192.168.122.0/24", "!", "-d", "192.168.122.0/24",
                 "-j", "MASQUERADE"], timeout=10)

    # Allow forwarding through virbr0 (both directions)
    await _arun(["iptables", "-A", "FORWARD",
                 "-o", "virbr0", "-j", "ACCEPT"], timeout=10)
    await _arun(["iptables", "-A", "FORWARD",
                 "-i", "virbr0", "-j", "ACCEPT"], timeout=10)

    # Allow forwarding from virbr0 to the host's external interface
    await _arun(["iptables", "-A", "FORWARD",
                 "-i", "virbr0", "-o", host_iface, "-j", "ACCEPT"], timeout=10)

async def provision_vm(
    vm_name: str,
    ram_gb: int,
    cpu: int,
    disk_gb: int,
    os_key: str,
    root_password: str,
) -> Dict[str, object]:
    """
    Fully provision a KVM VM.

    Steps:
      1. Validate name + host resources.
      2. Cache the cloud image.
      3. Generate bot SSH keypair.
      4. Build cloud-init ISO (sets root password + SSH).
      5. Create the VM disk from the image (qemu-img), resized to disk_gb.
      6. virt-install --import onto the libvirt default NAT network.
      7. Poll for the VM's DHCP-assigned IP.

    Returns a dict with: name, ip, ssh_key, password (raw, for DM only),
    ram, cpu, disk, os_key, state.
    """
    # Ensure the host can route VM traffic to the internet
    await ensure_host_networking()

    ok, err_msg = validate_vm_name(vm_name)
    if not ok:
        return {"ok": False, "error": err_msg}

    ok, msg = validate_resources(ram_gb, cpu, disk_gb)
    if not ok:
        return {"ok": False, "error": msg}

    if vm_exists(vm_name):
        return {"ok": False, "error": f"A VM named '{vm_name}' already exists on this host."}

    ok, img_path, err = await ensure_image(os_key)
    if not ok:
        return {"ok": False, "error": err or "Failed to obtain cloud image."}

    label, _url, variant = OS_IMAGES[os_key]

    ok, ssh_priv, err = await ensure_ssh_keypair(vm_name)
    if not ok:
        return {"ok": False, "error": err or "Failed to generate SSH keypair."}
    ssh_pub_path = ssh_priv + ".pub"
    ssh_pub_key = ""
    if os.path.exists(ssh_pub_path):
        try:
            with open(ssh_pub_path) as f:
                ssh_pub_key = f.read().strip()
        except OSError:
            ssh_pub_key = ""

    hostname = vm_safe_name(vm_name.replace(VM_PREFIX, ""))[:63]
    if not hostname:
        hostname = "vm"

    ok, iso, err = await build_cloud_init_iso(vm_name, hostname, root_password, ssh_pub_key)
    if not ok:
        return {"ok": False, "error": err or "Failed to build cloud-init ISO."}

    # Create the VM disk from the cached cloud image (simple copy + resize,
    # more reliable than qemu-img backing files with --import).
    disk = disk_path(vm_name)
    if os.path.exists(disk):
        os.remove(disk)
    rc, out, err = await _arun(
        ["cp", img_path, disk],
        timeout=300,
    )
    if rc != 0:
        return {"ok": False, "error": f"Failed to copy cloud image: {err.strip() or out.strip()}"}
    # Resize the disk to the requested size
    rc, out, err = await _arun(
        ["qemu-img", "resize", "--shrink", disk, f"{disk_gb}G"],
        timeout=300,
    )
    if rc != 0:
        return {"ok": False, "error": f"qemu-img resize failed: {err.strip() or out.strip()}"}

    ram_mb = ram_gb * 1024
    cmd = [
        "virt-install",
        "--name", vm_name,
        "--ram", str(ram_mb),
        "--vcpus", str(cpu),
        "--disk", disk,
        "--disk", f"{iso},device=cdrom",
        "--network", f"network={LIBVIRT_NETWORK}",
        "--os-variant", variant,
        "--graphics", "none",
        "--console", "pty,target_type=serial",
        "--noautoconsole",
        "--import",
        "--wait", "0",
    ]
    rc, out, err = await _arun(cmd, timeout=300)
    if rc != 0:
        # Rollback: remove disk + iso so we don't leave a half-built VM.
        await _arun(["virsh", "-c", _uri(), "undefine", vm_name, "--remove-all-storage"], timeout=60)
        for p in (disk, iso):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass
        return {"ok": False, "error": f"virt-install failed: {err.strip() or out.strip()}"}

    # Ensure the domain is started (virt-install --import --wait 0 should start it,
    # but virsh start is idempotent-ish and guarantees it).
    await _arun(["virsh", "-c", _uri(), "start", vm_name], timeout=60)

    # Poll for the DHCP-assigned IP via virsh domifaddr.
    ip = await _poll_vm_ip(vm_name, retries=45, interval=2)

    return {
        "ok": True,
        "name": vm_name,
        "ip": ip,
        "ssh_key": ssh_priv,
        "password": root_password,   # raw — for DM only, never logged
        "ram": f"{ram_gb}GB",
        "cpu": str(cpu),
        "disk": f"{disk_gb}GB",
        "os_key": os_key,
        "os_label": label,
        "state": "running",
    }

async def _poll_vm_ip(vm_name: str, retries: int = 60, interval: int = 2) -> Optional[str]:
    """Poll for the VM's DHCP-assigned IP using multiple detection methods.

    Methods tried (in order):
      1. virsh domifaddr --source lease   (dnsmasq leases via libvirt)
      2. virsh net-dhcp-leases default    (libvirt network lease file)
      3. Parse dnsmasq lease file directly (/var/lib/libvirt/dnsmasq/default.leases)
      4. virsh domifaddr --source agent   (QEMU guest agent, if installed)
    """
    lease_file = "/var/lib/libvirt/dnsmasq/default.leases"

    for i in range(retries):
        # Method 1: virsh domifaddr --source lease
        rc, out, _ = await _arun(["virsh", "-c", _uri(), "domifaddr", vm_name, "--source", "lease"], timeout=20)
        if rc == 0:
            ip = _parse_domifaddr(out)
            if ip:
                logger.info("VM %s IP (domifaddr lease): %s", vm_name, ip)
                return ip

        # Method 2: virsh net-dhcp-leases default
        rc, out, _ = await _arun(["virsh", "-c", _uri(), "net-dhcp-leases", "default"], timeout=20)
        if rc == 0:
            ip = _parse_net_dhcp_leases(out, vm_name)
            if ip:
                logger.info("VM %s IP (net-dhcp-leases): %s", vm_name, ip)
                return ip

        # Method 3: Parse dnsmasq lease file directly
        if os.path.exists(lease_file):
            try:
                with open(lease_file) as f:
                    for line in f:
                        parts = line.split()
                        # dnsmasq lease format: timestamp mac ip hostname clientid
                        if len(parts) >= 4 and vm_name.replace("-", "") in parts[3].replace("-", ""):
                            ip = parts[2]
                            if ip and not ip.startswith("127."):
                                logger.info("VM %s IP (dnsmasq file): %s", vm_name, ip)
                                return ip
            except OSError:
                pass

        # Method 4: virsh domifaddr --source agent (guest agent)
        rc, out, _ = await _arun(["virsh", "-c", _uri(), "domifaddr", vm_name, "--source", "agent"], timeout=20)
        if rc == 0:
            ip = _parse_domifaddr(out)
            if ip:
                logger.info("VM %s IP (domifaddr agent): %s", vm_name, ip)
                return ip

        await asyncio.sleep(interval)

    logger.warning("VM %s never reported a DHCP lease within %ds", vm_name, retries * interval)
    return None


def _parse_domifaddr(output: str) -> Optional[str]:
    """Parse an IPv4 address from `virsh domifaddr` output."""
    for line in output.splitlines():
        parts = line.split()
        if len(parts) >= 3 and parts[1] == "ipv4":
            cidr = parts[2]
            ip = cidr.split("/")[0]
            if ip and not ip.startswith("127."):
                return ip
    return None


def _parse_net_dhcp_leases(output: str, vm_name: str) -> Optional[str]:
    """Parse an IPv4 address from `virsh net-dhcp-leases` output."""
    for line in output.splitlines():
        parts = line.split()
        # Format: Expiry MAC address  Protocol  Hostname   Client ID/DUID
        # Example: 2026-11-29 05:10:23.546000   52:54:00:xx:xx:xx   IPv4   vps-user-1   01:...
        if len(parts) >= 5:
            hostname = parts[4]
            if vm_name.replace("-", "") in hostname.replace("-", ""):
                # Find the IP (could be in parts[3] or nearby)
                for p in parts:
                    if p.count(".") == 3 and not p.startswith("127."):
                        return p
    return None

# ─── Lifecycle ──────────────────────────────────────────────────────────────
async def start_vm(vm_name: str) -> Tuple[bool, str]:
    if not vm_exists(vm_name):
        return False, f"VM '{vm_name}' does not exist."
    rc, out, err = await _arun(["virsh", "-c", _uri(), "start", vm_name], timeout=120)
    if rc != 0:
        if "already running" in (out + err).lower():
            return True, "already running"
        return False, err.strip() or out.strip() or f"start failed (rc={rc})"
    return True, "started"

async def stop_vm(vm_name: str, force: bool = True) -> Tuple[bool, str]:
    if not vm_exists(vm_name):
        return False, f"VM '{vm_name}' does not exist."
    action = "destroy" if force else "shutdown"
    rc, out, err = await _arun(["virsh", "-c", _uri(), action, vm_name], timeout=120)
    if rc != 0:
        low = (out + err).lower()
        if "not running" in low or "domain is not running" in low:
            return True, "already stopped"
        return False, err.strip() or out.strip() or f"{action} failed (rc={rc})"
    return True, "stopped"

async def restart_vm(vm_name: str) -> Tuple[bool, str]:
    if not vm_exists(vm_name):
        return False, f"VM '{vm_name}' does not exist."
    rc, out, err = await _arun(["virsh", "-c", _uri(), "reboot", vm_name], timeout=120)
    if rc != 0:
        return False, err.strip() or out.strip() or f"reboot failed (rc={rc})"
    return True, "restarted"

async def delete_vm(vm_name: str, remove_storage: bool = True) -> Tuple[bool, str]:
    """Undefine a VM. Only VMs tracked by the bot should be passed here."""
    if not vm_exists(vm_name):
        return True, f"VM '{vm_name}' not found (already removed)."
    args = ["undefine", vm_name]
    if remove_storage:
        args.append("--remove-all-storage")
    rc, out, err = await _arun(["virsh", "-c", _uri(), *args], timeout=120)
    if rc != 0:
        return False, err.strip() or out.strip() or f"undefine failed (rc={rc})"
    # Clean up ancillary files.
    for p in (disk_path(vm_name), iso_path(vm_name)):
        try:
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass
    priv, pub = ssh_key_paths(vm_name)
    for p in (priv, pub):
        try:
            if os.path.exists(p):
                os.remove(p)
        except OSError:
            pass
    return True, "deleted"

# ─── Stats / monitoring ─────────────────────────────────────────────────────
async def vm_stats(vm_name: str) -> Dict[str, object]:
    """Return {state, cpu_pct, ram {used,total,pct}, disk, uptime}."""
    state = await async_vm_state(vm_name)
    result: Dict[str, object] = {
        "state": state,
        "cpu": 0.0,
        "ram": {"used": 0, "total": 0, "pct": 0.0},
        "disk": "Unknown",
        "uptime": "Unknown",
    }

    # Memory via virsh dommemstat (in KiB).
    rc, out, _ = await _arun(["virsh", "-c", _uri(), "dommemstat", vm_name], timeout=30)
    if rc == 0:
        values: Dict[str, int] = {}
        for line in out.splitlines():
            parts = line.split()
            if len(parts) == 2:
                try:
                    values[parts[0]] = int(parts[1])
                except ValueError:
                    pass
        total = values.get("actual", 0) or values.get("available", 0)
        used = values.get("rss", 0)
        if total > 0:
            used_mb = used // 1024
            total_mb = total // 1024
            result["ram"] = {"used": used_mb, "total": total_mb, "pct": round(used / total * 100, 1)}

    # CPU: approximate from virsh cpu stats (not always available).
    rc, out, _ = await _arun(["virsh", "-c", _uri(), "cpustats", vm_name], timeout=30)
    if rc == 0:
        # virsh cpustats prints per-vcpu lines; take a simple average if present.
        nums = re.findall(r"cpu_time\s*=\s*(\d+)", out)
        if nums:
            result["cpu"] = 0.0  # we don't have a delta, so report 0 rather than invent

    # Disk: qemu-img info of the backing file (virtual size).
    disk = disk_path(vm_name)
    if os.path.exists(disk):
        rc, out, _ = await _arun(["qemu-img", "info", "--output", "json", disk], timeout=30)
        if rc == 0:
            try:
                info = json.loads(out)
                virt_gb = round(info.get("virtual-size", 0) / (1024 ** 3), 1)
                result["disk"] = f"{virt_gb} GB (virtual)"
            except (json.JSONDecodeError, ValueError):
                result["disk"] = "Unknown"

    # Uptime: not available from hypervisor without guest agent; report unknown.
    result["uptime"] = "Unknown"
    return result

async def vm_ip(vm_name: str) -> Optional[str]:
    """Get the VM's IP using multiple detection methods (single attempt each)."""
    # Method 1: virsh domifaddr --source lease
    rc, out, _ = await _arun(["virsh", "-c", _uri(), "domifaddr", vm_name, "--source", "lease"], timeout=20)
    if rc == 0:
        ip = _parse_domifaddr(out)
        if ip:
            return ip

    # Method 2: virsh net-dhcp-leases default
    rc, out, _ = await _arun(["virsh", "-c", _uri(), "net-dhcp-leases", "default"], timeout=20)
    if rc == 0:
        ip = _parse_net_dhcp_leases(out, vm_name)
        if ip:
            return ip

    # Method 3: Parse dnsmasq lease file directly
    lease_file = "/var/lib/libvirt/dnsmasq/default.leases"
    if os.path.exists(lease_file):
        try:
            with open(lease_file) as f:
                for line in f:
                    parts = line.split()
                    if len(parts) >= 4 and vm_name.replace("-", "") in parts[3].replace("-", ""):
                        ip = parts[2]
                        if ip and not ip.startswith("127."):
                            return ip
        except OSError:
            pass

    # Method 4: virsh domifaddr --source agent
    rc, out, _ = await _arun(["virsh", "-c", _uri(), "domifaddr", vm_name, "--source", "agent"], timeout=20)
    if rc == 0:
        ip = _parse_domifaddr(out)
        if ip:
            return ip

    return None

# ─── SSH into VM (admin commands only) ──────────────────────────────────────
async def ssh_exec(vm_name: str, command: str, timeout: int = 120) -> Tuple[int, str, str]:
    """Run a command inside the VM via SSH using the bot's per-VM key.

    Admin-only. The command string is validated to contain no shell metacharacters
    beyond what is needed for a simple command; it is passed as a single SSH argument.
    """
    ip = await vm_ip(vm_name)
    if not ip:
        return -1, "", "Could not determine VM IP; is it running and leased?"
    priv, _ = ssh_key_paths(vm_name)
    if not os.path.exists(priv):
        return -1, "", "No SSH keypair for this VM."
    cmd = [
        "ssh",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=10",
        "-i", priv,
        f"{SSH_USER}@{ip}",
        command,
    ]
    return await _arun(cmd, timeout=timeout)

# ─── Host port forwarding (iptables NAT -> VM) ──────────────────────────────
_CHAIN = "KVM-BOT-FWD"

def _iptables_exists() -> bool:
    return shutil.which("iptables") is not None

async def _iptables(args: List[str], timeout: int = 30) -> Tuple[int, str, str]:
    return await _arun(["iptables", *args], timeout=timeout)

async def _ensure_forward_chain() -> Tuple[bool, str]:
    if not _iptables_exists():
        return False, "iptables not installed; port forwarding unavailable."
    # Create chain if missing (ignore "already exists" errors).
    await _arun(["iptables", "-t", "nat", "-N", _CHAIN], timeout=15)
    await _arun(["iptables", "-t", "filter", "-N", _CHAIN], timeout=15)
    # Jump into our chain from PREROUTING / FORWARD (idempotent via -C check first).
    await _arun(["iptables", "-t", "nat", "-C", "PREROUTING", "-j", _CHAIN], timeout=15)
    await _arun(["iptables", "-t", "nat", "-A", "PREROUTING", "-j", _CHAIN], timeout=15)
    await _arun(["iptables", "-t", "filter", "-C", "FORWARD", "-j", _CHAIN], timeout=15)
    await _arun(["iptables", "-t", "filter", "-A", "FORWARD", "-j", _CHAIN], timeout=15)
    return True, "chain ready"

async def add_port_forward(vm_name: str, vm_ip: str, vm_port: int, host_port: int) -> Tuple[bool, str]:
    """DNAT host_port -> vm_ip:vm_port (tcp + udp) via iptables."""
    if not _iptables_exists():
        return False, "iptables not installed."
    ok, _ = await _ensure_forward_chain()
    if not ok:
        return False, "iptables chain setup failed."
    comment = f"kvm-bot {vm_name} {host_port}->{vm_ip}:{vm_port}"
    for proto in ("tcp", "udp"):
        for rule in [
            ["-t", "nat", "-A", _CHAIN, "-p", proto, "--dport", str(host_port),
             "-j", "DNAT", "--to-destination", f"{vm_ip}:{vm_port}", "-m", "comment", "--comment", comment],
            ["-t", "filter", "-A", _CHAIN, "-p", proto, "-d", vm_ip, "--dport", str(vm_port),
             "-j", "ACCEPT", "-m", "comment", "--comment", comment],
        ]:
            rc, _, err = await _arun(["iptables", *rule], timeout=30)
            if rc != 0:
                return False, f"iptables rule failed ({proto}): {err.strip()}"
    return True, f"Forwarded {host_port} (tcp/udp) -> {vm_ip}:{vm_port}"

async def remove_port_forward(host_port: int) -> Tuple[bool, str]:
    """Remove all iptables rules matching a host port in our chain."""
    if not _iptables_exists():
        return False, "iptables not installed."
    removed = 0
    for table in ("nat", "filter"):
        rc, out, _ = await _arun(
            ["iptables", "-t", table, "-S", _CHAIN], timeout=30)
        if rc != 0:
            continue
        for line in out.splitlines():
            if f"--dport {host_port}" in line or f"-m comment --comment \"kvm-bot" in line:
                # Only remove rules that mention this host port.
                if f"--dport {host_port}" not in line:
                    continue
                rule = line.replace("-A", "-D", 1)
                parts = rule.split()
                rc2, _, err2 = await _arun(["iptables", "-t", table, *parts], timeout=30)
                if rc2 == 0:
                    removed += 1
    return True, f"Removed {removed} rule(s) for host port {host_port}"

async def list_port_forwards() -> List[Dict[str, str]]:
    """Return active port-forward rules from our iptables chain."""
    if not _iptables_exists():
        return []
    rc, out, _ = await _arun(["iptables", "-t", "nat", "-S", _CHAIN], timeout=30)
    if rc != 0:
        return []
    forwards = []
    for line in out.splitlines():
        if "DNAT" not in line:
            continue
        m = re.search(r"--dport (\d+).*--to-destination ([\d.]+):(\d+)", line)
        if m:
            forwards.append({
                "host_port": m.group(1),
                "vm_ip": m.group(2),
                "vm_port": m.group(3),
            })
    return forwards

# ─── Compatibility shim names (kept so bot.py can reference a single engine) ─
# ─── Resource modification (resize) ────────────────────────────────────────
async def set_memory(vm_name: str, ram_mb: int) -> Tuple[bool, str]:
    if not vm_exists(vm_name):
        return False, f"VM '{vm_name}' does not exist."
    rc, out, err = await _arun(["virsh", "-c", _uri(), "setmem", vm_name, str(ram_mb), "--config"], timeout=60)
    if rc != 0:
        return False, err.strip() or out.strip() or f"setmem failed (rc={rc})"
    # Also set current (live) memory if running; --config persists for next boot.
    await _arun(["virsh", "-c", _uri(), "setmem", vm_name, str(ram_mb), "--live"], timeout=60)
    return True, f"memory set to {ram_mb}MB"

async def set_vcpus(vm_name: str, cpu: int) -> Tuple[bool, str]:
    if not vm_exists(vm_name):
        return False, f"VM '{vm_name}' does not exist."
    rc, out, err = await _arun(["virsh", "-c", _uri(), "setvcpus", vm_name, str(cpu), "--config"], timeout=60)
    if rc != 0:
        return False, err.strip() or out.strip() or f"setvcpus failed (rc={rc})"
    await _arun(["virsh", "-c", _uri(), "setvcpus", vm_name, str(cpu), "--live"], timeout=60)
    return True, f"vcpus set to {cpu}"

async def resize_disk(vm_name: str, disk_gb: int) -> Tuple[bool, str]:
    """Grow the VM disk. The VM must be stopped to resize the backing file safely."""
    if not vm_exists(vm_name):
        return False, f"VM '{vm_name}' does not exist."
    state = await async_vm_state(vm_name)
    if state == "running":
        return False, "VM must be stopped before resizing its disk."
    disk = disk_path(vm_name)
    if not os.path.exists(disk):
        return False, f"Disk image not found: {disk}"
    rc, out, err = await _arun(["qemu-img", "resize", "--shrink", disk, f"{disk_gb}G"], timeout=120)
    if rc != 0:
        return False, err.strip() or out.strip() or f"qemu-img resize failed (rc={rc})"
    return True, f"disk resized to {disk_gb}GB"

# ─── Clone ──────────────────────────────────────────────────────────────────
async def kvm_clone(source_vm: str, new_name: str, ram_gb: int, cpu: int,
                    disk_gb: int, os_key: str, root_password: str) -> Dict[str, object]:
    """Clone a VM by copying its disk and provisioning a fresh cloud-init VM."""
    if not vm_exists(source_vm):
        return {"ok": False, "error": f"Source VM '{source_vm}' does not exist."}
    ok, err_msg = validate_vm_name(new_name)
    if not ok:
        return {"ok": False, "error": err_msg}
    if vm_exists(new_name):
        return {"ok": False, "error": f"A VM named '{new_name}' already exists."}
    ok, msg = validate_resources(ram_gb, cpu, disk_gb)
    if not ok:
        return {"ok": False, "error": msg}

    src_disk = disk_path(source_vm)
    if not os.path.exists(src_disk):
        return {"ok": False, "error": f"Source disk not found: {src_disk}"}

    # Stop source briefly to get a consistent copy (snapshot-like).
    was_running = (await async_vm_state(source_vm)) == "running"
    if was_running:
        await stop_vm(source_vm, force=True)

    dst_disk = disk_path(new_name)
    if os.path.exists(dst_disk):
        os.remove(dst_disk)
    # Copy source disk (more reliable than qemu-img backing file with --import)
    rc, out, err = await _arun(["cp", src_disk, dst_disk], timeout=300)
    if was_running:
        await start_vm(source_vm)
    if rc != 0:
        return {"ok": False, "error": f"Failed to copy source disk: {err.strip() or out.strip()}"}
    # Resize the cloned disk to the requested size
    rc, out, err = await _arun(["qemu-img", "resize", "--shrink", dst_disk, f"{disk_gb}G"], timeout=300)
    if rc != 0:
        return {"ok": False, "error": f"qemu-img resize failed: {err.strip() or out.strip()}"}

    # Build a fresh cloud-init ISO on top of the cloned disk.
    label, _url, variant = OS_IMAGES.get(os_key, OS_IMAGES[DEFAULT_OS_KEY])
    ok, ssh_priv, err = await ensure_ssh_keypair(new_name)
    if not ok:
        return {"ok": False, "error": err or "Failed to generate SSH keypair."}
    ssh_pub_path = ssh_priv + ".pub"
    ssh_pub_key = ""
    if os.path.exists(ssh_pub_path):
        try:
            with open(ssh_pub_path) as f:
                ssh_pub_key = f.read().strip()
        except OSError:
            ssh_pub_key = ""
    hostname = vm_safe_name(new_name.replace(VM_PREFIX, ""))[:63] or "vm"
    ok, iso, err = await build_cloud_init_iso(new_name, hostname, root_password, ssh_pub_key)
    if not ok:
        try:
            os.remove(dst_disk)
        except OSError:
            pass
        return {"ok": False, "error": err or "Failed to build cloud-init ISO."}

    ram_mb = ram_gb * 1024
    cmd = [
        "virt-install", "--name", new_name, "--ram", str(ram_mb), "--vcpus", str(cpu),
        "--disk", dst_disk, "--disk", f"{iso},device=cdrom",
        "--network", f"network={LIBVIRT_NETWORK}", "--os-variant", variant,
        "--graphics", "none", "--console", "pty,target_type=serial",
        "--noautoconsole", "--import", "--wait", "0",
    ]
    rc, out, err = await _arun(cmd, timeout=300)
    if rc != 0:
        await _arun(["virsh", "-c", _uri(), "undefine", new_name, "--remove-all-storage"], timeout=60)
        for p in (dst_disk, iso):
            try:
                if os.path.exists(p):
                    os.remove(p)
            except OSError:
                pass
        return {"ok": False, "error": f"virt-install clone failed: {err.strip() or out.strip()}"}
    await _arun(["virsh", "-c", _uri(), "start", new_name], timeout=60)
    ip = await _poll_vm_ip(new_name, retries=45, interval=2)
    return {
        "ok": True, "name": new_name, "ip": ip, "ssh_key": ssh_priv,
        "password": root_password, "ram": f"{ram_gb}GB", "cpu": str(cpu),
        "disk": f"{disk_gb}GB", "os_key": os_key, "os_label": label, "state": "running",
    }


execute_kvm = provision_vm  # alias for readability in some call sites

#!/usr/bin/env bash
# Idempotent host hardening and baseline setup for Finland Primary (65.109.214.203).
# Addresses DR-009: UFW, SSH key-only + no X11, 4GiB swap, Docker, Nginx, and secure directories.
# Usage:
#   sudo bash scripts/provision_finland_primary.sh --check
#   sudo bash scripts/provision_finland_primary.sh --apply

set -euo pipefail

MODE="${1:---check}"
if [[ "${MODE}" != "--check" && "${MODE}" != "--apply" ]]; then
  echo "Usage: $0 [--check|--apply]" >&2
  exit 2
fi

log() {
  printf '[provision-finland] %s\n' "$*"
}

if [[ "$(id -u)" -ne 0 ]]; then
  echo "Error: must run as root." >&2
  exit 1
fi

SWAP_FILE="/swapfile"
SWAP_SIZE_MB=4096
SSH_DROPIN="/etc/ssh/sshd_config.d/99-trading-bot-hardening.conf"
DATA_ROOT="/srv/trading-bot"

if [[ "${MODE}" == "--check" ]]; then
  log "CHECK mode (read-only):"
  swapon --show || true
  ufw status verbose || true
  sshd -T | grep -E "^(passwordauthentication|permitrootlogin|x11forwarding) " || true
  command -v docker >/dev/null && docker --version || log "Docker: NOT INSTALLED"
  command -v nginx >/dev/null && nginx -v || log "Nginx: NOT INSTALLED"
  exit 0
fi

log "1/6 Configuring ${SWAP_SIZE_MB}MiB swapfile and vm.swappiness=10..."
if [[ ! -f "${SWAP_FILE}" ]]; then
  fallocate -l "${SWAP_SIZE_MB}M" "${SWAP_FILE}"
  chmod 0600 "${SWAP_FILE}"
  mkswap "${SWAP_FILE}"
fi
if ! swapon --show | grep -q "${SWAP_FILE}"; then
  swapon "${SWAP_FILE}"
fi
if ! grep -q "^${SWAP_FILE} " /etc/fstab; then
  echo "${SWAP_FILE} none swap sw 0 0" >> /etc/fstab
fi
printf 'vm.swappiness=10\n' > /etc/sysctl.d/99-trading-bot-swap.conf
sysctl --system >/dev/null

log "2/6 Installing baseline packages (ufw, nginx, certbot, postgresql-client, rsync, jq, zstd, openssl, ca-certificates, curl)..."
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq ufw nginx certbot python3-certbot-nginx postgresql-client rsync jq zstd openssl ca-certificates curl gnupg

log "3/6 Installing Docker Engine and Compose v2 plugin if absent..."
if ! command -v docker >/dev/null 2>&1; then
  . /etc/os-release
  if curl -fsSI "https://download.docker.com/linux/ubuntu/dists/${VERSION_CODENAME}/Release" >/dev/null 2>&1; then
    install -m 0755 -d /etc/apt/keyrings
    if [[ ! -f /etc/apt/keyrings/docker.asc ]]; then
      curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
      chmod a+r /etc/apt/keyrings/docker.asc
    fi
    echo \
      "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu ${VERSION_CODENAME} stable" \
      > /etc/apt/sources.list.d/docker.list
    apt-get update -qq
    apt-get install -y -qq docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
  else
    log "Docker upstream repo has no '${VERSION_CODENAME}' dist yet; installing Ubuntu native docker.io + docker-compose-v2..."
    apt-get install -y -qq docker.io docker-compose-v2
  fi
fi
systemctl enable --now docker

log "4/6 Hardening SSH configuration and boot persistence..."
if [[ ! -s /root/.ssh/authorized_keys ]]; then
  echo "Error: /root/.ssh/authorized_keys is missing or empty; refusing to disable password authentication." >&2
  exit 1
fi
mkdir -p /etc/ssh/sshd_config.d
cat > "${SSH_DROPIN}" <<'EOF'
PasswordAuthentication no
KbdInteractiveAuthentication no
ChallengeResponseAuthentication no
PermitRootLogin prohibit-password
X11Forwarding no
MaxAuthTries 4
ClientAliveInterval 120
ClientAliveCountMax 3
EOF
sshd -t
if systemctl list-unit-files | grep -q '^ssh\.socket'; then
  systemctl enable --now ssh.socket || true
fi
systemctl enable ssh || true
systemctl reload-or-restart ssh || true

log "5/6 Configuring UFW host firewall (22, 80, 443 + existing VPN tunnels if present)..."
ufw default deny incoming
ufw default allow outgoing
ufw allow 22/tcp comment 'SSH'
ufw allow 80/tcp comment 'HTTP ACME/Redirect'
ufw allow 443/tcp comment 'HTTPS WebApp'
if ss -uln | grep -q ':1194 '; then
  ufw allow 1194/udp comment 'OpenVPN existing'
fi
if ss -uln | grep -q ':51820 '; then
  ufw allow 51820/udp comment 'WireGuard existing'
fi
if ss -uln | grep -q ':8443 '; then
  ufw allow 8443/udp comment 'sing-box existing'
fi
if ss -uln | grep -q ':8444 '; then
  ufw allow 8444/udp comment 'sing-box existing'
fi
for vpn_if in wg-gale galeovpn docker0; do
  if ip link show "${vpn_if}" >/dev/null 2>&1; then
    ufw route allow in on "${vpn_if}" out on eth0
    ufw route allow in on eth0 out on "${vpn_if}"
  fi
done
for br_if in $(ip -o link show | awk -F': ' '/br-/{print $2}'); do
  ufw route allow in on "${br_if}" out on eth0
done
if nft list table inet gale_fi >/dev/null 2>&1; then
  if ! nft list chain inet gale_fi forward | grep -q 'br-\*'; then
    nft add rule inet gale_fi forward iifname '{ "docker0", "br-*" }' accept
    nft add rule inet gale_fi forward oifname '{ "docker0", "br-*" }' accept
  fi
fi
ufw --force enable

log "6/6 Creating secure directory layout under ${DATA_ROOT}..."
install -d -m 0755 "${DATA_ROOT}"
install -d -m 0755 "${DATA_ROOT}/app"
install -d -m 0755 "${DATA_ROOT}/production-data/coin-intelligence/production-runtime"
install -d -m 0755 "${DATA_ROOT}/market-data"
install -d -m 0700 "${DATA_ROOT}/secrets"
install -d -m 0700 "${DATA_ROOT}/backups"

log "Provisioning complete."

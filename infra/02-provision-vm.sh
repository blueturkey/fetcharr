#!/usr/bin/env bash
# Example: provision the fetcharr VM — Docker engine + compose plugin, guest agent,
# app/data dirs. /opt/fetcharr/data is a scratch sync target until real storage is mounted.
set -euo pipefail
HOST="${HOST:-fetcharr}"        # SSH alias of the VM
REMOTE_USER="${REMOTE_USER:-debian}"

ssh "$HOST" REMOTE_USER="$REMOTE_USER" bash -s <<'EOF'
set -euo pipefail

echo "==> base packages"
sudo apt-get update -q
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q \
    ca-certificates curl qemu-guest-agent

echo "==> Docker (official convenience script)"
if ! command -v docker >/dev/null 2>&1; then
  curl -fsSL https://get.docker.com | sudo sh
fi
sudo usermod -aG docker $REMOTE_USER || true

echo "==> enable services"
sudo systemctl enable --now qemu-guest-agent || true
sudo systemctl enable --now docker

echo "==> app + data dirs"
sudo mkdir -p /opt/fetcharr/app /opt/fetcharr/data
sudo chown -R $REMOTE_USER:$REMOTE_USER /opt/fetcharr

echo "==> versions"
docker --version
sudo docker compose version
EOF

echo "==> provisioning done on $HOST"

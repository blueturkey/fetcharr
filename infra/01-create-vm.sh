#!/usr/bin/env bash
# Example: create a Debian 13 VM for fetcharr on a Proxmox VE host.
# Runs from your workstation; `qm` commands execute on the Proxmox host over SSH.
# Aborts if the VMID already exists. Override any setting via the environment, e.g.
#   PVE=myproxmox VMID=150 IP=192.168.1.60/24 GW=192.168.1.1 ./infra/01-create-vm.sh
set -euo pipefail

### --- config (override via environment) -------------------------------------
PVE="${PVE:-pve}"                       # SSH alias for the Proxmox host
VMID="${VMID:-130}"
NAME="${NAME:-fetcharr}"
CORES="${CORES:-2}"
MEM="${MEM:-2048}"                      # MiB
DISK="${DISK:-20G}"
BRIDGE="${BRIDGE:-vmbr0}"
IP="${IP:-192.168.1.50/24}"             # static address for the VM
GW="${GW:-192.168.1.1}"
DNS="${DNS:-$GW}"
CIUSER="${CIUSER:-debian}"
PRIVKEY="${PRIVKEY:-${HOME}/.ssh/id_ed25519}"
PUBKEY="${PUBKEY:-${PRIVKEY}.pub}"
STORAGE="${STORAGE:-local-lvm}"
IMG_URL="https://cloud.debian.org/images/cloud/trixie/latest/debian-13-genericcloud-amd64.qcow2"
IMG_PATH="/var/lib/vz/template/iso/debian-13-genericcloud-amd64.qcow2"
### ---------------------------------------------------------------------------

HOSTIP="${IP%/*}"

echo "==> Ensuring local public key exists ($PUBKEY)"
if [[ ! -f "$PUBKEY" ]]; then
  echo "    deriving from $PRIVKEY"
  ssh-keygen -y -f "$PRIVKEY" > "$PUBKEY"
fi

echo "==> Guard: VM $VMID must not already exist on $PVE"
if ssh "$PVE" "qm status $VMID >/dev/null 2>&1"; then
  echo "    ERROR: VM $VMID already exists. Aborting." >&2
  exit 1
fi

echo "==> Copying public key to $PVE"
scp -q "$PUBKEY" "$PVE:/tmp/fetcharr_key.pub"

echo "==> Creating and starting VM on $PVE"
ssh "$PVE" bash -s <<EOF
set -euo pipefail

if [[ ! -f "$IMG_PATH" ]]; then
  echo "    downloading Debian 13 cloud image"
  wget -q -O "$IMG_PATH" "$IMG_URL"
else
  echo "    image already present"
fi

echo "    qm create $VMID ($NAME)"
qm create $VMID \
  --name $NAME --memory $MEM --cores $CORES --cpu host \
  --machine q35 --scsihw virtio-scsi-single \
  --net0 virtio,bridge=$BRIDGE --ostype l26 --agent enabled=1

echo "    import disk -> scsi0, resize to $DISK"
qm set $VMID --scsi0 ${STORAGE}:0,import-from=$IMG_PATH
qm disk resize $VMID scsi0 $DISK

echo "    cloud-init drive, serial console, boot order"
qm set $VMID --ide2 ${STORAGE}:cloudinit
qm set $VMID --serial0 socket --vga serial0
qm set $VMID --boot order=scsi0

echo "    cloud-init: user/key/network"
qm set $VMID --ciuser $CIUSER --sshkeys /tmp/fetcharr_key.pub
qm set $VMID --ipconfig0 ip=$IP,gw=$GW
qm set $VMID --nameserver $DNS

echo "    starting"
qm start $VMID
rm -f /tmp/fetcharr_key.pub
EOF

echo "==> Waiting for $HOSTIP to come up (ICMP; avoids hammering SSH on first boot)"
for i in $(seq 1 60); do
  if ping -c1 -t2 "$HOSTIP" >/dev/null 2>&1; then echo "    $HOSTIP is up"; break; fi
  sleep 5
done

echo "==> Adding 'fetcharr' SSH alias to ~/.ssh/config"
if ! grep -qE "^Host fetcharr$" "${HOME}/.ssh/config" 2>/dev/null; then
  cat >> "${HOME}/.ssh/config" <<CFG

Host fetcharr
    HostName $HOSTIP
    User $CIUSER
    IdentityFile $PRIVKEY
    StrictHostKeyChecking accept-new
CFG
  echo "    added"
else
  echo "    already present"
fi

echo "==> Done. VM $VMID ($NAME) at $HOSTIP. Try: ssh fetcharr"

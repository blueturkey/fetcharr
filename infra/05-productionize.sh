#!/usr/bin/env bash
# Example: give the fetcharr VM real storage + TCP tuning, on Proxmox VE 8.4+:
#   - virtiofs-share a media folder on the Proxmox host into the VM (read-write)
#   - mount it at /mnt/media in the VM (fstab)
#   - apply TCP tuning for a long fat pipe (BBR, sized buffers)
# Run from your workstation. Restarts the VM (brief downtime).
set -euo pipefail
PVE="${PVE:-pve}"; VMID="${VMID:-130}"; HOST="${HOST:-fetcharr}"
HOSTIP="${HOSTIP:-$(ssh -G "$HOST" | awk '/^hostname /{print $2}')}"
MAPID="${MAPID:-mediadir}"; HOSTPATH="${HOSTPATH:-/srv/media}"; MNT="${MNT:-/mnt/media}"

echo "==> [$PVE] directory mapping '$MAPID' -> $HOSTPATH"
ssh "$PVE" "pvesh get /cluster/mapping/dir/$MAPID >/dev/null 2>&1 \
  || pvesh create /cluster/mapping/dir --id $MAPID --map node=$PVE,path=$HOSTPATH"

echo "==> [$PVE] attach virtiofs0 to VM $VMID"
ssh "$PVE" "qm set $VMID --virtiofs0 dirid=$MAPID,cache=auto"

echo "==> [$PVE] restart VM $VMID (full cycle for shared-memory backend)"
ssh "$PVE" "qm shutdown $VMID --timeout 60 --forceStop 1"
ssh "$PVE" "qm start $VMID"

echo "==> wait for $HOSTIP to answer"
for i in $(seq 1 80); do ping -c1 -t2 "$HOSTIP" >/dev/null 2>&1 && { echo "   up"; break; }; sleep 3; done

echo "==> [vm] mount virtiofs + persist in fstab"
ssh "$HOST" bash -s <<EOF
set -euo pipefail
sudo mkdir -p $MNT
grep -q " $MNT " /etc/fstab || echo "$MAPID $MNT virtiofs defaults,nofail 0 0" | sudo tee -a /etc/fstab
sudo mount -a
echo "   mount:"; findmnt -no SOURCE,FSTYPE,TARGET $MNT || { echo "   direct mount try"; sudo mount -t virtiofs $MAPID $MNT; }
echo "   /mnt/media contents (should show Movies/TV/...):"; ls $MNT | head
EOF

echo "==> [vm] TCP tuning"
ssh "$HOST" bash -s <<'EOF'
set -euo pipefail
sudo tee /etc/sysctl.d/99-fetcharr.conf >/dev/null <<SYS
net.core.default_qdisc=fq
net.ipv4.tcp_congestion_control=bbr
# Per-socket max 16 MB covers ~400 Mbit/s at 320 ms RTT. Larger buffers let idle
# lftp connections hoard memory and push the kernel into TCP memory pressure,
# which throttles every connection. lftp also caps its own sockets (transfer.py).
net.core.rmem_max=16777216
net.core.wmem_max=16777216
net.ipv4.tcp_rmem=4096 131072 16777216
net.ipv4.tcp_wmem=4096 65536 16777216
# total TCP memory in 4 KB pages: 192 MB / 256 MB pressure / 384 MB hard cap
net.ipv4.tcp_mem=49152 65536 98304
net.ipv4.tcp_window_scaling=1
net.ipv4.tcp_mtu_probing=1
SYS
sudo modprobe tcp_bbr 2>/dev/null || true
sudo sysctl --system >/dev/null
echo "   congestion control: $(sysctl -n net.ipv4.tcp_congestion_control)"
echo "   qdisc: $(sysctl -n net.core.default_qdisc)"
echo "   rmem_max: $(sysctl -n net.core.rmem_max)"
EOF

echo "==> productionize infra done"

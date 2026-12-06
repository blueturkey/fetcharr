#!/usr/bin/env bash
# Example: deploy this repo (including your config/) to the fetcharr VM and
# (re)build + restart the container. tar-over-SSH, so no rsync needed on either end.
# Downloads in progress continue after the restart (from lftp's status file).
set -euo pipefail
HOST="${HOST:-fetcharr}"                 # SSH alias of the VM
REMOTE_USER="${REMOTE_USER:-debian}"
APP="${APP:-/opt/fetcharr/app}"
DATA="${DATA:-/mnt/media}"               # host folder mounted at /data in the container
SRC="$(cd "$(dirname "$0")/.." && pwd)"

echo "==> ship repo -> $HOST:$APP (tar over ssh)"
COPYFILE_DISABLE=1 tar czf - -C "$SRC" \
    --exclude='./.git' --exclude='./data' --exclude='./infra/logs' --exclude='*__pycache__*' . \
  | ssh "$HOST" "sudo mkdir -p $APP && sudo tar xzf - -C $APP && sudo chown -R $REMOTE_USER:$REMOTE_USER $APP"

echo "==> build + start on $HOST"
ssh "$HOST" bash -s <<EOF
set -euo pipefail
cd "$APP"
echo "DATA_DIR=$DATA" > .env
sudo docker compose up -d --build
echo "---- containers ----"
sudo docker compose ps
EOF

echo "==> done. UI: http://$(ssh -G "$HOST" | awk '/^hostname /{print $2}'):8080"

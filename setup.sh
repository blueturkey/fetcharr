#!/usr/bin/env bash
# First-time setup: asks a few questions, then writes config/config.yml, config/.env,
# config/id_seedbox and ./.env (DATA_DIR), and optionally starts the container.
# Re-run it any time; it asks before overwriting. Every setting can be edited later
# in config/config.yml (see config/config.example.yml for the full list).
set -euo pipefail
cd "$(dirname "$0")"

bold() { printf '\033[1m%s\033[0m\n' "$*"; }
ask() {          # ask "Question" [default] -> answer on stdout
  local a
  read -r -p "$1${2:+ [$2]}: " a || true
  printf '%s' "${a:-${2:-}}"
}
ask_secret() {   # no echo, no default
  local a
  read -r -s -p "$1: " a || true
  echo >&2
  printf '%s' "$a"
}
yes_no() {       # yes_no "Question" Y|N
  local a
  read -r -p "$1 [$([ "$2" = Y ] && echo Y/n || echo y/N)]: " a || true
  a="${a:-$2}"
  [[ "$a" =~ ^[Yy] ]]
}
yq() { printf "'%s'" "${1//\'/\'\'}"; }               # YAML single-quoted string
envq() { [[ "$1" == *"'"* ]] && printf '%s' "$1" || printf "'%s'" "$1"; }  # literal in compose .env

if [ -f config/config.yml ] && ! yes_no "config/config.yml exists. Overwrite it?" N; then
  echo "Keeping your config. Start with: docker compose pull && docker compose up -d"
  exit 0
fi

bold "Seedbox (SSH, used to list files)"
HOST=$(ask "Seedbox hostname, e.g. box.example.net")
[ -n "$HOST" ] || { echo "A hostname is needed." >&2; exit 1; }
USER_NAME=$(ask "SSH username")
[ -n "$USER_NAME" ] || { echo "A username is needed." >&2; exit 1; }
PORT=$(ask "SSH port" 22)

mkdir -p config
if [ -f config/id_seedbox ]; then
  KEY_SRC=$(ask "SSH private key to use (blank = keep config/id_seedbox)" "")
else
  KEY_SRC=$(ask "SSH private key to use (blank = create a new one)" "")
fi
if [ -z "$KEY_SRC" ] && [ -f config/id_seedbox ]; then
  echo "Keeping config/id_seedbox."
elif [ -n "$KEY_SRC" ]; then
  KEY_SRC="${KEY_SRC/#\~/$HOME}"
  [ -f "$KEY_SRC" ] || { echo "No such file: $KEY_SRC" >&2; exit 1; }
  cp "$KEY_SRC" config/id_seedbox
else
  rm -f config/id_seedbox.pub
  ssh-keygen -q -t ed25519 -N "" -C fetcharr -f config/id_seedbox
  echo
  echo "New key created. Add this line to ~/.ssh/authorized_keys on the seedbox"
  echo "(or run: ssh-copy-id -i config/id_seedbox.pub -p $PORT $USER_NAME@$HOST):"
  echo
  cat config/id_seedbox.pub
  echo
fi
chmod 600 config/id_seedbox

echo
bold "Download channel"
echo "Most seedboxes also serve your files over HTTPS (often https://<user>.<server>/)."
echo "fetcharr splits big files across many HTTPS connections, which is much faster"
echo "over long distances. Leave blank to use SFTP only."
URL=$(ask "Seedbox HTTPS URL" "")
HTTPS_USER="" HTTPS_PASS="" STRIP="/home/$USER_NAME"
if [ -n "$URL" ]; then
  [[ "$URL" == */ ]] || URL="$URL/"
  echo "Which SFTP folder does that URL show? fetcharr maps /that/folder/x to ${URL}x"
  STRIP=$(ask "Folder behind the URL" "/home/$USER_NAME")
  HTTPS_USER=$(ask "HTTPS username (blank if none)" "$USER_NAME")
  [ -n "$HTTPS_USER" ] && HTTPS_PASS=$(ask_secret "HTTPS password")
fi

echo
bold "What to sync (folders on the seedbox; blank to skip)"
MOVIES=$(ask "Movies folder, e.g. /home/$USER_NAME/downloads/movies")
TV=$(ask "TV folder")
FILES=$(ask "Other files folder")
[ -n "$MOVIES$TV$FILES" ] || { echo "Pick at least one folder." >&2; exit 1; }

echo
bold "Where downloads go on this machine"
DATA=$(ask "Local media folder (Movies/, TV/, Files/ are created inside)" "./data")
DATA="${DATA/#\~/$HOME}"
mkdir -p "$DATA"

echo
bold "Optional extras (Enter to skip)"
OMDB=$(ask "OMDb API key, for covers and ratings (free at omdbapi.com)" "")
PLEX_URL=$(ask "Plex URL, to trigger library scans, e.g. http://192.168.1.10:32400" "")
PLEX_TOKEN=""
[ -n "$PLEX_URL" ] && PLEX_TOKEN=$(ask_secret "Plex token")

# --- write the files -------------------------------------------------------
{
  echo "# Written by setup.sh. Full reference: config/config.example.yml"
  echo "seedbox:"
  echo "  host: $(yq "$HOST")"
  echo "  ssh_port: $PORT"
  echo "  username: $(yq "$USER_NAME")"
  echo "  ssh_key: /config/id_seedbox"
  echo "  https:"
  if [ -n "$URL" ]; then
    echo "    enabled: true"
    echo "    base_url: $(yq "$URL")"
    echo "    strip_prefix: $(yq "$STRIP")"
    echo "    auth: $([ -n "$HTTPS_USER" ] && echo basic || echo none)"
  else
    echo "    enabled: false"
    echo "    base_url: ''"
  fi
  echo "transfer:"
  echo "  data_channel: auto"
  echo "  segments_per_file: 6"
  echo "  parallel_files: 4"
  echo "  segment_min_mb: 50"
  echo "scanner:"
  echo "  interval_seconds: 3600"
  echo "  stable_seconds: 120"
  echo "profiles:"
  for p in "Movies|$MOVIES|false" "TV|$TV|true" "Files|$FILES|false"; do
    IFS='|' read -r name path auto <<< "$p"
    [ -n "$path" ] || continue
    echo "  - name: $name"
    echo "    remote_path: $(yq "$path")"
    echo "    local_path: /data/$name"
    echo "    auto_sync: $auto"
  done
  echo "app:"
  echo "  host: 0.0.0.0"
  echo "  port: 8080"
  echo "  state_db: /config/fetcharr.db"
  echo "  write_uid: $(id -u)"
  echo "  write_gid: $(id -g)"
  if [ -n "$PLEX_URL" ]; then
    echo "plex:"
    echo "  url: $(yq "$PLEX_URL")"
  fi
} > config/config.yml

umask 077
{
  echo "# Written by setup.sh. Secrets only; git-ignored."
  echo "HTTPS_USER=$(envq "$HTTPS_USER")"
  echo "HTTPS_PASS=$(envq "$HTTPS_PASS")"
  echo "OMDB_API_KEY=$(envq "$OMDB")"
  echo "PLEX_TOKEN=$(envq "$PLEX_TOKEN")"
} > config/.env
umask 022
echo "DATA_DIR=$DATA" > .env

echo
bold "Done."
echo "  config/config.yml   settings (edit any time)"
echo "  config/.env         passwords and keys"
echo "  config/id_seedbox   SSH key"
echo "  .env                DATA_DIR=$DATA"
echo
if command -v docker >/dev/null 2>&1 && yes_no "Start fetcharr now?" Y; then
  # the published image if there is one; otherwise compose builds it from this checkout
  docker compose pull 2>/dev/null || echo "(no published image found; building locally)"
  docker compose up -d
  echo
  echo "fetcharr is running: http://localhost:8080 (or this machine's address, port 8080)"
else
  echo "Start it with: docker compose pull && docker compose up -d"
fi

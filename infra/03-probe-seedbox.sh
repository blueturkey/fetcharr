#!/usr/bin/env bash
# Diagnostic probe: (1) SFTP/SSH key auth, (2) find a sample file,
# (3) test whether the HTTPS endpoint honours Range requests (the segmentation test).
# Reads HTTPS creds from config/.env but never prints them.
set -euo pipefail

CFG_DIR="$(cd "$(dirname "$0")/../config" && pwd)"
KEY="$CFG_DIR/id_seedbox"

# --- your seedbox (same values as config.yml), via environment -------
#   SEEDBOX_HOST=seedbox.example.net SEEDBOX_USER=myuser \
#   HTTPS_BASE=https://seedbox.example.net/private/ ./infra/03-probe-seedbox.sh
HOST="${SEEDBOX_HOST:?set SEEDBOX_HOST}"; PORT="${SEEDBOX_PORT:-22}"; USER="${SEEDBOX_USER:?set SEEDBOX_USER}"
HOME_PREFIX="${HOME_PREFIX:-/home/$USER}"          # = https.strip_prefix
SEARCH_ROOT="${SEARCH_ROOT:-$HOME_PREFIX}"         # where to look for a sample file
HTTPS_BASE="${HTTPS_BASE:?set HTTPS_BASE (= https.base_url)}"
# ----------------------------------------------------------------------

SSH="ssh -i $KEY -p $PORT -o BatchMode=yes -o ConnectTimeout=12 -o StrictHostKeyChecking=accept-new $USER@$HOST"

echo "============================================================"
echo "[1/3] SSH key auth + remote info"
echo "============================================================"
$SSH 'echo "  SSH_OK as $(whoami)@$(hostname)"; echo "  server: $(uname -sr)"; echo "  lftp on server: $(command -v lftp || echo none)"'

echo
echo "============================================================"
echo "[2/3] Sample file (>=50MB) under $SEARCH_ROOT"
echo "============================================================"
SAMPLE="$($SSH "find '$SEARCH_ROOT' -type f -size +50M -printf '%s\t%p\n' 2>/dev/null | head -1" || true)"
if [[ -z "$SAMPLE" ]]; then
  echo "  no file >=50MB found; trying ANY file..."
  SAMPLE="$($SSH "find '$SEARCH_ROOT' -type f -printf '%s\t%p\n' 2>/dev/null | head -1" || true)"
fi
if [[ -z "$SAMPLE" ]]; then
  echo "  !! no files found under $SEARCH_ROOT — can't test HTTPS. Check the path."
  exit 1
fi
SIZE="$(printf '%s' "$SAMPLE" | cut -f1)"
SPATH="$(printf '%s' "$SAMPLE" | cut -f2-)"
echo "  size : $SIZE bytes"
echo "  path : $SPATH"

REL="${SPATH#"$HOME_PREFIX"/}"
ENC="$(python3 -c 'import urllib.parse,sys; print(urllib.parse.quote(sys.argv[1]))' "$REL")"
URL="${HTTPS_BASE}${ENC}"
echo "  url  : $URL"

echo
echo "============================================================"
echo "[3/3] HTTPS auth + Range (segmentation) test"
echo "============================================================"
# Read values literally (no shell execution — passwords may contain special chars).
HTTPS_USER="$(sed -n 's/^HTTPS_USER=//p' "$CFG_DIR/.env" | head -1)"
HTTPS_PASS="$(sed -n 's/^HTTPS_PASS=//p' "$CFG_DIR/.env" | head -1)"

echo "  -- response headers to a 1MB ranged GET --"
HDRS="$(curl -s -o /dev/null -D - -u "$HTTPS_USER:$HTTPS_PASS" -r 0-1048575 "$URL")"
echo "$HDRS" | grep -iE '^HTTP/|^Accept-Ranges:|^Content-Range:|^Content-Length:|^WWW-Authenticate:' | sed 's/^/     /'

CODE="$(printf '%s' "$HDRS" | awk 'NR==1{print $2}')"
echo
if [[ "$CODE" == "206" ]]; then
  echo "  >> RESULT: HTTPS honours Range (HTTP 206). Segmentation (pget -n) WILL work."
elif [[ "$CODE" == "200" ]]; then
  echo "  >> RESULT: HTTPS reachable but returned 200 (no Range). Falls back to SFTP parallel."
elif [[ "$CODE" == "401" || "$CODE" == "403" ]]; then
  echo "  >> RESULT: HTTPS auth failed ($CODE). Check HTTPS_USER/HTTPS_PASS in .env."
else
  echo "  >> RESULT: unexpected HTTP $CODE. See headers above."
fi

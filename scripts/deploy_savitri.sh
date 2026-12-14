#!/usr/bin/env bash
# Deploy the Savitri Study static wiki to EC2.
# See docs/DEPLOY.md § 8 for the full runbook.
set -euo pipefail

# CHANGED (2026-12-13): defaults were ec2-user@44.245.34.75 + ewcc.pem (AWS EC2). Savitri Study
# moved to the Azure VM ask-collectedworks; the login user is still ec2-user so paths are unchanged.
EC2="${EC2:-ec2-user@20.230.164.3}"
PEM="${PEM:-/Users/vbamba/Projects/aws-ssh-keys/azure-ask}"
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="$REPO_ROOT/savitri-wiki/"
BUILD="$REPO_ROOT/savitri-wiki-build/"

[ -d "$SRC" ] || { echo "ERROR: $SRC not found" >&2; exit 1; }
[ -f "$PEM" ] || { echo "ERROR: PEM key $PEM not found" >&2; exit 1; }

# CHANGED (2026-06-06): expand <code>raw/<book>/<section>.txt</code> source
# refs into linked chapter URLs on ask.collectedworksofsriaurobindo.com
# before rsync. Wiki sources keep the raw-path shorthand (lightweight,
# matches splitter filenames); deploy expands them to clickable links.
# See docs/DEPLOY.md §8.7.
echo "[1/4] expand <code>raw/...</code> source refs -> $BUILD"
python3 "$REPO_ROOT/scripts/convert_savitri_sources.py"

echo "[2/4] rsync $BUILD -> $EC2:/home/ec2-user/savitri-wiki/"
rsync -av --delete -e "ssh -i $PEM" "$BUILD" "$EC2":/home/ec2-user/savitri-wiki/

echo "[3/4] sync to nginx root + fix perms"
ssh -i "$PEM" "$EC2" '
  set -e
  sudo rsync -a --delete /home/ec2-user/savitri-wiki/ /usr/share/nginx/savitri-wiki/
  # CHANGED (2026-12-13): was nginx:nginx. The Azure VM runs Ubuntu, which has no "nginx" user
  # (nginx runs as www-data), so the old chown would abort the deploy. root-owned + 644/755 below
  # is all nginx needs to serve the files.
  sudo chown -R root:root /usr/share/nginx/savitri-wiki
  sudo find /usr/share/nginx/savitri-wiki -type d -exec chmod 755 {} \;
  sudo find /usr/share/nginx/savitri-wiki -type f -exec chmod 644 {} \;
'

echo "[4/4] smoke test"
curl -fsS -o /dev/null -w "  https://savitri.thesunlitpath.in/  -> %{http_code}\n" \
  https://savitri.thesunlitpath.in/

echo "Done."

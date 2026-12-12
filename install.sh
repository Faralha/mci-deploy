#!/usr/bin/env bash
# Install mci-deploy from this checkout onto the server.
#
#   git checkout 0.2.0 && sudo ./install.sh      # install a released tag
#   sudo ./install.sh --rollback                 # put the previously installed version back
#
# Keeps the previous package as mci_deploy.prev. Never overwrites files in /etc/mci.
set -euo pipefail

LIB=/usr/local/lib/mci-deploy
BIN=/usr/local/bin/mci-deploy

[ "$(id -u)" = 0 ] || { echo "run as root: sudo ./install.sh" >&2; exit 1; }
cd "$(dirname "$0")"

check() {
  python3 -I -B -c 'import sys; sys.path.insert(0, "'"$LIB"'")
import mci_deploy
from mci_deploy.config import load_config
load_config()
print(mci_deploy.__version__)'
}

if [ "${1:-}" = "--rollback" ]; then
  [ -d "$LIB/mci_deploy.prev" ] || { echo "no previous version in $LIB/mci_deploy.prev" >&2; exit 1; }
  rm -rf "$LIB/mci_deploy.failed"
  mv "$LIB/mci_deploy" "$LIB/mci_deploy.failed"
  mv "$LIB/mci_deploy.prev" "$LIB/mci_deploy"
  echo "==> rolled back to $(check)"
  exit 0
fi

python3 -I -B -c 'import yaml' 2>/dev/null || { echo "PyYAML is missing: apt install python3-yaml" >&2; exit 1; }
NEW=$(python3 -I -B -c 'import sys; sys.path.insert(0, "."); import mci_deploy; print(mci_deploy.__version__)')
echo "==> installing mci-deploy $NEW"

install -d -m 0755 -o root -g root "$LIB"
if [ -d "$LIB/mci_deploy" ]; then
  rm -rf "$LIB/mci_deploy.prev"
  mv "$LIB/mci_deploy" "$LIB/mci_deploy.prev"
fi
cp -r mci_deploy "$LIB/mci_deploy"
find "$LIB/mci_deploy" -name __pycache__ -prune -exec rm -rf {} +
chown -R root:root "$LIB"
chmod -R u=rwX,go=rX "$LIB"
install -m 0755 -o root -g root bin/mci-deploy "$BIN"

install -d -m 0755 -o root -g root /etc/mci
for f in config.yml policy.yml projects.yml; do
  if [ -e "/etc/mci/$f" ]; then
    echo "    keeping existing /etc/mci/$f"
  else
    install -m 0644 -o root -g root "etc/mci/${f%.yml}.example.yml" "/etc/mci/$f"
    echo "    installed example /etc/mci/$f (review it)"
  fi
done
install -d -m 0700 -o root -g root /etc/mci/cloudflared /srv/mci /var/log/mci-deploy

if ! got=$(check); then
  echo "!! the new version does not load with /etc/mci; restoring the previous one" >&2
  if [ -d "$LIB/mci_deploy.prev" ]; then
    rm -rf "$LIB/mci_deploy"
    mv "$LIB/mci_deploy.prev" "$LIB/mci_deploy"
  fi
  exit 1
fi
echo "==> mci-deploy $got installed ($BIN)"

#!/usr/bin/env bash
# Install start-share-containers. Run as root on oryx and on freddy:
#
#     sudo ./install.sh
#
# It restarts no container and no Docker. The service starts at once, finds
# nothing to do on a healthy host, and runs again at every boot. Idempotent;
# the installed files are COPIES, so run it again after a change here.
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "run as root: sudo $0" >&2; exit 1; }
src="$(dirname "$(readlink -f "$0")")"
unit=start-share-containers.service

install -o root -g root -m 0755 "$src/start-share-containers" /usr/local/sbin/start-share-containers
install -o root -g root -m 0644 "$src/$unit" "/etc/systemd/system/$unit"
systemctl daemon-reload
systemctl enable "$unit"
systemctl restart "$unit"
sleep 3
systemctl --no-pager --lines=10 status "$unit"

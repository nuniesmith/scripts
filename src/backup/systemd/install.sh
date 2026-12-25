#!/usr/bin/env bash
# Install or refresh the backup units in systemd --user and enable the timers.
#
# The units are COPIES in ~/.config/systemd/user, not links, so a change merged
# to this repo reaches systemd only when this runs. Idempotent.
#
# Each host gets its own units: sullivan those in sullivan/, freddy the ones
# beside this script. Any other host gets none.
set -euo pipefail
SRC="$(dirname "$(readlink -f "$0")")"
DEST="$HOME/.config/systemd/user"

# Installed, never enabled. archive-tier2 writes about 50 GB into ~/backups on
# freddy's system disk, which had 39 GB free on 2026-12-25, and doesn't check
# for space. It comes back with S3, on a disk that has room.
MANUAL=(archive-tier2.timer)

case "$(hostname -s)" in
  freddy)   UNITS="$SRC" ;;
  sullivan) UNITS="$SRC/sullivan" ;;
  *) echo "no backup units for $(hostname -s)" >&2; exit 1 ;;
esac

mkdir -p "$DEST"
install -m 644 "$UNITS"/*.service "$UNITS"/*.timer "$DEST"/
# On its own: freddy's units include it, and GNU install refuses to write the
# same file twice in one command.
install -m 644 "$SRC/notify-failure@.service" "$DEST"/
systemctl --user daemon-reload
for timer in "$UNITS"/*.timer; do
  name="$(basename "$timer")"
  if [[ " ${MANUAL[*]} " == *" $name "* ]]; then
    echo "$name: left $(systemctl --user is-enabled "$name" 2>/dev/null || true), this script does not enable it"
    continue
  fi
  systemctl --user enable --now "$name"
done
# User timers only fire without a login session when lingering is on.
[ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" = "yes" ] \
  || echo "WARNING: lingering is off -- run: sudo loginctl enable-linger $USER" >&2
systemctl --user list-timers --no-pager | grep -E 'backup|verify|copy' || true

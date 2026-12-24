#!/usr/bin/env bash
# Nightly snapshot of oryx's TIER 1 state:
#
#   immich_pg     albums, faces and which upload is whose; without it the files
#                 are an unsorted heap. The photos are on sullivan (tier 2)
#   parlour_pg    users, libraries, watch and listening progress
#   emby_*        users, watch history and settings
#   compose_media how the stack is assembled
#
# Artwork and metadata downloads are not covered: they come back by themselves.
#
# PULL model and every artifact rule are shared with the freddy job -- see
# lib.sh and README.md.
#
# Usage: backup-oryx-tier1.sh [--dest DIR] [--host HOST] [--keep N] [--dry-run]

set -euo pipefail

DEST="${BACKUP_DEST:-$HOME/backups/oryx}"
HOST="${BACKUP_HOST:-oryx}"
KEEP="${BACKUP_KEEP:-14}"
PREFIX="oryx"
DRY_RUN=0

while [ $# -gt 0 ]; do
  case "$1" in
    --dest) DEST="$2"; shift 2 ;;
    --host) HOST="$2"; shift 2 ;;
    --keep) KEEP="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) sed -n '2,15p' "$0"; exit 0 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

# shellcheck source=lib.sh
. "$(dirname "$(readlink -f "$0")")/lib.sh"

STAMP="$(date -u '+%Y%m%dT%H%M%SZ')"
STAGE="$(mktemp -d "${TMPDIR:-/tmp}/oryx-tier1.XXXXXX")"
trap 'rm -rf "$STAGE"' EXIT

info "oryx tier-1 backup -> $DEST  (host=$HOST keep=$KEEP)"
remote true || { fail "cannot reach $HOST over ssh"; exit 1; }

run dump_pg immich-postgres immich immich immich_pg
run dump_pg parlour-db parlour parlour parlour_pg
run dump_sqlite media_emby_data data/library.db        emby_library
run dump_sqlite media_emby_data data/users.db          emby_users
run dump_sqlite media_emby_data data/authentication.db emby_authentication
run dump_tree media_emby_data . emby_config \
  './cache' './logs' './metadata' './transcoding-temp' '*.db' '*.db-shm' '*.db-wal'

# Read through docker: .env is readable by the deploy user alone.
run dump_tree /home/actions/media . compose_media './.git'

finish

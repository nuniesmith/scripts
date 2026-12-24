#!/usr/bin/env bash
# Copy the backup host's archives to S3. Runs on freddy after the nightly jobs.
#
# Uploads only, never deletes: the key on this host can list the bucket and add
# objects, nothing else (offsite-s3-setup.sh). Someone who takes over freddy can
# upload rubbish, but not remove what is already there. Old copies expire by the
# bucket's own rules.
#
# Config, in ~/.config/homelab/offsite-s3.env:
#   S3_BUCKET=your-bucket-name
# Credentials, from `aws configure --profile offsite`.
#
# Usage: offsite-s3.sh [--dry-run]

set -euo pipefail

CONF="${OFFSITE_CONF:-$HOME/.config/homelab/offsite-s3.env}"
ROOT="${BACKUP_ROOT:-$HOME/backups}"
MAX_AGE_HOURS="${OFFSITE_MAX_AGE_HOURS:-36}"
export AWS_PROFILE="${AWS_PROFILE:-offsite}"

DRY=()
case "${1:-}" in
  "") ;;
  --dry-run) DRY=(--dryrun) ;;
  *) sed -n '2,13p' "$0"; exit 2 ;;
esac

[ -f "$CONF" ] || { echo "no $CONF -- nothing is going offsite" >&2; exit 1; }
# shellcheck source=/dev/null
. "$CONF"
: "${S3_BUCKET:?$CONF must set S3_BUCKET}"

sync_up() {  # sync_up DIR PREFIX STORAGE_CLASS [aws options...]
  aws s3 sync "$1" "s3://$S3_BUCKET/$2" --storage-class "$3" \
    --checksum-algorithm SHA256 --no-progress "${DRY[@]}" "${@:4}"
}

FAILED=0
for host in freddy sullivan oryx; do
  # An upload that succeeds because there is nothing new is not a backup.
  newest="$(find "$ROOT/$host" -name '*.tar.zst' -mmin "-$((MAX_AGE_HOURS * 60))" 2>/dev/null | sort | tail -1)"
  if [ -z "$newest" ]; then
    echo "FAIL $host: no archive newer than ${MAX_AGE_HOURS}h in $ROOT/$host" >&2
    FAILED=1; continue
  fi
  # Instant Retrieval: these are the first files a rebuild needs.
  sync_up "$ROOT/$host" "tier1/$host" GLACIER_IR --exclude '*' --include '*.tar.zst'
  [ ${#DRY[@]} -eq 0 ] || continue

  key="tier1/$host/$(basename "$newest")"
  there="$(aws s3api list-objects-v2 --bucket "$S3_BUCKET" --prefix "$key" --query 'Contents[0].Size' --output text)"
  if [ "$there" = "$(stat -c %s "$newest")" ]; then
    echo "OK   $key ($there bytes)"
  else
    echo "FAIL $key: ${there} bytes in S3, $(stat -c %s "$newest") here" >&2
    FAILED=1
  fi
done

if [ -d "$ROOT/tier2" ]; then
  sync_up "$ROOT/tier2" tier2/archives DEEP_ARCHIVE --exclude '*' --include '*.tar.zst'
  # The index says which archive holds a file, so it must open without a thaw.
  sync_up "$ROOT/tier2" tier2/index STANDARD --exclude '*' --include '*.manifest.tsv.gz' --include index.sqlite
else
  echo "FAIL no tier-2 archives in $ROOT/tier2 -- photos and Nextcloud files are not offsite" >&2
  FAILED=1
fi

exit "$FAILED"

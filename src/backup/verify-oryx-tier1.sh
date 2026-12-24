#!/usr/bin/env bash
# Restore rehearsal for an oryx tier-1 archive: the Immich and Parlour dumps must
# load into the Postgres they came from, and every app must have its users and
# content. See verify-freddy-tier1.sh for why every check demands content.
#
# Usage: verify-oryx-tier1.sh [ARCHIVE]   (default: newest, which must also be
#                                          recent)

set -euo pipefail

DEST="${BACKUP_DEST:-$HOME/backups/oryx}"
MAX_AGE_HOURS="${VERIFY_MAX_AGE_HOURS:-36}"
# Keep the tag equal to immich-postgres in oryx's docker-compose.yml.
IMMICH_IMAGE=ghcr.io/immich-app/postgres:19-vectorchord1.5.0
PG="oryx-verify-$$"

FAIL=0
ok()  { echo "[PASS] $1"; }
bad() { echo "[FAIL] $1" >&2; FAIL=1; }

ARCHIVE="${1:-}"
if [ -z "$ARCHIVE" ]; then
  ARCHIVE="$(find "$DEST" -name 'oryx-tier1-*.tar.zst' -mmin "-$((MAX_AGE_HOURS * 60))" 2>/dev/null | sort | tail -1)"
  [ -n "$ARCHIVE" ] || { bad "no archive newer than ${MAX_AGE_HOURS}h in $DEST; check: journalctl --user -u backup-oryx-tier1"; exit 1; }
fi

WORK="$(mktemp -d "${TMPDIR:-/tmp}/oryx-verify.XXXXXX")"
trap 'docker rm -fv "$PG" >/dev/null 2>&1 || true; rm -rf "$WORK"' EXIT

echo "rehearsing $ARCHIVE"
zstd -dc "$ARCHIVE" | tar -xf - -C "$WORK"
if ( cd "$WORK" && sha256sum --quiet -c <(grep -E '^\s+[0-9a-f]{64}' MANIFEST.txt | sed 's/^\s*//') ); then
  ok "every member matches its recorded sha256"
else
  bad "checksum mismatch -- the archive is corrupt"
fi

if tar -tzf "$WORK/compose_media.tar.gz" | grep -x './.env' >/dev/null; then
  ok "compose files and .env"
else
  bad "compose_media holds no .env"
fi

rehearse_pg() {  # rehearse_pg APP IMAGE "LABEL:TABLE"...
  local app="$1" image="$2" check n; shift 2
  docker rm -fv "$PG" >/dev/null 2>&1 || true
  docker run -d --name "$PG" -e POSTGRES_USER="$app" -e POSTGRES_DB="$app" \
    -e POSTGRES_HOST_AUTH_METHOD=trust "$image" >/dev/null
  # Over TCP: during its first start the image answers on the socket alone.
  for _ in $(seq 60); do docker exec "$PG" pg_isready -q -h 127.0.0.1 -U "$app" && break; sleep 1; done
  docker exec -i "$PG" pg_restore -U "$app" -d "$app" --no-owner --no-acl --exit-on-error \
    <"$WORK/${app}_pg.dump" || bad "$app: pg_restore failed"
  for check in "$@"; do
    n="$(docker exec "$PG" psql -U "$app" -d "$app" -tAc "SELECT count(*) FROM ${check#*:};" || echo 0)"
    if [ "${n:-0}" -ge 1 ]; then ok "$app ${check%%:*}: $n"; else bad "$app has no ${check%%:*}"; fi
  done
}
rehearse_pg immich "$IMMICH_IMAGE" 'users:"user"' 'photos and videos:asset'
rehearse_pg parlour postgres:17 'users:users' 'libraries:libraries'

for check in 'emby_users:users:LocalUsersv2' 'emby_library:library items:MediaItems' 'emby_library:watch history:UserDatas'; do
  IFS=: read -r file label table <<<"$check"
  n="$(python3 -c "
import sqlite3
print(sqlite3.connect('file:$WORK/$file.sqlite?mode=ro', uri=True).execute('SELECT count(*) FROM $table').fetchone()[0])" || echo 0)"
  if [ "${n:-0}" -ge 1 ]; then ok "emby $label: $n"; else bad "emby has no $label"; fi
done

[ "$FAIL" -eq 0 ] || { echo "REHEARSAL FAILED -- do not rely on this archive" >&2; exit 1; }
echo "REHEARSAL PASSED"

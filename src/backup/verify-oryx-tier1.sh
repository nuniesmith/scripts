#!/usr/bin/env bash
# Restore rehearsal for an oryx tier-1 archive: Immich's dump must load into
# Immich's own Postgres build and hold real photos. See verify-freddy-tier1.sh
# for why every check demands content.
#
# Usage: verify-oryx-tier1.sh [ARCHIVE]   (default: newest, which must also be
#                                          recent)

set -euo pipefail

DEST="${BACKUP_DEST:-$HOME/backups/oryx}"
MAX_AGE_HOURS="${VERIFY_MAX_AGE_HOURS:-36}"
# Keep the tag equal to immich-postgres in oryx's docker-compose.yml.
IMAGE=ghcr.io/immich-app/postgres:19-vectorchord1.5.0
PG="oryx-verify-immich-$$"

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

docker run -d --name "$PG" -e POSTGRES_USER=immich -e POSTGRES_DB=immich \
  -e POSTGRES_HOST_AUTH_METHOD=trust "$IMAGE" >/dev/null
# Over TCP: during its first start the image answers on the socket alone.
for _ in $(seq 60); do docker exec "$PG" pg_isready -q -h 127.0.0.1 -U immich && break; sleep 1; done
docker exec -i "$PG" pg_restore -U immich -d immich --no-owner --no-acl --exit-on-error \
  <"$WORK/immich_pg.dump" || bad "pg_restore failed"
for check in 'users:"user"' 'photos and videos:asset'; do
  n="$(docker exec "$PG" psql -U immich -d immich -tAc "SELECT count(*) FROM ${check#*:};" || echo 0)"
  if [ "${n:-0}" -ge 1 ]; then ok "immich ${check%%:*}: $n"; else bad "immich has no ${check%%:*}"; fi
done

[ "$FAIL" -eq 0 ] || { echo "REHEARSAL FAILED -- do not rely on this archive" >&2; exit 1; }
echo "REHEARSAL PASSED"

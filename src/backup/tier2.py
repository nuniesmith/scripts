#!/usr/bin/env python3
"""Tier-2 archival backup: chunked tar.zst with a searchable content index.

Tier 1 (backup-freddy-tier1.sh) protects the ~82MB of databases and config.
This is the other half: the 158GB of photos and files that has exactly one
copy, sized for cold storage like Glacier Deep Archive.

THE OBJECT-COUNT PROBLEM
------------------------
The naive approach -- sync 186,587 individual files to Glacier -- costs far
more than the storage does:

    186,587 objects            ~400 archives
    PUT        $11.20          $0.02
    metadata    7.1 GB/mo      ~0
    restore     $5.92          $0.80

Glacier bills 40KB of metadata per archived object (8KB at Standard rates,
32KB at Deep Archive rates). At 186k objects that is 7.1GB of permanent
overhead on 158GB of real data. So: archives, not files.

THE PROBLEM THAT CREATES
------------------------
Once data is in tarballs in cold storage, "which archive holds
IMG_4471.jpg?" becomes unanswerable without retrieving things -- and a Deep
Archive retrieval takes 12 hours. So every archive gets a MANIFEST, and every
manifest feeds a local SQLite index. The index is a few MB, lives outside
cold storage, and answers that question instantly.

The manifest is generated FROM the finished archive (`tar -t`), never from a
separate directory walk. A manifest built by listing the source can disagree
with what actually got archived; one built from the archive cannot.

USAGE
-----
    tier2.py plan    --source photos
    tier2.py archive --source photos [--dry-run]
    tier2.py find    IMG_4471
    tier2.py verify  photos-originals-2023-06
    tier2.py status
"""

from __future__ import annotations

import argparse
import fnmatch
import gzip
import hashlib
import os
import shlex
import socket
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

DEST = Path(os.environ.get("TIER2_DEST", str(Path.home() / "backups" / "tier2")))
# freddy holds the sources without a `host`. On freddy itself those are read
# directly, not over ssh.
LOCAL = socket.gethostname().split(".")[0] == "freddy" and "TIER2_HOST" not in os.environ
HOST = os.environ.get("TIER2_HOST", "freddy-claude")

# A chunk over this size is split by descending one directory level. 4GiB keeps
# archives small enough to re-upload cheaply when one changes, while staying
# far above the size where per-object costs matter.
MAX_CHUNK_BYTES = 4 * 1024**3


@dataclass(frozen=True)
class Source:
    name: str
    volume: str
    root: str  # path inside the volume
    exclude: tuple[str, ...] = ()
    host: str = ""  # another machine that holds it, reached over ssh


SOURCES = {
    "photos": Source(
        name="photos",
        volume="/mnt/media/photos",
        root="originals",
        host="sullivan",
    ),
    "immich": Source(
        name="immich",
        volume="/mnt/media/photos",
        root="immich",
        host="sullivan",
        # Phone uploads. Immich makes the thumbnails and converted videos again
        # from them, and its database is in tier 1. The photos it shows from
        # PhotoPrism's time are the `photos` source above.
        exclude=("thumbs", "encoded-video", "backups"),
    ),
    "nextcloud": Source(
        name="nextcloud",
        volume="freddy_nextcloud_data",
        root=".",
        # appdata_* is previews and thumbnails -- 5.3GB that Nextcloud
        # regenerates on demand, and a large share of the total file count.
        # index.html and the logs are noise.
        # games/ is a 101.8GB Clone Hero library -- 43,655 community chart
        # files, 88% of Nextcloud's bytes and re-downloadable. Archiving it
        # would quadruple both the cost and the restore time to protect
        # something that is not lost when the disk dies.
        exclude=("appdata_*", "index.html", "nextcloud.log", "*.log", "games"),
    ),
}


class ChunkFailed(Exception):
    """One chunk could not be archived. The others still are."""


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=False, **kw)


def on_source(src: Source, script: str) -> list[str]:
    """The command that runs a shell script on the host holding the source."""
    if LOCAL and not src.host:
        return ["bash", "-c", script]
    return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", src.host or HOST, script]


def remote(src: Source, script: str, capture: bool = True) -> subprocess.CompletedProcess:
    return run(
        on_source(src, script),
        capture_output=capture,
        text=capture,
    )


def in_volume(src: Source, shell: str) -> str:
    """Run a shell snippet inside a throwaway container with the volume mounted ro."""
    # The ssh login to freddy is a sudoer without a password; the local user and
    # the one on sullivan are in the docker group.
    docker = "docker" if LOCAL or src.host else "sudo docker"
    return (
        f"{docker} run --rm -v {shlex.quote(src.volume)}:/s:ro alpine "
        f"sh -c {shlex.quote(shell)}"
    )


# --------------------------------------------------------------------------- db
def db() -> sqlite3.Connection:
    DEST.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DEST / "index.sqlite")
    c.executescript(
        """
        CREATE TABLE IF NOT EXISTS archives (
            name        TEXT PRIMARY KEY,
            source      TEXT NOT NULL,
            chunk_path  TEXT NOT NULL,
            fingerprint TEXT NOT NULL,   -- source state when archived
            sha256      TEXT NOT NULL,   -- of the archive itself
            bytes       INTEGER NOT NULL,
            file_count  INTEGER NOT NULL,
            created_utc TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS files (
            archive TEXT NOT NULL REFERENCES archives(name) ON DELETE CASCADE,
            path    TEXT NOT NULL,
            bytes   INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_files_path ON files(path);
        CREATE INDEX IF NOT EXISTS idx_files_archive ON files(archive);
        """
    )
    return c


# ------------------------------------------------------------------------ plan
def chunk_plan(src: Source) -> list[tuple[str, int]]:
    """(relative path, bytes) chunks, splitting anything over MAX_CHUNK_BYTES.

    Sizes come from one `du` pass on the remote rather than a walk per level:
    the whole tree is measured once and the splitting decided locally.
    """
    # Excludes are applied to du's OUTPUT below, not passed to du. They are
    # find predicates; busybox du accepts them as paths, matches nothing, and
    # prints nothing at all -- a silent empty plan rather than an error.
    # -d 4 reaches year/month (photos) and user/files/folder/sub (nextcloud).
    # A chunk with no children at this depth cannot be split further and is
    # emitted whole however large -- `plan` shows that so it is visible.
    shell = f"cd /s/{src.root} 2>/dev/null && du -b -d 4 . 2>/dev/null"
    r = remote(src, in_volume(src, shell))
    if r.returncode != 0:
        sys.exit(f"could not size {src.name}: {r.stderr.strip()[:200]}")

    sizes: dict[str, int] = {}
    for line in r.stdout.splitlines():
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        n, p = parts
        p = p.removeprefix("./").strip()
        if p == ".":
            p = ""
        sizes[p] = int(n)

    def is_excluded(p: str) -> bool:
        return any(
            fnmatch.fnmatch(seg, pat) for pat in src.exclude for seg in p.split("/")
        )

    def depth(p: str) -> int:
        return 0 if p == "" else p.count("/") + 1

    def children(p: str) -> list[str]:
        d = depth(p) + 1
        pre = f"{p}/" if p else ""
        return sorted(k for k in sizes if depth(k) == d and k.startswith(pre))

    out: list[tuple[str, int]] = []

    def walk(p: str) -> None:
        if is_excluded(p):
            return
        size = sizes.get(p, 0)
        kids = children(p)
        # Small enough, or nothing left to split by: take it whole.
        if size <= MAX_CHUNK_BYTES or not kids:
            if size > 0:
                out.append((p, size))
            return
        # Too big: descend. Files sitting directly in this directory are not
        # covered by any child, so they need a chunk of their own or they
        # would be silently dropped.
        covered = sum(sizes.get(k, 0) for k in kids)
        if size - covered > 0:
            out.append((p + "/." if p else ".", size - covered))
        for k in kids:
            walk(k)

    for top in children(""):
        walk(top)
    # Loose files at the root, computed against EVERY top-level entry. Using
    # only the included ones would hand back the excluded bytes as a phantom
    # "root" chunk -- which is exactly what 5.3GB of Nextcloud appdata did.
    loose = sizes.get("", 0) - sum(sizes.get(k, 0) for k in children(""))
    if loose > 0:
        out.append((".", loose))
    return out


def fingerprint(src: Source, chunk: str) -> tuple[str, int]:
    """(hash of the chunk's file state, file count).

    Hashes path+size+mtime for every file so an unchanged chunk can be skipped
    without re-reading its contents. Sorted, because directory order is not
    stable across filesystems and an unstable order would make every chunk
    look changed on every run.
    """
    flat = chunk.rstrip("/.") or "."
    only_here = chunk.endswith("/.") or chunk == "."
    maxdepth = "-maxdepth 1" if only_here else ""
    shell = (
        f"cd /s/{src.root}/{flat} 2>/dev/null && "
        f"find . {maxdepth} -type f -exec stat -c '%n %s %Y' {{}} + 2>/dev/null | sort"
    )
    r = remote(src, in_volume(src, shell))
    data = r.stdout or ""
    n = sum(1 for line in data.splitlines() if line.strip())
    return hashlib.sha256(data.encode()).hexdigest(), n


# --------------------------------------------------------------------- archive
def archive_name(src: Source, chunk: str) -> str:
    flat = chunk.strip("/").replace("/", "-").replace(".", "root") or "root"
    return f"{src.name}-{flat}"


def archive_chunk(src: Source, chunk: str, size: int, dry: bool) -> str | None:
    name = archive_name(src, chunk)
    fp, n_files = fingerprint(src, chunk)

    # A chunk can measure non-zero and still hold no FILES: du counts each
    # directory's own inode (typically 4KB), so "loose files in this
    # directory" comes out positive for a directory that only has
    # subdirectories. tar then produces an empty archive and every downstream
    # step fails confusingly. The file count is the honest test.
    if n_files == 0:
        return None

    con = db()
    row = con.execute("SELECT fingerprint FROM archives WHERE name=?", (name,)).fetchone()
    # The fingerprint alone is not enough. It describes the SOURCE; the index
    # can say "unchanged" long after the archive itself was moved to cold
    # storage or deleted to free disk. Skipping then produces no archive at
    # all while reporting success -- a backup run that silently backs up
    # nothing. Require the artifact to still exist before trusting the skip.
    if row and row[0] == fp and (DEST / f"{name}.tar.zst").exists():
        print(f"  = {name:44} unchanged ({n_files} files)")
        return None
    if row and row[0] == fp:
        print(f"  ! {name:44} index says unchanged but the archive is gone "
              f"-- rebuilding")
    if dry:
        verb = "would update" if row else "would create"
        print(f"  + {name:44} {verb} ({n_files} files, {size/1024**3:.2f} GiB)")
        return None

    DEST.mkdir(parents=True, exist_ok=True)
    out = DEST / f"{name}.tar.zst"
    part = out.with_suffix(".part")

    flat = chunk.rstrip("/.") or "."
    only_here = chunk.endswith("/.") or chunk == "."
    # `--no-recursion` with an explicit file list is what makes a "loose files
    # in this directory" chunk possible without dragging in subdirectories
    # that have their own archives.
    if only_here:
        inner = (
            f"cd /s/{src.root}/{flat} && "
            f"find . -maxdepth 1 -type f > /tmp/l && tar -cf - -T /tmp/l"
        )
    else:
        inner = f"tar -cf - -C /s/{src.root}/{flat} ."

    # The remote emits an UNCOMPRESSED tar and zstd compresses once, locally.
    # Compressing twice (tar -czf into zstd) wastes a pass, compresses worse
    # -- zstd on raw bytes beats zstd on gzip output -- and leaves a gzip
    # stream inside the .zst that `tar -t` refuses on a pipe unless told it is
    # there ("Archive is compressed. Use -z option").
    print(f"  + {name:44} archiving {size/1024**3:.2f} GiB ...", flush=True)
    t0 = time.time()
    with open(part, "wb") as fh:
        p = subprocess.Popen(
            on_source(src, in_volume(src, inner)),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        z = subprocess.Popen(["zstd", "-q", "-3", "-T0"], stdin=p.stdout, stdout=fh)
        p.stdout.close()
        z.communicate()
        err = p.stderr.read().decode(errors="replace")
        p.wait()

    # Check the PRODUCER's status, not the compressor's. `ssh ... | zstd`
    # reports zstd's exit code, and zstd happily succeeds on a truncated
    # stream -- which is exactly how a half-fetched archive gets kept.
    if p.returncode != 0 or z.returncode != 0:
        part.unlink(missing_ok=True)
        raise ChunkFailed(f"source={p.returncode} zstd={z.returncode} {err.strip()[:200]}")

    h = hashlib.sha256()
    with open(part, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    sha = h.hexdigest()

    # Manifest FROM the archive, never from a separate walk of the source.
    listing = run(
        ["sh", "-c", f"zstd -dc {shlex.quote(str(part))} | tar -tvf -"],
        capture_output=True, text=True,
    )
    if listing.returncode != 0:
        part.unlink(missing_ok=True)
        raise ChunkFailed("archive is not readable back")

    entries: list[tuple[str, int]] = []
    man = DEST / f"{name}.manifest.tsv.gz"
    with gzip.open(man, "wt") as mf:
        mf.write("# size\tmtime\tpath\n")
        for line in listing.stdout.splitlines():
            f = line.split(None, 5)
            if len(f) < 6 or line.startswith("d"):
                continue
            try:
                nbytes = int(f[2])
            except ValueError:
                continue
            path = f[5]
            mf.write(f"{nbytes}\t{f[3]} {f[4]}\t{path}\n")
            entries.append((path, nbytes))

    part.rename(out)
    con.execute("DELETE FROM files WHERE archive=?", (name,))
    con.execute(
        "INSERT OR REPLACE INTO archives VALUES (?,?,?,?,?,?,?,?)",
        (name, src.name, chunk, fp, sha, out.stat().st_size, len(entries),
         time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())),
    )
    con.executemany(
        "INSERT INTO files VALUES (?,?,?)", [(name, p, b) for p, b in entries]
    )
    con.commit()
    print(f"    {out.stat().st_size/1024**3:.2f} GiB, {len(entries)} files, "
          f"{time.time()-t0:.0f}s")
    return name


# ----------------------------------------------------------------------- verbs
def cmd_plan(a):
    src = SOURCES[a.source]
    plan = chunk_plan(src)
    total = sum(s for _, s in plan)
    print(f"{src.name}: {len(plan)} chunks, {total/1024**3:.1f} GiB total\n")
    for p, s in sorted(plan, key=lambda x: -x[1])[: a.limit]:
        print(f"  {s/1024**3:8.2f} GiB  {archive_name(src, p)}")
    if len(plan) > a.limit:
        print(f"  ... and {len(plan)-a.limit} more")


def cmd_archive(a):
    src = SOURCES[a.source]
    plan = chunk_plan(src)
    print(f"{src.name}: {len(plan)} chunks -> {DEST}\n")
    made = failed = 0
    for p, s in plan:
        try:
            if archive_chunk(src, p, s, a.dry_run):
                made += 1
        except ChunkFailed as e:
            print(f"    FAILED: {e}")
            failed += 1
    print(f"\n{made} archive(s) written or updated")
    # A timer reads only the exit status, so a missing chunk must show there.
    if failed or not plan:
        sys.exit(f"{failed} chunk(s) FAILED" if plan else f"nothing found in {src.volume}")


def cmd_find(a):
    con = db()
    rows = con.execute(
        "SELECT f.path, f.bytes, f.archive FROM files f WHERE f.path LIKE ? "
        "ORDER BY f.path LIMIT ?",
        (f"%{a.pattern}%", a.limit),
    ).fetchall()
    if not rows:
        print("no match in the index")
        return
    print(f"{'archive':40} {'bytes':>12}  path")
    for path, b, arch in rows:
        print(f"{arch:40} {b:>12}  {path}")
    print(f"\n{len(rows)} match(es). Retrieve only the archive(s) named above.")


def cmd_verify(a):
    con = db()
    row = con.execute(
        "SELECT sha256, bytes, file_count FROM archives WHERE name=?", (a.name,)
    ).fetchone()
    if not row:
        sys.exit(f"{a.name} is not in the index")
    sha, nbytes, count = row
    f = DEST / f"{a.name}.tar.zst"
    if not f.exists():
        sys.exit(f"{f} is not here (in cold storage?)")

    h = hashlib.sha256()
    with open(f, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    ok_sha = h.hexdigest() == sha
    print(f"  sha256   {'OK' if ok_sha else 'MISMATCH'}")

    # Extracting and counting is the real test: a matching hash proves the
    # bytes are the bytes we wrote, not that they are a working archive.
    r = run(["sh", "-c", f"zstd -dc {shlex.quote(str(f))} | tar -tf - | grep -vc '/$'"],
            capture_output=True, text=True)
    got = int(r.stdout.strip() or 0)
    ok_n = got == count
    print(f"  files    {got} (index says {count}) {'OK' if ok_n else 'MISMATCH'}")
    if not (ok_sha and ok_n):
        sys.exit("VERIFY FAILED")
    print("  VERIFY PASSED")



def cmd_push(a):
    """Copy archives to another host, verify there, then optionally free local disk.

    Archives are built on the backup host but are not meant to LIVE there. A
    second copy on the machine you would restore from is not really a second
    copy, and 49GB of cold-storage archives sitting on warm disk is what took
    oryx to 90%.

    S3 is the eventual target; this is host-to-host so the archives can leave
    today without waiting on credentials.
    """
    host, _, remote_dir = a.dest.partition(":")
    if not remote_dir:
        sys.exit("dest must look like host:/path")

    files = sorted(DEST.glob("*.tar.zst")) + sorted(DEST.glob("*.manifest.tsv.gz"))
    idx = DEST / "index.sqlite"
    if not files:
        sys.exit(f"nothing to push from {DEST}")

    run(["ssh", "-o", "BatchMode=yes", host, f"mkdir -p {shlex.quote(remote_dir)}"])
    print(f"  pushing {len(files)} file(s) + index to {a.dest}")
    # -c makes rsync compare by CHECKSUM, not size+mtime. These archives are
    # written once and never touched, so a size-and-time match on a corrupt
    # file would be silently accepted by the default heuristic.
    r = run(["rsync", "-a", "-c", "--info=progress2", "--", *[str(f) for f in files],
             str(idx), f"{a.dest.rstrip('/')}/"])
    if r.returncode != 0:
        sys.exit(f"rsync failed ({r.returncode}) -- nothing pruned")
    print("  rsync reported success")

    # rsync exiting 0 is not proof the bytes are readable at the far end.
    # Re-hash there and compare against what the index recorded.
    con = db()
    want = {n: h for n, h in con.execute("SELECT name, sha256 FROM archives")}
    print(f"  verifying {len(want)} archive checksum(s) on {host}")
    listed = run(["ssh", "-o", "BatchMode=yes", host,
                  f"cd {shlex.quote(remote_dir)} && sha256sum *.tar.zst 2>/dev/null"],
                 capture_output=True, text=True)
    got = {}
    for line in listed.stdout.splitlines():
        h, _, fname = line.partition("  ")
        got[fname.strip().removesuffix(".tar.zst")] = h.strip()

    bad = [n for n, h in want.items() if got.get(n) != h]
    missing = [n for n in want if n not in got]
    if bad or missing:
        print(f"  FAIL: {len(bad)} checksum mismatch, {len(missing)} missing on {host}")
        for n in (bad + missing)[:5]:
            print(f"    {n}")
        sys.exit("NOT pruning local copies")
    print(f"  all {len(want)} archives verified byte-identical on {host}")

    if not a.prune_local:
        print("  local copies kept (pass --prune-local to free the disk)")
        return
    freed = sum(f.stat().st_size for f in DEST.glob("*.tar.zst"))
    for f in DEST.glob("*.tar.zst"):
        f.unlink()
    print(f"  pruned local archives, freed {freed/1024**3:.1f} GiB")
    # The index and manifests STAY. They are a few MB and they are the only
    # thing that can answer "which archive holds this file?" without pulling
    # archives back. Losing them turns the remote copy into an opaque pile.
    print("  index and manifests kept locally on purpose -- they are the map")


def cmd_status(a):
    con = db()
    rows = con.execute(
        "SELECT source, count(*), sum(bytes), sum(file_count) FROM archives GROUP BY source"
    ).fetchall()
    if not rows:
        print("nothing archived yet")
        return
    print(f"{'source':14}{'archives':>10}{'size':>12}{'files':>12}")
    for s, n, b, fc in rows:
        print(f"{s:14}{n:>10}{b/1024**3:>10.2f}GiB{fc:>12,}")
    idx = (DEST / "index.sqlite").stat().st_size
    print(f"\nindex: {idx/1024**2:.1f} MiB -- keep this OUT of cold storage.")
    print("It is what turns a Glacier bucket into something you can search.")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("plan", help="show the chunk plan without archiving")
    p.add_argument("--source", choices=sorted(SOURCES), required=True)
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(fn=cmd_plan)

    p = sub.add_parser("archive", help="create or update archives")
    p.add_argument("--source", choices=sorted(SOURCES), required=True)
    p.add_argument("--dry-run", action="store_true")
    p.set_defaults(fn=cmd_archive)

    p = sub.add_parser("find", help="which archive holds a path")
    p.add_argument("pattern")
    p.add_argument("--limit", type=int, default=25)
    p.set_defaults(fn=cmd_find)

    p = sub.add_parser("verify", help="check an archive against the index")
    p.add_argument("name")
    p.set_defaults(fn=cmd_verify)

    p = sub.add_parser("push", help="copy archives to another host and verify there")
    p.add_argument("--dest", required=True, help="host:/path")
    p.add_argument("--prune-local", action="store_true",
                   help="delete local .tar.zst AFTER remote checksums verify")
    p.set_defaults(fn=cmd_push)

    p = sub.add_parser("status", help="what is archived")
    p.set_defaults(fn=cmd_status)

    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()

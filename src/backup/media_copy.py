#!/usr/bin/env python3
"""Nightly copies of files that exist on one server only.

    --job media      on freddy: photos, ebooks and audiobooks from sullivan
    --job nextcloud  on sullivan: Nextcloud's files from freddy

Plain files, not archives: to restore, copy them back. Movies, shows and music
are not covered; they can be downloaded again and don't fit.

    media_copy.py run [--dry-run] [--allow-changes NAME]
    media_copy.py verify [--only NAME]
    media_copy.py prepare
    media_copy.py --job nextcloud run

The server that keeps the copy PULLS. On the other one the files are read
through a throwaway container that mounts one folder read-only, because some
are readable by their owner alone. The container runs that server's own rsync,
so there is no image to build or pull at night.

A file that changes or disappears at the source is moved to the job's history
folder, below <time of the run>/<name>/, and kept for KEEP_DAYS.

Before anything is written, every folder is compared in a dry run. If one is
missing, empty, or would lose or replace too many files, or the disk would get
too full, the whole run stops and nothing changes in ANY of them.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import random
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, replace
from pathlib import Path

IMAGE = "alpine:latest"
KEEP_DAYS = 90
MIN_FREE_GB = int(os.environ.get("MEDIA_COPY_MIN_FREE_GB", "50"))
# Losing or replacing more than this share of a copy in one night looks like an
# accident at the source, not like housekeeping. Small folders get the floor.
MAX_CHANGED = 0.10
CHANGED_FLOOR = 25
MAX_AGE_HOURS = 36
STAMP = "%Y%m%dT%H%M%SZ"


@dataclass(frozen=True)
class Source:
    name: str
    path: str  # on the job's host
    dest: str  # below the job's dest
    exclude: tuple[str, ...] = ()


@dataclass(frozen=True)
class Job:
    name: str
    host: str  # where the files are
    runs_on: str  # where the copy is
    dest: Path
    history: str  # below dest
    state: Path
    sources: tuple[Source, ...]
    private: bool = False  # only the user who runs the job may read the copy


JOBS = {
    # /mnt/1tb also holds everything else on freddy's data disk. Only the
    # sources' folders and the history are ever written.
    "media": Job("media", "sullivan", "freddy", Path("/mnt/1tb"), "media-history",
                 Path.home() / ".local/state/media-copy", (
        Source("audiobooks", "/mnt/media/books/audiobooks", "audiobooks"),
        Source("ebooks", "/mnt/media/ebooks", "ebooks"),
        Source("photos", "/mnt/media/photos/originals", "photos/originals"),
        # Immich makes the first two again by itself, and its database is in
        # oryx's nightly backup.
        Source("immich", "/mnt/media/photos/immich", "photos/immich",
               ("/thumbs/", "/encoded-video/", "/backups/")),
    )),
    # On the system disk: everything below /mnt/media is on the Samba share.
    "nextcloud": Job("nextcloud", "freddy", "sullivan", Path.home() / "backups/nextcloud", "history",
                     Path.home() / ".local/state/nextcloud-copy", (
        # games is a 102 GB Clone Hero library that can be downloaded again.
        # Nextcloud makes the previews again by itself.
        Source("nextcloud", "/mnt/1tb/nextcloud/data", "files",
               ("/jordan/files/games/", "/jordan/files_versions/games/",
                "/appdata_*/preview/", "/*/cache/", "/*/uploads/", "/nextcloud.log*")),
    ), private=True),
}
job = JOBS["media"]  # main() sets it


class Stop(Exception):
    """The run must not go on."""


def container(src: Source, *command: str, options: tuple[str, ...] = ()) -> str:
    """A command for the source host's shell that sees src.path, read-only, at /src."""
    # --mount, not -v: with -v Docker CREATES a missing folder, and an empty
    # source is the last thing a mirror should be handed.
    return shlex.join([
        "docker", "run", "--rm", "-i", "--network", "none", "--read-only",
        "--cap-drop", "ALL", "--cap-add", "DAC_READ_SEARCH",
        *options, "--mount", f"type=bind,src={src.path},dst=/src,readonly",
        IMAGE, *command])


def ssh(command: str, data: bytes = b"") -> bytes:
    p = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", job.host, command],
                       input=data, capture_output=True)
    if p.returncode:
        raise Stop(f"{job.host}: {p.stderr.decode(errors='replace').strip()[-400:]}")
    return p.stdout


def rsync(src: Source, *options: str) -> str:
    """Run rsync from the source into the copy and return its output."""
    # The host's own /usr supplies rsync. Calling the loader by its path lets
    # an Ubuntu program run in the Alpine image.
    server = container(src, "/usr/lib/x86_64-linux-gnu/ld-linux-x86-64.so.2", "/usr/bin/rsync",
                       options=("--mount", "type=bind,src=/usr,dst=/usr,readonly"))
    cmd = ["rsync", "-rltO", "--chmod=" + ("D700,F600" if job.private else "D775,F664"), "--delete-delay", "--no-h", "--stats",
           "--out-format=%i|%l|%n",
           "-e", "ssh -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=30",
           f"--rsync-path={server}", *(f"--exclude={e}" for e in src.exclude), *options,
           f"{job.host}:/src/", f"{job.dest / src.dest}/"]
    p = subprocess.run(cmd, capture_output=True, text=True, errors="surrogateescape",
                       env={**os.environ, "LC_ALL": "C"})
    # 24: a file went away at the source while rsync ran. The next night sees it.
    if p.returncode not in (0, 24):
        hint = " -- run `media_copy.py prepare`" if "Permission denied" in p.stderr else ""
        raise Stop(f"{src.name}: rsync exited {p.returncode}{hint}\n{p.stderr.strip()[-600:]}")
    return p.stdout


@dataclass
class Plan:
    source_files: int
    new: list[str]
    replaced: list[str]
    deleted: list[str]
    deleted_folders: int
    damaged: list[str]  # same size and time on both sides, other content
    incoming: int  # bytes


def unescape(name: str) -> str:
    """rsync prints the bytes it finds unusual in a name as \\#ooo."""
    raw = re.sub(rb"\\#([0-7]{3})", lambda m: bytes([int(m[1], 8)]), os.fsencode(name))
    return os.fsdecode(raw)


def parse(output: str) -> Plan:
    found = re.search(r"^Number of files: .*\breg: ([\d,]+)", output, re.M)
    plan = Plan(int(found[1].replace(",", "")) if found else 0, [], [], [], 0, [], 0)
    for line in output.splitlines():
        flags, _, rest = line.partition("|")
        size, _, name = rest.partition("|")
        name = unescape(name)
        if flags.startswith("*deleting"):
            if name.endswith("/"):
                plan.deleted_folders += 1
            else:
                plan.deleted.append(name)
        elif flags.startswith(">f"):
            plan.incoming += int(size)
            if flags[2] == "+":
                plan.new.append(name)
            elif flags[2:5] == "c..":
                plan.damaged.append(name)
            else:
                plan.replaced.append(name)
    return plan


def count_files(folder: Path) -> int:
    return sum(len(files) for _, _, files in os.walk(folder))


def check(src: Source, plan: Plan, have: int, allowed: bool) -> None:
    if plan.source_files == 0:
        raise Stop(f"{src.name}: {src.path} is EMPTY on {job.host}")
    lost = len(plan.replaced) + len(plan.deleted)
    limit = max(CHANGED_FLOOR, int(have * MAX_CHANGED))
    if lost > limit and not allowed:
        raise Stop(f"{src.name}: {len(plan.deleted)} files would be deleted and {len(plan.replaced)} "
                   f"replaced, of {have} (limit {limit}). If that is right: "
                   f"media_copy.py --job {job.name} run --allow-changes {src.name}")


def cmd_run(a) -> None:
    started = dt.datetime.now(dt.timezone.utc)
    plans = {}
    for src in job.sources:
        folder = job.dest / src.dest
        plan = parse(rsync(src, "--dry-run"))
        have = count_files(folder)
        print(f"{src.name}: {plan.source_files} files on {job.host}, {have} here; {len(plan.new)} new, "
              f"{len(plan.replaced)} changed, {len(plan.deleted)} deleted, {plan.incoming / 1e9:.2f} GB to copy")
        check(src, plan, have, src.name in a.allow_changes)
        plans[src.name] = plan
    free = shutil.disk_usage(job.dest).free - sum(p.incoming for p in plans.values())
    if free < MIN_FREE_GB * 1e9:
        raise Stop(f"{job.dest} would have {free / 1e9:.0f} GB free, less than {MIN_FREE_GB} GB")
    if a.dry_run:
        print("dry run: nothing was changed")
        return

    for src in job.sources:
        (job.dest / src.dest).mkdir(parents=True, exist_ok=True)
        old = job.dest / job.history / started.strftime(STAMP) / src.name
        # The dry run allowed this many; more means the source changed since.
        # rsync counts folders here too.
        plan = plans[src.name]
        limit = len(plan.deleted) + plan.deleted_folders + CHANGED_FLOOR
        rsync(src, "--backup", f"--backup-dir={old}", f"--max-delete={limit}", "--timeout=900")
        print(f"{src.name}: copied")
    (job.state / "last-success").write_text(started.strftime(STAMP))
    prune(started)


def prune(now: dt.datetime) -> None:
    """Drop history older than KEEP_DAYS. Only folders named by a run count."""
    for folder in sorted((job.dest / job.history).glob("*")):
        try:
            made = dt.datetime.strptime(folder.name, STAMP).replace(tzinfo=dt.timezone.utc)
        except ValueError:
            continue
        if now - made > dt.timedelta(days=KEEP_DAYS) and not folder.is_symlink():
            print(f"removing history of {folder.name} ({count_files(folder)} files)")
            shutil.rmtree(folder)


def on_source(src: Source, names: list[str], *command: str) -> list[str]:
    """Run `command FILE...` on the source host and return the first word per file."""
    data = b"".join(os.fsencode("./" + n) + b"\0" for n in names)
    out = ssh(container(src, "/bin/sh", "-c", f"cd /src && xargs -0 {shlex.join(command)}"), data)
    # sha256sum puts a backslash before the hash when the name needs escaping.
    words = [line.split()[0].decode().lstrip("\\") for line in out.splitlines()]
    if len(words) != len(names):
        raise Stop(f"{src.name}: asked {job.host} about {len(names)} files, got {len(words)} answers")
    return words


def sha256(path: Path) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def verify(src: Source, last: float, samples: int) -> list[str]:
    """What is wrong with one copy. Compares every file's content."""
    bad = []
    plan = parse(rsync(src, "--dry-run", "--checksum"))
    if plan.source_files == 0:
        return [f"{src.path} is EMPTY on {job.host}"]
    bad += [f"DAMAGED on one side (same size and time, other content): {n}" for n in plan.damaged]
    # New and changed files are fine if they arrived after the last run.
    waiting = plan.new + plan.replaced
    if waiting:
        changed = on_source(src, waiting, "stat", "-c", "%Z")
        bad += [f"not copied, though it was there at the last run: {n}"
                for n, t in zip(waiting, changed) if int(t) < last]

    # The restore: copy a few files out, as one would after a loss, and compare
    # them with the originals.
    folder = job.dest / src.dest
    skip = set(plan.deleted) | set(waiting) | set(plan.damaged)
    names = sorted(str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file())
    names = [n for n in names if n not in skip]
    chosen = random.sample(names, min(samples, len(names)))
    if not chosen:
        return bad + ["there is nothing to restore"]
    wanted = on_source(src, chosen, "sha256sum")
    with tempfile.TemporaryDirectory(prefix="media-restore.", dir=job.dest) as tmp:
        for n, (name, sha) in enumerate(zip(chosen, wanted)):
            restored = Path(shutil.copy2(folder / name, Path(tmp) / str(n)))
            if sha256(restored) != sha:
                bad.append(f"restored file differs from the original: {name}")
            else:
                print(f"  restored {name}")
    print(f"  {plan.source_files} files compared by checksum, {len(waiting)} waiting for the next run, "
          f"{len(plan.deleted)} deleted on {job.host} since")
    return bad


def cmd_verify(a) -> None:
    try:
        last = dt.datetime.strptime((job.state / "last-success").read_text(), STAMP)
    except FileNotFoundError:
        raise Stop("the copy has never succeeded") from None
    last = last.replace(tzinfo=dt.timezone.utc).timestamp()
    failed = 0
    if (age := (time.time() - last) / 3600) > MAX_AGE_HOURS:
        print(f"[FAIL] the last successful copy is {age:.0f}h old")
        failed += 1
    for src in job.sources:
        if a.only and src.name != a.only:
            continue
        print(f"{src.name}:")
        bad = verify(src, last, a.samples)
        for line in bad[:20]:
            print(f"  [FAIL] {line}")
        failed += len(bad)
    if failed:
        raise Stop(f"RESTORE TEST FAILED: {failed} problem(s)")
    print("RESTORE TEST PASSED")


def cmd_prepare(a) -> None:
    """Once: open folders to the group that only their owner, `actions`, can use."""
    if job.private:
        raise Stop(f"the {job.name} copy needs no preparation")
    for src in job.sources:
        folder = job.dest / src.dest
        if folder.is_dir():
            subprocess.run(["docker", "run", "--rm", "--network", "none",
                            "--mount", f"type=bind,src={folder},dst=/d",
                            IMAGE, "chmod", "-R", "g+rwX", "/d"], check=True)
        folder.mkdir(parents=True, exist_ok=True)
        closed = [d for d, _, _ in os.walk(folder, onerror=lambda e: print(f"  {e}"))
                  if not os.access(d, os.R_OK | os.W_OK | os.X_OK)]
        print(f"{src.name}: {count_files(folder)} files, {len(closed)} folders still closed")
        if closed:
            raise Stop(f"{closed[0]} is not writable for this user")


def main() -> None:
    global job
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--job", choices=sorted(JOBS), default="media")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run", help="copy what is new, keep what changed")
    p.add_argument("--dry-run", action="store_true", help="compare only")
    p.add_argument("--allow-changes", action="append", metavar="NAME", default=[],
                   help="accept many deletions or changes in this folder, once")
    p.set_defaults(fn=cmd_run)
    p = sub.add_parser("verify", help="compare checksums on both sides and restore a few files")
    p.add_argument("--only", metavar="NAME")
    p.add_argument("--samples", type=int, default=3, help="files to restore per folder")
    p.set_defaults(fn=cmd_verify)
    p = sub.add_parser("prepare", help="media only, once, before the first run: open the existing copies")
    p.set_defaults(fn=cmd_prepare)
    a = ap.parse_args()

    sys.stdout.reconfigure(line_buffering=True, errors="surrogateescape")
    job = JOBS[a.job]
    names = [s.name for s in job.sources]
    for name in [*getattr(a, "allow_changes", []), *filter(None, [getattr(a, "only", None)])]:
        if name not in names:
            ap.error(f"{name} is not in the {job.name} job, which has: {', '.join(names)}")
    if "MEDIA_COPY_DEST" in os.environ:  # tests
        job = replace(job, dest=Path(os.environ["MEDIA_COPY_DEST"]), state=Path(os.environ["MEDIA_COPY_STATE"]))
    elif socket.gethostname().split(".")[0] != job.runs_on:
        sys.exit(f"the {job.name} job runs on {job.runs_on}")
    elif job.name == "media" and not os.path.ismount(job.dest):
        sys.exit(f"{job.dest} is not mounted")
    if job.private:
        job.dest.mkdir(parents=True, exist_ok=True)
        job.dest.chmod(0o700)  # covers everything below, the history too
    job.state.mkdir(parents=True, exist_ok=True)
    with open(job.state / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # copy and test never overlap
        try:
            a.fn(a)
        except Stop as e:
            sys.exit(f"STOPPED: {e}")


if __name__ == "__main__":
    main()

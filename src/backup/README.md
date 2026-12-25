# Backups

## freddy, the backup host

Since 2026-12 the jobs run on **freddy** (they ran on oryx until it was wiped).
Every night freddy archives its own databases, sullivan's and oryx's, then copies the
archives to S3, and copies the photos, ebooks and audiobooks from sullivan.

| when | unit | what |
|---|---|---|
| 03:20 | `backup-freddy-tier1` | freddy's databases and config, read locally |
| 04:10 | `backup-sullivan-tier1` | sullivan's, over ssh |
| 04:50 | `backup-oryx-tier1` | oryx's: Immich, Parlour and Emby, over ssh |
| 05:45 | `offsite-s3` | uploads `~/backups` to S3 |
| 06:30 | `copy-media` | photos, Immich uploads, ebooks and audiobooks, over ssh, into `/mnt/1tb` |
| Sun | `verify-*` | restore rehearsals |
| off | `archive-tier2` | photos, Immich uploads and Nextcloud files as archives in `~/backups/tier2` |

`archive-tier2` is off since 2026-12-25. It would put about 50 GB on freddy's
system disk, which had 39 GB free, and it does not check. `install.sh` installs
it but never enables it. It comes back with S3, on a disk with room.

sullivan runs one pair of its own (times in UTC):

| when | unit | what |
|---|---|---|
| 07:15 | `copy-nextcloud` | Nextcloud's files from freddy, into `~/backups/nextcloud` on sullivan |
| Sun | `verify-nextcloud` | checksum and restore test |

**freddy's own archives sit beside the data they protect until they reach S3.**
A dead disk takes both, so for freddy the S3 copy is the backup. Its key can
add objects but not delete them, and the bucket keeps replaced versions, so a
compromised freddy cannot erase what is already there.

Set up S3 once:

1. In AWS CloudShell, as an administrator: `bash offsite-s3-setup.sh BUCKET`
   (paste the file in). It makes the bucket and the upload-only user.
2. There, `aws iam create-access-key --user-name freddy-offsite`.
3. On freddy: `aws configure --profile offsite`, then put `S3_BUCKET=BUCKET` in
   `~/.config/homelab/offsite-s3.env`.
4. `./offsite-s3.sh --dry-run`, then `systemctl --user start offsite-s3`.

Until step 3 the unit is skipped, not failed. The archives hold the hosts'
`.env` files, so whoever can read the bucket can read those secrets.

To restore, use an administrator's credentials: freddy's key cannot download.
`tier1/` opens at once; `tier2/archives/` needs a Deep Archive retrieval first
(up to 12 hours, 48 for bulk). `tier2/index/` says which archive to ask for.

## Photos, ebooks and audiobooks

> **`/mnt/1tb/audiobooks`, `/mnt/1tb/ebooks`, `/mnt/1tb/photos` and
> `/mnt/1tb/media-history` ARE the backup. They look like leftovers from before
> the library moved to sullivan. Never clean them up.**

| on sullivan | copy on freddy |
|---|---|
| `/mnt/media/books/audiobooks` | `/mnt/1tb/audiobooks` |
| `/mnt/media/ebooks` | `/mnt/1tb/ebooks` |
| `/mnt/media/photos/originals` | `/mnt/1tb/photos/originals` |
| `/mnt/media/photos/immich` (phone uploads) | `/mnt/1tb/photos/immich` |

```bash
./media_copy.py prepare           # once, before the first run
./media_copy.py run --dry-run     # compare, change nothing
./media_copy.py verify            # checksums on both sides, and restore a few files
```

The copies are plain files: to restore, copy them back and give them to
`actions`. A file that changed or was deleted on sullivan moves to
`/mnt/1tb/media-history/<time of the run>/` and stays for 90 days.

**freddy pulls**, so nothing that sullivan runs by itself writes to its backup.
That stops accidents, not a break-in: freddy and sullivan can each log in to the
other as `jordan`, so whoever takes over that user on one of them can reach the
copy on the other. Only a copy neither can delete, like S3, covers that. Some books are
readable by their owner alone, so sullivan reads them in a throwaway container
that mounts one folder read-only.

**It stops before changing anything**, in all four folders, when one of them:

- is missing or empty on sullivan;
- would lose or replace more than 10% of its files (at least 25) in one night;
- or when `/mnt/1tb` would have less than 50 GB free.

After a clean-up that really was that large, look at what `run --dry-run` says
and accept it once: `./media_copy.py run --allow-changes audiobooks`.

**`verify`** runs on Sundays. It compares every file's checksum, so it also
finds a file that went bad on either disk while its size and date stayed the
same. The nightly run cannot see that.

### Nextcloud's files

The same script and rules, the other way round: sullivan pulls from freddy.

```bash
./media_copy.py --job nextcloud run --dry-run     # on sullivan, as jordan
```

The copy is in `~jordan/backups/nextcloud/files`, about 8 GB, and replaced or
deleted files are in `history` beside it. It is on sullivan's system disk, not
under `/mnt/media`, because that is the Samba share, and only `jordan` and root
can read it. Left out: Jordan's `games` folder (102 GB, can be downloaded
again), and the previews, caches, unfinished uploads and logs.

To restore, copy the files into Nextcloud's data folder on freddy, give them to
user and group 33, and run `occ files:scan --all`. The database is in freddy's
tier 1 archive.

### Preparing the copies on freddy

`prepare` gives freddy's `actions` group access to the folders that only their
owner could open. It changes no file contents and nothing on sullivan.

## What exists

| script | what it does |
|---|---|
| `backup-freddy-tier1.sh` | Nightly snapshot of freddy's irreplaceable databases and config. Pull model — runs on the backup host, reaches into freddy. |
| `verify-freddy-tier1.sh` | Restore rehearsal. Restores an archive into throwaway containers and asserts real, named content comes back. |

```bash
./backup-freddy-tier1.sh                  # nightly job
./backup-freddy-tier1.sh --dry-run        # stage everything, archive nothing
./verify-freddy-tier1.sh                  # rehearse the newest archive
./verify-freddy-tier1.sh path/to/x.tar.zst
```

Defaults: `BACKUP_DEST=~/backups/freddy`, `BACKUP_HOST=freddy`, `BACKUP_KEEP=14`.
First archive: 34 MB compressed from ~82 MB staged. Since LifeOS joined
(2026-09-24): ~300 MB from ~350 MB, nearly all of it LifeOS's uploads, which
are PNG/WebP and do not compress further.

## Why these files and not others

Tier 1 is the ~350 MB that costs the most **per byte** to lose. It is explicitly
**not** full protection for freddy:

| tier | what | size | covered |
|---|---|---|---|
| 1 | databases + config + curated metadata + LifeOS uploads | ~350 MB | **yes** |
| 2 | photo originals, Immich uploads | ~46 GB | by `copy-media`, above |
| 2 | Nextcloud files | ~8 GB without games | by `copy-nextcloud`, above |
| 3 | audiobook/ebook library | ~110 GB | by `copy-media`, above |

## Design decisions worth keeping

**Pull, not push.** The backup host reaches into freddy, so nothing running on
freddy can reach back and delete its own history. That is the half of "backup"
that ransomware actually tests.

**SQLite goes through the online backup API, never a file copy.** Every SQLite
database here is in WAL mode — `kuma.db-wal` and friends are on disk. A plain
copy of the `.db` silently drops every write still sitting in the write-ahead
log. `sqlite3 ".backup"` takes a read lock and produces a consistent file while
the application keeps running.

**`--entrypoint sh` on the SQLite helper is load-bearing.** The helper image is
`louislam/uptime-kuma` (chosen because it is already on freddy and ships
sqlite3, so the 03:00 job does not depend on a registry). Its entrypoint starts
the uptime-kuma server, which greets stdout with `==> Performing startup jobs`.
Without the override those bytes land at offset 0 of every artifact — a corrupt
database that still weighs about the right amount.

**Content checks, not exit codes.** Every producer writes to `.part` and is
promoted only after passing a magic-byte check. A failed source aborts the whole
archive rather than shipping a partial one, because an incomplete archive that
looks successful is worse than no archive.

**The manifest is built outside the staging directory.** Redirecting into
`$STAGE/MANIFEST.txt` creates the file empty *before* `sha256sum ./*` runs, so
the manifest records its own checksum as the empty file's and every archive
reports itself corrupt. Caught by the rehearsal on the first run.

**The rehearsal asserts positive capability.** `PRAGMA integrity_check` proves
the file is sound; it does not prove it is the *right* file — a pristine empty
database passes it. So every check demands named content: 190 library items,
Kayla's `mediaProgresses` rows, `reconciled_torrents`, `oc_filecache` rows.
Checks phrased as prohibitions are passed trivially by empty data, which is
how a hollow backup earns a green tick for months.

**Postgres dumps restore into the major version they came from.** nextcloud
runs 16, and `pg_restore` refuses a dump from a newer `pg_dump`, so the
throwaway runs 16 too. LifeOS runs 17 and needs its own when its checks come
back (below).

**The rehearsal pulls its own image, and says why when it can't.** Docker Hub
answers a stored login that has expired with `401 Unauthorized` and does not
fall back to an anonymous pull. oryx's login had lapsed by 2026-10-11, and the
rehearsals of 10-11 and 10-18 lost their postgres restores to it while
reporting only "throwaway … never came up", because `docker run`'s own error
went to `/dev/null`. The rehearsal now pulls with the stored login, then
anonymously (these images are public), then falls back to a copy already on
the host, and prints Docker's error at each step. `journalctl -u
docker.service` around the run shows what the daemon saw.

**LifeOS is best-effort (2026-10-20).** It is in development and Kayla stays on
Notion until it is ready, so nothing relies on its data yet. Its dump and
uploads are still taken nightly, but through `best_effort`: a failure is
reported and the archive goes ahead without them, because a development change
(the 2026-10-09 container rename) withheld every freddy archive for a week.
The rehearsal no longer restores LifeOS. When LifeOS becomes the household's
record, switch both sources back to `run` and bring back its checks from git
history: imported records, attachments, and every attachment's file in the
uploads tar, so the pages' images come back rather than rows pointing at
nothing.

**The newest archive must also be recent.** When the rehearsal picks the
archive itself, it fails if that archive is older than 36 hours
(`VERIFY_MAX_AGE_HOURS`). See the next section for why.

## The source list must follow the stack

On 2026-09-23 authentik (freddy#16) and `photoprism-postgres` (freddy#15) were
removed from freddy. This script still dumped both, so every nightly run failed
on a container that no longer existed, and because one failed source withholds
the whole archive, **freddy had no new backup for two nights** — from
2026-09-22 07:21 to 2026-09-24 08:02 UTC. Nothing said so: the unit sat in
`failed`, the timer read "active (waiting)", and a status check that looked at
the timers called them armed. Meanwhile LifeOS moved onto freddy and was in no
backup at all.

Two things would have caught it, and both are now true:

- the rehearsal checks the age of the newest archive, so a job that keeps
  failing cannot keep earning a green rehearsal on its last success;
- the rule: **a change that removes a service from a host removes its sources
  here in the same change, and a change that adds a stateful service adds
  them.** Fail-closed is right, but it means a stale source list takes down the
  whole host's backup, not just the missing piece.

**Assertions must be true of the real system.** The first rehearsal failed on
`authentik applications >= 1`. Live authentik has zero applications configured,
so the backup was faithful and the *check* was wrong. It asserts flows now. A
check that lies about the archive is worse than no check.

## Two outages this work uncovered

### PhotoPrism has been down since roughly 2026-08-25

**Replaced by Immich in December 2026.** Kept for the lesson.

**Resolved 2026-09-23 (freddy#15).** The password diagnosis below was a red
herring: this PhotoPrism build supports only SQLite and MariaDB
(`sql: unknown driver "postgres"`), so it never tried to connect at all. It
runs on the SQLite index now, `photoprism-postgres` is gone, and the backup
captures `index.db` alone. Kept for the record:

`docker ps` reports it **healthy**. It is not. It has been sitting in
`config: waiting for the database to become available` continuously.

- It is configured for postgres (`PHOTOPRISM_DATABASE_DRIVER=postgres`).
- `photoprism-postgres` has **zero tables** and has never been written to.
- Password authentication fails over TCP even though `POSTGRES_PASSWORD` in the
  postgres container matches what PhotoPrism is configured with — `POSTGRES_PASSWORD`
  only applies when the data directory is **first initialised**, so changing it
  later in compose does nothing to the already-initialised volume.
- The real index is the SQLite left behind at the migration: `index.db`,
  **11,290 photos**, frozen at 2026-08-25.

The one-line fix is `ALTER USER photoprism WITH PASSWORD '…'` over the unix
socket, then restart. **Do not run it blind.** PhotoPrism would then connect to
an empty postgres and adopt it as truth, and the 11,290-photo index with its
albums, labels and faces stays stranded in SQLite. Decide the migration first;
back up before either way. This script already captures both stores for exactly
that reason.

### Duplicati on sullivan is crashing, not backing up

Configured `/home/jordan` → `/mnt/media/backup`. It crash-loops at startup on
`EncryptedFieldHelper.Decrypt` — it cannot decrypt its own settings database,
so it never gets as far as running a job. Container state reads `unhealthy`,
which is easy to scroll past. A backup tool that looks present and does nothing
is worse than an empty slot, because it stops anyone asking the question.

## Install

```bash
./systemd/install.sh                       # copies every unit, reloads, enables the timers
systemctl --user list-units --failed       # the health check -- NOT list-timers
journalctl --user -u backup-freddy-tier1 -n 50
```

`install.sh` looks at the host's name: freddy gets the units beside it, sullivan
those in `systemd/sullivan/`, and any other host none. Each needs the webhook
file below, and lingering (`sudo loginctl enable-linger jordan`), or its timers
only run while someone is logged in.

The units are copies in `~/.config/systemd/user`, so a change merged here
reaches systemd only when `install.sh` runs again.

## Alerts

Every backup and rehearsal unit has `OnFailure=notify-failure@%n.service`,
which posts the failed unit and its last log lines to Discord through the
webhook in `~/.config/homelab/discord-webhook` (one line, mode 600; the same
file Uptime-Kuma's notification is provisioned from). `notify-failure.sh
--test` sends a test message.

This exists because a failed unit alerts no one by itself: freddy's nightly
backup failed two nights running (2026-09-23/24) while its timer read `active
(waiting)`. The alert path fails loudly too -- no webhook file, or Discord not
answering 204, exits non-zero with "alerts NOBODY" / "NOT delivered", which
leaves the notify unit itself in `--failed`.

Verified 2026-09-25: test message delivered; a drill unit that failed on
purpose delivered its alert through `OnFailure=`; a missing and a rejected
webhook both exit 1.

Units live in `systemd/`. The timer runs 03:20 daily with a randomised delay;
the rehearsal runs weekly, because a backup nobody has restored is a hypothesis.

**The units run the scripts straight out of `~/github/scripts`**, so the
nightly job runs whatever branch that checkout is on. Keep it on `main` and
develop in a worktree (`git worktree add ../scripts-wt -b my-branch`); on
2026-09-24 it was found sitting on an already-merged feature branch.

## sullivan

`backup-sullivan-tier1.sh` / `verify-sullivan-tier1.sh`, same engine (`lib.sh`).
First archive 290 MB; rehearsal 27 assertions, 0 failures.

Sullivan's volumes are dominated by **cache** that regenerates itself. What
actually hurts is small and buried inside those volumes:

- `radarr/sonarr/lidarr.db` — indexers, quality profiles, custom formats and
  the library index. Months of tuning. (187 movies, 97 series, 72 artists.)
- `prowlarr.db` + `Definitions/` — every indexer and its credentials.
- **`qBittorrent/BT_backup`** — 238 `.fastresume` files. Without them a
  restore re-checks 18 TB against the array before seeding resumes.
- compose + `.env` from `/home/jordan/sullivan` and `/home/actions/sullivan`.
  A backup of every database and none of these restores a pile of data nobody
  can start.

18 TB of media is **not** covered and is not meant to be. It is re-acquirable.

### Plex needs Plex's own SQLite

Plex and Dispatcharr were retired on 2026-12-24. Only archives from before then
hold their data.

Stock `sqlite3` cannot run `PRAGMA integrity_check` on Plex's database — it
registers a custom FTS tokenizer (`collating`) in its own build, so an
ordinary SQLite reports `unknown tokenizer: collating`. The page-level
`.backup` is still faithful (it copies pages and never parses the schema) and
the row counts still prove real content, but **restoring it needs the
`Plex SQLite` binary from inside the Plex container**, not `sqlite3`.

### The bug that found: a verifier that failed silently

That tokenizer error aborted the rehearsal under `set -e` — and the script
**exited 0 with no verdict**, having skipped every remaining check. A caller,
or a systemd timer, reads that as success. It is the exact hollow green tick
this tool exists to prevent, in the tool itself.

Both verifiers now set `VERDICT_REACHED` only at the summary; the EXIT trap
fails loudly if the script ends before it. Every probe carries `|| true` so a
database that cannot be opened is *reported*, not fatal.

### Assertions must be true of the real system — three times over

The rehearsals rejected three assertions that were simply false:

| assertion | reality |
|---|---|
| `authentik applications >= 1` | zero applications configured |
| `mealie recipes >= 1` | 1 user, zero recipes — installed, unused |
| `grocy products >= 1` | completely empty — installed, unused |

Each time the backup was faithful and the *check* was wrong. A check that lies
about the archive is worse than no check, so each was lowered to something
true and meaningful. Raise them if those services ever get used.

## A third dead service: wiki.js

Same root cause as PhotoPrism, on a different machine. `wiki` crash-loops with
`Database Connection Error: 28P01` — PostgreSQL's `invalid_password`. Its
database has **zero tables**, so wiki.js has never successfully initialised.

`POSTGRES_PASSWORD` applies only at first `initdb`. Changing it in compose
later does nothing to an already-initialised volume, and the app is then
locked out of its own database forever.

Unlike PhotoPrism this one is safe to fix — there is no data to strand:

```bash
docker exec wiki-postgres psql -U wikijs -c "ALTER USER wikijs WITH PASSWORD '<compose value>';"
docker restart wiki
```

**Check every other service sharing this pattern before assuming two is all
there are.** authentik and nextcloud are fine (they dump real data), but the
failure is silent by construction: the app retries forever, the database
container reports healthy, and nothing alerts.

## Tier 2 — archival backup for cold storage

`tier2.py` — chunked `tar.zst` with a searchable content index, sized for
Glacier Deep Archive.

```bash
tier2.py plan    --source photos      # chunk plan, nothing written
tier2.py archive --source nextcloud   # create/update archives
tier2.py find    IMG_4471             # WHICH archive holds it
tier2.py verify  photos-2023-06       # sha256 + extract + count
tier2.py status
```

### Archives, not files

Syncing individual files to Glacier costs far more than the storage does.
Glacier bills **40 KB of metadata per archived object** (8 KB at Standard
rates, 32 KB at Deep Archive rates):

| | 186,587 objects | ~79 archives |
|---|---:|---:|
| One-time PUT | $11.20 | $0.02 |
| Metadata overhead | **7.1 GB/mo** | ~0 |
| Full restore (Bulk) | $5.92 | $0.80 |

### Two exclusions worth more than the tool

Measuring the sources before archiving cut tier 2 from 158 GB to ~51 GB:

- **`jordan/files/games` — 101.8 GB**, a Clone Hero library of 43,655
  community chart files. 88% of all Nextcloud bytes, and re-downloadable.
- **`appdata_*` — 5.3 GB** of Nextcloud previews that regenerate on demand.

Nextcloud went from 114.7 GiB to **7.7 GiB**. At Deep Archive rates
(Canada Central, $0.0018/GB/mo) the whole of tier 2 is about **$0.09/month**.

At that scale, do not optimise the storage class. Deep Archive is $3.41/yr
and Flexible Retrieval is $7.68/yr — $4 a year buys retrieval in minutes
instead of 12 hours.

### The index is the point

Once data is in tarballs in cold storage, "which archive holds IMG_4471?"
is unanswerable without retrieving things, and a Deep Archive retrieval takes
12 hours. Every archive gets a manifest; the manifests feed a local SQLite
index that answers it instantly. **Keep that index out of cold storage.**

Manifests are generated **from the finished archive** (`tar -t`), never from
a separate walk of the source. A manifest built by listing the source can
disagree with what actually got archived; one built from the archive cannot.

### Bugs the first real run caught

- **`find` predicates spliced into `du`.** `du -b -d 3 . ! -name appdata_*`
  is not valid — busybox `du` takes them as paths, matches nothing, and
  prints nothing. The result was a silent empty plan, not an error.
- **Excluded data came back as a phantom chunk.** Loose files were computed
  as `size(parent) − sum(included children)`, so excluding `appdata_*`
  reappeared as a 5.3 GB "root" chunk that would have been archived anyway.
  The subtraction has to count *every* child.
- **Double compression.** `tar -czf` piped into `zstd` produced gzip inside
  zstd — one wasted pass, worse ratio, and `tar -t` refuses a gzip stream on
  a pipe (`Archive is compressed. Use -z option`), so every archive failed
  read-back. Single-pass is also ~1% smaller.
- **Zero-file chunks.** `du` counts each directory's own inode, so "loose
  files here" is positive for a directory holding only subdirectories. The
  file count is the honest test, not the byte count.

### Not Duplicati

Duplicati is installed on sullivan, has been configured, and **has never run
a job** — it crash-loops unable to decrypt its own settings database. For a
tool whose whole purpose is to work on the worst day, that is disqualifying
evidence from this very environment.

`restic` is the better managed alternative if chunk-level incremental proves
too coarse — it deduplicates and packs small files automatically. Its caveat
is that index and snapshot objects must stay in warm storage, not Deep
Archive.

What `tar.zst` buys instead is restore simplicity: `zstd -dc x.tar.zst |
tar -x`, with no tool version to match and no repository database to rebuild.

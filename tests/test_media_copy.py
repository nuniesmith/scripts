"""Run the real media_copy.py with real rsync. Only ssh and docker are fake."""

import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "src/backup/media_copy.py"
FAKE = r'''#!/usr/bin/python3
import os, subprocess, sys

args = sys.argv[1:]
if os.path.basename(sys.argv[0]) == "ssh":
    while args[0] == "-o":
        args = args[2:]
    sys.exit(subprocess.run(["sh", "-c", " ".join(args[1:])]).returncode)

# docker run: carry out the command on the mounted folder itself.
mounts = [args[i + 1] for i, a in enumerate(args) if a == "--mount"]
folder = [dict(p.partition("=")[::2] for p in m.split(","))["src"] for m in mounts][-1]
if "dst=/src" in mounts[-1]:
    assert "readonly" in mounts[-1].split(","), "the source must be mounted read-only"
    folder = os.environ["FAKE_SULLIVAN"] + folder
if not os.path.isdir(folder):
    sys.exit("bind source path does not exist: " + folder)
command = args[args.index("alpine:latest") + 1:]
# The host's /usr hides Alpine's xargs, so only rsync may have it.
assert any("dst=/usr" in m for m in mounts) == ("ld-linux" in command[0])
if "ld-linux" in command[0]:
    command = command[1:]
command = [folder + "/" if c in ("/src/", "/d") else c.replace("cd /src", "cd '" + folder + "'") for c in command]
sys.exit(subprocess.run(command).returncode)
'''
NAMES = {"audiobooks": ("books/audiobooks", "audiobooks"), "ebooks": ("ebooks", "ebooks"),
         "photos": ("photos/originals", "photos/originals"), "immich": ("photos/immich", "photos/immich")}


@unittest.skipUnless(shutil.which("rsync"), "needs rsync")
class Fakes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dest = self.root / "freddy"
        self.dest.mkdir()
        (self.root / "bin").mkdir()
        for name in ("ssh", "docker"):
            tool = self.root / "bin" / name
            tool.write_text(FAKE)
            tool.chmod(0o755)
        for name in NAMES:
            for n in range(60):
                self.write(name, f"Author {n % 5}/Book — {n}/file {n}.bin", f"{name} {n}")
            self.write(name, "Odd/back\\slash \\#101 and\nnew line é.bin", name)
        self.write("immich", "thumbs/t.webp", "made again by Immich")

    def source(self, name):
        return self.root / "sullivan/mnt/media" / NAMES[name][0]

    def copy(self, name):
        return self.dest / NAMES[name][1]

    def write(self, name, path, text):
        file = self.source(name) / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
        return file

    def run_script(self, *args, ok=True, **env):
        p = subprocess.run([SCRIPT, *args], capture_output=True, text=True, env={
            **os.environ, "PATH": f"{self.root}/bin:{os.environ['PATH']}",
            "FAKE_SULLIVAN": str(self.root / "sullivan"), "MEDIA_COPY_DEST": str(self.dest),
            "MEDIA_COPY_STATE": str(self.root / "state"), "MEDIA_COPY_MIN_FREE_GB": "0", **env})
        self.assertEqual(p.returncode == 0, ok, p.stdout + p.stderr)
        return p.stdout + p.stderr

    def tree(self, folder):
        return {str(p.relative_to(folder)): p.read_text() for p in folder.rglob("*") if p.is_file()}

    def history(self):
        return {k.split("/", 1)[1]: v for k, v in self.tree(self.dest / "media-history").items()}


class MediaCopyTest(Fakes):
    def assert_stops_unchanged(self, message, *args, **env):
        before = self.tree(self.dest)
        # Something harmless is waiting too, and must not be copied either.
        self.write("audiobooks", "New/waiting.bin", "new")
        self.assertIn(message, self.run_script("run", *args, ok=False, **env))
        self.assertEqual(self.tree(self.dest), before)

    def test_copies_everything_but_what_immich_makes_again(self):
        self.run_script("run")
        for name in NAMES:
            want = self.tree(self.source(name))
            want.pop("thumbs/t.webp", None)
            self.assertEqual(self.tree(self.copy(name)), want)
        self.assertIn("0 new, 0 changed, 0 deleted", self.run_script("run"))
        self.assertIn("RESTORE TEST PASSED", self.run_script("verify"))

    def test_keeps_changed_and_deleted_files(self):
        self.run_script("run")
        self.write("ebooks", "Author 0/Book — 0/file 0.bin", "a new edition")
        (self.source("photos") / "Author 1/Book — 1/file 1.bin").unlink()
        self.run_script("run")
        self.assertEqual(self.history(), {"ebooks/Author 0/Book — 0/file 0.bin": "ebooks 0",
                                          "photos/Author 1/Book — 1/file 1.bin": "photos 1"})
        self.assertEqual(self.tree(self.copy("ebooks"))["Author 0/Book — 0/file 0.bin"], "a new edition")
        self.assertNotIn("Author 1/Book — 1/file 1.bin", self.tree(self.copy("photos")))

    def test_history_goes_after_90_days_and_nothing_else_does(self):
        self.run_script("run")
        for name in ("20200101T000000Z/photos", "29990101T000000Z/photos", "notes"):
            (self.dest / "media-history" / name).mkdir(parents=True)
            (self.dest / "media-history" / name / "f").touch()
        self.run_script("run")
        self.assertEqual(sorted(p.name for p in (self.dest / "media-history").iterdir()),
                         ["29990101T000000Z", "notes"])

    def test_stops_when_a_folder_is_missing(self):
        self.run_script("run")
        shutil.rmtree(self.source("immich"))
        self.assert_stops_unchanged("does not exist")

    def test_stops_when_a_folder_is_empty(self):
        self.run_script("run")
        shutil.rmtree(self.source("ebooks"))
        self.source("ebooks").mkdir()
        self.assert_stops_unchanged("is EMPTY", "--allow-changes", "ebooks")

    def test_stops_when_many_files_are_gone_unless_allowed(self):
        self.run_script("run")
        shutil.rmtree(self.source("photos") / "Author 0")
        shutil.rmtree(self.source("photos") / "Author 1")
        shutil.rmtree(self.source("photos") / "Author 2")
        self.assert_stops_unchanged("36 files would be deleted")
        self.assert_stops_unchanged("36 files would be deleted", "--allow-changes", "ebooks")
        self.run_script("run", "--allow-changes", "photos")
        self.assertEqual(len(self.history()), 36)

    def test_stops_when_many_files_are_rewritten(self):
        self.run_script("run")
        for file in self.source("photos").rglob("*.bin"):
            file.write_text("encrypted by something")
        self.assert_stops_unchanged("61 replaced")

    def test_stops_when_the_disk_would_get_too_full(self):
        self.run_script("run")
        self.assert_stops_unchanged("GB free, less than", MEDIA_COPY_MIN_FREE_GB="100000000")

    def test_dry_run_changes_nothing(self):
        self.run_script("run", "--dry-run")
        self.assertEqual(self.tree(self.dest), {})

    def test_verify_finds_silent_damage(self):
        self.run_script("run")
        file = self.copy("photos") / "Author 3/Book — 3/file 3.bin"
        before = file.stat()
        file.write_text("photos X")
        os.utime(file, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertIn("DAMAGED", self.run_script("verify", "--only", "photos", ok=False))
        self.run_script("verify", "--only", "ebooks")

    def test_verify_tells_a_missed_file_from_a_late_one(self):
        self.run_script("run")
        self.write("ebooks", "Late/late.bin", "came after the run")
        self.assertIn("1 waiting for the next run", self.run_script("verify"))
        (self.copy("ebooks") / "Author 2/Book — 2/file 2.bin").unlink()
        # Date the run after both files, so both should have been copied.
        (self.root / "state/last-success").write_text("29990101T000000Z")
        self.assertIn("not copied, though it was there", self.run_script("verify", ok=False))

    def test_verify_fails_when_the_copy_is_old_or_never_ran(self):
        self.assertIn("never succeeded", self.run_script("verify", ok=False))
        self.run_script("run")
        (self.root / "state/last-success").write_text("20260101T000000Z")
        self.assertIn("old", self.run_script("verify", ok=False))

    def test_prepare_opens_folders_for_the_group(self):
        self.run_script("run")
        closed = self.copy("ebooks") / "Author 0"
        closed.chmod(0o700)
        self.run_script("prepare")
        self.assertEqual(closed.stat().st_mode & 0o070, 0o070)


class NextcloudTest(Fakes):
    def setUp(self):
        super().setUp()
        self.data = self.root / "sullivan/mnt/1tb/nextcloud/data"
        for path in ("jordan/files/documents/tax.pdf", "jordan/files/documents/games/chess.txt",
                     "jordan/files_versions/a.v1", "joe/files/Photos/p.jpg", ".ncdata",
                     "appdata_x/avatar/a.png"):
            self.add(path)
        for path in ("jordan/files/games/song.chart", "jordan/files_versions/games/song.v1",
                     "appdata_x/preview/p.jpg", "joe/cache/c", "joe/uploads/part", "nextcloud.log.1"):
            self.add(path)

    def add(self, path):
        (self.data / path).parent.mkdir(parents=True, exist_ok=True)
        (self.data / path).write_text(path)

    def run_job(self, *args, **kw):
        return self.run_script("--job", "nextcloud", *args, **kw)

    def test_leaves_out_only_games_and_what_nextcloud_makes_again(self):
        self.run_job("run")
        self.assertEqual(set(self.tree(self.dest / "files")), {
            "jordan/files/documents/tax.pdf", "jordan/files/documents/games/chess.txt",
            "jordan/files_versions/a.v1", "joe/files/Photos/p.jpg", ".ncdata", "appdata_x/avatar/a.png"})
        self.assertIn("RESTORE TEST PASSED", self.run_job("verify"))

    def test_nobody_else_can_read_the_copy(self):
        self.dest.chmod(0o755)
        self.run_job("run")
        for path in [self.dest, *(self.dest / "files").rglob("*")]:
            self.assertEqual(path.stat().st_mode & 0o077, 0, path)

    def test_nextcloud_keeps_deleted_files_and_stops_on_an_empty_source(self):
        self.run_job("run")
        (self.data / "joe/files/Photos/p.jpg").unlink()
        self.run_job("run")
        (kept,) = (self.dest / "history").rglob("p.jpg")
        self.assertEqual(kept.read_text(), "joe/files/Photos/p.jpg")
        shutil.rmtree(self.data)
        self.assertIn("does not exist", self.run_job("run", ok=False))
        self.data.mkdir()
        self.assertIn("is EMPTY", self.run_job("run", ok=False))
        self.assertIn("jordan/files/documents/tax.pdf", self.tree(self.dest / "files"))

    def test_folder_names_belong_to_their_job(self):
        self.assertIn("not in the nextcloud job", self.run_job("run", "--allow-changes", "photos", ok=False))

    def test_refuses_to_run_on_the_wrong_host(self):
        env = {k: v for k, v in os.environ.items() if not k.startswith("MEDIA_COPY")}
        (self.root / "wrong.py").write_text(
            "import sys, socket; sys.dont_write_bytecode = True\n"
            f"sys.path.insert(0, {str(SCRIPT.parent)!r}); socket.gethostname = lambda: 'freddy'\n"
            "import media_copy; sys.argv[1:] = ['--job', 'nextcloud', 'run']; media_copy.main()\n")
        p = subprocess.run(["python3", self.root / "wrong.py"], capture_output=True, text=True,
                           env={**env, "HOME": str(self.root)})
        self.assertIn("runs on sullivan", p.stderr)
        self.assertFalse((self.root / "backups").exists())


class InstallTest(unittest.TestCase):
    def install(self, host):
        """Run install.sh as if on `host`: (exit status, installed units, enabled timers)."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bin").mkdir()
            for name, does in (("systemctl", f'echo "$@" >> {root}/calls'), ("loginctl", "echo yes"),
                               ("hostname", f"echo {host}")):
                tool = root / "bin" / name
                tool.write_text(f"#!/bin/sh\n{does}\n")
                tool.chmod(0o755)
            # Ubuntu's own install is less strict than GNU's, so use GNU's if it is there.
            if gnu := shutil.which("gnuinstall"):
                (root / "bin/install").symlink_to(gnu)
            p = subprocess.run(["bash", ROOT / "src/backup/systemd/install.sh"], capture_output=True,
                               env={**os.environ, "HOME": tmp, "USER": "test",
                                    "PATH": f"{root}/bin:{os.environ['PATH']}"})
            calls = (root / "calls").read_text().splitlines() if (root / "calls").exists() else []
            return (p.returncode, {f.name for f in (root / ".config/systemd/user").glob("*")},
                    {c.split()[-1] for c in calls if " enable " in c})

    def test_freddy_gets_all_its_timers_but_archive_tier2(self):
        status, units, enabled = self.install("freddy")
        timers = {p.name for p in (ROOT / "src/backup/systemd").glob("*.timer")}
        self.assertEqual(status, 0)
        self.assertIn("archive-tier2.timer", units)
        self.assertEqual(enabled, timers - {"archive-tier2.timer"})
        self.assertFalse([u for u in units if "nextcloud" in u])

    def test_sullivan_gets_only_the_nextcloud_copy(self):
        status, units, enabled = self.install("sullivan")
        self.assertEqual((status, enabled), (0, {"copy-nextcloud.timer", "verify-nextcloud.timer"}))
        self.assertEqual(units, enabled | {"copy-nextcloud.service", "verify-nextcloud.service",
                                           "notify-failure@.service"})

    def test_other_hosts_get_nothing(self):
        status, units, enabled = self.install("oryx")
        self.assertEqual((status, units, enabled), (1, set(), set()))


if __name__ == "__main__":
    unittest.main()

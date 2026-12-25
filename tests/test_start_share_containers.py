"""Run the service's main loop against a fake Docker and a fake share."""

import importlib.machinery
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "src/boot/start-share-containers"


def load():
    loader = importlib.machinery.SourceFileLoader("start_share_containers", str(SCRIPT))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(loader.name, loader))
    with mock.patch("sys.dont_write_bytecode", True):
        loader.exec_module(module)
    return module


class StartShareContainersTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.share = Path(tmp.name) / "media"
        self.m = load()
        self.m.SHARE = str(self.share)
        self.m.MAY_BE_EMPTY = ["edu"]
        self.m.mounted = lambda: self.is_mounted
        self.m.docker = self.docker
        self.m.print = lambda *a: self.log.append(" ".join(a))
        self.is_mounted = True
        self.containers, self.volumes, self.log, self.events = {}, {}, [], []
        self.broken = set()

    def folder(self, name, *files):
        (self.share / name).mkdir(parents=True, exist_ok=True)
        for f in files:
            (self.share / name / f).touch()

    def container(self, name, *folders, error="failed to create task", policy="unless-stopped", volume=None):
        mounts = [{"Type": "bind", "Source": str(self.share / f)} for f in folders]
        if volume:
            self.volumes["vol"] = {"device": str(self.share / volume)}
            mounts.append({"Type": "volume", "Name": "vol", "Source": "/var/lib/docker/volumes/vol/_data"})
        self.containers[name] = {"Name": "/" + name, "Mounts": mounts, "State": {"Error": error},
                                 "HostConfig": {"RestartPolicy": {"Name": policy}}}

    def docker(self, *args):
        if args[0] == "ps":
            return " ".join(self.containers)
        if args[0] == "inspect":
            return json.dumps([self.containers[i] for i in args[1:]])
        if args[:2] == ("volume", "inspect"):
            return json.dumps([{"Options": self.volumes.get(args[2])}])
        assert args[0] == "start", args
        if args[1] in self.broken:
            raise RuntimeError("no such device")
        self.events.append(args[1])
        del self.containers[args[1]]
        return ""

    def run_until_done(self, *steps):
        """Run main; each sleep carries out the next step. No step left = stuck."""
        steps = iter(steps)

        def sleep(_):
            if self.containers:
                next(steps, self.fail)()
        with mock.patch.object(self.m, "time", mock.Mock(sleep=sleep)):
            self.m.main()

    def test_starts_binds_and_volumes_that_failed(self):
        self.folder("movies", "a")
        self.folder("ebooks", "b")
        self.folder("edu")
        self.container("emby", "movies", "edu", policy="always")
        self.container("audiobookshelf", volume="ebooks")
        self.run_until_done()
        self.assertEqual(self.events, ["audiobookshelf", "emby"])

    def test_waits_until_sullivan_is_back(self):
        self.container("emby", "movies")
        self.run_until_done(lambda: self.events.append("still down"),
                            lambda: self.folder("movies"),
                            lambda: self.events.append("still empty"),
                            lambda: self.folder("movies", "a"))
        self.assertEqual(self.events, ["still down", "still empty", "emby"])
        self.assertEqual(sum("can't be read" in line for line in self.log), 1)

    def test_a_local_folder_is_not_the_share(self):
        self.folder("movies", "a")
        self.container("emby", "movies")
        self.is_mounted = False
        self.run_until_done(lambda: self.events.append("local"), lambda: setattr(self, "is_mounted", True))
        self.assertEqual(self.events, ["local", "emby"])

    def test_one_empty_folder_holds_back_only_its_own_container(self):
        self.folder("movies", "a")
        self.folder("photos")
        self.container("emby", "movies")
        self.container("immich", "photos")
        self.run_until_done(lambda: self.events.append("photos back") or self.folder("photos", "p"))
        self.assertEqual(self.events, ["emby", "photos back", "immich"])

    def test_leaves_other_containers_alone(self):
        self.folder("movies", "a")
        self.container("stopped-by-hand", "movies", error="")
        self.container("no-restart", "movies", policy="no")
        self.container("not-on-the-share")
        self.container("neighbour")
        self.containers["neighbour"]["Mounts"] = [{"Type": "bind", "Source": str(self.share) + "-old/movies"}]
        with mock.patch.object(self.m, "time", mock.Mock(sleep=self.fail)):
            self.m.main()
        self.assertEqual(self.events, [])

    def test_keeps_trying_when_a_start_fails(self):
        self.folder("movies", "a")
        self.container("emby", "movies")
        self.broken.add("emby")
        self.run_until_done(lambda: None, lambda: self.broken.clear())
        self.assertEqual(self.events, ["emby"])

    def test_a_container_stopped_for_good_while_waiting_is_left_alone(self):
        self.container("emby", "movies")
        self.run_until_done(lambda: self.container("emby", "movies", policy="no") or self.folder("movies", "a"))
        self.assertEqual(self.events, [])

    def test_sees_through_the_automount(self):
        real = load()
        real.SHARE = "/mnt/s"
        line = "36 25 0:31 / /mnt/s rw - {} src rw\n"
        for kinds, want in ((["autofs"], False), (["autofs", "cifs"], True), ([], False)):
            text = "".join(line.format(k) for k in kinds)
            with mock.patch("builtins.open", mock.mock_open(read_data=text)):
                self.assertIs(real.mounted(), want)


if __name__ == "__main__":
    unittest.main()

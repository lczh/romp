#!/usr/bin/env python3
"""A path a message names that is not there: remembered as missing until its directory or the repo's listing moves (kernel._PATH_MISS,
2026-12-25). An open tab is rebuilt at every update, and looked for every such path of its last turn each time."""
import os
import random
import shutil
import tempfile
import unittest
from unittest import mock

from romp_load import load_source

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
HERE = os.path.dirname(os.path.realpath(__file__))
km = load_source("romp_kernel_path_miss", os.path.join(os.path.dirname(HERE), "bin", "romp-kernel"))
SID = "5f3e2d1c-0b9a-4876-9543-210fedcba0a1"


class PathMisses(unittest.TestCase):
    def setUp(self):
        self.cwd = os.path.realpath(tempfile.mkdtemp()); self.addCleanup(shutil.rmtree, self.cwd, ignore_errors=True)
        self.listing = [None, 0]                             # the repo's file list as last completed, and its generation
        for p in (mock.patch.object(km, "_cwd_of", lambda sid: self.cwd), mock.patch.object(km, "_repo_index_served", lambda cwd: tuple(self.listing)),
                  mock.patch.dict(km._PATH_MISS, clear=True), mock.patch.dict(km._PATH_LINK_CACHE, clear=True)):
            p.start(); self.addCleanup(p.stop)

    def put(self, rel):
        p = os.path.join(self.cwd, rel); os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write("x")

    def list(self):
        idx = {}
        for d, _dirs, files in os.walk(self.cwd):
            for f in files:
                idx.setdefault(f, []).append(os.path.relpath(os.path.join(d, f), self.cwd))
        self.listing = [idx, self.listing[1] + 1]

    def look(self, tok):
        """Answered as a build pass answers it, and by a kernel that remembers nothing."""
        got = km._resolve_path_token(tok, SID, {})
        with mock.patch.dict(km._PATH_MISS, clear=True):
            fresh = km._resolve_path_token(tok, SID, {})
        self.assertEqual(got, fresh, (tok, self.listing[1]))
        return got

    def test_a_file_that_appears_is_found_at_once(self):
        self.assertIsNone(self.look("docs/report.md")); self.assertIsNone(self.look("docs/report.md"))
        self.put("docs/report.md")                           # the directory with it
        self.assertEqual(self.look("docs/report.md"), "docs/report.md")
        self.assertIsNone(self.look("docs/other.md"))
        self.put("docs/other.md")                            # and into one that is there
        self.assertEqual(self.look("docs/other.md"), "docs/other.md")

    def test_a_new_listing_is_asked_again(self):
        self.put("src/deep/tool.py")
        self.assertIsNone(self.look("tool.py")); self.assertIsNone(self.look("deep/tool.py"))
        self.list()
        self.assertEqual((self.look("tool.py"), self.look("deep/tool.py")), ("src/deep/tool.py", "src/deep/tool.py"))

    def test_the_same_answers_as_a_fresh_look_while_files_come_and_go(self):
        r, found, missed = random.Random(4), 0, 0
        names = ["%s%s.py" % (d, f) for d in ("", "a/", "a/b/", "c/") for f in ("x", "y", "z")]
        toks = names + ["b/x.py", "b/z.py", os.path.join(self.cwd, "a/x.py"), "~/no-such-file-here.py"]
        for _ in range(1500):
            what, rel = r.random(), r.choice(names); p = os.path.join(self.cwd, rel)
            if what < .15:
                self.put(rel)
            elif what < .25 and os.path.exists(p):
                os.unlink(p)
            elif what < .28:
                shutil.rmtree(os.path.join(self.cwd, r.choice(("a", "c", "a/b"))), ignore_errors=True)
            elif what < .33:
                self.list()
            got = self.look(r.choice(toks)); found += got is not None; missed += got is None
        self.assertGreater(min(found, missed), 200)

    def test_an_unchanged_tree_costs_one_look_at_each_directory(self):
        self.put("src/a.py"); self.list(); looked = []
        md = " ".join("src/gone%d.py" % i for i in range(60))
        km._path_links(md, SID, "u1", {})
        real = os.stat
        with mock.patch.object(km.os, "stat", side_effect=lambda p, *a, **k: looked.append(str(p)) or real(p, *a, **k)):
            self.assertEqual(km._path_links(md, SID, "u1", {}), {})
        self.assertLessEqual(len(looked), 2, looked[:5])

    def test_a_macs_automounter_is_asked_once_a_minute_for_a_name(self):
        """/home on a Mac: 11 ms for every look at a name that is not mounted."""
        root = os.path.join(self.cwd, "home") + "/"; os.makedirs(root); asked = []
        real = os.stat
        with mock.patch.object(km, "_AUTOMOUNTS", (root,)), mock.patch.dict(km._AUTOMOUNT_SEEN, clear=True), \
                mock.patch.object(km.os, "stat", side_effect=lambda p, *a, **k: asked.append(str(p)) or real(p, *a, **k)), \
                mock.patch.object(km.os.path, "isfile", side_effect=lambda p: asked.append("file " + str(p)) or os.path.lexists(p)), \
                mock.patch.object(km.os.path, "isdir", side_effect=lambda p: asked.append("dir " + str(p)) or os.path.lexists(p)):
            for i in range(30):
                self.assertIsNone(km._resolve_path_token(root + "ann/work/d%d/f.py" % i, SID, {}))
            self.assertEqual([p for p in asked if root in p + "/"], ["dir " + root + "ann"], "one question for all of them")
            self.put("home/ann/work/d1/f.py")                # it is mounted now: found within the minute, not at once
            self.assertIsNone(km._resolve_path_token(root + "ann/work/d1/f.py", SID, {}))
            km._AUTOMOUNT_SEEN[root + "ann"] = (km.time.monotonic() - 61, False)
            self.assertEqual(km._resolve_path_token(root + "ann/work/d1/f.py", SID, {}), root + "ann/work/d1/f.py")


if __name__ == "__main__":
    unittest.main()

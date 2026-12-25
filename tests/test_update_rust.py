#!/usr/bin/env python3
"""An update builds the Rust programs again where they have been built before (the user's own update of 2026-12-25 moved the checkout and
left rust/target/ext at the commit before it, beside a kernel of the new one). The build script here is a stand-in that writes what it did."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from romp_load import load_source

HERE = Path(os.path.realpath(__file__)).parent
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
os.environ["ROMP_KERNEL_NO_OPEN"] = "1"
os.environ.setdefault("ROMP_SERVE_TOKEN", "test-token-DO-NOT-USE")
km = load_source("romp_kernel_update_rust", str(HERE.parent / "bin" / "romp-kernel"))


class UpdateBuildsRust(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        self.root, self.did, self.notices = Path(d.name) / "a checkout", [], []
        (self.root / "scripts").mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        self.script("exit 0")
        (self.root / ".gitignore").write_text("rust/target\nbuilt\n")
        self.commit("one")
        for name, value in (("ROOT", self.root), ("_release_remote", lambda: "origin"), ("_sync_notice", lambda text, ok=True: self.notices.append((ok, text))),
                            ("_audit_restart_request", lambda *a, **k: self.did.append("restart asked for")), ("_TERMINATING", [False]),
                            ("_rebuild_dist", lambda: (self.did.append("pages"), (True, ""))[1])):
            p = mock.patch.object(km, name, value); p.start(); self.addCleanup(p.stop)

    def git(self, *args):
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        return subprocess.run(["git", *args], cwd=self.root, env=env, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, text):
        (self.root / "file").write_text(text)
        self.git("add", "-A"); self.git("commit", "-q", "-m", text)
        return self.git("rev-parse", "HEAD")

    def script(self, end):
        (self.root / "scripts" / "build-rust-ext.sh").write_text('#!/bin/bash\ncat "$(dirname "$0")/../file" >> "$(dirname "$0")/../built"\n%s\n' % end)

    def built(self):
        p = self.root / "built"
        return p.read_text() if p.exists() else ""

    def programs(self):
        (self.root / "rust/target/ext").mkdir(parents=True)
        (self.root / "rust/target/ext/romp-read").write_text("")

    def update(self, changed=True):
        """An update from the first commit onto a second one, which this checkout already has under another name."""
        first = self.git("rev-parse", "HEAD")
        self.git("checkout", "-q", "-b", "next"); target = self.commit("two"); self.git("checkout", "-q", "main")
        self.git("remote", "add", "origin", str(self.root)); self.assertEqual(self.git("rev-parse", "HEAD"), first)
        with mock.patch.object(km, "_kernel_code_changed", lambda *a: self.did.append("built: " + self.built()) or changed), \
                mock.patch.object(km, "_in_place_converge", lambda target: self.did.append("in place") or True):
            km._run_main_update("pull", target=target, manager_port=1)      # a port nobody answers on
        self.assertEqual((self.root / "file").read_text(), "two", "the checkout moved")

    def test_the_new_commit_is_built_before_the_kernel_goes(self):
        self.programs(); self.update()
        self.assertEqual((self.built(), self.did), ("two", ["built: two", "pages", "restart asked for"]))

    def test_so_it_is_where_no_kernel_code_changed(self):
        self.programs(); self.update(changed=False)
        self.assertEqual((self.built(), self.did, self.notices), ("two", ["built: two", "in place"], []))

    def test_where_they_were_never_built_nothing_is(self):
        self.update()
        self.assertEqual((self.built(), self.did[-1]), ("", "restart asked for"))

    def test_a_build_that_fails_is_said_and_holds_nothing_up(self):
        for end, want in (("echo 'error: no such crate' >&2; exit 3", "error: no such crate"), ("exit 3", "exit 3")):
            self.script(end)
            (self.root / "rust/target/ext").mkdir(parents=True, exist_ok=True); (self.root / "rust/target/ext/libromp_ext.so").write_text("")
            self.assertFalse(km._rebuild_rust())
            (ok, text), = self.notices
            self.assertFalse(ok); self.assertIn("could not be rebuilt", text); self.assertIn(want, text)
            self.notices.clear()
        self.commit("the script"); self.did.clear(); self.update()
        self.assertEqual(self.did[-1], "restart asked for")

    def test_a_build_that_hangs_is_given_up(self):
        self.programs(); self.script("exec sleep 30")
        with mock.patch.object(km, "RUST_BUILD_S", 0.5):
            self.assertFalse(km._rebuild_rust())
        self.assertIn("timed out", self.notices[0][1])


if __name__ == "__main__":
    unittest.main()

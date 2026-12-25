#!/usr/bin/env python3
"""Who serves the mail: postal_service.ensure starts the Rust bus when STATE/rust-mail names `bus` and it is built, and its own when that
one ends before it answers. In a checkout of its own with stand-ins for the launcher, on a private port and state root."""
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REAL = ROOT / "rust" / "target" / "ext" / "romp-mail"
PYTHONS = '#!/bin/sh\necho "$ROMP_MAIL_PYTHON" > "$ROMP_STATE_DIR/told"\nexec "$ROMP_MAIL_PYTHON" "${0%/*}/romp-postal-service" serve\n'      # what the Rust bus does where it will not run
DIES = '#!/bin/sh\necho no such thing >&2\nexit 9\n'
HANGS = '#!/bin/sh\nexec sleep 30\n'


class WhoServes(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="romp-mail-start-")); self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.co, self.state = self.dir / "a checkout", self.dir / "state"
        for d in ("bin", "postal", "rust/target/ext"):
            (self.co / d).mkdir(parents=True)
        self.state.mkdir()
        shutil.copy(ROOT / "postal" / "postal_service.py", self.co / "postal" / "postal_service.py")
        os.symlink("../postal/postal_service.py", self.co / "bin" / "romp-postal-service")
        self.program(self.co / "rust/target/ext/romp-mail", "#!/bin/sh\n")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0)); self.port = s.getsockname()[1]
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("ROMP_", "CLAUDE", "CODEX"))}
        self.env.update(ROMP_STATE_DIR=str(self.state), XDG_STATE_HOME=str(self.dir / "xdg"), ROMP_POSTAL_PORT=str(self.port), ROMP_POSTAL_HERMETIC="1", ROMP_KERNEL_PORT="1", PYTHONDONTWRITEBYTECODE="1")
        self.addCleanup(self.stop)

    def program(self, path, text):
        path.write_text(text); path.chmod(0o755)

    def say(self, words, launcher=None):
        (self.state / "rust-mail").write_text(words)
        if launcher is not None:
            self.program(self.co / "bin" / "romp-mail", launcher)

    def ensure(self):
        t = time.monotonic()
        p = subprocess.run([sys.executable, str(self.co / "bin" / "romp-postal-service"), "ensure"], env=self.env, capture_output=True, text=True, timeout=60)
        self.took = time.monotonic() - t
        return p

    def serving(self):
        """(the bus's pid, its command line, its Server header), or None."""
        try:
            with urllib.request.urlopen("http://127.0.0.1:%d/ping" % self.port, timeout=5) as r:
                head = r.headers.get("Server")
        except OSError:
            return None
        pid = int((self.state / "postal" / "server.pid").read_text())
        return pid, subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout.strip(), head

    def stop(self):
        for p in subprocess.run(["pgrep", "-f", str(self.co)], capture_output=True, text=True).stdout.split():      # this checkout's own, by its path under the temp root
            try:
                os.kill(int(p), signal.SIGTERM)
            except ProcessLookupError:
                pass

    def log(self):
        p = self.state / "postal" / "server.log"
        return p.read_text() if p.exists() else ""

    def pythons(self, p):
        got = self.serving()
        self.assertEqual(p.returncode, 0, p.stderr); self.assertIsNotNone(got, self.log())
        self.assertTrue(got[1].endswith("serve") and "romp-postal-service" in got[1] and got[1].split()[0] != str(REAL), got); self.assertIn("Python", got[2])

    def test_with_no_word_for_it_the_bus_is_pythons(self):
        for words in (None, "clients", "mcp clients"):
            if words:
                self.say(words, DIES)
            self.pythons(self.ensure()); self.assertNotIn("Rust", self.log()); self.stop()
            for _ in range(100):
                if self.serving() is None:
                    break
                time.sleep(.05)

    def test_what_the_rust_one_leaves_to_python_runs_under_this_interpreter(self):
        self.say("clients bus\n", PYTHONS)
        self.pythons(self.ensure())
        self.assertEqual((self.state / "told").read_text().strip(), sys.executable); self.assertNotIn("Rust", self.log(), "one process all along, no second start")

    def test_one_that_ends_leaves_a_bus_all_the_same(self):
        self.say("bus", DIES)
        p = self.ensure(); self.pythons(p)
        self.assertIn("the Rust bus ended (9) before it answered; starting this one", self.log()); self.assertLess(self.took, 30)

    def test_one_that_cannot_be_started_does_too(self):
        self.say("bus", "\x00\x01 no program")
        self.pythons(self.ensure())
        self.assertIn("the Rust bus ", self.log())

    def test_not_built_or_not_to_be_run_it_is_never_tried(self):
        self.say("bus", DIES); (self.co / "rust/target/ext/romp-mail").chmod(0o644)
        self.pythons(self.ensure()); self.assertNotIn("Rust", self.log())

    def test_beside_one_still_at_its_start_no_second_bus_is_started(self):
        self.say("bus", HANGS)
        p = self.ensure()
        self.assertNotEqual(p.returncode, 0); self.assertIsNone(self.serving()); self.assertNotIn("starting this one", self.log())

    @unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
    def test_the_real_one_serves_and_restart_brings_the_other_back(self):
        shutil.rmtree(self.co / "rust"); (self.co / "rust/target/ext").mkdir(parents=True)
        shutil.copy(REAL, self.co / "rust/target/ext/romp-mail"); shutil.copy(ROOT / "bin" / "romp-mail", self.co / "bin" / "romp-mail")
        (self.state / "serve-token").write_text("t" * 40); (self.state / "serve-token").chmod(0o600)
        self.say("bus")
        p = self.ensure(); got = self.serving()
        self.assertEqual(p.returncode, 0, p.stderr + self.log()); self.assertNotIn("Python", got[2]); self.assertTrue(got[1].endswith("/bin/romp-postal-service serve"), got)
        (self.state / "rust-mail").unlink()
        p = subprocess.run([sys.executable, str(self.co / "bin" / "romp-postal-service"), "restart"], env=self.env, capture_output=True, text=True, timeout=60)
        self.pythons(p)


if __name__ == "__main__":
    unittest.main()

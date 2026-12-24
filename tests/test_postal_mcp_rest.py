#!/usr/bin/env python3
"""An idle mail server rests in the small Rust program and comes back for the next request (postal_service._mcp_rest, 2026-12-24).
Real processes: this server, over a stubbed bus, and the program where it is built."""
import json
import os
import select
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RUST = Path(os.environ.get("ROMP_HOST_BIN") or ROOT / "rust" / "target" / "ext" / "romp-host")
SID = "11111111-2222-3333-4444-555555555555"
SERVER = '''import json, os, sys
sys.path.insert(0, %r)
from romp_load import load_source
pm = load_source("romp_postal_rest", %r)
pm.MCP_REST_AFTER_S = 0.3
pm.ensure = lambda: True
pm._self_identity = lambda: (%r, "web")
def bus(method, path, payload=None):
    with open(os.environ["BUS_LOG"], "a") as f:
        f.write("%%s %%s\\n" %% (method, path.split("?")[0]))
    if path == "/heartbeat":
        return {"ok": True, "local": os.environ["BUS_LOCAL"] == "1"}
    return {"ok": True, "echo": len(json.dumps(payload or {}))}
pm._http = bus
sys.exit(pm.main(sys.argv[1:]))
''' % (str(ROOT / "tests"), str(ROOT / "bin" / "romp-postal-service"), SID)


@unittest.skipUnless(RUST.exists(), "scripts/build-rust-ext.sh was not run")
class Resting(unittest.TestCase):
    def start(self, setting="on", local="1", program=None):
        td = tempfile.TemporaryDirectory(); self.addCleanup(td.cleanup)
        d = Path(td.name); (d / "server.py").write_text(SERVER); self.log = d / "bus.log"; self.log.write_text("")
        state = d / "state"; state.mkdir()
        if setting:
            (state / "rust-host").write_text(setting)
        env = dict(os.environ, ROMP_STATE_DIR=str(state), BUS_LOG=str(self.log), BUS_LOCAL=local, ROMP_HOST_BIN=program or str(RUST),
                   PYTHONDONTWRITEBYTECODE="1")
        p = self.p = subprocess.Popen([sys.executable, str(d / "server.py"), "mcp"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                      stderr=open(d / "err", "w"), env=env, cwd=td.name)
        self.addCleanup(p.stdout.close); self.addCleanup(p.wait, 10); self.addCleanup(p.kill); self.addCleanup(p.stdin.close)
        self.buf, self.n = b"", 0
        return p

    def ask(self, method, **params):
        self.n += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}).encode() + b"\n")
        self.p.stdin.flush()
        return self.answer(self.n)

    def answer(self, n):
        end = time.time() + 15
        while b"\n" not in self.buf:
            self.assertTrue(select.select([self.p.stdout], [], [], max(0, end - time.time()))[0], "an answer to %d" % n)
            chunk = os.read(self.p.stdout.fileno(), 1 << 20)
            self.assertTrue(chunk, "the server lives")
            self.buf += chunk
        line, self.buf = self.buf.split(b"\n", 1)
        got = json.loads(line)
        self.assertEqual(got["id"], n)
        return got["result"]

    def resting(self):
        return "--rest" in subprocess.run(["ps", "-o", "command=", "-p", str(self.p.pid)], capture_output=True, text=True).stdout

    def rests(self, within=10):
        end = time.time() + within
        while time.time() < end:
            if self.resting():
                return True
            time.sleep(0.02)
        return False

    def send(self, body):
        return self.ask("tools/call", name="send_message", arguments={"to": "api", "body": body, "kind": "coordinate"})

    def test_it_rests_answers_and_rests_again_as_one_process(self):
        p = self.start()
        self.assertEqual(self.ask("initialize")["serverInfo"]["name"], "romp-postal-service")
        for body in ("one", "two \U0001f600", "long " + "x" * 400000):
            self.assertTrue(self.rests(), "at rest")
            self.assertEqual(self.send(body)["content"][0]["text"], "Delivered to 'api'.")
        self.assertTrue(self.rests())
        self.assertEqual(self.log.read_text().split("\n").count("POST /heartbeat"), 1, "confirmed once, never asked again")
        self.assertEqual(self.log.read_text().split("\n").count("POST /send"), 3)
        p.stdin.close()
        self.assertEqual(p.wait(timeout=10), 0, "the session's end is its end")

    def test_requests_that_come_in_pieces_or_together_are_all_answered(self):
        p = self.start(); self.ask("ping")
        for cut in (1, 20):
            self.assertTrue(self.rests())
            a, b = (json.dumps({"id": 100 + cut + i, "method": "ping"}).encode() + b"\n" for i in range(2))
            p.stdin.write(a[:cut]); p.stdin.flush(); time.sleep(0.8)
            self.assertFalse(self.resting(), "half a request is held: no rest on top of it")
            p.stdin.write(a[cut:] + b); p.stdin.flush()
            self.answer(100 + cut); self.answer(101 + cut)

    def test_it_stays_awake_when_it_may_not_rest(self):
        old = tempfile.NamedTemporaryFile("w", suffix=".sh", delete=False); self.addCleanup(os.unlink, old.name)
        old.write("#!/bin/sh\nexit 2\n"); old.close(); os.chmod(old.name, 0o755)
        for why, kw in (("the setting off", {"setting": "off"}), ("no setting", {"setting": ""}), ("a session that must keep beating", {"local": "0"}),
                        ("a program from before it could", {"program": old.name}), ("no program", {"program": "/no/such"})):
            with self.subTest(why):
                p = self.start(**kw); self.ask("ping")
                self.assertFalse(self.rests(within=1.0), why)
                self.ask("ping")
                self.assertIsNone(p.poll())


if __name__ == "__main__":
    unittest.main()

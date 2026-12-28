#!/usr/bin/env python3
"""The Rust mail bus (rust/crates/romp-mail) where something goes wrong around it: a client that leaves, a program that was replaced or
does not run, a setting that cannot be read, no interpreter to go back to. What the two programs do alike is held by
tests/romp_mail_bus_harness.py; this is what only the Rust one has to get right. Every bus here is this file's own, on a private port and
state root, in a copy of the checkout. Skipped where scripts/build-rust-ext.sh was not run."""
import collections
import http.client
import http.server
import json
import os
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
REAL = ROOT / "rust" / "target" / "ext" / "romp-mail"
TOKEN = "test-token-0123456789"
WEB, API = "0a1b2c3d-0000-4000-8000-000000000001", "0a1b2c3d-0000-4000-8000-000000000002"
AS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0            # nothing is closed to root


def program(path, text):
    path.write_text(text)
    path.chmod(0o755)


def until(what, wait=15):
    end = time.monotonic() + wait
    while time.monotonic() < end:
        got = what()
        if got:
            return got
        time.sleep(0.02)
    return what()


MARKER = re.compile("<!-- romp-" + r"msg-id: (\S+) -->")            # in two pieces, so no whole marker stands in this file


class Kernel(http.server.ThreadingHTTPServer):
    """Lists `sessions`, which wait for an answer of the user's, so that nothing is pushed to them, and says yes to everything else. Mail
    it took it knows, as the real one does: `handed` says how often each message reached its session. While `is_mute` it takes mail and
    hangs up without a word."""
    daemon_threads = True

    def __init__(self):
        kernel = self
        self.sessions, self.asked = [{"id": i, "name": n, "state": "asking", "dir": ""} for i, n in ((WEB, "web"), (API, "api"))], []
        self.handed, self.is_mute = collections.Counter(), False

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def answer(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                kernel.asked.append((self.command, self.path, json.loads(body) if body else None))
                if self.path == "/deliver":
                    ids = MARKER.findall(kernel.asked[-1][2]["text"])
                    kernel.handed.update(i for i in ids if i not in kernel.handed)
                    if kernel.is_mute:
                        self.close_connection = True
                        return
                out = json.dumps(kernel.sessions if self.path.startswith("/sessions") else {"ok": True, "injected": True}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)
            do_GET = do_POST = answer
        super().__init__(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()


class Lab(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="romp-mail-faults-")).resolve()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.co, self.state = self.dir / "a checkout", self.dir / "state"
        for d in ("bin", "postal", "rust/target/ext"):
            (self.co / d).mkdir(parents=True)
        (self.dir / "home").mkdir()
        self.state.mkdir()
        shutil.copy2(ROOT / "postal/postal_service.py", self.co / "postal")
        shutil.copy2(ROOT / "bin/romp-mail", self.co / "bin")
        os.symlink("../postal/postal_service.py", self.co / "bin/romp-postal-service")
        self.binary = self.co / "rust/target/ext/romp-mail"
        shutil.copy2(REAL, self.binary)
        self.launcher = str(self.co / "bin/romp-mail")
        self.log = self.dir / "server.log"
        self.say("bus clients")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.env = {"PATH": "%s:/usr/bin:/bin" % os.path.dirname(sys.executable), "HOME": str(self.dir / "home"), "ROMP_STATE_DIR": str(self.state), "XDG_STATE_HOME": str(self.dir / "xdg"), "ROMP_POSTAL_PORT": str(self.port),
                    "ROMP_POSTAL_HERMETIC": "1", "ROMP_KERNEL_PORT": "1", "ROMP_SERVE_TOKEN": TOKEN, "ROMP_POSTAL_HOST": "testhost", "ROMP_POSTAL_POLL": "1", "ROMP_POSTAL_IDLE_GRACE": "1000",
                    "ROMP_MAIL_PYTHON": sys.executable, "PYTHONDONTWRITEBYTECODE": "1", "LANG": "en_US.UTF-8"}

    def say(self, words):
        (self.state / "rust-mail").write_text(words)

    def no_python(self):
        """No interpreter by name and none on PATH."""
        (self.dir / "path").mkdir()
        self.env["PATH"] = str(self.dir / "path")
        del self.env["ROMP_MAIL_PYTHON"]

    def up(self, *argv, kernel=False):
        if kernel:
            self.kernel = Kernel()
            self.addCleanup(self.kernel.server_close)
            self.addCleanup(self.kernel.shutdown)
            self.env["ROMP_KERNEL_PORT"] = str(self.kernel.server_address[1])
        with open(self.log, "ab") as log:
            self.bus = subprocess.Popen(argv or [self.launcher, "serve"], env=self.env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=self.dir)
        self.addCleanup(self.end, self.bus)
        self.assertTrue(until(self.serving), self.logged())

    def end(self, bus):
        if bus.poll() is None:
            bus.send_signal(signal.SIGCONT)
            bus.kill()
        bus.wait(10)

    def serving(self):
        """"rust" or "python", by whoever answers; None for nobody."""
        try:
            return "python" if "Python" in self.ask("GET", "/ping")[2] else "rust"
        except OSError:
            return None

    def ask(self, method, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        try:
            c.request(method, path, body if body is None or isinstance(body, bytes) else json.dumps(body), {"X-Romp-Token": TOKEN})
            r = c.getresponse()
            return r.status, json.loads(r.read()), r.headers.get("Server")
        finally:
            c.close()

    def send(self, text):
        status, said, _ = self.ask("POST", "/send", {"to": "api", "from": "web", "from_id": WEB, "body": text, "kind": "coordinate"})
        self.assertEqual((status, said.get("ok")), (200, True), said)

    def logged(self):
        return self.log.read_text(errors="replace") if self.log.exists() else ""

    def rows(self, ev):
        return [r["id"] for r in map(json.loads, (self.state / "timeline/messages.jsonl").read_text().splitlines()) if r["ev"] == ev]

    def held(self, box, sid=API):
        d = self.state / "postal/mail" / sid / box
        return sorted(os.listdir(d)) if d.is_dir() else []

    def record(self, sid=API):
        """The mail in doubt, or in hand."""
        p = self.state / "postal/mail-in-doubt" / sid
        return sorted(p.read_text().split()) if p.exists() else []

    def awake(self, state="idle"):
        self.kernel.sessions = [dict(s, state=state) for s in self.kernel.sessions]

    def run_command(self, *argv, **kw):
        return subprocess.run([str(a) for a in argv], env=self.env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30, **kw)


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class WhichProgram(Lab):
    def stand_in(self):
        """A Python file that is not the one this program was made from, and tells who runs it and how."""
        program(self.co / "postal/postal_service.py", "#!/usr/bin/env python3\nimport os, sys\nprint('python', os.environ.get('BY', ''), *sys.argv[1:])\n")

    def test_beside_a_changed_python_file_it_does_nothing_itself(self):
        def first(*args):
            return self.run_command(self.launcher, *args).stdout.split("\n")[0]
        made_from = first("--fingerprint")
        self.assertRegex(made_from, r"^%d [0-9a-f]{16}$" % (self.co / "postal/postal_service.py").stat().st_size)
        self.assertIn("the Romp Postal Service", first("help"))
        self.stand_in()
        for args in (["help"], ["serve"], ["peek"], ["working", "serve"], ["mcp"]):
            self.assertEqual(first(*args), "python  " + " ".join(args))
        self.assertEqual(first("--fingerprint"), made_from)
        self.assertIn("the Rust bus leaves this start to postal_service.py: postal_service.py is not the one", self.run_command(self.launcher, "serve").stderr)

    def test_the_way_back_takes_the_interpreter_it_was_given(self):
        self.stand_in()
        given = self.dir / "given python"
        program(given, "#!/bin/sh\nBY=given exec '%s' \"$@\"\n" % sys.executable)
        self.env["ROMP_MAIL_PYTHON"] = str(given)
        self.assertEqual(self.run_command(self.launcher, "serve").stdout, "python given serve\n")
        given.chmod(0o644)
        self.assertEqual(self.run_command(self.launcher, "serve").stdout, "python  serve\n", "else the one on PATH")

    def test_the_launcher_finds_the_program_from_wherever_it_is_typed(self):
        for argv, cwd in ((["./romp-mail"], "bin"), (["bin/romp-mail"], "."), (["../bin/romp-mail"], "postal"), (["sh", "romp-mail"], "bin")):
            p = self.run_command(*argv, "--fingerprint", cwd=self.co / cwd)
            self.assertEqual((p.returncode, len(p.stdout.split())), (0, 2), (argv, p))

    def test_a_note_of_the_one_word_serve_is_a_note(self):
        self.up(kernel=True)
        self.env["CLAUDE_CODE_SESSION_ID"] = WEB
        for words in ("bus clients", "bus"):                      # by this program, and by Python after it
            self.say(words)
            self.kernel.asked.clear()
            p = self.run_command(self.launcher, "working", "serve")
            self.assertEqual((p.returncode, [a[2] for a in self.kernel.asked if a[1] == "/working"]), (0, [{"id": WEB, "text": "serve"}]), p)
        self.assertIn("nothing to recall", self.run_command(self.launcher, "recall", "serve").stdout)

    def test_a_running_bus_keeps_its_port_when_it_cannot_become_the_other_program(self):
        self.no_python()
        self.up("/bin/sh", self.launcher, "serve")
        self.assertIn("[postal] rust bus listening on http://127.0.0.1:%d (pid %d)" % (self.port, self.bus.pid), self.logged())
        setting = self.state / "rust-mail"
        if not AS_ROOT:
            setting.chmod(0)                                      # a setting that cannot be read is no order to stop
            time.sleep(2.5)
            self.assertNotIn("handing over", self.logged())
        setting.unlink()
        self.assertTrue(until(lambda: "not handed over" in self.logged()), self.logged())
        self.assertIn("there is no python3 on PATH", self.logged())
        self.assertEqual((self.serving(), self.bus.poll()), ("rust", None))
        self.say("bus")
        time.sleep(1.5)                                           # a look that finds nothing to say
        with open(self.co / "postal/postal_service.py", "a") as f:
            f.write("\n")
        self.assertTrue(until(lambda: "source changed on disk" in self.logged()), self.logged())
        time.sleep(3.5)
        said = self.logged()
        self.assertEqual([said.count(line) for line in ("] handing over to", "] not handed over", "source changed on disk")], [2, 2, 1], "each cause once, not at each look: " + said)
        self.assertEqual((self.serving(), self.bus.poll()), ("rust", None))
        os.symlink(sys.executable, self.dir / "path/python3")
        self.assertTrue(until(lambda: self.serving() == "python"), "and it is tried again at each")
        self.assertIsNone(self.bus.poll())

    def test_a_python_file_that_is_being_written_is_nothing_new_yet(self):
        self.up()
        service = self.co / "postal/postal_service.py"
        whole = service.read_bytes()
        for text, serves in ((whole, "rust"), (whole + b"\n", "python")):
            size = len(text) // 7
            with open(service, "wb") as f:                        # the same file, and for three looks there is only a part of it
                for at in range(0, len(text), size):
                    f.write(text[at:at + size])
                    f.flush()
                    time.sleep(.45)
            self.assertNotIn("handing over", self.logged())
            time.sleep(1.5 if serves == "rust" else 0)
            self.assertTrue(until(lambda: self.serving() == serves), self.logged())
            self.assertIsNone(self.bus.poll())

    def test_a_new_build_takes_over_and_one_that_is_not_fit_never_does(self):
        self.up()
        real = self.binary.with_name("real")
        os.link(self.binary, real)
        new = self.binary.with_name("new")
        program(new, "#!/bin/sh\n[ \"$1\" = --fingerprint ] || echo \"$@\" >> '%s/started'\nexec '%s' \"$@\"\n" % (self.dir, real))
        os.replace(new, self.binary)
        self.assertTrue(until(lambda: self.logged().count("rust bus listening") == 2), self.logged())
        self.assertIn("handing over to the new build of romp-mail (pid %d)" % self.bus.pid, self.logged())
        self.assertEqual((self.serving(), self.bus.poll()), ("rust", None))
        self.assertEqual((self.dir / "started").read_text(), "%s/bin/romp-postal-service serve\n" % self.co)
        # what runs now is `real`, and takes that for its own file
        for n, bad in enumerate(("echo 17 0123456789abcdef", "exit 1", "kill -9 $$"), 1):       # made from another postal_service.py, or of no use at all
            program(new, "#!/bin/sh\necho >> '%s/tried'\n%s\n" % (self.dir, bad))
            os.replace(new, real)
            self.assertTrue(until(lambda: self.logged().count("the new build of romp-mail does not run, or was made from another") == n), self.logged())
            tried = (self.dir / "tried").stat().st_size
            self.assertTrue(until(lambda: (self.dir / "tried").stat().st_size > tried + 1), "looked at again")
            self.assertEqual((self.serving(), self.logged().count("does not run, or"), self.logged().count("handing over")), ("rust", n, 1), "and said once")
        with open(self.co / "postal/postal_service.py", "a") as f:        # with that one changed too there is no Rust bus for it
            f.write("\n")
        self.assertTrue(until(lambda: self.serving() == "python"), self.logged())
        self.assertIn("handing over to postal_service.py", self.logged())
        self.assertIsNone(self.bus.poll(), "one process all along")

    def test_a_build_that_does_not_run_is_never_put_in_place(self):
        (self.co / "scripts").mkdir()
        shutil.copy2(ROOT / "scripts/build-rust-ext.sh", self.co / "scripts")
        cargo, ext = self.dir / "cargo", self.binary.parent
        makes = "#!/bin/sh\nout=\"$CARGO_TARGET_DIR/ext\"; mkdir -p \"$out\"; echo lib%d > \"$out/libromp_ext.so\"\nfor p in romp-read romp-host romp-mail; do printf '#!/bin/sh\\necho %d; exit %d\\n' > \"$out/$p\"; chmod 755 \"$out/$p\"; done\n"
        self.env["CARGO"] = str(cargo)
        for n, code, stands in ((1, 0, 1), (2, 3, 1), (3, 0, 3)):
            program(cargo, makes % (n, n, code))
            before = {p.name: p.stat().st_ino for p in ext.iterdir()}
            p = self.run_command(self.co / "scripts/build-rust-ext.sh")
            self.assertEqual(p.returncode, 1 if code else 0, p)
            self.assertEqual([self.run_command(ext / q).stdout for q in ("romp-read", "romp-host", "romp-mail")] + [(ext / "libromp_ext.so").read_text()], ["%d\n" % stands] * 3 + ["lib%d\n" % stands], p.stderr)
            self.assertEqual(sorted(os.listdir(ext)), ["libromp_ext.so", "romp-host", "romp-mail", "romp-read"])
            if not code and "romp-mail" in before:
                self.assertNotEqual(before["romp-mail"], (ext / "romp-mail").stat().st_ino, "another file under the name, not the old one written over")


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class MailAndItsReader(Lab):
    def setUp(self):
        super().setUp()
        self.up(kernel=True)

    def leaving(self, method, path, body=None, half=False):
        """Ask while the bus stands still, as in the queue of a start that takes long, and be gone before it goes on."""
        data = json.dumps(body).encode() if body is not None else b""
        self.bus.send_signal(signal.SIGSTOP)
        try:
            s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
            s.sendall(("%s %s HTTP/1.1\r\nX-Romp-Token: %s\r\nContent-Length: %d\r\n\r\n" % (method, path, TOKEN, len(data))).encode() + data)
            if half:
                s.shutdown(socket.SHUT_WR)
            else:
                s.close()
        finally:
            self.bus.send_signal(signal.SIGCONT)
        if half:
            got = b"".join(iter(lambda: s.recv(65536), b""))
            s.close()
            return got

    def test_nothing_is_done_for_a_client_that_has_gone(self):
        self.send("wanted")
        ids = self.held("new")
        for n, (method, path, body) in enumerate([("GET", "/drain?id=" + API, None), ("GET", "/inbox?id=" + API, None), ("POST", "/recall", {"from_id": WEB, "to": "api"}),
                                                  ("POST", "/send", {"to": "api", "from": "web", "from_id": WEB, "body": "asked again since", "kind": "question"})], 1):
            self.leaving(method, path, body)
            self.assertTrue(until(lambda: self.logged().count("the client had gone") == n), (path, self.logged()))
            self.assertEqual((self.held("new"), self.held("cur"), self.rows("exec"), self.rows("recall"), len(self.rows("sent"))), (ids, [], [], [], 1), path)
        # a client that has closed only its sending half looks the same, and hears why it gets nothing
        got = self.leaving("GET", "/drain?id=" + API, half=True)
        self.assertTrue(got.startswith(b"HTTP/1.0 503 ") and b"unread mail stays unread" in got, got)
        self.assertEqual(self.held("new"), ids)
        self.assertEqual([m["body"] for m in self.ask("GET", "/drain?id=" + API)[1]["messages"]], ["wanted"])
        # a kernel that gave up on its /restore has put the mail back itself
        self.leaving("POST", "/restore", {"id": API, "mids": ids})
        self.assertTrue(until(lambda: "/restore: the client had gone" in self.logged()), self.logged())
        self.assertEqual((self.held("new"), self.held("cur")), ([], ids))
        box = self.state / "postal/mail" / API
        os.utime(box / "cur" / ids[0], (1, 1))
        self.assertEqual(self.ask("POST", "/restore", {"id": API, "mids": ids})[1]["restored"], ids)
        self.assertGreater((box / "new" / ids[0]).stat().st_mtime, time.time() - 60, "an ended session's mail has its grace from the hand-back on")

    def test_mail_of_an_answer_that_was_not_read_to_its_end_is_unread_again(self):
        """Nobody uses a part of an answer. A client that dies leaves its system to say so: with a reset, when bytes were left."""
        def ask(path, size):
            s = socket.socket()
            s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
            s.settimeout(20)
            s.connect(("127.0.0.1", self.port))
            s.sendall(("GET %s?id=%s HTTP/1.1\r\nX-Romp-Token: %s\r\n\r\n" % (path, API, TOKEN)).encode())
            select.select([s], [], [], 20)                        # the answer is there, and not a byte of it read
            got = b""
            while len(got) < size:
                got += s.recv(min(5000, size - len(got)))
            return s, got
        broken = 0
        for size, many in ((20, 3), (700000, 8)):
            for i in range(many):
                self.send("%d" % i * size)
            ids = self.held("new")
            sent = {r["id"]: r["body"] for r in map(json.loads, (self.state / "timeline/messages.jsonl").read_text().splitlines()) if r["ev"] == "sent"}
            for path, read, how in (("/inbox", 0, "close"), ("/drain", 0, "reset"), ("/inbox", 400, "close"), ("/drain", 400, "reset")):
                s, _ = ask(path, read)
                if how == "reset":
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                s.close()
                broken += 1
                self.assertTrue(until(lambda: self.logged().count("the client of %s went before it had its mail: " % API) == broken), (size, path, read, how, self.logged()[-2000:]))
                self.assertEqual((self.held("new"), self.held("cur")[:-3 if size > 20 else None], len(self.rows("unexec"))), (ids, [], len(self.rows("exec")) - (3 if size > 20 else 0)))
            again = self.ask("GET", "/inbox?id=" + API)[1]["messages"]
            self.assertEqual([(m["id"], m["body"]) for m in again], [(i, sent[i]) for i in ids])
            self.assertEqual((self.held("new"), self.ask("GET", "/inbox?id=" + API)[1]["messages"]), ([], []), "and once")
        # one that has read it all and keeps the connection has read it, and holds nobody up for long
        self.send("kept")
        t = time.monotonic()
        s, _ = ask("/inbox", 100)
        s.recv(65536)
        self.assertEqual(self.ask("GET", "/ping")[0], 200)
        time.sleep(2.5)
        s.close()
        self.send("next")
        self.assertEqual(([m["body"] for m in self.ask("GET", "/inbox?id=" + API)[1]["messages"]], self.logged().count("went before it had")), (["next"], broken))
        self.assertLess(time.monotonic() - t, 10)

    def test_a_client_that_stands_still_and_then_goes_has_not_read_its_mail(self):
        self.send("wanted")
        ids = self.held("new")
        with socket.create_connection(("127.0.0.1", self.port), timeout=20) as s:
            s.sendall(("GET /drain?id=%s HTTP/1.1\r\nX-Romp-Token: %s\r\n\r\n" % (API, TOKEN)).encode())
            s.recv(20)
            time.sleep(3)
            self.assertEqual((self.held("new"), self.record()), ([], ids), "in hand all the while")
        self.assertTrue(until(lambda: self.held("new") == ids), self.logged())
        self.assertEqual(self.record(), [])

    def test_mail_is_in_hand_until_its_reader_has_all_of_it(self):
        """While a slow client reads, no retry pass gives its mail to the session too; and a bus that is killed then leaves it on record."""
        self.end(self.bus)
        self.env["ROMP_POSTAL_RETRY"] = "1"
        self.up()
        for cut in (False, True):
            self.awake("asking")
            for i in range(8):
                self.send("%d" % i * 700000)
            ids = self.held("new")
            s = socket.create_connection(("127.0.0.1", self.port), timeout=20)
            s.sendall(("GET /drain?id=%s HTTP/1.1\r\nX-Romp-Token: %s\r\n\r\n" % (API, TOKEN)).encode())
            select.select([s], [], [], 20)
            self.awake()
            time.sleep(2.5)                                       # two passes of the retry loop
            self.assertEqual((self.held("new"), self.record(), self.kernel.handed), ([], ids, {}), "neither unread nor asked about")
            if cut:
                self.bus.kill()
                self.bus.wait(10)
                s.close()
                self.up()
                self.assertTrue(until(lambda: not self.record()), self.logged())
                self.assertEqual((dict(self.kernel.handed), self.held("new")), (dict.fromkeys(ids, 1), []), "nobody had read it")
            else:
                said = b"".join(iter(lambda: s.recv(1 << 20), b""))
                s.close()
                self.assertEqual([m["id"] for m in json.loads(said.partition(b"\r\n\r\n")[2])["messages"]], ids)
                self.assertTrue(until(lambda: not self.record()))
                self.assertEqual((self.held("new"), self.kernel.handed, self.rows("unexec")), ([], {}, []))

    def test_what_one_program_has_in_doubt_the_other_asks_about(self):
        """Handed over by exec from Rust to Python, and by a stop from Python to Rust, with a record of every kind."""
        self.end(self.bus)
        self.env["ROMP_POSTAL_RETRY"] = "1"
        log = self.state / "timeline/messages.jsonl"

        def plant(n, box, *rows):
            mid = "1766600000.%d_%s.testhost" % (n, "%032x" % n)
            if box:
                (self.state / "postal/mail" / WEB / box).mkdir(parents=True, exist_ok=True)
                (self.state / "postal/mail" / WEB / box / mid).write_text("From: api\nFrom-Id: %s\nDate: 2026-03-01T10:00:00+0000\nX-Kind: question\n\nplanted %d\n" % (API, n))
            with open(log, "a") as f:
                for ev in ("sent",) + rows:
                    f.write(json.dumps(dict({"t": 1766600000, "ev": ev, "id": mid}, **({"from": "api", "from_id": API, "to_id": WEB, "body": "planted %d" % n} if ev == "sent" else {}))) + "\n")
            return mid
        log.parent.mkdir(parents=True, exist_ok=True)
        for first, words, n in (("rust", "bus clients", 10), ("python", "clients", 20)):
            self.say(words)
            wanted = [plant(n, "new"), plant(n + 1, "cur"), plant(n + 2, "cur", "exec"), plant(n + 3, "new", "exec"), plant(n + 4, "cur", "exec", "unexec")]
            over = [plant(n + 5, "cur", "exec", "unexec", "bounced"), plant(n + 6, "")]
            (self.state / "postal/mail-in-doubt").mkdir(parents=True, exist_ok=True)
            (self.state / "postal/mail-in-doubt" / WEB).write_bytes("".join(i + "\n" for i in wanted + over).encode() + b"\xff\xfe\n../x\n")
            self.kernel.handed.clear()
            self.awake()
            self.kernel.is_mute = True                            # it takes all it is asked to, and says nothing
            self.up()
            self.assertEqual(self.serving(), first)
            self.assertTrue(until(lambda: "/deliver" in [a[1] for a in self.kernel.asked]), self.logged())
            self.assertNotEqual(self.record(WEB), [])
            if first == "rust":
                self.say("clients")
                self.assertTrue(until(lambda: self.serving() == "python"), self.logged())
                self.assertIsNone(self.bus.poll())
            else:
                self.bus.terminate()
                self.bus.wait(10)
                self.say("bus clients")
                self.up()
                self.assertEqual(self.serving(), "rust")
            self.kernel.is_mute = False
            self.assertTrue(until(lambda: self.record(WEB) == [] and not self.held("new", WEB) and len(self.kernel.handed) == 5, 30), (self.record(WEB), self.logged()[-3000:]))
            self.assertEqual(self.kernel.handed, dict.fromkeys(wanted, 1), first)
            sent = {r["id"]: "bounced" if r["bounced"] else "read" if r["exec"] else "pending" for r in self.ask("GET", "/sent?id=" + API)[1]["sent"]}
            self.assertEqual([sent[i] for i in wanted + over], ["read"] * 5 + ["bounced", "pending"], first)
            self.assertIn("2 entries of its record are no message ids", self.logged())
            self.end(self.bus)
            self.kernel.asked.clear()

    def test_every_character_is_mail_and_half_of_one_is_none(self):
        text = "a \U0010fffd\U0010f800\U0010f7ff\U0010ffff b \U0001f642"
        self.send(text)
        self.ask("POST", "/heartbeat", {"id": "far-1", "name": "far \U0010f800 \ud83d"})
        said = self.ask("GET", "/agents?me=" + quote("\U0010f801"))[1]
        self.assertEqual(said["me"], "\U0010f801")
        [(_, name)] = [(a["id"], a["name"]) for a in said["agents"] if a["id"] == "far-1"]
        self.assertEqual(name, "far \U0010f800 \ud83d")
        [file] = (self.state / "postal/mail" / API / "new").iterdir()
        self.assertEqual(file.read_text(encoding="utf-8").partition("\n\n")[2], text + "\n")
        self.assertEqual([m["body"] for m in self.ask("GET", "/drain?id=" + API)[1]["messages"]], [text])
        with self.assertRaises(http.client.RemoteDisconnected):   # as Python, which cannot write it to a file
            self.ask("POST", "/send", b'{"to": "api", "from": "web", "from_id": "%s", "body": "cut \\ud83d", "kind": "question"}' % WEB.encode())
        self.assertIn("can't encode character '\\ud83d'", self.logged())
        self.assertEqual((self.held("new"), len(self.rows("sent"))), ([], 1))

    def test_a_kernel_that_does_not_answer_is_no_word_that_nobody_lives(self):
        self.assertEqual([a["name"] for a in self.ask("GET", "/agents")[1]["agents"]], ["web", "api"])
        self.kernel.shutdown(), self.kernel.server_close()
        status, said, _ = self.ask("GET", "/agents")
        self.assertEqual((status, list(said)), (503, ["error"]))
        self.assertIn("can't tell which sessions are live right now: the liveness source (the romp kernel) didn't answer", said["error"])

    def test_the_sessions_branches_are_asked_for_a_few_at_a_time_and_come_in_order(self):
        git = self.dir / "gits"
        git.mkdir()
        program(git / "git", "#!/bin/sh\n[ \"$2\" = /w/1 ] && exit 1\nsleep 0.4\necho \"on $2\"\n")
        self.end(self.bus)
        self.env["PATH"] = "%s:/usr/bin:/bin" % git
        self.kernel.sessions = [{"id": "s-%d" % i, "name": "s%d" % i, "state": "idle", "dir": "/w/%d" % i if i else ""} for i in range(10)]
        self.up()
        t = time.monotonic()
        rows = self.ask("GET", "/agents")[1]["agents"]
        took = time.monotonic() - t
        self.assertEqual([(r["name"], r["branch"], list(r)[-1]) for r in rows], [("s%d" % i, "on /w/%d" % i if i > 1 else "", "branch") for i in range(10)])
        self.assertLess(took, 8 * 0.4, "one after the other")


if __name__ == "__main__":
    unittest.main()

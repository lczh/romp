#!/usr/bin/env python3
"""The mail commands in Rust (rust/crates/romp-mail) against postal/postal_service.py's own: the same command line in the same world gives
the same stdout, stderr and exit code, asks the bus and the kernel the same, and leaves the same files. And bin/romp-mail, which starts
the one or the other.

A world is a state directory, a kernel that answers in some way, and the real bus Handler, in this process, on a port of its own, with
its clock and its ids held still. Each command runs twice, once as each program, on the world built anew. bin/romp-postal-service of the
checkout the commands run from is a few lines that note the call and start the real one, so a test knows when Rust left the work to it."""
import collections
import fcntl
import http.server
import json
import os
import py_compile
import random
import resource
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

from romp_load import load_source

from tests import test_postal_hook_box_after_clear as hb         # the module the suite runs, not a second load of it: both would share one bus module
from tests.conftest import restore_env

REPO = Path(__file__).resolve().parent.parent
REAL = REPO / "rust" / "target" / "ext" / "romp-mail"
TOKEN = "mail-client-test-token"                                # invented, never a real credential
TOP = Path(tempfile.mkdtemp())
ROOT = TOP / "state" / "romp"
_prior = {k: os.environ.get(k) for k in ("XDG_STATE_HOME", "ROMP_SERVE_TOKEN", "ROMP_SESSIONS_FILE")}
os.environ["XDG_STATE_HOME"] = str(TOP / "state")
os.environ.pop("ROMP_STATE_DIR", None)
os.environ["ROMP_SERVE_TOKEN"] = TOKEN
os.environ.pop("ROMP_SESSIONS_FILE", None)
try:
    pm = load_source("romp_postal_for_mail_client", str(REPO / "bin" / "romp-postal-service"))
finally:
    for _k, _v in _prior.items():
        restore_env(_k, _v)

NOW = 1790000000
NOWHERE = 1                                                     # a port that refuses
WEB, API, DOCS, THREAD, TWIN = ("%s1e7a90-3b2d-4f68-9e41-0a7d2c8b6f%02d" % (p, i) for i, p in enumerate(("5c", "8f", "a1", "b2", "a1")))
WEB_NOW, WEB_OLD, STRANGER = "0c5e7a90-3b2d-4f68-9e41-0a7d2c8b6f13", "1d5e7a90-3b2d-4f68-9e41-0a7d2c8b6f14", "2e5e7a90-3b2d-4f68-9e41-0a7d2c8b6f15"
MARK = "<!-- " + "romp-msg" + "-id: x -->"
BODIES = ("please rebase", "two\n\nparts\n", "", "\n\n\n", "a\r\nb\rc\r\n", b"caf\xe9 \xff\xf0\x9f ok", "é 日本 \U0001F642 \u2028 x\u0085y", "\x1b[31mred\x1b[0m\x00\x07 \x1c",
          "says " + MARK, "x" * 200000, "é" * 90000, " spaces  ")
WORDS = ("rebase", "the", "é", "\U0001F642", "", " ", "\u3000", "\x1f", "a\nb", "a\r\nb", '"quoted"', "back\\slash", "--id", "--kind", "%s 100%", "x" * 3000)


# postal_service.py run again and again: a process that has its imports and its compiled source forks for each command line, which costs a
# tenth of a start. The fork sees the environment, the arguments and the standard files of a start of its own.
FORKS = """
import http.server, json, os, sys, tempfile, time, urllib.request
src, out, err = sys.argv[1:]
code = compile(open(src, encoding="utf-8").read(), src, "exec")
for line in sys.stdin:
    args, env = json.loads(line)
    pid = os.fork()
    if not pid:
        break
    print(os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]), flush=True)
else:
    os._exit(0)
for fd, path in enumerate((os.devnull, out, err)):
    os.dup2(os.open(path, (os.O_WRONLY | os.O_CREAT | os.O_TRUNC) if fd else os.O_RDONLY, 0o600), fd)
os.environ.clear()
os.environ.update(env)
time.tzset()
sys.argv = [src, *args]
exec(code, {"__name__": "__main__", "__file__": src})
"""


class Recorder(http.server.BaseHTTPRequestHandler):
    """The kernel's stand-in: `mode` says how it answers."""
    def log_message(self, *a):
        pass

    def answer(self, status, body, length=None):
        self.send_response(status)
        self.send_header("Content-Length", str(len(body) if length is None else length))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        w = self.server.world
        w.asked.append(("kernel", "GET", self.path, self.headers.get("X-Romp-Token"), None, ""))
        u = urlparse(self.path)
        if u.path == "/sessions/by-fsid":
            fsid = parse_qs(u.query)["fsid"][0]
            status, row = w.by_fsid.get(fsid, (404, {"ok": False, "error": "no session\n  has %s" % fsid}))
            return self.answer(status, json.dumps(row).encode())
        kind, *what = w.kernel
        if kind == "says":
            return self.answer(*what)
        if kind == "cut":
            return self.answer(200, b"[{", 900)
        if kind == "hangs up":
            return None
        rows = w.rows if "threads=1" in u.query else [r for r in w.rows if not (isinstance(r, dict) and r.get("thread"))]
        return self.answer(200, json.dumps(rows).encode())

    def do_POST(self):
        w = self.server.world
        body = self.rfile.read(int(self.headers["Content-Length"]))
        w.asked.append(("kernel", "POST", self.path, self.headers.get("X-Romp-Token"), self.headers.get("Content-Type"), body))
        kind, *what = w.working
        if kind == "says":
            return self.answer(*what)
        if kind == "cut":
            return self.answer(200, b"{", 9)
        if kind == "waits":
            time.sleep(what[0])


class Bus(pm.Handler):
    """The real bus, whose answers can go wrong on the way out, after it has done what was asked."""
    def _send(self, obj, code=200, close=False):
        w = self.server.world
        path = urlparse(self.path).path
        kind, *what = w.fault if path != "/ping" else ("",)
        if not kind:
            return super()._send(obj, code, close)
        if kind == "hangs up":
            self.close_connection = True
            return None
        body, length = json.dumps(obj).encode(), None
        if kind == "cut":
            length = len(body)
            body = body[:length // 2]
        else:
            code, body = what
        self.send_response(code)
        self.send_header("Content-Length", str(len(body) if length is None else length))
        self.end_headers()
        self.wfile.write(body)

    def parse_request(self):
        ok = super().parse_request()
        if ok:
            self.server.world.asked.append(("bus", self.command, self.path, self.headers.get("X-Romp-Token"), self.headers.get("Content-Type"), ""))
        return ok

    def _body(self):
        data = super()._body()
        self.server.world.asked.append(("bus body", json.dumps(data)))
        return data


class BusServer(pm._LoopbackServer):
    """One request after the other, each to its end. The bus answers first, then settles what it handed out and tells the kernel what it has
    to tell; and what a client asks next would cross that in an order nobody can compare."""
    def __init__(self, *a):
        super().__init__(*a)
        self.open, self.turned = 0, threading.Condition()

    def count(self, n):
        with self.turned:
            self.open += n
            self.turned.notify_all()

    def process_request(self, request, address):
        self.rest()
        self.count(1)
        super().process_request(request, address)

    def process_request_thread(self, request, address):
        try:
            super().process_request_thread(request, address)
        finally:
            self.count(-1)

    def rest(self):
        with self.turned:
            assert self.turned.wait_for(lambda: not self.open, 60), "the bus does not come to rest"


Ran = collections.namedtuple("Ran", "code out err asked files fell")


class World:
    """What both programs find. `files` maps a path under STATE to its bytes, or to a function that makes it."""
    def __init__(self):
        self.files, self.rows, self.by_fsid, self.env, self.modes = {}, [], {}, {}, {}
        self.kernel, self.working, self.fault = ("lists",), ("says", 200, b'{"ok": true}'), ("",)
        self.peers, self.beats, self.asked = {}, {}, []
        self.put("serve-token", TOKEN + "\n", 0o600)
        self.put("serve-token.lock", "", 0o600)
        self.put("rust-mail", "clients\n")

    def put(self, path, data, mode=0o644):
        self.files[path] = data if isinstance(data, bytes) else data.encode() if isinstance(data, str) else json.dumps(data).encode()
        self.modes[path] = mode

    def mail(self, sid, mid, text):
        self.put("postal/mail/%s/new/%s" % (sid, mid), text)

    def build(self):
        clean(ROOT)
        ROOT.mkdir(parents=True)
        for path, data in self.files.items():
            p = ROOT / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        for path, mode in sorted(self.modes.items(), reverse=True):   # what is in a directory before the directory
            (ROOT / path).chmod(mode)
        self.asked = []
        for table in (pm.STREAKS, pm.HEARTBEATS, pm.PEERS, pm.PEER_STATE, pm._REFUSAL_SAID):
            table.clear()
        pm.HEARTBEATS.update(self.beats)
        for host, (up, rows) in self.peers.items():
            pm.PEERS[host] = {"port": 1, "up": up, "at": NOW}
            pm.PEER_STATE[host] = {"presence": rows, "epoch": 1, "seenAt": NOW - 9}
        pm._FLAGS_LAST[0], pm._FLAGS_FAULT_SAID[0] = None, False
        pm._unique = iter("1790000000.1_%032x.here" % n for n in range(99)).__next__


def clean(root):
    for d, dirs, _ in os.walk(root):
        for name in dirs:
            os.chmod(os.path.join(d, name), 0o755)
    shutil.rmtree(root, ignore_errors=True)


def left(root):
    out = {}
    for d, dirs, names in os.walk(root):
        for name in dirs + names:
            p = os.path.join(d, name)
            mode = os.lstat(p).st_mode
            try:
                out[os.path.relpath(p, root)] = (mode, os.readlink(p) if os.path.islink(p) else Path(p).read_bytes() if name in names else None)
            except PermissionError:
                out[os.path.relpath(p, root)] = (mode, "closed")
    return out


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class TwoPrograms(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.co = TOP / "checkout"
        shutil.rmtree(cls.co, ignore_errors=True)
        (cls.co / "bin").mkdir(parents=True)
        (cls.co / "rust/target/ext").mkdir(parents=True)
        shutil.copy2(REPO / "bin/romp-mail", cls.co / "bin")
        shutil.copy2(REAL, cls.co / "rust/target/ext")
        (cls.co / "postal").mkdir()                              # what a program made from another postal_service.py leaves everything to
        (cls.co / "postal/postal_service.py").symlink_to(REPO / "postal/postal_service.py")
        cls.fell = TOP / "fell"
        service = cls.co / "bin/romp-postal-service"
        compiled = py_compile.compile(str(REPO / "postal/postal_service.py"), cfile=str(TOP / "postal_service.pyc"), doraise=True)   # most of its start is this
        service.write_text("#!/bin/sh\necho x >> '%s'\nexec '%s' -S '%s' \"$@\"\n" % (cls.fell, sys.executable, compiled))
        service.chmod(0o755)
        (TOP / "home/.claude").mkdir(parents=True, exist_ok=True)
        cls.forks = subprocess.Popen([sys.executable, "-S", "-W", "ignore", "-c", FORKS, str(REPO / "postal/postal_service.py"), str(TOP / "out"), str(TOP / "err")], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     text=True, cwd=TOP)
        cls.kernel = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
        cls.bus = BusServer(("127.0.0.1", 0), Bus)
        cls.bus.handle_error = lambda *a: None                   # the bus trips over some of these worlds itself; its client hears that
        cls.held, cls.around = dict(vars(pm)), {k: os.environ.get(k) for k in ("no_proxy", "ROMP_SESSIONS_FILE")}
        os.environ["no_proxy"] = "*"                             # as for the commands (run_one): the bus asks the kernel from in here
        os.environ.pop("ROMP_SESSIONS_FILE", None)               # other test files leave theirs, and the bus would list those sessions
        pm.time = SimpleNamespace(time=lambda: NOW, gmtime=lambda: time.gmtime(NOW), strftime=time.strftime, sleep=time.sleep, time_ns=time.time_ns)
        pm._iso_now = lambda: "2026-09-21T10:13:20-0400"
        pm._push = pm._wake_when_ready = lambda *a: None
        pm._git_branch = lambda d: {"/w/web": "main", "/w/api": "api-2"}.get(d, "")
        pm.self_host = lambda: "here"
        pm._log = lambda m: None
        for s in (cls.kernel, cls.bus):
            threading.Thread(target=s.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.forks.stdin.close()
        cls.forks.wait(10)
        cls.forks.stdout.close()
        for s in (cls.kernel, cls.bus):
            s.shutdown()
            s.server_close()
        vars(pm).update(cls.held)
        for k, v in cls.around.items():
            restore_env(k, v)
        clean(TOP / "state")

    def run_one(self, w, program, args, **files):
        w.build()
        self.kernel.world = self.bus.world = w
        self.fell.unlink(missing_ok=True)
        kernel_port = NOWHERE if w.kernel[0] == "down" else self.kernel.server_address[1]
        pm.KERNEL_BASE = "http://127.0.0.1:%d" % kernel_port
        env = {"PATH": "/usr/bin:/bin", "HOME": str(TOP / "home"), "XDG_STATE_HOME": str(TOP / "state"), "ROMP_POSTAL_PORT": str(self.bus.server_address[1]),
               "ROMP_KERNEL_PORT": str(kernel_port), "TZ": "America/New_York", "LANG": "en_US.UTF-8",
               "no_proxy": "*", **w.env}                         # or urllib asks macOS for its proxies, which a fork cannot
        env = {k: v for k, v in env.items() if v is not None}
        if program == "a fork":
            self.forks.stdin.write(json.dumps([list(args), env]) + "\n")
            self.forks.stdin.flush()
            code = int(self.forks.stdout.readline())
            self.bus.rest()
            return Ran(code, (TOP / "out").read_bytes(), (TOP / "err").read_bytes(), list(w.asked), left(ROOT), True)
        p = subprocess.run([str(self.co / "bin" / program), *args], env=env, stdin=subprocess.DEVNULL, timeout=60, cwd=TOP,
                           **{"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, **files})
        self.bus.rest()
        return Ran(p.returncode, p.stdout, p.stderr, list(w.asked), left(ROOT), self.fell.exists())

    def both(self, w, *args, falls=False, launched=True):
        """Run it as each program and hold the two against each other. `falls`: whether Rust leaves it to Python. `launched`: through
        bin/romp-mail."""
        # where Python fails, or reads its locale, it is started as a user would start it
        py = self.run_one(w, "romp-postal-service" if falls or "LC_ALL" in w.env else "a fork", args)
        rs = self.run_one(w, "romp-mail" if launched else "../rust/target/ext/romp-mail", args)
        self.hold_against(py, rs, falls, "\nargs %r\nenv %r\nkernel %r fault %r\n" % (args, w.env, w.kernel, w.fault))
        return rs

    def hold_against(self, py, rs, falls, told):
        for f in ("code", "out", "err"):
            self.assertEqual(getattr(rs, f), getattr(py, f), f + told)
        asked = rs.asked
        if rs.fell:                                              # it may have looked before it left; it asked for nothing to be done
            looked, asked = asked[:len(asked) - len(py.asked)], asked[len(asked) - len(py.asked):]
            for q in looked:
                self.assertTrue(q[1] == "GET" and q[2].startswith(("/ping", "/sessions")), (q, told))
        self.assertEqual(asked, py.asked, told)
        self.assertEqual({k: v for k, v in rs.files.items() if py.files.get(k) != v}, {k: v for k, v in py.files.items() if rs.files.get(k) != v}, told)
        self.assertEqual(rs.fell, falls, "left to Python: %s%s" % (rs.fell, told))

    # ---- random worlds

    def world(self, r):
        w = World()
        w.rows = [{"id": WEB, "name": "web", "state": r.choice(("working", "idle", "")), "dir": "/w/web", "working": r.choice(("", "the parser é", "a\nb")), "lastSid": WEB_NOW, "backend": "sdk"},
                  {"id": API, "name": r.choice(("api", "api", "Ünï tests", "web", "", None)), "state": "waiting", "dir": r.choice(("/w/api", "", "/none")), "working": "routes", "lastSid": API, "bg": "#1"}]
        w.rows += r.sample([{"id": DOCS, "name": "docs"}, {"id": TWIN, "name": "docs", "state": "working"}, {"id": "", "name": "none"}, {"name": "no id"},
                            {"id": THREAD, "name": "web-comment-1", "thread": True, "parent": r.choice((WEB, WEB, "gone", None)), "state": "idle", "working": "a note", "lastSid": THREAD}], r.randrange(5))
        r.shuffle(w.rows)
        w.by_fsid = {WEB_OLD: r.choice(((200, w.rows[0]), (200, w.rows[0]), (409, {"ok": False, "error": "two claim it"}), (200, {"ok": False}), (200, []), (200, {"id": "../x", "name": "x"})))}
        for sid, name in ((WEB, "web\t/w\t#1"), (API, " api \n"), (WEB_OLD, "web of old\t"), (STRANGER, r.choice(("a stranger\t/x", "", "\t", b"\xff\t")))):
            if r.random() < .7:
                w.put("names/" + sid, name)
        w.kernel = r.choice((("lists",),) * 8 + (("down",), ("hangs up",), ("cut",), ("says", 200, b"not json"), ("says", 200, b'{"rows": 1}'), ("says", 200, b""), ("says", 503, b'{"ok": false, "error": "the  tag\\nstore"}'),
                                                ("says", 503, json.dumps({"error": "é " * 300}).encode()), ("says", 500, b"<h1>oh\xff no</h1>"), ("says", 403, b"")))
        w.working = r.choice((("says", 200, b'{"ok": true}'),) * 4 + (("says", 200, b'{"ok": false}'), ("says", 200, b""), ("says", 200, b"null"), ("says", 409, b"no such\n session"), ("cut",), ("hangs up",)))
        me = r.choice((WEB, WEB, WEB_NOW, WEB_OLD, API, THREAD, STRANGER, "../" + WEB, " %s\n" % WEB, " ", None))
        w.env["CLAUDE_CODE_SESSION_ID"] = me
        if me in (" ", None) or r.random() < .2:
            w.env["CODEX_THREAD_ID"] = r.choice((None, "", " ", "t-1", "t-1", "t-2", "t-3", "t-4", "t-5", "t-9"))
            w.put("codex/registry.json", r.choice(({API: {"tid": "t-1"}, "s2": {"tid": "t-2", "dead": True}, "s3": {"tid": "t-3"}, "s3b": {"tid": "t-3", "dead": False}, "../s": {"tid": "t-4"}, "s5": 1, DOCS: {"tid": "t-1", "dead": 1}},) * 5
                                                  + ([], "{\"a\": 1,\n é", b"\xff", "\ufeff{}", "")), r.choice((0o644,) * 9 + (0,)))
            if r.random() < .1:
                del w.files["codex/registry.json"], w.modes["codex/registry.json"]
        if r.random() < .5:
            w.put("session-flags.json", r.choice(({}, {WEB: {"postalServiceOff": True}}, {API: {"postalOff": 1}}, {WEB: {"postalServiceOff": False}, THREAD: {"threadMail": True}}, {WEB: []}, [], "{", b"\xff{", "")), r.choice((0o644,) * 9 + (0,)))
        elif r.random() < .1:
            w.put("session-flags.json.corrupt-1", "{")
        w.put("sdk/%s.json" % THREAD, {"threadOf": WEB, "lastSid": THREAD})
        if r.random() < .7:
            w.put("sdk/%s.json" % WEB, r.choice(({"lastSid": WEB_NOW, "alive": True},) * 6 + ({"lastSid": WEB_NOW, "threadOf": "?"}, {}, [], "{\"lastSid\": ", b"\xff")), r.choice((0o644,) * 12 + (0,)))
        for sid in (WEB, WEB, API, THREAD, STRANGER, WEB_NOW):
            for i in range(r.choice((0, 0, 1, 1, 3))):
                w.mail(sid, "17%02d.%s" % (r.randrange(40), i), self.letter(r))
        if r.random() < .06:
            w.modes["postal/mail/%s/new" % WEB] = 0
            w.files.setdefault("postal/mail/%s/new/x" % WEB, b"")
        if r.random() < .1:
            w.mail(WEB, "1799.closed", "From: x\n\nno")
            w.modes["postal/mail/%s/new/1799.closed" % WEB] = 0
        rows = []
        for i in range(r.randrange(24)):
            to = r.choice((API, WEB, STRANGER, "peer:far"))
            rows.append({"t": NOW - r.randrange(90000), "ev": "sent", "id": "m%d" % i, "from": "web", "from_id": r.choice((WEB, WEB, API)), "to_id": to, "body": "b"})
            if to == "peer:far":
                rows[-1]["toName"] = "far:ops"
                if r.random() < .6:
                    w.put("postal/outbox/far/m%d.json" % i, {"mid": "m%d" % i, "to": "ops", "frm": "web", "frm_id": rows[-1]["from_id"], "body": "b  c", **({"carried": NOW} if r.random() < .5 else {})})
            if r.random() < .2:
                rows[-1]["relayed"] = True
            for ev in r.sample(("exec", "recall", "relayed", "bounced", "unexec"), r.choice((0, 0, 1, 1, 2))):
                rows.append({"t": NOW - r.randrange(9000), "ev": ev, "id": "m%d" % i, **({"why": r.choice(("not published: no", "the far side said no", ""))} if ev == "bounced" else {})})
        if rows:
            w.put("timeline/messages.jsonl", "".join(json.dumps(x) + "\n" for x in rows) + r.choice(("", "{\"torn")))
        if r.random() < .4:
            w.peers["far"] = (r.random() < .5, [{"id": "far:" + STRANGER, "name": r.choice(("ops", "far:ops", "docs"))}, {"id": "", "name": ""}])
        if r.random() < .2:
            w.beats["hub:" + STRANGER] = ("beater", NOW - 5)
        if r.random() < .15:
            w.fault = r.choice((("cut",), ("hangs up",), ("says", 200, b"what"), ("says", 200, b""), ("says", 500, b"<h1>no</h1>"), ("says", 503, b'{"error": "inbox of x cannot be listed"}'), ("says", 404, b'{"error": null}'), ("says", 418, b"[]")))
        return w

    @staticmethod
    def letter(r):
        body = r.choice(BODIES)
        head = "".join(r.sample(["From: %s\n" % r.choice(("api", "api", "Ünï", "unknown", " ? ", "", "a\x1cFrom-Id: %s" % WEB)), "From-Id: %s\n" % r.choice((API, WEB, WEB, "ext:cron")), "Date: 2026-09-21T10:13:20-0400\n",
                                 "X-Kind: %s\n" % r.choice(("question", "delegate", "")), "X-Park: 1\n", "X-Relayed: romp\n", "X-From-Host: far\n", "no colon here\n", "from: later\n"], r.randrange(2, 9)))
        text = head.encode() + (b"\n" if r.random() < .95 else b"") + (body if isinstance(body, bytes) else body.encode()) + b"\n"
        return text.replace(b"\n", b"\r\n") if r.random() < .1 else text

    @staticmethod
    def line(r):
        to = r.choice(("web", "api", "docs", "Ünï tests", "ghost", "far:ops", "ops", "here:api", "far:nobody", API, API[:8], WEB, "a1", "", "it's", "100%s"))
        words = [r.choice(WORDS) for _ in range(r.choice((0, 1, 1, 2, 2, 3, 6)))]
        flags = []
        for _ in range(r.choice((0, 1, 1, 2, 3))):
            flags += r.choice((["--kind", "question"], ["--kind", "Delegate "], ["--kind", "coordinate"], ["--kind", "delegate"], ["--kind", "ask"], ["--kind"], ["--tracked"], ["--from", "cron-1"], ["--from", "two words"],
                               ["--from", "x" * 33], ["--from"], ["--from", "é"], ["--from", " ok_ "]))
        ids = r.choice((WEB, WEB_NOW, WEB_NOW, API, STRANGER, "a b/é", "../x", ""))
        return r.choice((["send", *flags, to, *words],) * 6 + (["inbox"], ["inbox", "--id", "x"], ["recv"], ["peek"], ["agents"], ["ls"], ["working", *words], ["working", "routes", "é"], ["sent"], ["sent"], ["recall"], ["recall", to], ["recall", to, "m1"],
                         ["recall", "far:ops"], ["drain", "--id", ids], ["drain", "--id", ids], ["drain", "--id", ids], ["drain"], ["drain", "--id"], ["wake", "--id", ids], ["wake"], ["inbox"], ["peek"], ["agents"], []))

    def test_random_command_lines_in_random_worlds(self):
        seen, first, n = collections.Counter(), int(os.environ.get("ROMP_MAIL_FIRST", "0")), int(os.environ.get("ROMP_MAIL_CASES", "260"))
        for seed in range(first, first + n):
            r = random.Random(seed)
            w, args = self.world(r), self.line(r)
            if args[:1] in (["drain"], ["wake"]):
                w.env["ROMP_SID"] = r.choice((WEB, WEB, WEB, None, " ", API, "../x"))
            with self.subTest(seed=seed):
                ran = self.both(w, *args, launched=False)
                seen[args[0] if args else ""] += 1
                seen["out" if ran.out else "quiet"] += 1
        if n >= 260:
            self.assertGreater(min(seen[k] for k in ("send", "inbox", "peek", "agents", "working", "sent", "recall", "drain", "wake", "out", "quiet")), 2, seen)

    # ---- what a random world does not hold, or must hold for sure

    def plain(self, **env):
        w = World()
        w.rows = [{"id": WEB, "name": "web", "lastSid": WEB_NOW}, {"id": API, "name": "api"}]
        w.env = {"CLAUDE_CODE_SESSION_ID": WEB, **env}
        w.mail(WEB, "1", "From: api\nFrom-Id: %s\n\nhello\n" % API)
        return w

    def test_what_rust_leaves_to_python(self):
        def token(data=None, mode=0o600, link=False):
            w = self.plain()
            w.put("serve-token", data if data is not None else TOKEN, mode)
            if link:
                w.build_, w.build = w.build, lambda: (w.build_(), (ROOT / "serve-token").rename(ROOT / "kept"), (ROOT / "serve-token").symlink_to(ROOT / "kept"))
            return w
        odd_rows = self.plain()
        odd_rows.rows.append(5)
        cases = [(self.plain(ROMP_POSTAL_PORT=str(NOWHERE)), "drain --id " + WEB), (self.plain(ROMP_POSTAL_PORT=str(NOWHERE)), "ensure"), (self.plain(ROMP_POSTAL_PORT=str(NOWHERE)), "agents"),
                 (self.plain(ROMP_POSTAL_PORT="x"), "inbox"), (self.plain(ROMP_POSTAL_PORT=""), "help"), (self.plain(ROMP_POSTAL_POLL="1.5"), "help"), (self.plain(ROMP_POSTAL_PEERS="0", SSH_TTY="1"), "agents"), (self.plain(), "what"), (self.plain(), "remote"),
                 (self.plain(), "drain --id \udcff"),
                 (token(mode=0o644), "peek"), (token(mode=0o640), "inbox"), (token(data=""), "help"), (token(link=True), "inbox"), (token(data=b"\xff"), "inbox"), (token(data="a\nb"), "peek"), (odd_rows, "sent")]
        for word in ("", "mcp bus", "client", "clients-not"):
            w = self.plain()
            w.put("rust-mail", word)
            cases.append((w, "inbox"))
        w = self.plain()
        del w.files["rust-mail"], w.modes["rust-mail"]
        cases.append((w, "peek"))
        for w, line in cases:
            with self.subTest(line=line, env=w.env, token=w.files["serve-token"]):
                if w.files["serve-token"] == b"":                # a token made anew is another each time
                    for program in ("romp-postal-service", "romp-mail"):
                        ran = self.run_one(w, program, line.split())
                        self.assertEqual((ran.code, ran.fell, ran.err.count(b"minting")), (0, True, 1))
                    continue
                self.both(w, *line.split(), falls=True)

    def test_what_it_does_itself(self):
        for env in ({}, {"ROMP_SERVE_TOKEN": " %s " % TOKEN}, {"XDG_STATE_HOME": None, "ROMP_STATE_DIR": "%s//./" % ROOT}, {"LC_ALL": "C", "LANG": None}, {"ROMP_POSTAL_PEERS": "1"}, {"TZ": "Asia/Kolkata"}):
            for line in ("drain --id %s" % WEB, "sent", "send api hi") + (() if env else ("inbox", "peek", "agents", "working x", "recall api", "wake", "ensure", "help")):
                w = self.plain(**env)
                w.put("rust-mail", "bus\n\tclients  mcp")
                w.put("timeline/messages.jsonl", json.dumps({"t": NOW, "ev": "sent", "id": "m", "from_id": WEB, "to_id": API, "body": "b"}) + "\n")
                with self.subTest(line=line, env=env):
                    self.both(w, *line.split())

    def test_the_traps(self):
        """What random worlds reach too seldom to be sure of, each by itself."""
        gone = {"CLAUDE_CODE_SESSION_ID": None}
        registry = {API: {"tid": "live"}, "s2": {"tid": "ended", "dead": True}, "s3": {"tid": "two"}, "s4": {"tid": "two"}, "../s": {"tid": "bad"}}
        cases = []

        def case(name, *lines, files=(), modes=(), falls=False, working=None, peers=(), more=(), own=None, kernel=("lists",), **env):
            for line in lines:
                w = self.plain(**env)
                for path, data in dict(files).items():
                    w.put(path, data)
                w.modes.update(modes)
                w.kernel = kernel
                w.working, w.peers, w.rows = working or w.working, dict(peers), ([own, *w.rows[1:]] if own else w.rows) + list(more)
                cases.append((name, w, line if isinstance(line, list) else line.split(), falls))
        for thread in ("live", "ended", "two", "bad", "unknown", " "):
            case("codex " + thread, "send --from cron api hi", "send api hi", "inbox", "working x", "sent", "recall api", "agents", files={"codex/registry.json": registry}, CODEX_THREAD_ID=thread, **gone)
        case("codex, no registry", "send --from cron api hi", "peek", CODEX_THREAD_ID="live", **gone)
        case("codex, a registry of another kind", "peek", files={"codex/registry.json": []}, CODEX_THREAD_ID="live", **gone)
        case("codex, a comma too many", "peek", files={"codex/registry.json": '{"a": {"tid": "live"},}'}, falls=True, CODEX_THREAD_ID="live", **gone)   # words of Python's version
        case("codex, torn", "peek", files={"codex/registry.json": '{"a": 1,\n'}, CODEX_THREAD_ID="live", **gone)
        case("codex, closed", "peek", files={"codex/registry.json": registry}, modes={"codex/registry.json": 0}, CODEX_THREAD_ID="live", **gone)
        ops, sent = [{"id": "far:" + STRANGER, "name": "ops"}], {"t": NOW, "ev": "sent", "id": "m1", "from_id": WEB, "to_id": "peer:far", "toName": "far:ops"}
        for up in (True, False):
            case("a peer that is %s" % ("up" if up else "down"), "send far:ops hi", "send --kind delegate --tracked ops hi", "sent", "recall far:ops", "agents", peers={"far": (up, ops)},
                 files={"timeline/messages.jsonl": json.dumps(sent) + "\n", "postal/outbox/far/m1.json": {"mid": "m1", "to": "ops", "frm_id": WEB, "body": "b"}})
        case("carried off", "sent", "recall far:ops", files={"timeline/messages.jsonl": json.dumps(sent) + "\n", "postal/outbox/far/m1.json": {"mid": "m1", "to": "ops", "frm_id": WEB, "body": "b", "carried": NOW}})
        case("sent", "send api hi", "send --kind delegate --tracked api hi there", "send --kind question " + API, "send --kind question %s é" % API, "send --kind coordinate %s x" % API[:8], "send here:api x", "send --from cron api x",
             "send web x", "send ghost x")
        case("a thread listed", "agents", files={"session-flags.json": {THREAD: {"threadMail": True}}}, more=[{"id": THREAD, "name": "t", "thread": True, "parent": "gone", "working": "x", "state": "idle"}])
        halves = {"id": WEB, "name": "w\ud83d \U0010f800\udfff", "lastSid": WEB_NOW}                     # half a pair, a character of the last ones, and another half
        case("a name no file can hold", "send api hi", "working \U0010f800", "inbox", "recall api", own=halves)
        case("a session with a number for an id", "send api hi", "agents", "inbox", more=[{"id": 5, "name": "five"}])
        case("no session", "send api hi", "send --from cron api hi", "inbox", "working x", "drain", **gone)
        case("every body", "drain --id " + WEB, "peek", files={"postal/mail/%s/new/%d" % (WEB, 100 * i + n): text.replace(b"\n", b"\r\n") if n else text
                                                              for i, b in enumerate(BODIES) for text in [b"From: api\nFrom-Id: x\nX-Park: 1\n\n" + (b if isinstance(b, bytes) else b.encode())] for n in (0, 1)})
        case("one's own", "inbox", files={"postal/mail/%s/new/2" % WEB: "From: web\nFrom-Id: %s\n\nmine\n" % WEB})
        case("an inbox that cannot be listed", "drain --id " + WEB, "inbox", modes={"postal/mail/%s/new" % WEB: 0})
        case("after a clear", "drain --id " + WEB_NOW, "wake --id " + WEB_NOW, files={"sdk/%s.json" % WEB: {"lastSid": WEB_NOW}}, ROMP_SID=WEB)
        case("a child of the session", "drain --id " + STRANGER, "wake --id " + STRANGER, files={"sdk/%s.json" % WEB: {"lastSid": WEB_NOW}}, ROMP_SID=WEB)
        case("a record that cannot be read", "drain --id " + WEB_NOW, files={"sdk/%s.json" % WEB: "{"}, ROMP_SID=WEB)
        for who in (WEB_NOW, STRANGER):
            case("after a clear, or a child, and a silent kernel", "inbox", "sent", "agents", "recall api", "send api hi", kernel=("hangs up",), ROMP_SID=WEB, CLAUDE_CODE_SESSION_ID=who,
                 files={"sdk/%s.json" % WEB: {"lastSid": WEB_NOW}, "names/" + WEB: "web\t/w/web\n", "postal/mail/%s/new/m1" % WEB: "From: api\n\nhello\n",
                        "timeline/messages.jsonl": json.dumps({"t": NOW, "ev": "sent", "id": "m2", "from_id": WEB, "to_id": API}) + "\n"})
        case("said once, by the one that ends it", "drain --id " + WEB_NOW, files={"sdk/%s.json" % WEB: "{"}, falls=True, ROMP_SID=WEB, ROMP_POSTAL_PORT=str(NOWHERE))
        case("white space of Python's", ["send", "api", "\x1f \u3000"], ["send", "--from", "\x1cok", "api", "hi"], ["working", "\x1f"])
        case("twenty sent", "sent", files={"timeline/messages.jsonl": "".join(json.dumps({"t": NOW + 60 * i, "ev": "sent", "id": "m%d" % i, "from_id": WEB, "to_id": API}) + "\n" for i in range(20))})
        case("mail off", "send api hi", "send --from cron api hi", files={"session-flags.json": {WEB: {"postalServiceOff": True}}})
        case("a thread's own", "send api hi", "send --from cron api hi", files={"sdk/%s.json" % WEB: {"threadOf": API}})
        case("a thread let out", "send api hi", files={"sdk/%s.json" % WEB: {"threadOf": API}, "session-flags.json": {WEB: {"threadMail": True}}})
        case("a session's record closed", "send api hi", files={"sdk/%s.json" % WEB: "{}"}, modes={"sdk/%s.json" % WEB: 0})
        for name, data in (("torn", "{"), ("of another kind", "[]")):
            case("flags " + name, "send api hi", files={"session-flags.json": data})
        for text in ('{"a": 1,}', '{"a": [1, ]}', '{"a\\u0041'):
            case("flags whose fault has other words in 3.13: " + text, "send api hi", files={"session-flags.json": text}, falls=True)
        case("a session's record with a comma too many", "drain --id " + WEB_NOW, files={"sdk/%s.json" % WEB: '{"lastSid": 1,\n}'}, falls=True, ROMP_SID=WEB)
        case("flags moved aside", "send api hi", files={"session-flags.json.corrupt-1": "{"})
        for said in ((200, b"null"), (200, b'{"ok": false}'), (409, b"no\n such")):
            case("a note not taken", "working x", ["working", " "], working=("says", *said))
        for name, w, args, falls in cases:
            with self.subTest(name, args=args[:3]):
                ran = self.both(w, *args, falls=falls, launched=falls or " " in "".join(args))   # the launcher where it could split a word
                self.assertTrue(ran.out or ran.err or args[0] in ("drain", "wake", "inbox"), "nothing said")

    def test_a_bus_gone_between_two_questions(self):
        said = []
        for program in ("romp-postal-service", "romp-mail"):
            w = self.plain()
            gone = http.server.HTTPServer(("127.0.0.1", 0), type("Once", (http.server.BaseHTTPRequestHandler,), {"do_GET": lambda h: (h.server.socket.close(), h.wfile.write(b"HTTP/1.0 200 OK\r\n\r\n{}")),
                                                                                                             "log_message": lambda *a: None}))
            port = str(gone.server_address[1])
            w.env["ROMP_POSTAL_PORT"] = port
            t = threading.Thread(target=gone.handle_request, daemon=True)
            t.start()
            ran = self.run_one(w, program, ["peek"])
            t.join(10)
            said.append((ran.code, ran.out, ran.err.replace(port.encode(), b"PORT")))
        self.assertEqual(said[0], said[1])
        self.assertIn(b"can't reach the Romp Postal Service bus at http://127.0.0.1:PORT ([Errno ", said[1][2])

    def test_the_listing_can_come_from_a_file(self):
        for text in (json.dumps([{"id": WEB, "name": "file's own"}, {"id": THREAD, "name": "t", "thread": True, "parent": WEB}]), "{}", "no"):
            w = self.plain(ROMP_SESSIONS_FILE=str(ROOT / "rows.json"))
            w.put("rows.json", text)
            os.environ["ROMP_SESSIONS_FILE"] = w.env["ROMP_SESSIONS_FILE"]       # the bus's, which is in this process
            self.addCleanup(os.environ.pop, "ROMP_SESSIONS_FILE", None)
            for line in ("agents", "peek", "working x"):
                self.both(w, *line.split())

    def test_mail_is_handed_over_once_whatever_the_answer_does(self):
        for fault in (("cut",), ("hangs up",), ("says", 200, b"what"), ("says", 500, b"")):
            for line in ("drain --id " + WEB, "inbox", "send api hi", "recall api", "wake"):
                w = self.plain()
                w.fault = fault
                ran = self.both(w, *line.split())
                self.assertEqual(sum(q[0] == "bus" and q[2] != "/ping" for q in ran.asked), 1, (fault, line))

    def test_an_answer_that_is_no_bus_s_is_never_nothing(self):
        for said in (b"[]", b"[5]", b'"text"', b"null", b'{"messages": 5, "agents": "x", "sent": {"a": 1}, "removed": 1}'):
            for line in ("inbox", "peek", "agents", "sent", "recall api", "send api hi", "drain --id " + WEB):
                w = self.plain()
                w.fault = ("says", 200, said)
                py, rs = (self.run_one(w, program, line.split()) for program in ("a fork", "romp-mail"))
                with self.subTest(line=line, said=said):         # Python ends in a traceback
                    self.assertEqual((rs.code, rs.out, rs.fell), (py.code, py.out, False), rs.err)
                    self.assertEqual(b"is not the Romp Postal Service: " + said[:2] in rs.err, b"Traceback" in py.err, (rs.err, py.err))

    def test_a_kernel_that_answers_a_note_with_no_object_has_not_confirmed_it(self):
        w = self.plain()
        w.working = ("says", 200, b"[]")
        py, rs = (self.run_one(w, program, ["working", "routes"]) for program in ("a fork", "romp-mail"))
        self.assertEqual((rs.code, rs.out, rs.fell), (py.code, py.out, False), "Python ends in a traceback")
        self.assertIn(b"may not be published", rs.err)

    def test_an_answer_that_cannot_be_written_is_said_to_be_lost(self):
        """Python says so too, in a traceback; the exit codes are its own."""
        gone, full = "[Errno 32] Broken pipe", "[Errno 27] File too large"
        for size, line, done in ((9, "inbox", None), (9, "drain --id " + WEB, None), (9, "peek", ""), (9, "help", ""), (9, "send api hi", "[romp mail] delivered to 'api'"), (9, "working x", "[romp mail] working: x"),
                                 (9, "recall api", "[romp mail] nothing to recall"), (30000, "inbox", None), (30000, "peek", "")):
            for why in (gone, full) if size > 9 else (gone,):
                w = self.plain()
                w.mail(WEB, "2", "From: api\n\n%s\n" % ("x" * size))
                ran = []
                for program in ("romp-postal-service", "romp-mail"):
                    if why == gone:
                        r, out = os.pipe()
                        os.close(r)
                        files = {}
                    else:
                        out = os.open(TOP / "full", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                        files = {"preexec_fn": lambda: resource.setrlimit(resource.RLIMIT_FSIZE, (1024, 1024))}
                    ran.append(self.run_one(w, program, line.split(), stdout=out, **files))
                    os.close(out)
                    if why == full:
                        self.assertEqual((TOP / "full").stat().st_size, 1024)
                py, rs = ran
                with self.subTest(line=line, size=size, why=why):
                    self.assertEqual((rs.code, rs.files, rs.fell), (py.code, py.files, False), rs.err)
                    self.assertGreater(rs.code, 0)
                    self.assertIn(why.encode(), py.err)
                    if done is None:
                        self.assertTrue(all("postal/mail/%s/cur/%s" % (WEB, mid) in rs.files for mid in "12"))
                        done = "this mail counts as read now and is not shown again; it is in %s/postal/mail/%s/cur: 1, 2" % (ROOT, WEB)
                    self.assertTrue(rs.err.decode().startswith("[romp mail] the answer could not be written (%s)%s" % (why, ": " + done if done else "\n")), rs.err)

    def test_a_pipe_that_is_full_for_now_is_waited_for(self):
        w = self.plain()
        w.mail(WEB, "2", "From: api\n\n%s\nthe end\n" % ("x" * 200000))
        r, out = os.pipe()
        fcntl.fcntl(out, fcntl.F_SETFL, os.O_NONBLOCK)
        got = []

        def read():
            time.sleep(.5)
            with os.fdopen(r, "rb") as f:
                got.append(f.read())
        t = threading.Thread(target=read)
        t.start()
        ran = self.run_one(w, "romp-mail", ["inbox"], stdout=out)
        os.close(out)
        t.join(20)
        self.assertEqual((ran.code, ran.err), (0, b""))
        self.assertIn(b"x" * 200000 + b"\nthe end\n", got[0])

    def test_the_two_streams_in_one_come_in_pythons_order(self):
        for line in ("peek", "inbox", "agents", "sent", "working x", "send api hi", "recall api", "drain"):
            w = self.plain(CLAUDE_CODE_SESSION_ID=WEB_OLD)       # which the kernel does not know: one line on stderr
            w.mail(WEB_OLD, "1", "From: api\n\nhello\n")
            py, rs = (self.run_one(w, program, line.split(), stderr=subprocess.STDOUT) for program in ("romp-postal-service", "romp-mail"))
            with self.subTest(line=line):
                self.assertEqual((rs.code, rs.out, rs.fell), (py.code, py.out, False))
                self.assertTrue(rs.out.startswith(b"[postal] kernel refused GET "), rs.out)

    @unittest.skipIf(sys.platform.startswith("linux"), "one argument is 128 KB at most there, so no command line carries such a body")
    def test_a_body_past_the_limit_is_refused_and_goes_nowhere(self):
        w = self.plain()
        body = "é" * 190000                                      # 1.1 MB as JSON
        for program in ("romp-postal-service", "romp-mail"):     # which error is heard is a race in both: the bus closes with the body unread
            ran = self.run_one(w, program, ["send", "api", body])
            self.assertEqual((ran.code, ran.out, ran.fell), (1, b"", program != "romp-mail"))
            self.assertNotIn("postal/mail/" + API, ran.files)

    def test_a_kernel_that_does_not_answer_a_note(self):
        w = self.plain()
        w.working = ("waits", 3)
        self.both(w, "working", "routes")

    def test_without_the_program_the_launcher_runs_python(self):
        rust = self.co / "rust/target/ext/romp-mail"
        rust.rename(rust.with_suffix(".away"))
        try:
            self.both(self.plain(), "inbox", falls=True)
        finally:
            rust.with_suffix(".away").rename(rust)
        for cmd, cwd in ((["bin/romp-mail"], self.co), (["sh", "romp-mail"], self.co / "bin")):
            p = subprocess.run([*cmd, "help"], cwd=cwd, env={"PATH": "/bin", "HOME": str(TOP), "ROMP_STATE_DIR": str(ROOT), "ROMP_SERVE_TOKEN": "t"}, capture_output=True, text=True, timeout=60)
            self.assertEqual((p.returncode, p.stdout), (0, pm.USAGE + "\n"), p.stderr)


class Launcher(unittest.TestCase):
    """bin/romp-mail, and bin/romp's mail command, between two stand-ins: which one they start. Needs no Rust."""
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.co = self.dir / "a checkout"
        for d in ("bin", "rust/target/ext"):
            (self.co / d).mkdir(parents=True)
        for name in ("romp", "romp-mail"):
            shutil.copy2(REPO / "bin" / name, self.co / "bin")
        self.rust = self.co / "rust/target/ext/romp-mail"
        self.program(self.rust, "rust")
        self.program(self.co / "bin/romp-postal-service", "python")
        self.env = {"PATH": "/usr/bin:/bin", "HOME": str(self.dir / "home")}

    def program(self, path, name):
        path.write_text("#!/bin/sh\necho %s \"$#\" \"$@\"\n" % name)
        path.chmod(0o755)

    def ran(self, *argv, cwd=None, **env):
        p = subprocess.run(argv, env={**self.env, **env}, cwd=cwd or self.dir, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        return p.stdout.split(" ")[0].strip(), p

    def started(self, **env):
        """By each way in, which must agree and pass the arguments on as they are."""
        said = set()
        for argv in ([self.co / "bin/romp-mail"], [self.co / "bin/romp", "mail"], [self.co / "bin/romp", "--mail"]):
            who, p = self.ran(*argv, "send", "a  b", "", "*", **env)
            self.assertEqual((p.stdout, p.returncode), ("%s 4 send a  b  *\n" % who, 0), p)
            said.add(who)
        self.assertEqual(len(said), 1, said)
        return said.pop()

    def test_without_a_setting_nothing_depends_on_the_program(self):
        torn = b"\xcf\xfa\xed\xfe\x0c\x00\x00\x01" + bytes(4000)          # the head of a program of macOS, and no more of it
        for data in (None, torn, b"\x7fELF\2\1\1", b""):
            if data is not None:
                self.rust.write_bytes(data)
            self.assertEqual(self.started(), "python", data)

    def test_the_setting_is_found_where_the_programs_look_for_it(self):
        for env, root in (({}, "home/.local/state/romp"), ({"XDG_STATE_HOME": ""}, "home/.local/state/romp"), ({"XDG_STATE_HOME": "%s/x y" % self.dir}, "x y/romp"),
                          ({"XDG_STATE_HOME": "%s/x y" % self.dir, "ROMP_STATE_DIR": "%s/own" % self.dir}, "own"), ({"XDG_STATE_HOME": "%s/x y" % self.dir, "ROMP_STATE_DIR": ""}, "x y/romp")):
            setting = self.dir / root / "rust-mail"
            with self.subTest(env=env):
                self.assertEqual(self.started(**env), "python")
                setting.parent.mkdir(parents=True, exist_ok=True)
                setting.write_text("")
                self.assertEqual(self.started(**env), "rust")
                self.rust.chmod(0o644)
                self.assertEqual(self.started(**env), "python", "one that is not built")
                self.rust.chmod(0o755)
                setting.unlink()

    def test_it_is_found_from_wherever_it_is_typed(self):
        (self.dir / "home/.local/state/romp").mkdir(parents=True)
        (self.dir / "home/.local/state/romp/rust-mail").write_text("clients")
        (self.dir / "elsewhere").mkdir()
        (self.dir / "elsewhere/romp").symlink_to(self.co / "bin/romp")          # and the rest of the checkout's programs on PATH
        for argv, cwd, path in ((["bin/romp-mail"], ".", ""), (["bin/romp", "mail"], ".", ""), (["sh", "romp-mail"], "bin", ""), (["bash", "romp", "mail"], "bin", ""), (["romp", "mail"], "rust", "../bin:"),
                                ([self.dir / "elsewhere/romp", "mail"], ".", "%s/bin:" % self.co)):
            with self.subTest(argv=argv):
                who, p = self.ran(*argv, "help", cwd=self.co / cwd, PATH=path + self.env["PATH"])
                self.assertEqual(who, "rust", p)

    def test_the_seam_of_the_tests_comes_first(self):
        self.program(self.dir / "mock", "mock")
        self.assertEqual(self.ran(self.co / "bin/romp", "mail", "x", ROMP_POSTAL_BIN=str(self.dir / "mock"))[0], "mock")

    def test_a_directory_that_is_gone_is_told_of_no_oftener(self):
        said = []
        for seam in (str(self.co / "bin/romp-postal-service"), ""):               # what romp ran before bin/romp-mail, and what it runs
            gone = self.dir / "gone"
            gone.mkdir()
            who, p = self.ran("/bin/sh", "-c", 'rmdir "$PWD"; exec "$@"', "sh", self.co / "bin/romp", "mail", "help", cwd=gone, ROMP_POSTAL_BIN=seam)
            self.assertEqual(who, "python", p)
            said.append(p.stderr)
        self.assertEqual(said[1], said[0])


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class HooksOnRust(hb.TurnEndDrainAfterClear, hb.ReviveWakeAfterClear):
    """The hooks after a /clear, as test_postal_hook_box_after_clear.py runs them, with the commands on Rust."""
    def setUp(self):
        super().setUp()
        setting = hb.ps.STATE.parent / "rust-mail"
        setting.write_text("clients")
        self.addCleanup(setting.unlink)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""The per-session mail server in Rust (rust/crates/romp-mail, `mcp`) against postal/postal_service.py's own: over the same pipes, in the
same worlds, for the same bytes, both write the same, say the same on stderr, ask the bus and the kernel the same in the same order, leave
the same files and end with the same code.

The worlds, the kernel's stand-in and the real bus Handler are test_romp_mail_client.py's. A session is one server of each program, with
an environment of its own; the worlds change around it from one sequence of messages to the next. A sequence is cut into reads anywhere and
ends with a ping, whose answer says that all before it is done."""
import json
import os
import py_compile
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from tests import test_romp_mail_client as mc                    # the module the suite runs: both would share one bus module
from tests.test_romp_mail_client import API, DOCS, MARK, NOWHERE, REAL, REPO, ROOT, STRANGER, THREAD, TOKEN, TOP, WEB, WEB_NOW, WEB_OLD, World, clean, left, pm

END = "the end of a sequence"
VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25", "", "9", "é\ud800")
IDS = (0, 1, -7, 10 ** 30, "a", "", "é \ud83d", 1.5, -0.0, 1e22, float("nan"), True, False, [1, None], {"b": 2, "a": ["it's"]})
ODD = (0, 5, 1.0, 1e400, True, False, "", " ", "text", [], ["text"], [1, "it's \u00ad\u200b\u0301\udfff"], {}, {"get": 1, "\ud800": None}, "a\udc00b")
TOOLS = ("send_message", "check_inbox", "list_agents", "set_working", "check_sent", "recall_message")


class Talk:
    """One server, and what it has said so far."""
    def __init__(self, argv, env, err):
        self.err = open(err, "wb+")
        self.p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.err, env=env, cwd=TOP, bufsize=0)
        self.guard = threading.Timer(90, self.p.kill)            # an answer that never comes ends the wait for it, and the test
        self.guard.daemon = True
        self.guard.start()
        self.out, self.told = os.fdopen(os.dup(self.p.stdout.fileno()), "rb"), 0

    def write(self, *pieces, close=False):
        """From a thread: a server that waits for its answers to be read does not read on."""
        def run():
            try:
                for piece in pieces:
                    self.p.stdin.write(piece) if isinstance(piece, bytes) else time.sleep(piece)
                if close:
                    self.p.stdin.close()
            except OSError:
                pass
        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t

    def until(self, last):
        """The lines up to the one that is the answer `last`, without it; or all there are."""
        out = b""
        while True:
            line = self.out.readline()
            if not line or line == last:
                return out, bool(line)
            out += line

    def said(self):
        """What came on stderr since this was last asked."""
        self.err.seek(self.told)
        text = self.err.read()
        self.told += len(text)
        return text

    def close(self):
        self.guard.cancel()
        for f in (self.p.stdin, self.p.stdout, self.out, self.err):
            try:
                f.close()
            except OSError:
                pass
        if self.p.poll() is None:
            self.p.kill()
        self.p.wait(10)


class Bus(mc.Bus):
    def do_POST(self):
        super().do_POST()
        self.server.beats += self.path == "/heartbeat"


def answer(i, result):
    return json.dumps({"jsonrpc": "2.0", "id": i, "result": result}).encode() + b"\n"


def ask(i, method, **params):
    return json.dumps({"jsonrpc": "2.0", "id": i, "method": method, "params": params}).encode() + b"\n"


def tool(i, name, **arguments):
    return ask(i, "tools/call", name=name, arguments=arguments)


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class TwoServers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        mc.TwoPrograms.setUpClass.__func__(cls)                  # the kernel's stand-in, the bus, and a clock that stands still
        cls.bus.RequestHandlerClass = Bus
        cls.co = TOP / "a checkout for mcp"
        cls.compiled = py_compile.compile(str(REPO / "postal/postal_service.py"), cfile=str(TOP / "mcp.pyc"), doraise=True)
        cls.checkout()

    @classmethod
    def tearDownClass(cls):
        mc.TwoPrograms.tearDownClass.__func__(cls)
        shutil.rmtree(cls.co, ignore_errors=True)

    def setUp(self):
        self.checkout()                                          # a test may have changed it

    @classmethod
    def checkout(cls):
        """<co> as an installed checkout, with an interpreter that notes what it is asked to run."""
        shutil.rmtree(cls.co, ignore_errors=True)
        for d in ("bin", "postal", "rust/target/ext"):
            (cls.co / d).mkdir(parents=True)
        shutil.copy2(REPO / "bin/romp-mail", cls.co / "bin")
        shutil.copy2(REPO / "postal/postal_service.py", cls.co / "postal")
        os.symlink("../postal/postal_service.py", cls.co / "bin/romp-postal-service")
        shutil.copy2(REAL, cls.co / "rust/target/ext")
        cls.runs = cls.co / "runs"
        cls.python = cls.co / "python"
        cls.python.write_text("#!/bin/sh\necho \"${ROMP_POSTAL_LOCAL-unset} $*\" >> '%s'\nexec '%s' \"$@\"\n" % (cls.runs, sys.executable))
        cls.python.chmod(0o755)

    def ran(self):
        """What Python was asked to run since this was last asked, and with which word of the session's being local."""
        text = self.runs.read_text() if self.runs.exists() else ""
        self.runs.unlink(missing_ok=True)
        return text.replace(str(self.co.resolve()) + "/", "").replace(str(self.co) + "/", "").splitlines()

    def enter(self, w):
        w.put("rust-mail", w.setting if hasattr(w, "setting") else "mcp")
        w.build()
        self.kernel.world = self.bus.world = w

    def env(self, w, **more):
        port = NOWHERE if w.kernel[0] == "down" else self.kernel.server_address[1]
        pm.KERNEL_BASE = "http://127.0.0.1:%d" % port
        env = {"PATH": "/usr/bin:/bin", "HOME": str(TOP / "home"), "XDG_STATE_HOME": str(TOP / "state"), "ROMP_POSTAL_PORT": str(self.bus.server_address[1]), "ROMP_KERNEL_PORT": str(port),
               "TZ": "America/New_York", "LANG": "en_US.UTF-8", "no_proxy": "*", "ROMP_POSTAL_HEARTBEAT_TTL": "9000", "ROMP_MAIL_PYTHON": str(self.python), **w.env, **more}
        return {k: v for k, v in env.items() if v is not None}

    def start(self, program, w, **more):
        """The server, once it has told the bus of its session, if it has one."""
        self.enter(w)
        self.bus.beats = 0
        argv = [sys.executable, "-S", self.compiled, "mcp"] if program == "python" else [str(self.co / "bin/romp-mail"), "mcp"]
        t = Talk(argv, self.env(w, **more), TOP / "err")
        self.addCleanup(t.close)
        self.assertEqual(self.exchange(t, []), b"")
        if self.env(w, **more).get("ROMP_POSTAL_LOCAL") != "1" and self.knows_itself(w):
            self.wait_for(lambda: self.bus.beats)
            time.sleep(0.05)                                     # the answer is on its way back
        return t

    @staticmethod
    def knows_itself(w):
        env = w.env
        if (env.get("CLAUDE_CODE_SESSION_ID") or "").strip():
            return True
        rows = json.loads(w.files["codex/registry.json"]) if w.files.get("codex/registry.json", b"")[:2] == b'{"' and w.modes["codex/registry.json"] else {}
        return bool((env.get("CODEX_THREAD_ID") or "").strip()) and len([k for k, r in rows.items() if r != 1 and r.get("tid") == env["CODEX_THREAD_ID"] and not r.get("dead")]) == 1 \
            and not any(r != 1 and r.get("tid") == env["CODEX_THREAD_ID"] and "/" in k for k, r in rows.items())

    def wait_for(self, fact, within=20):
        end = time.time() + within
        while not fact():
            self.assertLess(time.time(), end, "in time")
            time.sleep(0.005)

    def exchange(self, t, pieces, end=True):
        """Say these and hear the answers. `end` False: the pieces end the server."""
        last = ask(END, "ping")
        writer = t.write(*pieces, *([last] if end else []), close=not end)
        out, came = t.until(answer(END, {}) if end else None)
        self.assertEqual(came, end, "the server lives" if end else "the server ends")
        writer.join(20)
        self.bus.rest()
        return out

    # ---- random sessions

    @staticmethod
    def arguments(r, name):
        def one(*usual):
            return r.choice(usual) if r.random() < .85 else r.choice((*ODD, None))
        args = {}
        if name == "send_message":
            args = {"to": one("api", "api", API, "docs", "web", "ghost", "far:ops", "Ünï tests", API[:8]), "body": one("please rebase", "é \U0001f642\n\n", MARK, "%s 100%", " ", "x" * r.choice((3000, 70000)) if r.random() < .3 else "hi"),
                    "kind": one("delegate", "coordinate", "question", " Question\n", "DELEGATE", "ask")}
            if r.random() < .4:
                args["tracked"] = one(True, True, False)
            if r.random() < .05:
                args["from_id"] = API
        elif name == "set_working":
            args = {"text": one("the parser", "é \U0001f642", "", " \x1f", "100%s")}
        elif name == "recall_message":
            args = {"to": one("api", "far:ops", "docs", ""), "id": one("m1", "m2", "", "1790000000.1")}
        for k in list(args):
            if r.random() < .12:
                del args[k]
        return args if r.random() < .93 else r.choice((*ODD, None))

    def message(self, r):
        """One line without its end."""
        if r.random() < .08:
            return r.choice((b"", b" \t", b"\x1c\xc2\xa0", b"{", b"no", b"{\"id\": 1, \"method\": \"ping\"", b"\xff\xfe", b"\xef\xbb\xbf{\"id\": 1, \"method\": \"ping\"}", b"{'id': 1}", b"{\"id\": 1, \"method\": \"pi\nng\"}",
                             b"{\"id\": %s, \"method\": \"ping\"}" % (b"1" * 4301), b"{\"id\": 1} {}", b"[" * 200000))
        msg = {"jsonrpc": "2.0"}
        if r.random() < .93:
            msg["id"] = r.randrange(1000) if r.random() < .6 else r.choice((*IDS, None))
        method = r.choice(("tools/call",) * 14 + ("initialize", "initialize", "ping", "tools/list", "notifications/initialized", "notifications/cancelled", "resources/list", "Ping", "é%s", "\udfff", *r.sample(ODD, 1), None))
        if r.random() < .98:
            msg["method"] = method
        params = {}
        if method == "initialize":
            params = {"protocolVersion": r.choice(VERSIONS), "capabilities": {"roots": {"listChanged": True}}, "clientInfo": {"name": "x", "version": "1"}}
            if r.random() < .2:
                params["protocolVersion"] = r.choice((*ODD, *IDS, None))
            elif r.random() < .2:
                del params["protocolVersion"]
        elif method == "tools/call":
            name = r.choice(TOOLS + TOOLS[:1] * 6)
            params = {"name": name, "arguments": self.arguments(r, name), "_meta": {"progressToken": 1}}
            if r.random() < .06:
                params["name"] = r.choice(("nope", "send_message ", *ODD, None))
            if r.random() < .06:
                del params[r.choice(("name", "arguments"))]
        if r.random() < .06:
            params = r.choice((*ODD, None))
        if r.random() < .95:
            msg["params"] = params
        line = json.dumps(msg, ensure_ascii=r.random() < .5).encode("utf-8", "surrogatepass")          # a half of a pair as three bytes: not UTF-8
        if r.random() < .05:
            line = line.replace(b"e", b"\xe9", 1) if r.random() < .5 else line.replace(b'"id"', b'"id": 5, "id"')
        return line + r.choice((b"",) * 9 + (b"\r", b"  "))

    @staticmethod
    def pieces(r, data):
        """The same bytes in one write or many, a few of them apart in time."""
        cuts = sorted(r.randrange(len(data) + 1) for _ in range(r.choice((0, 0, 1, 2, 5)))) if data else []
        out = []
        for a, b in zip([0, *cuts], [*cuts, len(data)]):
            out += [data[a:b], *([.002] if r.random() < .3 else [])]
        return out

    def session(self, seed, steps):
        """What happens to one session: its worlds, the pieces that are said in each, and how it ends."""
        r = random.Random(seed)
        make = lambda: mc.TwoPrograms.world(mc.TwoPrograms, r)
        worlds = [make() for _ in range(steps + 1)]
        env = worlds[0].env
        if not (env.get("CLAUDE_CODE_SESSION_ID") or "").strip() and r.random() < .6:
            env["CODEX_THREAD_ID"] = "t-1"
        registry = {API: {"tid": "t-1"}, "s2": {"tid": "t-2", "dead": True}, "s3": {"tid": "t-3"}, "s3b": {"tid": "t-3"}, "../s": {"tid": "t-4"}}
        down = r.random() < .08
        for w in worlds:
            w.env = env
            if r.random() < .5:                                  # nothing wrong in it
                w.kernel, w.working, w.fault = ("lists",), ("says", 200, b'{"ok": true}'), ("",)
                for path in ("session-flags.json", "sdk/%s.json" % WEB):
                    w.files.pop(path, None), w.modes.pop(path, None)
                w.peers["far"] = (True, [{"id": "far:" + STRANGER, "name": "ops"}])
                w.mail(API, "m1", "From: web\nFrom-Id: %s\n\nto be taken back\n" % WEB)
            elif r.random() < .2:
                w.fault = ("says", 503, b'{"error": "inbox of x cannot be listed"}')
            if "CODEX_THREAD_ID" in env and r.random() < .8:
                w.put("codex/registry.json", registry)
            if down:
                w.kernel = ("down",)
            elif w.kernel == ("down",):
                w.kernel = ("lists",)
        said = [self.pieces(r, b"".join(self.message(r) + b"\n" for _ in range(r.choice((1, 2, 4, 8, 14))))) for _ in worlds]
        last = b"".join(self.message(r) + b"\n" for _ in range(3))
        last += r.choice((b"", b"", self.message(r), b"{\"id\": 7, \"meth", b"[" + ask(1, "ping")[:-1] + b"]\n" + ask(2, "ping"), b"null\n" + ask(2, "ping"), b"5\n", b"\"ping\""))
        return worlds, said, last

    def run_session(self, program, worlds, said, last):
        got = []
        for i, (w, pieces) in enumerate(zip(worlds, said)):
            if i == 0:
                t = self.start(program, w)
            else:
                self.enter(w)
            out = self.exchange(t, pieces)
            got.append((out, re.sub(rb"(refused since )\d\d:\d\d", rb"\1HH:MM", t.said()), list(w.asked), left(ROOT)))
        w.asked = []
        out = self.exchange(t, [last], end=False)
        code = t.p.wait(20)
        return got + [(out, t.said().splitlines()[-1:] if code else t.said(), list(w.asked), code)]

    def test_random_messages_in_random_worlds(self):
        first, n, steps = int(os.environ.get("ROMP_MAIL_FIRST", "0")), int(os.environ.get("ROMP_MAIL_CASES", "20")), 12
        text = b""
        for seed in range(first, first + n):
            worlds, said, last = self.session(seed, steps)
            py, rs = (self.run_session(program, worlds, said, last) for program in ("python", "rust"))
            for i, (a, b) in enumerate(zip(py, rs)):
                text += a[0]
                with self.subTest(seed=seed, step=i):
                    self.hold_against(a, b, worlds[min(i, steps)], said[i] if i <= steps else last)
            self.assertEqual(self.ran(), [], "nothing was left to Python")
        if n >= 20:
            words = ("Delivered to '", "Message to '", "Need both", "Need 'kind'", "No new messages", "romp-msg-id", "live romp session", "set_working needs", "Published", "Your recent sent", "Unknown tool",
                     "method not found", "internal error: 'list'", "protocolVersion", "inputSchema")
            self.assertEqual([word for word in words if json.dumps(word)[1:-1].encode() not in text], [], "never seen")

    def hold_against(self, py, rs, w, said):
        for what, x, y in zip(("written", "stderr", "asked", "left"), py, rs):
            if what == "written":                                # Python 3.14's words for one of its errors
                x = x.replace(b"is not a container or iterable", b"is not iterable")
            if what == "asked":                                  # the bus posts its notices after its answer, while the server asks the kernel on
                x, y = (sorted(asked, key=lambda q: "/postal-notice" in q) for asked in (x, y))
            self.same(what, x, y, "\nenv %r\nkernel %r fault %r working %r\nsaid %.2000r" % (w.env, w.kernel, w.fault, w.working, said))

    def same(self, what, x, y, told):
        if x != y and isinstance(x, bytes):
            pairs = [(a, b) for a, b in zip(x.split(b"\n"), y.split(b"\n")) if a != b] or [(len(x), len(y))]
            self.fail("%s differs, Python then Rust:\n%.900r\n%.900r%s" % (what, *pairs[0], told))
        if isinstance(x, dict) and x != y:
            self.fail("%s differs: %.1500r%s" % (what, {k: (x.get(k), y.get(k)) for k in {*x, *y} if x.get(k) != y.get(k)}, told))
        self.assertEqual(x, y, what + told)

    # ---- what random ones may not reach

    @staticmethod
    def plain(**env):
        w = World()
        w.rows = [{"id": WEB, "name": "web", "lastSid": WEB_NOW}, {"id": API, "name": "api"}, {"id": DOCS, "name": "docs"}, {"id": STRANGER, "name": "docs"}]
        w.env = {"CLAUDE_CODE_SESSION_ID": WEB, **env}
        return w

    def both(self, worlds, said, last=b""):
        py, rs = (self.run_session(program, worlds, said, last) for program in ("python", "rust"))
        for i, (a, b) in enumerate(zip(py, rs)):
            with self.subTest(step=i):
                self.hold_against(a, b, worlds[min(i, len(worlds) - 1)], (*said, last)[i])
        self.assertEqual(self.ran(), [])
        return rs

    def test_every_answer_there_is(self):
        def world(**what):
            w = self.plain()
            for k, v in what.items():
                setattr(w, k, v)
            return w
        kept = world(peers={"far": (False, [{"id": "far:" + STRANGER, "name": "ops"}])})
        for i, more in enumerate(({"carried": mc.NOW}, {})):
            kept.put("postal/outbox/far/m%d.json" % i, {"mid": "m%d" % i, "to": "ops", "frm_id": WEB, "body": "b", **more})
        kept.put("timeline/messages.jsonl", "".join(json.dumps({"t": mc.NOW, "ev": "sent", "id": "m%d" % i, "from_id": WEB, "to_id": "peer:far", "toName": "far:ops"}) + "\n" for i in (0, 1)))
        waiting = world()
        waiting.mail(API, "m1", "From: web\nFrom-Id: %s\n\nto be taken back\n" % WEB)
        waiting.mail(WEB, "m2", "From: api\nFrom-Id: %s\nX-Kind: question\n\nhello \xe9\n" % API)
        send = lambda **a: tool(1, "send_message", **{"to": "api", "body": "hi", "kind": "coordinate", **a})
        say = lambda name, **a: tool(1, name, **a)
        inbox, sent, agents, note = say("check_inbox"), say("check_sent"), say("list_agents"), say("set_working", text="routes")
        steps = [
            (world(), send(), "Delivered to 'api'."), (world(), send(kind="question"), "as a question"), (world(), send(kind="delegate", tracked=True), "as a tracked"), (world(), send(kind="delegate"), "as a handoff"),
            (world(), send(kind="question", tracked=True), "as a question"), (world(), send(to=["api"]), "isError\": true"), (world(), send(tracked="yes" * 40), "'tracked' must be true or false, got"), (world(), send(to=None), "Need both"),
            (world(), send(kind=None), "Need 'kind'"), (world(), send(to="web"), "isError\": true"), (world(), send(to="docs"), "isError\": true"), (kept, send(to="far:ops"), "Message to 'far:ops'"),
            (kept, say("recall_message", to="far:ops"), "NOT recalled"), (kept, sent, "left for far"), (waiting, say("recall_message", to="api"), "Recalled 1"), (waiting, say("recall_message", id="m9"), "Nothing to recall"),
            (waiting, say("recall_message"), "Give 'to'"), (waiting, inbox + inbox, "No new messages"), (waiting, sent, "No messages sent"), (waiting, agents, "(you)"), (world(rows=[]), agents, "no live romp"),
            (world(fault=("says", 503, b'{"error": "inbox of x cannot be listed"}')), inbox, "cannot be read right now"), (world(fault=("says", 503, b'{"error": "no"}')), inbox, "could not be reached just now"),
            (world(fault=("hangs up",)), inbox + sent + agents + send() + say("recall_message", to="api"), "internal error: Remote end closed"), (world(fault=("says", 200, b"[]")), inbox + sent + agents, "'list' object has no"),
            (world(fault=("says", 200, b"[]")), send(), "Delivered to 'api'."), (world(fault=("says", 200, b"[1]")), send(), "'list' object has no"), (world(fault=("says", 200, b'{"note": "went to \\ud83d"}')), send(), "went to \\ud83d"),
            (world(), note, "Published"), (world(), say("set_working", text=" "), "Cleared your"), (world(), say("set_working"), "needs its `text`"), (world(), say("set_working", text=5), "'int' object has no attribute 'strip'"),
            (world(working=("says", 200, b"[]")), note, "'list' object has no"), (world(working=("hangs up",)), note, "note may not"), (world(working=("says", 409, b"no\n such")), say("set_working", text=""), "note may still"),
            (world(), ask(1, "tools/call", name=["x", "it's"]), "Unknown tool: ['x', "), (world(), ask(1, "tools/call", name=["\U0010f7ff\U0010f800\ud800\xad"]), "['\\\\U0010f7ff\\\\U0010f800\\\\ud800\\\\xad']"),
            (world(fault=("says", 500, b'{"error": "no \\ud83d \\udbfe\\udc00"}')), inbox + sent, "no \\ud83d \\udbfe\\udc00"), (world(kernel=("says", 200, b"")), inbox * 2, "No new messages"),
            (world(rows=[*world().rows, {"id": 5, "name": "five"}]), agents + send() + inbox, "Delivered to 'api'."),
            (world(), json.dumps({"id": 1, "method": "tools/call", "params": [1]}).encode() + b"\n", "'list' object has no attribute 'get'"),
            (world(kernel=("hangs up",)), agents, "can't tell which sessions are live right now: the liveness source (the romp kernel) didn't answer"),
            (world(kernel=("says", 503, b'{"error": "starting"}')), agents, 'saying: \\"starting\\". This is NOT a claim that there are none.'),
            (world(kernel=("hangs up",)), send() + note, "didn't answer"), (world(kernel=("says", 503, b"no")), inbox * 2, "No new messages")]
        got = self.both([w for w, *_ in steps], [[line] for _, line, _ in steps])
        for (w, line, word), (out, *_) in zip(steps, got):
            self.assertIn(word, out.decode(), line)
        for env, word in (({"CLAUDE_CODE_SESSION_ID": None}, "Not inside a romp session."), ({"CLAUDE_CODE_SESSION_ID": None, "CODEX_THREAD_ID": "gone"}, "did not resolve (CODEX_THREAD_ID is set but")):
            for out, *_ in self.both([self.plain(**env)], [[inbox, sent, agents, note, send(), say("recall_message", to="api")]])[:1]:
                self.assertEqual(out.count(word.encode()), 5 if "gone" in env.values() else 4)
                self.assertIn(b"Cannot send: this session's own identity", out)

    def test_an_answer_that_is_no_bus_s_is_never_nothing(self):
        """Python ends each of these in an exception, by its words; "No new messages." would hide mail."""
        for said in (b"5.5", b'"text"', b'{"a": 1}'):
            for program in ("python", "rust"):
                w = self.plain(ROMP_POSTAL_LOCAL="1")
                w.fault = ("says", 200, b'{"messages": %s, "agents": %s, "sent": %s, "removed": %s}' % ((said,) * 4))
                out = self.exchange(self.start(program, w), [tool(1, "check_inbox") + tool(2, "list_agents") + tool(3, "check_sent") + tool(4, "recall_message", to="api")]).splitlines()
                texts = [(a["result"]["isError"], a["result"]["content"][0]["text"][:16]) for a in map(json.loads, out)]
                self.assertEqual(texts, [(True, "internal error: ")] * 4, (program, said, out))

    def test_after_a_clear_it_is_still_the_same_session(self):
        w = self.plain(CLAUDE_CODE_SESSION_ID=WEB_OLD)
        w.by_fsid = {WEB_OLD: (200, w.rows[0])}
        w.mail(WEB, "m1", "From: api\n\nhello\n")
        gone = self.plain(**w.env)                               # nobody claims it: the id as it is, the refusal said once
        gone.mail(WEB_OLD, "m1", "From: api\n\nto the old one\n")
        silent = self.plain(CLAUDE_CODE_SESSION_ID=WEB_NOW, ROMP_SID=WEB)   # a kernel that restarts: the session's own record says whose transcript it is
        silent.kernel = ("hangs up",)
        silent.put("sdk/%s.json" % WEB, {"lastSid": WEB_NOW})
        silent.put("timeline/messages.jsonl", json.dumps({"t": mc.NOW, "ev": "sent", "id": "m2", "from_id": WEB, "to_id": API}) + "\n")
        silent.mail(WEB, "m1", "From: api\n\nwhile it restarts\n")
        got = self.both([w, gone], [[tool(1, "check_inbox"), tool(2, "send_message", to="api", body="hi", kind="question")], [tool(1, "check_inbox") * 2]])
        self.assertIn(b"hello", got[0][0])
        self.assertIn(b"to the old one", got[1][0])
        [(out, *_), *_] = self.both([silent], [[tool(1, "check_inbox") + tool(2, "check_sent")]])
        self.assertIn(b"while it restarts", out)
        self.assertIn(b"Your recent sent messages", out)
        self.assertEqual(sum(q[0] == "bus body" and '"from_id": "%s"' % WEB in q[1] for q in got[0][2]), 1)
        self.assertEqual(got[1][1].count(b"by-fsid"), 1)

    def test_how_it_ends(self):
        ping, half = ask(1, "ping"), ask(2, "ping")[:-1]
        for last, code, answers in ((b"", 0, 0), (ping, 0, 1), (half, 0, 1), (half[:-1], 0, 0), (ping + b"[" + half + b"]\n" + ping, 1, 1), (b"null\n" + ping, 1, 0), (b"[]", 1, 0), (b"7\n", 1, 0), (b'"ping"\n', 1, 0)):
            with self.subTest(last=last):
                got = self.both([self.plain(ROMP_POSTAL_LOCAL="1")], [[]], last)[-1]
                self.assertEqual((got[3], got[0].count(b"\n")), (code, answers))
        for lines in (ping * 2, b'{"method": "ping"}\n' * 2, b'{"method": "ping"}\n' + ping, b'{"method": "notifications/initialized"}\n', b""):
            ends = []
            for program in ("python", "rust"):
                w = self.plain(ROMP_POSTAL_LOCAL="1")
                t = self.start(program, w)
                t.p.stdout.close(), t.out.close()                # nobody listens any more
                t.write(lines, close=True)
                ends.append((t.p.wait(20), t.said().splitlines()[:1 if lines else 0]))
            self.assertEqual(ends[1], ends[0], lines)

    def test_long_lines_and_many_at_once(self):
        body = "é" * 150000                                      # 0.9 MB as JSON
        many = b"".join(ask(i, "ping") for i in range(3000))
        long = tool(1, "send_message", to="api", body=body, kind="coordinate")
        cut = [long[i:i + 60001] for i in range(0, len(long), 60001)]
        one = ask(3, "initialize", protocolVersion="2025-06-18")
        got = self.both([self.plain(ROMP_POSTAL_LOCAL="1") for _ in range(5)], [[many], cut, [many + long + many], [one[i:i + 1] for i in range(len(one))], [ask(4, "ping", x="y" * 5000000)]])
        self.assertEqual([g[0].count(b"\n") for g in got[:5]], [3000, 1, 6001, 1, 1])

    # ---- one program after the other

    def rust(self, w=None, **more):
        self.checkout()
        w = w or self.plain()
        t = self.start("rust", w, **more)
        self.assertEqual(self.ran(), [])
        return w, t

    def command(self, t):
        return subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(t.p.pid)], capture_output=True, text=True).stdout.strip()

    def says(self, t, body, *more):
        """Send mail through the server: it is delivered, by whichever program."""
        out = self.exchange(t, [tool(1, "send_message", to="api", body=body, kind="coordinate"), *more])
        self.assertIn(b"Delivered to 'api'.", out.splitlines()[0])
        return out

    def sent(self, w):
        """The mail that went out, and how often this session gave a sign of life."""
        bodies = [json.loads(q[1]) for q in w.asked if q[0] == "bus body"]
        return [b["body"] for b in bodies if "body" in b], sum("body" not in b for b in bodies)

    def test_the_setting_gone_python_goes_on(self):
        for how in ("empty", "another word", "gone"):
            w, t = self.rust()
            self.says(t, "one")
            setting = ROOT / "rust-mail"
            setting.unlink() if how == "gone" else setting.write_text("" if how == "empty" else "clients bus")
            pid = t.p.pid
            self.says(t, "two", tool(2, "send_message", to="api", body="three", kind="question"))
            self.assertEqual(self.ran(), ["1 bin/romp-postal-service mcp"], "it knows that this session is its bus's own")
            self.assertIn("postal-service mcp", self.command(t))
            self.says(t, "four")
            self.assertEqual((self.sent(w), t.p.pid), ((["one", "two", "three", "four"], 1), pid))
            t.p.stdin.close()
            self.assertEqual(t.p.wait(20), 0)

    def test_what_is_in_hand_is_done_before_another_program_takes_over(self):
        w, t = self.rust()
        whole = [tool(i, "send_message", to="api", body="n%d" % i, kind="coordinate") for i in range(6)]
        t.write(whole[0] + whole[1] + whole[2][:40]).join()
        for i in (0, 1):
            self.assertEqual(json.loads(t.out.readline())["id"], i)
        (ROOT / "rust-mail").write_text("")
        time.sleep(.2)
        self.assertEqual(self.ran(), [], "half a request is held")
        t.write(whole[2][40:] + whole[3] + whole[4][:9]).join()
        for i in (2, 3):
            self.assertEqual(json.loads(t.out.readline())["id"], i)
        time.sleep(.2)
        self.assertEqual(self.ran(), [])
        t.write(whole[4][9:]).join()
        self.assertEqual(json.loads(t.out.readline())["id"], 4)
        self.assertEqual(self.ran(), [])
        self.exchange(t, [whole[5]])
        self.assertEqual((self.ran(), self.sent(w)[0]), (["1 bin/romp-postal-service mcp"], ["n%d" % i for i in range(6)]))

    def test_a_session_its_bus_does_not_know_goes_on_beating(self):
        w = self.plain(CLAUDE_CODE_SESSION_ID=STRANGER[:-1] + "0")   # no such row
        w, t = self.rust(w)
        self.exchange(t, [tool(1, "check_inbox")])
        self.assertEqual(self.sent(w)[1], 2, "at the start and with the call")
        (ROOT / "rust-mail").write_text("")
        self.exchange(t, [])
        self.assertEqual(self.ran(), ["unset bin/romp-postal-service mcp"])
        self.wait_for(lambda: self.sent(w)[1] == 3)

    def test_another_python_file_or_another_build(self):
        w, t = self.rust()
        self.says(t, "one")
        service, build, other = self.co / "postal/postal_service.py", self.co / "rust/target/ext/romp-mail", self.co / "rust/target/ext/real"
        os.utime(service)                                        # touched, and the same
        shutil.copy2(build, other)
        self.says(t, "two")
        new = '#!/bin/sh\n[ "$1" = --fingerprint ] || echo "build ${ROMP_POSTAL_LOCAL-unset} $*" >> \'%s\'\nexec "${0%%/*}/real" "$@"\n' % self.runs
        self.put(build, new)
        pid = t.p.pid
        self.says(t, "three")
        self.assertEqual((self.ran(), t.p.pid), (["build 1 mcp"], pid), "a new build that is in step takes over")
        self.says(t, "four")
        build.unlink()                                           # it runs on without its file
        self.says(t, "five")
        self.assertEqual(self.ran(), [])
        self.changed(service)
        self.says(t, "six")
        self.assertEqual((self.ran(), self.sent(w)), (["1 bin/romp-postal-service mcp"], (["one", "two", "three", "four", "five", "six"], 1)))
        for bad in ("#!/bin/sh\nexit 1\n", "#!/bin/sh\necho 5 0000\n", "#!/no/such/shell\n", "nothing"):
            w, t = self.rust()
            self.put(build, bad)                                 # no reason for the one that runs to go
            self.says(t, "one")
            self.says(t, "two")
            self.assertEqual((self.ran(), t.said().count(b"does not run, or was made from another")), ([], 1), bad)
            self.changed(service)
            self.says(t, "three")
            self.assertEqual((self.ran(), self.sent(w)), (["1 bin/romp-postal-service mcp"], (["one", "two", "three"], 1)), bad)

    @staticmethod
    def changed(service, ago=9):
        """Another postal_service.py, that was written a while ago."""
        with open(service, "a") as f:
            f.write("\n")
        os.utime(service, (time.time() - ago,) * 2)

    def test_a_python_file_that_is_being_written_is_nothing_new_yet(self):
        w, t = self.rust()
        self.says(t, "0")
        service = self.co / "postal/postal_service.py"
        whole = service.read_bytes() + b"\n"
        with open(service, "wb") as f:
            f.write(whole[:200000])                              # which Python would run, and end
            f.flush()
            self.says(t, "1")
            self.assertEqual(self.ran(), [])
            f.write(whole[200000:])
        self.says(t, "2")
        self.assertEqual(self.ran(), [])
        os.utime(service, (time.time() - 3,) * 2)
        self.says(t, "3")
        self.assertEqual((self.ran(), self.sent(w)[0]), (["1 bin/romp-postal-service mcp"], ["0", "1", "2", "3"]))

    @staticmethod
    def put(path, text):
        """A program put in place as the build script does it."""
        new = path.with_suffix(".new")
        new.write_text(text)
        new.chmod(0o755)
        os.replace(new, path)

    def test_no_python_to_go_to(self):
        for way in ("no file", "no interpreter"):
            w, t = self.rust()
            service = self.co / "postal/postal_service.py"
            if way == "no file":
                service.rename(self.co / "away")
            else:
                self.put(self.python, "#!/no/such/shell\n")
            (ROOT / "rust-mail").write_text("")
            self.says(t, "one")                                  # it goes on
            self.assertIn(b"romp-mail: ", t.said())
            self.assertIn("romp-mail mcp", self.command(t))
            t.p.stdout.close(), t.out.close()
            t.write(ask(1, "ping"), close=True)
            self.assertEqual(t.p.wait(20), 120, "a closed pipe is still an error and no signal")

    def test_the_start_that_is_python_s(self):
        for name, env, setting, words in (("off", {}, "clients bus", "unset"), ("one bus", {"ROMP_POSTAL_PEERS": "off"}, "mcp", "unset"), ("a number", {"ROMP_POSTAL_POLL": " 5"}, "mcp", "unset"), ("known", {"ROMP_POSTAL_LOCAL": "1"}, "", "1")):
            self.checkout()
            w = self.plain(**env)
            w.setting = setting
            t = Talk([str(self.co / "bin/romp-mail"), "mcp"], (self.enter(w), self.env(w))[1], TOP / "err")
            self.addCleanup(t.close)
            self.says(t, name)
            self.assertEqual((self.ran(), self.sent(w)[0]), ([words + " bin/romp-postal-service mcp"], [name]))
        self.checkout()
        service = self.co / "postal/postal_service.py"
        service.write_text(service.read_text() + "\n")
        w = self.plain()
        t = Talk([str(self.co / "bin/romp-mail"), "mcp"], (self.enter(w), self.env(w))[1], TOP / "err")
        self.addCleanup(t.close)
        self.says(t, "out of step")
        self.assertEqual(self.ran(), ["unset bin/romp-postal-service mcp"])

    def test_known_to_be_local_it_never_beats(self):
        for program in ("python", "rust"):
            w = self.plain()
            t = self.start(program, w, ROMP_POSTAL_LOCAL="1")
            self.says(t, "one")
            self.assertEqual(self.sent(w), (["one"], 0))

    def test_after_a_quiet_minute_it_looks_as_a_start_does(self):
        w, t = self.rust(ROMP_POSTAL_TEST_REST_AFTER_MS="150")
        self.says(t, "one")
        pings = lambda: sum(q[:3] == ("bus", "GET", "/ping") for q in w.asked)
        before = pings()
        time.sleep(.3)
        token, w_token = ROOT / "serve-token", "another-invented-token"
        token.write_text(w_token)                                # a machine whose token was made anew
        real, pm.SERVE_TOKEN = pm.SERVE_TOKEN, w_token
        self.addCleanup(setattr, pm, "SERVE_TOKEN", real)
        self.says(t, "two")
        self.assertEqual((pings() - before, self.sent(w), self.ran()), (1, (["one", "two"], 1), []))
        time.sleep(.3)
        token.chmod(0o644)                                       # which is Python's to mend
        self.says(t, "three")
        self.assertEqual((self.ran(), self.sent(w)), (["1 bin/romp-postal-service mcp"], (["one", "two", "three"], 1)))

    def test_a_python_server_moves_over_at_its_first_quiet(self):
        quick = """import sys
src = sys.argv[1]; sys.argv = sys.argv[1:]
g = {"__name__": "a quick rest", "__file__": src}
exec(compile(open(src, encoding="utf-8").read(), src, "exec"), g)
g["MCP_REST_AFTER_S"] = .3
sys.exit(g["main"](sys.argv[1:]))"""
        def start(w, setting="mcp", **more):
            w.setting = setting
            self.enter(w)
            t = Talk([sys.executable, "-c", quick, str(self.co / "bin/romp-postal-service"), "mcp"], self.env(w, **more), TOP / "err")
            self.addCleanup(t.close)
            self.says(t, "one")
            return t
        self.checkout()
        w = self.plain()
        t = start(w)
        pid = t.p.pid
        self.wait_for(lambda: self.command(t).endswith("romp-mail mcp"))
        self.says(t, "two")
        self.assertEqual((self.sent(w)[0], self.sent(w)[1] < 3, self.ran()), (["one", "two"], True, []))
        beats = self.sent(w)[1]
        (ROOT / "rust-mail").write_text("")                      # and back, and it may move again
        self.says(t, "three")
        self.assertIn("romp-postal-service mcp", self.command(t))
        self.assertEqual((self.sent(w), t.p.pid), ((["one", "two", "three"], beats), pid))
        self.assertNotIn("ROMP_POSTAL_MCP_ASKED", subprocess.run(["ps", "-E", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout)
        real = REAL.read_bytes()
        for name, setting, build, more in (("off", "clients bus", real, {}), ("given back once", "mcp", real, {"ROMP_POSTAL_MCP_ASKED": "1"}), ("another state of the file", "mcp", b"#!/bin/sh\necho 5 00\n", {}), ("a build from before", "mcp", b"#!/bin/sh\nexit 2\n", {})):
            self.checkout()
            (self.co / "rust/target/ext/romp-mail").write_bytes(build)
            w = self.plain()
            t = start(w, setting, **more)
            time.sleep(1)
            self.assertIn("romp-postal-service mcp", self.command(t), name)
            self.says(t, "two")

    def test_the_end_of_a_quiet_session_starts_nothing(self):
        w, t = self.rust(ROMP_POSTAL_TEST_REST_AFTER_MS="100")
        self.says(t, "one")
        time.sleep(.2)
        (ROOT / "rust-mail").write_text("")
        asked = len(w.asked)
        t.p.stdin.close()
        self.assertEqual((t.p.wait(20), len(w.asked), self.ran()), (0, asked, []))

    def test_a_bus_that_is_down_is_python_s_to_start(self):
        w = self.plain()
        self.checkout()
        self.python.write_text("#!/bin/sh\necho \"${ROMP_POSTAL_LOCAL-unset} $*\" >> '%s'\ncat\necho not for the session\necho what went wrong >&2\nexit 1\n" % self.runs)
        self.enter(w)
        t = Talk([str(self.co / "bin/romp-mail"), "mcp"], self.env(w, ROMP_POSTAL_PORT=str(NOWHERE), ROMP_POSTAL_LOCAL="1"), TOP / "err")
        self.addCleanup(t.close)
        out = self.exchange(t, [ask(1, "ping"), tool(2, "check_inbox"), tool(3, "check_sent")]).splitlines()
        self.assertEqual(self.ran(), ["unset bin/romp-postal-service ensure"])
        self.assertEqual([json.loads(x)["id"] for x in out], [1, 2, 3], "its output is not in the protocol, and its input is not the session's")
        self.assertIn(b"internal error: can't reach the Romp Postal Service bus at http://127.0.0.1:%d" % NOWHERE, out[2])
        self.assertTrue(t.said().startswith(b"what went wrong\n"))

    def test_at_rest_it_is_small_and_still(self):
        w, t = self.rust()
        self.exchange(t, [ask(0, "initialize", protocolVersion="2025-06-18"), ask(1, "tools/list"), tool(2, "list_agents"), tool(3, "send_message", to="api", body="x" * 400000, kind="coordinate")])
        def usage():
            rss, cpu = subprocess.run(["ps", "-o", "rss=,time=", "-p", str(t.p.pid)], capture_output=True, text=True).stdout.split()
            return int(rss), cpu
        time.sleep(.3)
        size, cpu = usage()
        self.assertLess(size, 3072, "KB resident")
        if sys.platform == "darwin":
            threads = subprocess.run(["ps", "-M", "-p", str(t.p.pid)], capture_output=True, text=True).stdout.splitlines()[1:]
            self.assertEqual(len(threads), 1, "the thread that beats has ended")
        time.sleep(1)
        self.assertEqual(usage()[1], cpu)
        t.p.send_signal(signal.SIGTERM)
        self.assertEqual(t.p.wait(20), -signal.SIGTERM)


if __name__ == "__main__":
    unittest.main()

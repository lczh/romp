#!/usr/bin/env python3
"""Two mail buses, one scenario: what the comparison in tests/test_romp_mail_bus.py is made of.

A World is one bus as a process, with a state directory, a home, a port and a stand-in kernel of its own. A Scenario
plays the same seeded steps to two worlds and compares, after every step, everything the bus did: the answers, the files
under its state root, the rows of messages.jsonl, what the stand-in kernel was asked, and the bus's log. The first world
always runs postal/postal_service.py. The second runs the command in ROMP_BUS_SECOND (default: the same Python program).

    python3 tests/romp_mail_bus_harness.py --count 330 --jobs 2                     # Python against Python
    ROMP_BUS_SECOND=rust/target/ext/romp-mail python3 tests/romp_mail_bus_harness.py --count 330 --jobs 2
    python3 tests/romp_mail_bus_harness.py --mutant wrong-box                       # a planted mistake must be found
    python3 tests/romp_mail_bus_harness.py --only 17 --show                         # one scenario, its steps named
    python3 tests/romp_mail_bus_harness.py --family script --only 4                 # one of the scripts (Scenario.SCRIPTS)

ROMP_BUS_LOG=0 leaves the bus's stderr out of the comparison. ROMP_BUS_FORK=0 starts each Python bus as a program of its own
instead of forking it from a process with the imports done (slower; the family `start` always does). A second
program gets `serve` as its last word and finds the word `bus` in STATE/rust-mail.

TIME, AND HOW A BUS IS DRIVEN. No scenario waits for the bus's clocks. A bus under test holds one connection to the
harness and takes its time from there. These are the names whoever writes another bus needs:

  ROMP_POSTAL_TEST_CONTROL   a port on 127.0.0.1. Read only when all of this holds: the state root is a test's (what
                             _test_root_signal answers), ROMP_POSTAL_HERMETIC is set, and ROMP_POSTAL_PORT is not 25302.
                             The bus connects before it does anything else that has a time in it, writes `hello <pid> <what>`
                             (`python` for the Python bus, another word for another: a second program that quietly ran the
                             Python one would compare clean), and from then on answers each line it reads with one line.
                             When the connection closes the bus exits at once, so none outlives its test. The socket is
                             closed on exec.
  ROMP_POSTAL_TEST_PROGRAM   the program to exec where the bus hands itself back to postal_service.py, in place of the
                             checkout's own, under the same three conditions. It is the driven Python bus below.

  clock <seconds> [<steady>] -> ok        the time of day, a decimal number, until the next such line. All of the bus's own
                                          times come from it: ids, rows, Date headers in mail and in HTTP, ages, the loop
                                          guard, heartbeats. File times stay the system's; the harness sets them. The second
                                          number is the clock nobody sets (time.monotonic), the same as the first where it is
                                          left out: for how long the kernel has refused to answer for mail in doubt, and for
                                          how long nobody has seen its session.
  limit <name> <seconds>     -> ok        how long to wait for `deliver`, `listing`, `healthz`, `tunnels`, `post` (any other
                                          POST to the kernel) or `body` (a request's body), in place of the bus's own limit.
  go                         -> up        go on with the start. `up` is written once the port listens.
  retry                      -> ok <n>    one turn of the retry loop, answered when the pass has ended and the loop is about
                                          to sleep its n seconds again. The loop never turns by itself.
  monitor                    -> ok <n>    the same for the monitor loop, or `ended` when that pass decided to stop the bus.
  settle                     -> ok        once no accepted connection is open and no push or wake runs in the background.
  limits                     -> ok a=1 b=2   the limits the bus would use without the harness, by the names above, with
                                          `retry` and `monitor` for the two loops' sleeps.

  The half-second naps of a wake (_wake_when_ready) take no time: each moves the clock of that one thread on by as much.

WHAT IT CANNOT SEE. The order of two writes inside one step, unless a fault or a kill falls between them. What fsync
leaves after a power cut. Real durations: a limit is reported by the bus and replaced, not measured, so a bus that reports
12 s and waits 20 is not caught. Races, beyond the few pairs played here: a missing lock can pass; and a mail-pending marker written by two threads at once is not compared. A disk that
is full (a file size limit stands in for it, and the bus's log is not compared under it; closed directories stand in for what it refuses to move). A /deliver answer that is JSON but
no object. How a machine finds its own name (ROMP_POSTAL_HOST is always set). An order that hangs on Python's hash seed,
which two buses forked from one process share. Anything between machines, the restart when the program's own file changes,
the start through `ensure`, systemd scopes, SIGTERM's effect inside a pass, memory and speed. The Server header is not
compared. As root the scripts and the closed files are left out.
"""
import contextlib
import hashlib
import json
import os
import queue
import random
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SERVICE = os.path.join(os.path.dirname(HERE), "postal", "postal_service.py")
REAL_PORTS = (25302, 29855)                     # the machine's own bus and kernel: never bound, never dialed
HOST_NAME = "testhost"
TOKEN = "test-token-0123456789"
MARK = "<!-- romp-" + "msg-id: "                # assembled, so no whole marker stands in this file
BAR = "#" * 44
PATIENCE = 60                                   # seconds before the harness calls a bus stuck; a loaded machine stretches a start to ten


# ---------------------------------------------------------------------------------------------------------------------
# The Python bus as a driven program. Runs in a process of its own; nothing here is used by the harness's side.
# ---------------------------------------------------------------------------------------------------------------------
class _Driven:
    """The bus's end of the control connection, and the patches that put the module on the harness's time."""
    LIMIT_OF = {"/deliver": "deliver", "/sessions": "listing", "/sessions/by-fsid": "listing", "/healthz": "healthz",
                "/tunnels": "tunnels"}

    def __init__(self, port):
        self.clock, self.limits, self.asked = time.time(), {}, {}
        self.steady = self.clock
        self.busy, self.cond = 0, threading.Condition()
        self.loops = {}                         # "retry" / "monitor" -> the state of that loop's sleep
        self.local = threading.local()
        self.pm = None
        self.sock = socket.create_connection(("127.0.0.1", port))
        self.lines = self.sock.makefile("r", encoding="utf-8")
        self.say("hello %d python" % os.getpid())
        while self.take() != "go":
            pass

    def say(self, line):
        self.sock.sendall((line + "\n").encode("utf-8"))

    def take(self):
        """One command read and, but for `go`, answered. The harness gone is the end of this process."""
        line = self.lines.readline()
        if not line:
            os._exit(3)
        word, *rest = line.split()
        if word == "clock":
            self.clock, self.steady = float(rest[0]), float(rest[-1])
        elif word == "limit":
            self.limits[rest[0]] = float(rest[1])
            if rest[0] == "body" and self.pm:
                self.pm._POST_BODY_TIMEOUT = float(rest[1])
        elif word in ("retry", "monitor"):
            self.say(self.turn(word))
            return word
        elif word == "settle":
            with self.cond:
                self.cond.wait_for(lambda: not self.busy)
        elif word == "limits":
            self.say("ok " + " ".join("%s=%g" % kv for kv in sorted(self.asked.items())))
            return word
        elif word == "go":
            return word
        self.say("ok")
        return word

    def serve(self):
        while True:
            self.take()

    def now(self):
        return self.clock + getattr(self.local, "ahead", 0.0)

    def uptime(self):
        return self.steady + getattr(self.local, "ahead", 0.0)

    def count(self, n):
        with self.cond:
            self.busy += n
            self.cond.notify_all()

    def loop(self, name):
        with self.cond:
            return self.loops.setdefault(name, {"parked": False, "go": False, "every": None, "ended": False})

    def turn(self, name):
        st = self.loop(name)
        with self.cond:
            self.cond.wait_for(lambda: st["parked"] or st["ended"])
            if not st["ended"]:
                st["parked"], st["go"] = False, True
                self.cond.notify_all()
                self.cond.wait_for(lambda: st["parked"] or st["ended"])
            return "ended" if st["ended"] else "ok %g" % st["every"]

    def patch(self, pm):
        """Everything the module takes from the system's clock, its sockets' limits and its threads, from here instead."""
        import types
        import urllib.parse
        import urllib.request
        from datetime import datetime as real_datetime
        me, real_sleep, real_open, thread = self, time.sleep, urllib.request.urlopen, threading.Thread
        self.pm, self.asked["body"] = pm, pm._POST_BODY_TIMEOUT
        if "body" in self.limits:
            pm._POST_BODY_TIMEOUT = self.limits["body"]

        class Clocked(real_datetime):
            @classmethod
            def now(cls, tz=None):
                return cls.fromtimestamp(me.now(), tz)

        def sleep(seconds):
            role = getattr(me.local, "role", "")
            if role in ("retry", "monitor"):
                st = me.loop(role)
                with me.cond:
                    me.asked[role] = st["every"] = seconds
                    st["parked"] = True
                    me.cond.notify_all()
                    me.cond.wait_for(lambda: st["go"])
                    st["go"] = False
            elif role == "background":
                me.local.ahead = getattr(me.local, "ahead", 0.0) + seconds
            else:
                real_sleep(seconds)

        def urlopen(req, timeout=None, **kw):
            path = urllib.parse.urlsplit(req if isinstance(req, str) else req.full_url).path
            name = me.LIMIT_OF.get(path, "post")
            me.asked[name] = timeout
            return real_open(req, timeout=me.limits.get(name, timeout), **kw)

        class Thread(thread):
            ROLES = {"_push": "background", "_wake_when_ready": "background", "_retry_loop": "retry", "_monitor": "monitor"}

            def __init__(self, *a, target=None, **kw):
                super().__init__(*a, target=target, **kw)
                self.role = self.ROLES.get(getattr(target, "__name__", ""), "")

            def start(self):
                if self.role == "background":
                    me.count(1)                 # counted before the caller answers its client
                super().start()

            def run(self):
                me.local.role = self.role
                try:
                    super().run()
                finally:
                    if self.role == "background":
                        me.count(-1)
                    elif self.role:
                        st = me.loop(self.role)
                        with me.cond:
                            st["ended"] = True
                            me.cond.notify_all()

        class Server(pm._LoopbackServer):
            def server_activate(self):
                super().server_activate()
                me.say("up")
                thread(target=me.serve, daemon=True).start()

            def process_request(self, request, address):
                me.count(1)                     # in the accepting thread, so a later connection's answer proves this one counted
                super().process_request(request, address)

            def process_request_thread(self, request, address):
                try:
                    super().process_request_thread(request, address)
                finally:
                    me.count(-1)

        pm.datetime, pm._LoopbackServer, time.sleep, urllib.request.urlopen = Clocked, Server, sleep, urlopen
        pm.threading = types.SimpleNamespace(Thread=Thread, Lock=threading.Lock, Event=threading.Event)


def python_bus(argv):
    """postal_service.py with its command line, driven by the harness where the environment says so."""
    from importlib.machinery import SourceFileLoader
    from importlib.util import module_from_spec, spec_from_loader
    env, control = os.environ, None
    if argv == ["serve"] and env.get("ROMP_POSTAL_TEST_CONTROL") and env.get("ROMP_POSTAL_HERMETIC") \
            and env.get("ROMP_POSTAL_PORT") != str(REAL_PORTS[0]):
        control = _Driven(int(env["ROMP_POSTAL_TEST_CONTROL"]))
        real_gmtime = time.gmtime
        time.time, time.monotonic = control.now, control.uptime        # the library's own waits took theirs at import
        time.gmtime = lambda s=None: real_gmtime(control.now() if s is None else s)
    loader = SourceFileLoader("romp_postal_service_driven", SERVICE)
    pm = module_from_spec(spec_from_loader(loader.name, loader))
    exec(_CODE[0] if _CODE else loader.get_code(loader.name), pm.__dict__)
    if control:
        if not pm._test_root_signal():
            sys.exit("the driven bus runs under a test's state root only")
        control.patch(pm)
        if env.get("ROMP_BUS_MUTANT"):
            MUTANTS[env["ROMP_BUS_MUTANT"]](pm)
    sys.exit(pm.main(argv))


_CODE = []                                      # postal_service.py compiled, in a nursery and the buses forked from it


def nursery(fd):
    """A process that starts driven Python buses by fork, its imports done: most of what a scenario costs is the start of an
    interpreter. Reads one JSON line per order, writes one per bus started and one per bus ended, and leaves with its reader."""
    import http.server                          # noqa: F401  what postal_service.py imports, once for all
    import urllib.request                       # noqa: F401
    import fcntl                                # noqa: F401
    import hmac                                 # noqa: F401
    import itertools                            # noqa: F401
    import resource
    import select
    import traceback
    from datetime import datetime               # noqa: F401
    from importlib.machinery import SourceFileLoader
    _CODE.append(SourceFileLoader("romp_postal_service_driven", SERVICE).get_code("romp_postal_service_driven"))
    line, living = socket.socket(fileno=fd), set()
    woke, wake = os.pipe()
    os.set_blocking(wake, False)
    signal.signal(signal.SIGCHLD, lambda *_: None)
    signal.set_wakeup_fd(wake)
    for sig in (signal.SIGTERM, signal.SIGINT):     # a stop meant for the whole group: the harness still needs it to end its buses
        signal.signal(sig, signal.SIG_IGN)
    orders = b""

    def child(o):
        line.close()
        signal.set_wakeup_fd(-1)
        for sig in (signal.SIGCHLD, signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, signal.SIG_DFL)
        os.environ.clear()
        os.environ.update(o["env"])
        time.tzset()
        os.chdir(o["cwd"])
        log = os.open(o["log"], os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        for n in (1, 2):
            os.dup2(log, n)
        os.closerange(3, 64)
        if o["limit"]:
            resource.setrlimit(resource.RLIMIT_FSIZE, (o["limit"],) * 2)
        try:
            python_bus(o["argv"])
        except SystemExit as e:
            if isinstance(e.code, str):
                print(e.code, file=sys.stderr)
            return 1 if isinstance(e.code, str) else int(e.code or 0)
        except BaseException:
            traceback.print_exc()
            return 1

    while True:
        ready, _, _ = select.select([line, woke], [], [])
        if woke in ready:
            os.read(woke, 512)
            while living:
                pid, status = os.waitpid(-1, os.WNOHANG)
                if not pid:
                    break
                living.discard(pid)
                line.sendall(b'{"ended": %d, "status": %d}\n' % (pid, os.waitstatus_to_exitcode(status)))
        if line in ready:
            got = line.recv(1 << 16)
            if not got:
                for pid in living:
                    os.kill(pid, signal.SIGKILL)
                os._exit(0)
            orders += got
            *whole, orders = orders.split(b"\n")
            for text in whole:
                o = json.loads(text)
                if "signal" in o:
                    if o["pid"] in living:          # still this process's child, so the number is still that bus's
                        os.kill(o["pid"], o["signal"])
                    continue
                pid = os.fork()
                if not pid:
                    code = 1
                    try:
                        code = child(o)
                        sys.stderr.flush()
                    finally:
                        os._exit(code)
                living.add(pid)
                line.sendall(b'{"started": %d}\n' % pid)


# ---------------------------------------------------------------------------------------------------------------------
# Planted mistakes: each changes the driven Python bus in one way. A comparison that misses one is worth nothing there.
# ---------------------------------------------------------------------------------------------------------------------
MUTANTS = {}


def mutant(name):
    def add(fn):
        MUTANTS[name] = fn
        return fn
    return add


@mutant("lost-unexec-row")
def _m_lost_row(pm):
    real = pm._tl_append
    pm._tl_append = lambda f, o: True if o.get("ev") == "unexec" else real(f, o)


@mutant("temp-left-behind")
def _m_temp_left(pm):
    pm._publish_new = lambda tmp, dst: os.link(tmp, dst)


@mutant("row-before-publish")
def _m_row_first(pm):
    publish, append, waiting = pm._publish_new, pm._tl_append, {}
    # the row is written first and the publish follows, so a publish that fails leaves a row for mail nobody has

    def publish_later(tmp, dst):
        waiting[dst.name] = (tmp, dst)

    def row_first(f, o):
        ok = append(f, o)
        if o.get("ev") == "sent" and o["id"] in waiting:
            with contextlib.suppress(OSError):
                publish(*waiting.pop(o["id"]))
        return ok
    pm._publish_new, pm._tl_append = publish_later, row_first


@mutant("doubled-after-late-answer")
def _m_doubled(pm):
    real = pm._kernel_post

    def post(path, body, timeout=2):
        r = real(path, body, timeout)
        return None if path == "/deliver" and r and r.get("unanswered") else r
    pm._kernel_post = post


@mutant("wrong-status")
def _m_wrong_status(pm):
    real = pm.Handler._send
    pm.Handler._send = lambda self, obj, code=200, close=False: real(self, obj, 400 if code == 413 else code, close)


@mutant("header-dropped")
def _m_header_dropped(pm):
    real = pm.Handler._send
    pm.Handler._send = lambda self, obj, code=200, close=False: real(self, obj, code, False)


@mutant("receipt-missing")
def _m_receipt_missing(pm):
    real = pm._sent_receipts
    pm._sent_receipts = lambda sid: [dict(r, recalled=None) for r in real(sid)]


@mutant("park-flag-lost")
def _m_park_lost(pm):
    real = pm._mail_entry
    pm._mail_entry = lambda mid, meta, body: dict(real(mid, meta, body), park=False)


@mutant("refusal-text")
def _m_refusal_text(pm):
    pm.ISOLATION_SENDER = pm.ISOLATION_SENDER.replace("nothing was sent", "nothing was delivered")


@mutant("retry-never-ends")
def _m_retry_never_ends(pm):
    pm._doubt_forget = lambda sid, mids: None


@mutant("token-not-checked")
def _m_token(pm):
    pm.Handler._authorized = lambda self: True


@mutant("wrong-box")
def _m_wrong_box(pm):
    real = pm.deliver

    def deliver(to_id, frm, frm_id, body, **kw):
        # one message in seven, by its length, goes to its sender's own box
        return real(frm_id if len(body) % 7 == 0 and pm._safe_id(frm_id) else to_id, frm, frm_id, body, **kw)
    pm.deliver = deliver


@mutant("ambiguous-name-guessed")
def _m_ambiguous(pm):
    real = pm.resolve_recipient

    def resolve(to, frm_id=""):
        r = real(to, frm_id)
        if r.get("status") == 409 and "ambiguous" in r.get("error", ""):
            return {"kind": "direct", "agent": next(a for a in pm.all_agents(threads=True) if a["name"] == to.split(":")[-1])}
        return r
    pm.resolve_recipient = resolve


@mutant("loop-guard-off-by-one")
def _m_guard(pm):
    pm.MAX = 7


@mutant("warned-twice")
def _m_warned_twice(pm):
    pm.WARNED = pm.STATE / "warned-elsewhere"
    real = pm._warn_stuck_mail

    def warn():
        real()
        shutil.rmtree(pm.WARNED, ignore_errors=True)
    pm._warn_stuck_mail = warn


@mutant("orphan-grace-inclusive")
def _m_grace(pm):
    pm.ORPHAN_GRACE += 1


@mutant("newlines-kept")
def _m_newlines(pm):
    real = pm.Path.read_text

    def read_text(self, encoding=None, errors=None):
        if self.parent.name == "new":
            return self.read_bytes().decode("utf-8", errors or "strict")
        return real(self, encoding, errors)
    pm.Path.read_text = read_text


@mutant("row-keys-reordered")
def _m_keys(pm):
    real = pm._tl_append
    pm._tl_append = lambda f, o: real(f, dict(sorted(o.items())))


@mutant("marker-not-cleared")
def _m_marker(pm):
    real = pm._mark_pending

    def mark(sid):
        had = (pm.MAILPENDING / sid).exists()
        real(sid)
        if had and not (pm.MAILPENDING / sid).exists():
            (pm.MAILPENDING / sid).touch()
    pm._mark_pending = mark


@mutant("id-repeated")
def _m_id(pm):
    pm._unique = lambda: "%d.%d_%s.%s" % (time.time(), os.getpid(), "ab" * 16, pm.self_host())


@mutant("shorter-deliver-limit")
def _m_limit(pm):
    real = pm._kernel_post
    pm._kernel_post = lambda path, body, timeout=2: real(path, body, 5 if path == "/deliver" else timeout)


@mutant("claim-lost-at-start")
def _m_start(pm):
    pm._rebuild_rows_for_rowless_mail = lambda box, sent, ended: 0


@mutant("oversize-note-missing")
def _m_oversize(pm):
    # an oversize message is dropped with no note to its sender
    pm._bounce_oversize = lambda sid, m, reply_tool=False: None


@mutant("unwritten-row-accepted")
def _m_row_ignored(pm):
    real = pm._tl_append

    def append(f, o):
        real(f, o)
        return True
    pm._tl_append = append


@mutant("refused-banner-not-first")
def _m_redo(pm):
    class Forgets(dict):
        def __setitem__(self, k, v):
            pass
    pm._PUSH_UNLANDED = Forgets()


@mutant("torn-flags-open")
def _m_flags(pm):
    real = pm._session_flags_read

    def read():
        flags, known = real()
        return ({}, True) if not known else (flags, known)
    pm._session_flags_read = read


@mutant("claim-not-recorded")
def _m_unrecorded(pm):
    pm._doubt_add = lambda sid, mids: False


@mutant("mail-in-hand-asked-about")
def _m_in_hand(pm):
    def open_(sid, take=False):
        mids = pm._doubt_read(sid) or []
        if take:
            pm._IN_HAND.update(((sid, m), threading.get_ident()) for m in mids)
        return mids
    pm._doubt_open = open_


@mutant("cut-claims-left")
def _m_cut_claims(pm):
    pm._undo_cut_claims = lambda: None


@mutant("bounced-mail-asked-about")
def _m_over(pm):
    real = pm._undo_cut_claims

    def undo():
        before = {sid: pm._doubt_read(sid) for sid in pm._doubt_sids()}
        real()
        for sid, mids in before.items():
            pm._doubt_add(sid, [m for m in mids if (pm.MAILROOT / sid / "cur" / m).exists()])
    pm._undo_cut_claims = undo


@mutant("patience-by-the-time-of-day")
def _m_wall(pm):
    time.monotonic = time.time


@mutant("patience-a-second-short")
def _m_patience(pm):
    pm.DOUBT_PATIENCE -= 1


@mutant("refusals-never-over")
def _m_refusals(pm):
    class Keeps(dict):
        def pop(self, k, d=None):
            return self.get(k, d)
    pm._DOUBT_REFUSED = Keeps()


@mutant("doubt-of-the-gone-kept")
def _m_gone(pm):
    pm._sweep_gone_doubts = lambda live, by_id: None


@mutant("doubt-given-up-by-the-records-age")
def _m_gone_age(pm):
    real = pm._sweep_gone_doubts

    def sweep(live, by_id):
        for sid in pm._doubt_sids():
            if time.time() - (pm.MAILDOUBT / sid).stat().st_mtime >= pm.ORPHAN_GRACE:
                pm._DOUBT_GONE[sid] = time.monotonic() - pm.ORPHAN_GRACE
        real(live, by_id)
    pm._sweep_gone_doubts = sweep


@mutant("a-session-once-missed-is-gone")
def _m_missed(pm):
    class Keeps(dict):
        def __delitem__(self, k):
            pass
    pm._DOUBT_GONE = Keeps()


@mutant("damage-unsaid")
def _m_damage(pm):
    pm._say_fault_once = lambda where, text: None


@mutant("recall-left-open")
def _m_recalled(pm):
    real = pm._tl_append
    pm._tl_append = lambda f, o: real(f, o) and o.get("ev") != "recall"


@mutant("stuck-mail-settled")
def _m_stuck(pm):
    real = pm._hold_claim
    pm._hold_claim = lambda sid, mid: real(sid, mid) or True


@mutant("kernel-told-the-bus-holds-it")
def _m_unnamed(pm):
    real = pm.restore_stranded

    def restore_stranded(data):
        res, code = real(data)
        return ({"ok": True, **{k: v for k, v in res.items() if k not in ("ok", "error")}}, 200) if code == 503 else (res, code)
    pm.restore_stranded = restore_stranded


@mutant("one-message-stops-the-claim")
def _m_claim_stops(pm):
    real = pm.Path.rename

    def rename(self, target):
        try:
            return real(self, target)
        except FileNotFoundError:
            raise
        except OSError as e:
            if self.parent.name == "new":
                raise ValueError(e)
            raise
    pm.Path.rename = rename


@mutant("nothing-claimed-counts-as-a-turn")
def _m_empty_turn(pm):
    real = pm._drain_locked

    def drain(sid):
        now, (count, last), res = time.time(), pm.STREAKS.get(sid, (0, 0)), real(sid)
        if res["paused"] and count <= pm.MAX:
            pm.STREAKS[sid] = (count + 1 if now - last <= pm.WINDOW else 1, now)
        return res
    pm._drain_locked = drain


@mutant("nothing-claimed-reads-as-no-mail")
def _m_no_mail(pm):
    real = pm.read_box

    def read_box(sid, consume):
        try:
            return real(sid, consume)
        except pm.InboxUnreadable as e:
            if "cannot be claimed" in str(e):
                return []
            raise
    pm.read_box = read_box


@mutant("room-again-and-nothing-written")
def _m_not_saved(pm):
    pm._save_doubts = lambda: True


@mutant("unread-mail-destroyed-untold")
def _m_untold(pm):
    real = pm._sweep_box

    def sweep_box(*a):
        deliver = pm.deliver

        def lost(*b, **kw):
            try:
                return deliver(*b, **kw)
            except OSError:
                return "lost"
        pm.deliver = lost
        try:
            real(*a)
        finally:
            pm.deliver = deliver
    pm._sweep_box = sweep_box


@mutant("told-again-at-every-sweep")
def _m_told_again(pm):
    class Forgets(set):
        def add(self, item):
            pass
    pm._GIVEN_UP = Forgets()


@mutant("one-sender-ends-the-session")
def _m_sender_ends(pm):
    real, failed = pm._tell_cut_and_gone, set()

    def tell(sid, *a):
        if sid in failed:
            return False
        try:
            return real(sid, *a)
        except Exception:
            failed.add(sid)
            raise
    pm._tell_cut_and_gone = tell


@mutant("a-fault-with-its-path-is-new-each-time")
def _m_path_in_fault(pm):
    pm._bare = str


@mutant("old-clock-beside-the-unreadable")
def _m_old_clock(pm):
    real = pm._ask_about_doubt

    def ask(sid, reply_tool):
        since, (landed, settled) = pm._DOUBT_REFUSED.get(sid), real(sid, reply_tool)
        if since is not None and settled and not landed and pm._doubt_open(sid):
            pm._DOUBT_REFUSED[sid] = since
        return landed, settled
    pm._ask_about_doubt = ask


@mutant("unwritten-record-forgotten")
def _m_unsaved(pm):
    class Forgets(dict):
        def __setitem__(self, k, v):
            pass
    pm._DOUBT_UNSAVED = Forgets()


@mutant("mail-in-doubt-noted-as-well")
def _m_noted_twice(pm):
    hold, open_ = pm._hold_claim, pm._doubt_open

    def hold_claim(sid, mid):
        pm._doubt_open = lambda sid, take=False: []
        try:
            return hold(sid, mid)
        finally:
            pm._doubt_open = open_
    pm._hold_claim = hold_claim


@mutant("note-rewritten-in-place")
def _m_note_in_place(pm):
    def retry_held(m):
        keep = [mid for mid in m.read_text(errors="replace").split() if pm._safe_id(mid) and pm.restore(m.name, mid) == pm.RESTORE_UNKNOWN]
        m.write_text("".join(mid + "\n" for mid in keep)) if keep else m.unlink()
        pm._mark_pending(m.name)
    pm._retry_held = retry_held


@mutant("one-fault-ends-the-sweep")
def _m_sweep_ends(pm):
    real = pm._say_fault_once

    def say(where, text):
        real(where, text)
        if text and where.startswith(("sweep ", "gone ")):
            raise OSError(text)
    pm._say_fault_once = say


@mutant("unreadable-mail-in-the-way")
def _m_in_the_way(pm):
    real = pm._ask_about_doubt

    def ask(sid, reply_tool):
        landed, settled = real(sid, reply_tool)
        return landed, settled and not pm._doubt_open(sid)
    pm._ask_about_doubt = ask


@mutant("cut-row-swallows-the-next")
def _m_cut_row(pm):
    real = pm._tl_append

    def append(f, o):
        path = pm.TLDIR / f
        cut = path.exists() and not path.read_bytes().endswith(b"\n")
        if not cut:
            return real(f, o)
        with open(path, "a") as out:
            out.write(json.dumps(o) + "\n")
        return True
    pm._tl_append = append


# ---------------------------------------------------------------------------------------------------------------------
# The stand-in kernel.
# ---------------------------------------------------------------------------------------------------------------------
class Kernel:
    """The few routes a bus asks of the kernel, answered as scripted and written down in the order they came.

    `policy` keys: sessions (the listing's rows), listing / healthz / notice / tunnels (a mode each), deliver (session id ->
    a list of modes, one per post, the last one standing; "*" for the rest), leaves (true: the kernel is gone once it has
    answered for its sessions). A mode is a word below or (status, text)."""
    STALLS = ("stall", "late")

    def __init__(self, port):
        self.port, self.policy, self.asked, self.taken = port, {}, [], set()
        self.lock, self.listener, self.on_ask = threading.Lock(), None, None

    def up(self):
        if self.listener:
            return
        s = socket.socket()
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", self.port))
        s.listen(64)
        self.listener = s
        threading.Thread(target=self._accept, args=(s,), daemon=True).start()

    def down(self):
        s, self.listener = self.listener, None
        if s:
            with contextlib.suppress(OSError):      # wakes the accept below, which then sees that it was put down
                socket.create_connection(("127.0.0.1", self.port), timeout=2).close()
            s.close()

    def _accept(self, s):
        while True:
            try:
                c, _ = s.accept()
            except OSError:
                return
            if self.listener is not s:
                c.close()
                return
            threading.Thread(target=self._one, args=(c,), daemon=True).start()

    def _one(self, c):
        with c, contextlib.suppress(OSError):
            c.settimeout(2 * PATIENCE)
            f = c.makefile("rb")
            first = f.readline().decode("latin-1").split()
            if len(first) < 2:                      # down()'s own knock, or a bus killed before it asked
                return
            method, target = first[:2]
            heads = {}
            for line in iter(f.readline, b"\r\n"):
                if not line:
                    return
                k, _, v = line.decode("latin-1").partition(":")
                heads[k.strip().lower()] = v.strip()
            n = int(heads.get("content-length") or 0)
            body = f.read(n)
            if len(body) < n:                       # a bus killed while it asked
                return
            with self.lock:
                self.asked.append((method, target, heads.get("x-romp-token"), heads.get("content-type"), body))
                mode, answer = self._answer(method, target.split("?")[0], target, body)
            if self.on_ask and self.on_ask(method, target):
                return
            if mode in self.STALLS:
                c.recv(1)                           # until the bus has given up on the answer
            elif mode == "short":
                c.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 999\r\n\r\n{")
            elif mode != "drop":
                status, text = answer
                raw = text.encode("utf-8")
                c.sendall(b"HTTP/1.1 %d X\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
                          % (status, len(raw)) + raw)

    def _answer(self, method, path, target, body):
        p = self.policy
        if (method, path) == ("GET", "/sessions"):
            if p.get("leaves"):
                self.down()
            rows = [r for r in p.get("sessions", []) if "threads=1" in target or not r.get("thread")]
            return self._as(p.get("listing", "ok"), json.dumps(rows))
        if (method, path) == ("GET", "/healthz"):
            return self._as(p.get("healthz", "ok"), '{"ok": true}')
        if (method, path) == ("GET", "/tunnels"):
            return self._as(p.get("tunnels", "ok"), json.dumps({"tunnels": [], "known": p.get("known", [])}))
        if (method, path) == ("POST", "/postal-notice"):
            return self._as(p.get("notice", "ok"), '{"ok": true}')
        if (method, path) == ("POST", "/deliver"):
            ask = json.loads(body)
            mids = re.findall(re.escape(MARK) + r"(\S+) -->", ask["text"])
            script = p.get("deliver", {}).get(ask["id"]) or p.get("deliver", {}).get("*") or ["take"]
            mode = script.pop(0) if len(script) > 1 else script[0]
            if mode in ("take", "late", "drop-taken"):
                self.taken.update(mids)
            if mode == "drop-taken":
                return "drop", None
            injected = mode == "take" or (mode == "no" and bool(mids) and set(mids) <= self.taken)
            said = {"ok": True, "injected": injected}
            if mode == "busy":
                said["busy"] = True
            return self._as("ok" if mode in ("take", "no", "busy") else mode, json.dumps(said))
        return "ok", (404, '{"error": "not found"}')

    @staticmethod
    def _as(mode, good):
        if isinstance(mode, (tuple, list)):
            return "ok", tuple(mode)
        return mode, {"ok": (200, good), "garbage": (200, "not json"), "empty": (200, ""),
                      "object": (200, '{"error": "no list today"}')}.get(mode)


# ---------------------------------------------------------------------------------------------------------------------
# One bus and everything around it.
# ---------------------------------------------------------------------------------------------------------------------
class BusTrouble(Exception):
    """The harness could not do its own part: no verdict about the two programs."""


_ID = re.compile(r"(\d{9,11})\.(\d+)_([0-9a-f]{32,37})\." + HOST_NAME)
_CUT_ID = re.compile(r"\b\d{9,11}\.\d+_[0-9a-f]{0,37}(?:\.[a-z]*)?")
_REF = re.compile(r"<(id\d+)>")
_CRASH = re.compile(r"^-{40}\nException occurred during processing.*?^-{40}\n", re.M | re.S)


def port_slice(pid):
    """The ports a process of this number tries, 70 of them below the ephemeral range, so that two runs seldom meet and no
    outgoing connection takes one between two starts of a bus."""
    first = 20000 + pid % 100 * 70
    return [p for p in range(first, first + 70) if p not in REAL_PORTS]


_PORTS = []


def free_port():
    """(a port nobody listens on, a socket that keeps it this run's). The bus's port is free while its bus is down, and
    another run of this file could take it then and be answered by the wrong bus: holding the UDP port of the same number
    tells such a run to try another."""
    for _ in range(140):
        if not _PORTS:
            _PORTS.extend(port_slice(os.getpid()))
        port, held = _PORTS.pop(0), socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        with socket.socket() as s:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                held.bind(("127.0.0.1", port))
                s.bind(("127.0.0.1", port))
                return port, held
            except OSError:
                held.close()
    raise BusTrouble("no free port")


class Forked:
    """A bus the nursery started, with the few Popen methods the harness uses."""

    def __init__(self, order):
        n = _nursery()
        with n["lock"]:
            n["line"].sendall((json.dumps(order) + "\n").encode())
            while n["started"] is None:
                self._read(n, PATIENCE)
            self.pid, n["started"] = n["started"], None

    @staticmethod
    def _read(n, timeout):
        n["line"].settimeout(timeout)
        try:
            got = n["line"].recv(1 << 16)
        except (socket.timeout, BlockingIOError):
            return False
        if not got:
            raise BusTrouble("the nursery is gone")
        n["text"] += got
        *whole, n["text"] = n["text"].split(b"\n")
        for o in map(json.loads, whole):
            if "started" in o:
                n["started"] = o["started"]
            else:
                n["ended"][o["ended"]] = o["status"]
        return True

    def wait(self, timeout=None):
        n, until = _nursery(), time.monotonic() + (timeout if timeout is not None else PATIENCE)
        while True:
            with n["lock"]:
                if self.pid in n["ended"]:
                    return n["ended"][self.pid]
                left = until - time.monotonic()
                if not self._read(n, max(0, min(left, 0.05))) and left <= 0:
                    raise subprocess.TimeoutExpired("bus", timeout)

    def poll(self):
        try:
            return self.wait(0)
        except subprocess.TimeoutExpired:
            return None

    def send_signal(self, sig):
        n = _nursery()
        n["line"].sendall(b'{"signal": %d, "pid": %d}\n' % (sig, self.pid))

    def kill(self):
        self.send_signal(signal.SIGKILL)


class World:
    """One bus: its files, its port, its stand-in kernel, and the names its ids and pids go by in a comparison."""

    def __init__(self, tag, root, command):
        self.root = os.path.join(root, tag)
        self.state = os.path.join(self.root, "state", "romp")
        self.postal = os.path.join(self.state, "postal")
        self.rows_file = os.path.join(self.state, "timeline", "messages.jsonl")
        self.command, self.forked = command, os.environ.get("ROMP_BUS_FORK") != "0"
        self.home = os.path.join(self.root, "home")
        for d in (self.state, self.home, os.path.join(self.state, "names"), os.path.join(self.state, "sdk")):
            os.makedirs(d)
        (self.port, held), (kernel_port, held_too) = free_port(), free_port()
        self.held, self.kernel = (held, held_too), Kernel(kernel_port)
        self.control = socket.create_server(("127.0.0.1", 0))
        self.proc = self.link = self.lines = None
        self.log_path, self.log_at, self.log_cut = os.path.join(self.root, "bus.log"), 0, False
        self.names, self.raws, self.pids, self.rands, self.facts = {}, {}, {}, set(), []
        self.rows_seen, self.stamped = b"", set()
        self.env, self.clock, self.steady, self.limits = {}, 0.0, None, {}      # steady None: as the clock
        self.bus_ids, self.starts, self.programs, self.token = {}, 0, [], TOKEN

    def path(self, *parts):
        return os.path.join(self.state, *parts)

    # -- the process -----------------------------------------------------------------------------------------------
    def spawn(self, file_limit=0):
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": self.home, "TMPDIR": os.path.realpath(tempfile.gettempdir()),
               "LANG": "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8", "XDG_STATE_HOME": os.path.join(self.root, "state"),
               "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "PYTHONPYCACHEPREFIX": PYC(), "no_proxy": "*",
               "ROMP_POSTAL_PORT": str(self.port), "ROMP_KERNEL_PORT": str(self.kernel.port), "ROMP_POSTAL_HERMETIC": "1",
               "ROMP_POSTAL_HOST": HOST_NAME, "ROMP_SERVE_TOKEN": TOKEN,
               "ROMP_POSTAL_TEST_CONTROL": str(self.control.getsockname()[1]), "ROMP_POSTAL_TEST_PROGRAM": python_program()}
        for k, v in self.env.items():
            env.pop(k, None) if v is None else env.__setitem__(k, v.replace("<root>", self.root))
        if self.forked and self.command == [python_program()]:
            return Forked({"env": env, "cwd": self.root, "log": self.log_path, "limit": file_limit, "argv": ["serve"]})
        argv = self.command + ["serve"]
        if file_limit:                              # files that may not grow past this many bytes: a write stops half way with an error
            argv = [sys.executable, "-S", "-c", "import os, resource, signal, sys; signal.signal(signal.SIGXFSZ, signal.SIG_IGN); "
                    "resource.setrlimit(resource.RLIMIT_FSIZE, (%d, %d)); os.execv(sys.argv[1], sys.argv[1:])" % (file_limit, file_limit)] + argv
        with open(self.log_path, "ab") as log:
            return subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log, cwd=self.root)

    def start(self, file_limit=0):
        self.proc, self.log_cut = self.spawn(file_limit), bool(file_limit)     # the log is a file like any other
        self.pids[str(self.proc.pid)] = "p%d" % self.starts
        self.starts += 1

    def finish_start(self):
        """`up`, or None when the program ended instead of listening."""
        up = self._link_up(self.proc)
        if up:
            for _ in range(200):                    # the records beside the port are written after the bind and before the first answer
                if self.ask("GET", "/ping").startswith("HTTP"):
                    return True
            raise BusTrouble("the bus is up and does not answer")
        return None

    def _accept(self, proc):
        self.control.settimeout(0.05)
        until = time.monotonic() + PATIENCE
        while time.monotonic() < until:
            try:
                link, _ = self.control.accept()
            except socket.timeout:
                if proc.poll() is not None:
                    return False
                continue
            link.settimeout(PATIENCE)
            if self.link:
                self.link.close()
            self.link, self.lines = link, link.makefile("r", encoding="utf-8")
            hello = self.lines.readline().split()
            if hello[:1] == ["hello"]:
                self.pids.setdefault(hello[1], "x")
                self.programs.append(hello[2] if len(hello) > 2 else "?")
                return True
        raise BusTrouble("no bus came to the control port")

    def _link_up(self, proc):
        """The set-up lines and `go`, again for a program that hands itself over to another before it listens."""
        while self._accept(proc):
            try:
                for line in [self._clock_line()] + ["limit %s %g" % kv for kv in self.limits.items()]:
                    self._say(line)
                if self._say("go") == "up":
                    return True
            except ConnectionError:
                pass
        return False

    def _say(self, line):
        try:
            self.link.sendall((line + "\n").encode())
            got = self.lines.readline()
        except OSError as e:
            raise ConnectionError(str(e))
        if not got:
            raise ConnectionError("closed")
        return got.strip()

    def cmd(self, line):
        """One command to the bus. A bus that went over to another program meanwhile is set up again and asked again."""
        if self.link is None:
            return "gone"
        for _ in range(2):
            try:
                return self._say(line)
            except socket.timeout:
                raise BusTrouble("the bus does not answer `%s`" % line)
            except ConnectionError:
                try:
                    self.proc.wait(0.3)
                except subprocess.TimeoutExpired:
                    if self._link_up(self.proc):
                        continue
                self.link = None
                return "gone"
        return "gone"

    def set_clock(self, t, steady=None):
        self.clock, self.steady = t, steady
        self.cmd(self._clock_line())

    def _clock_line(self):
        return "clock %r" % self.clock + ("" if self.steady is None else " %r" % self.steady)

    def set_limits(self, **limits):
        for k, v in limits.items():
            if self.limits.get(k) != v:
                self.limits[k] = v
                self.cmd("limit %s %g" % (k, v))

    def stop(self, sig=signal.SIGKILL):
        """End this bus, by its own pid. Returns its exit status."""
        if self.proc is None:
            return None
        if self.proc.poll() is None:
            self.proc.send_signal(sig)
        try:
            code = self.proc.wait(PATIENCE)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            code = "had to be killed, status %s" % self.proc.wait(PATIENCE)
        if self.link:
            self.link.close()
        self.link = self.proc = None
        return code

    def close(self):
        self.stop()
        self.kernel.down()
        for s in (self.control,) + self.held:
            s.close()

    # -- requests ----------------------------------------------------------------------------------------------------
    def raw(self, data, later=b"", hang_up=False, half=False):
        """Bytes to the bus and all it answers, "closed" when it hangs up without a word. `later` is sent after the answer,
        for a request the bus must refuse without reading on; `half` ends the sending side after the bytes; `hang_up` goes
        away without listening."""
        got, wait = b"", PATIENCE // 3 if later else PATIENCE
        try:
            with socket.create_connection(("127.0.0.1", self.port), timeout=wait) as s:
                s.sendall(data)
                if hang_up:
                    return "hung up"
                if half:
                    s.shutdown(socket.SHUT_WR)
                while True:
                    chunk = s.recv(1 << 16)
                    if not chunk:
                        break
                    got += chunk
                    if later:
                        with contextlib.suppress(OSError):
                            s.sendall(later)
                        later = b""
        except socket.timeout:
            return "no answer in %d s" % wait
        except OSError as e:
            if not got:
                return "refused" if isinstance(e, ConnectionRefusedError) else "closed"
        return got.decode("utf-8", "surrogateescape") if got else "closed"

    def resolve(self, text):
        return _REF.sub(lambda m: self.raws.get(m.group(0), m.group(0)), text)

    def ask(self, method, path, body=None, token=TOKEN, **kw):
        """A request as the bus's clients make it. `<id3>` in the path or the body becomes this world's own id."""
        head = ["%s %s HTTP/1.1" % (method, self.resolve(path)), "Host: 127.0.0.1"]
        if token is not None:
            head.append("X-Romp-Token: " + token)
        data = b""
        if body is not None:
            data = body if isinstance(body, bytes) else self.resolve(json.dumps(body)).encode()
            head += ["Content-Type: application/json", "Content-Length: %d" % len(data)]
        return self.raw(("\r\n".join(head) + "\r\n\r\n").encode() + data, **kw)

    # -- the names -------------------------------------------------------------------------------------------------------
    def name_id(self, raw):
        if raw not in self.names:
            name = "<id%d>" % (len(self.names) + 1)
            self.names[raw], self.raws[name] = name, raw
            t, pid, rand, *_ = _ID.fullmatch(raw).groups()
            self.facts.append("%s made at %s by %s%s" % (name, t, self.pids.get(pid, pid), ", ITS RANDOM PART IS NOT NEW" if rand in self.rands else ""))
            self.rands.add(rand)
        return self.names[raw]

    def order(self, raw):
        """What one id sorts by in both worlds: its second, then its name, for the random part decides inside a second."""
        m = _ID.fullmatch(raw)
        return (m.group(1), "%09d" % int(self.name_id(raw)[3:-1])) if m else (raw, "")

    def map(self, text):
        text = text.replace(self.root, "<root>")
        if "cannot be" in text:                     # an error text cut at a length may end inside the root's path
            for k in range(len(self.root) - 1, len(self.root) - 24, -1):
                text = text.replace("'" + self.root[:k] + ")", "'<root cut at %d>)" % k)
        text = re.sub(r"(127\.0\.0\.1:|running on |port |names )%d\b" % self.port, r"\1<port>", text)
        text = re.sub(r"\(pid (\d+)\)", lambda m: "(pid %s)" % self.pids.get(m.group(1), m.group(1)), text)
        text = re.sub(r"\.tmp-(\d+)-[0-9a-f]{8}\b", lambda m: ".tmp-%s-(8 hex digits)" % self.pids.get(m.group(1), m.group(1)), text)
        return _ID.sub(lambda m: self.name_id(m.group(0)), text)

    def map_row(self, line):
        """A row of the log. One that a full disk or a kill cut short may end inside an id."""
        def known(m):
            whole = next((r for r in self.names if r.startswith(m.group(0))), None)
            return "%s cut at %d" % (self.names[whole], len(m.group(0))) if whole else m.group(0)
        return _CUT_ID.sub(known, self.map(line))

    # -- what it did -------------------------------------------------------------------------------------------------------
    def stamp(self):
        """Give mail the bus wrote in this step the step's time. A bus writes with the system's clock, later than any time a
        scenario plays, so its own mail is always young to it until here; mail it only moved keeps the time it had."""
        for d, _, files in os.walk(os.path.join(self.postal, "mail")):
            for n in files:
                p = os.path.join(d, n)
                with contextlib.suppress(OSError):
                    at = os.lstat(p).st_mtime_ns
                    if at not in self.stamped:
                        new = int(self.clock) * 10 ** 9
                        self.stamped.add(new)
                        os.utime(p, ns=(new, new), follow_symlinks=False)

    def files(self):
        """{path under the state root: what is there}, raw, but for the message log."""
        out = {}
        for d, dirs, files in os.walk(self.state):
            for n in dirs + files:
                p = os.path.join(d, n)
                st = os.lstat(p)
                kind = {stat.S_IFDIR: "dir", stat.S_IFREG: "file", stat.S_IFLNK: "link"}.get(stat.S_IFMT(st.st_mode), "other")
                entry = [kind, "%04o" % stat.S_IMODE(st.st_mode)]
                if kind == "file" and p != self.rows_file:
                    try:
                        with open(p, "rb") as f:
                            entry.append(f.read().decode("utf-8", "surrogateescape"))
                    except OSError as e:
                        entry.append("unreadable: %s" % e.strerror)
                    if os.sep + "mail" + os.sep in p:
                        entry.append(st.st_mtime_ns // 10 ** 9)
                out[os.path.relpath(p, self.state)] = entry
        return out

    def new_rows(self):
        try:
            with open(self.rows_file, "rb") as f:
                now = f.read()
        except OSError:
            return []
        seen, self.rows_seen = self.rows_seen, now
        if not now.startswith(seen):
            return ["THE LOG WAS REWRITTEN"] + now.decode("utf-8", "surrogateescape").split("\n")
        new = now[len(seen):].decode("utf-8", "surrogateescape").split("\n")
        return new[:-1] if not new[-1] else new[:-1] + ["NO LINE END: " + new[-1]]

    def learn(self, rows, files):
        """Name the ids this step made, by what they carry, so that both worlds give one message one name in any order."""
        fresh = []
        for i, line in enumerate(rows):
            with contextlib.suppress(ValueError, AttributeError):
                o = json.loads(line)
                raw = str(o.get("id") or "")
                if o.get("ev") == "sent" and _ID.fullmatch(raw) and raw not in self.names:
                    fresh.append((0, self.map(line.replace(raw, "")), i, raw))
        for path in sorted(files):
            raw = os.path.basename(path)
            if _ID.fullmatch(raw) and raw not in self.names:
                fresh.append((1, os.path.dirname(path) + repr(files[path]), 0, raw))
        for *_, raw in sorted(fresh):
            self.name_id(raw)

    def new_log(self):
        with open(self.log_path, "rb") as f:
            f.seek(self.log_at)
            text = f.read()
        self.log_at += len(text)
        return _CRASH.sub("", text.decode("utf-8", "replace")).splitlines()

    def mend_markers(self):
        """Make each mail-pending marker say what its inbox says. Two threads of the Python bus that touch one box can cross
        between reading the inbox and writing the marker, so after such a step the marker is chance."""
        d = os.path.join(self.postal, "mail-pending")
        for box in os.listdir(os.path.join(self.postal, "mail")):
            with contextlib.suppress(OSError):      # a box or the markers may be closed just now
                if os.listdir(os.path.join(self.postal, "mail", box, "new")):
                    os.makedirs(d, exist_ok=True)
                    open(os.path.join(d, box), "a").close()
                else:
                    os.unlink(os.path.join(d, box))

    def adopt(self, other):
        """Take over another world's files, names and kernel memory, both buses being down."""
        self.heal()
        shutil.rmtree(self.state)
        shutil.copytree(other.state, self.state, symlinks=True)
        self.names, self.raws, self.rands = dict(other.names), dict(other.raws), set(other.rands)
        self.pids.update({k: v for k, v in other.pids.items() if v != "x"})
        self.rows_seen, self.stamped = other.rows_seen, set(other.stamped)
        self.kernel.taken, self.starts = set(other.kernel.taken), other.starts

    def heal(self):
        for d, dirs, _ in os.walk(self.state):
            for n in dirs:
                with contextlib.suppress(OSError):
                    os.chmod(os.path.join(d, n), 0o755)


# ---------------------------------------------------------------------------------------------------------------------
# The views the two worlds are compared in.
# ---------------------------------------------------------------------------------------------------------------------
def view_reply(w, text):
    """A reply as compared: the status line, every header but Server, and the body with its lists in an order both share.
    Anything about the bytes a parsed body would hide (Python's own spacing and escapes) is said beside it."""
    head, sep, body = text.partition("\r\n\r\n")
    if not sep:
        return [w.map(text)]
    lines = [ln for ln in head.split("\r\n") if not ln.startswith("Server:")]
    n = len(body.encode("utf-8", "surrogateescape"))
    lines = ["Content-Length: right" if ln == "Content-Length: %d" % n else ln for ln in lines]
    try:
        o = json.loads(body)
    except ValueError:
        return lines + [w.map(body)]
    if json.dumps(o) != body:
        lines.append("NOT AS PYTHON WRITES IT: " + w.map(body))
    if isinstance(o, dict):
        for key in ("messages", "sent", "removed"):
            rows = o.get(key)
            if isinstance(rows, list) and rows:
                if key == "messages" and [r["id"] for r in rows] != sorted(r["id"] for r in rows):
                    lines.append("MESSAGES OUT OF ORDER")
                if key == "sent" and [r["sent"] for r in rows] != sorted(r["sent"] for r in rows):
                    lines.append("RECEIPTS OUT OF ORDER")
                rows.sort(key=lambda r: w.order(str(r["id"])))
        if "busId" in o:
            boot = w.pids.get(str(w.proc.pid)) if w.proc else ""
            fresh = o["busId"] not in w.bus_ids or w.bus_ids[o["busId"]] == boot
            w.bus_ids[o["busId"]] = boot
            o["busId"] = "%s of this start" % ("32 hex digits" if re.fullmatch("[0-9a-f]{32}", o["busId"]) else o["busId"]) if fresh else "AN EARLIER START'S"
    return lines + [w.map(json.dumps(o))]


def banner_blocks(w, text):
    """(blocks, last line) of a /deliver text. Messages of one second stand in an order only their random parts decide, so
    those are put in the names' order; the last line names the first block's sender, which is checked before that."""
    ids = re.findall(re.escape(MARK) + r"(\S+) -->", text)
    seconds = [w.order(i)[0] for i in ids]
    if len(set(seconds)) == len(ids):
        return [text], ""
    body, _, last = text.rpartition("\n")
    blocks = re.split(r"\n(?=%s\n## \U0001F4EC from )" % BAR, body)
    first = re.match(r"%s\n## \U0001F4EC from (.*?) \u00b7 " % BAR, blocks[0])
    if not first or first.group(1) not in last:
        blocks.append("THE LAST LINE NAMES ANOTHER SENDER")
    if ids != sorted(ids):
        blocks.append("MESSAGES OUT OF ORDER")
    blocks.sort(key=lambda b: [w.order(i) for i in re.findall(re.escape(MARK) + r"(\S+) -->", b)] or [("~", "")])
    return blocks, last.replace(first.group(1), "<sender>") if first else last


def view_ask(w, ask, apart=False):
    """What the kernel was asked, as (method and path, session, the rest). `apart` takes a banner's messages one by one."""
    method, target, token, ctype, body = ask
    head = "%s %s%s%s" % (method, target, "" if token is None else " with the token" if token == w.token else " WITH A WRONG TOKEN",
                          " " + ctype if ctype else "")
    if target != "/deliver":
        return [(head, "", w.map(body.decode("utf-8", "replace")))]
    o = json.loads(body)
    if json.dumps(o).encode() != body or list(o) != ["id", "text"]:
        head += " NOT AS PYTHON WRITES IT"
    blocks, last = banner_blocks(w, o["text"])
    if apart:
        if not last:                                # one message, or several of different seconds
            whole, _, last = o["text"].rpartition("\n")
            blocks = re.split(r"\n(?=%s\n## \U0001F4EC from )" % BAR, whole)
            first = re.match(r"%s\n## \U0001F4EC from (.*?) \u00b7 " % BAR, blocks[0])
            last = last.replace(first.group(1), "<sender>") if first and first.group(1) in last else "THE LAST LINE NAMES ANOTHER SENDER"
        return [(head, o["id"], w.map(b) + "\n" + last) for b in blocks]
    return [(head, o["id"], w.map("\n".join(blocks + ([last] if last else []))))]


def view_files(w, files):
    out = {}
    for path, entry in files.items():
        name = os.path.basename(path)
        entry = list(entry)
        if entry[0] == "file" and len(entry) > 2 and isinstance(entry[2], str):
            text = entry[2]
            if name == "server.pid":
                text = w.pids.get(text, text)
            elif name == "postal-port":
                with contextlib.suppress(ValueError):
                    o = json.loads(text)
                    form = "" if json.dumps(o) == text else " NOT AS PYTHON WRITES IT"
                    o["port"] = "right" if o.get("port") == w.port else o.get("port")
                    o["pid"] = w.pids.get(str(o.get("pid")), o.get("pid"))
                    o["tok"] = "right" if o.get("tok") == hashlib.sha256(w.token.encode()).hexdigest()[:16] else o.get("tok")
                    text = json.dumps(o) + form
            elif name == "serve-token" and text == w.token:
                text = "<token>"
            elif os.path.basename(os.path.dirname(path)) in ("mail-in-doubt", "mail-held"):
                text = "".join(sorted(text.splitlines(True), key=lambda s: w.order(s.strip())))
            entry[2] = w.map(text)
        out[w.map(path)] = entry
    return out


def net_rows(rows):
    """Per message, the rows a race cannot change: that it was sent, how often it is claimed in the end, and how it ended."""
    out = {}
    for line in rows:
        try:
            o = json.loads(line)
        except ValueError:
            return {"rows": rows}
        m = out.setdefault(str(o.get("id")), {"claimed": 0, "rows": []})
        if o.get("ev") in ("exec", "unexec"):
            m["claimed"] += 1 if o["ev"] == "exec" else -1
        else:
            m["rows"].append(line)
    return {k: dict(v, rows=sorted(v["rows"])) for k, v in out.items()}


def grouped(items, key):
    out = {}
    for it in items:
        out.setdefault(str(key(it)), []).append(it)
    return out


def row_id(line):
    try:
        return json.loads(line).get("id")
    except (ValueError, AttributeError):
        return None


def in_shared_order(w, rows):
    """A run of claims, or of claims taken back, follows the ids, and inside one second the ids are chance: such a run is put
    in the names' order, and a run of claims that did not follow its own world's ids is told."""
    out, i = [], 0
    while i < len(rows):
        ev = re.match(r'\{"t": \d+, "ev": "(exec|unexec)", "id": "[^"]+"\}$', rows[i])
        n = i + 1
        while ev and n < len(rows) and rows[n].startswith(rows[i][:rows[i].index('"id"')]):
            n += 1
        run = rows[i:n]
        if n - i > 1:
            ids = [str(row_id(r)) for r in run]
            run.sort(key=lambda r: w.order(str(row_id(r))))
            if ev.group(1) == "exec" and ids != sorted(ids):
                run.append("CLAIMED OUT OF ORDER")
        out += run
        i = n
    return out


class Seen:
    """Everything one world did in one step."""

    SAID_ONCE = "kept for the next pass"

    def __init__(self, w, replies, mode, spells=True):
        rows, files = w.new_rows(), w.files()
        with w.kernel.lock:
            asked, w.kernel.asked = w.kernel.asked, []
        w.learn(rows, files)
        self.raw_files = files
        rows = [w.map_row(r) for r in (in_shared_order(w, rows) if mode == "strict" else rows)]
        self.view = {}
        if mode == "race":
            texts = [r for r in replies if isinstance(r, str)]
            got = re.findall(r'"id": "([^"]+)", "park"', "\n".join(texts))
            for a in asked:
                if a[1] == "/deliver":
                    got += re.findall(re.escape(MARK) + r"(\S+) -->", json.loads(a[4])["text"])
            self.view["statuses"] = sorted(t.split("\r\n")[0] for t in texts)
            self.view["handed over"] = sorted(w.map(g) for g in got)
            self.view["rows"] = net_rows(rows)
        else:
            self.view["replies"] = [view_reply(w, r) if isinstance(r, str) else r for r in replies]
            apart = mode == "crowd"
            asks = [v for a in asked for v in view_ask(w, a, apart)]
            if mode == "strict":
                self.view["asked"], self.view["rows"] = asks, rows
            else:                                   # several boxes or threads in one step: each box's and message's own order
                by = grouped(asks, lambda a: a[:2])
                self.view["asked"] = {k: sorted(v) if apart or "postal-notice" in k else v for k, v in by.items()}
                self.view["rows"] = net_rows(rows) if apart else grouped(rows, row_id)
        boxes = re.findall(r'"ev": "sent".*?"to_id": "([^"]*)"', "\n".join(rows))
        self.crossed = mode == "race" or (mode == "crowd" and len(boxes) > len(set(boxes)))
        if self.crossed:
            w.mend_markers()
            files = w.files()
        self.view["files"] = view_files(w, files)
        log = [w.map(ln) for ln in w.new_log()]
        self.spoke = any(self.SAID_ONCE in ln for ln in log)
        if not spells:
            log = [ln for ln in log if self.SAID_ONCE not in ln]
        if mode != "race" and LOG_COMPARED() and not w.log_cut:
            self.view["log"] = sorted(_REF.sub("<an id>", ln) for ln in log) if mode == "crowd" else sorted(log)
        self.view["ids"], w.facts = sorted(w.facts), []


def LOG_COMPARED():
    return os.environ.get("ROMP_BUS_LOG", "1") != "0"


class Difference(AssertionError):
    pass


def compare(what, a, b, trail):
    if a == b:
        return
    import difflib
    out = []
    for part in a:
        if a[part] != b.get(part):
            left, right = (json.dumps(x, indent=1, sort_keys=isinstance(x, dict), ensure_ascii=False, default=str).split("\n")
                           for x in (a[part], b.get(part)))
            diff = list(difflib.unified_diff(left, right, "first: " + part, "second: " + part, lineterm="", n=2))
            out += [ln[:600] for ln in diff[:60]]
    raise Difference("%s\n  steps so far:\n    %s\n%s" % (what, "\n    ".join(trail[-14:]), "\n".join(out)))


# ---------------------------------------------------------------------------------------------------------------------
# Scenarios.
# ---------------------------------------------------------------------------------------------------------------------
FAMILIES = ("plain kernel script time wire script plain isolation kernel foreign script faults plain race crash script kernel time big start "
            "script plain wire kernel script isolation idle foreign script crash race faults script plain time").split()
KINDS = ["delegate", "coordinate", "question"]
WORDS = "please check the notes page then tell me what the build said about it tomorrow morning thanks".split()
NOT_TAKEN = ["no", "busy", (503, '{"error": "restarting"}'), (413, '{"ok": false, "error": "too large"}'), (500, "oops \u00e9 " * 200),
             "garbage", "empty", "short", (404, '{"error": "no such session"}')]
IN_DOUBT = ["late", "stall", "drop", "drop-taken", "busy"]


def at_once(jobs):
    """The answers of some calls made by two clients."""
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(2) as pool:
        return list(pool.map(lambda job: job(), jobs))


class Scenario:
    """One seeded run of two worlds. Every choice comes from the seed and from what the first world did, so a number says it
    all: `--only N` plays it again."""

    def __init__(self, index, round_=0, second=None, mutant_=None, family=None, show=False):
        self.index, self.family = index, family or FAMILIES[index % len(FAMILIES)]
        rounds, place = divmod(index, len(FAMILIES))
        self.nth_script = index if family else rounds * FAMILIES.count("script") + FAMILIES[:place].count("script")
        self.rng = random.Random("%s:%s:%s" % (round_, self.family, index))
        self.show, self.trail, self.steps = show, [], 0
        python, self.worlds = [python_program()], []
        self.dir = os.path.realpath(tempfile.mkdtemp(prefix="rmb-"))
        _LIVE.add(self)
        for tag, command in (("a", python), ("b", second or python)):
            self.worlds.append(World(tag, self.dir, command))
        self.a, self.b = self.worlds
        if second:                                  # the switch of the crate's own bus, in both state roots so that they stay alike
            self.write("rust-mail", "bus\n")
        if mutant_:
            self.b.env["ROMP_BUS_MUTANT"] = mutant_
        self.serial, self.now, self.set_back, self.last = 0, 0.0, 0.0, {}     # set_back: by how much the time of day was
        self.seam, self.spells = False, True

    # -- the machinery -----------------------------------------------------------------------------------------------------
    def both(self, fn):
        return [fn(w) for w in self.worlds]

    def play(self, label, fn, mode="strict", after=None, listening=True):
        """One step: the clock moves, both worlds do `fn` (a reply or a list of them), settle, and are compared."""
        self.now += after if after is not None else self.rng.choice([1, 1, 2, 3])
        self.steps += 1
        self.trail.append("%d. %s" % (self.steps, label))
        if self.show:
            print("   ", self.trail[-1][:200])
        seen = []
        for w in self.worlds:
            w.kernel.policy["sessions"] = json.loads(json.dumps(self.sessions))
            if listening:
                w.set_clock(self.now, self.now + self.set_back)
        for w in self.worlds:
            got = fn(w)
            got = got if isinstance(got, list) else [got]
            if listening:
                w.cmd("settle")
            w.stamp()
            seen.append(Seen(w, got, mode, self.spells and mode != "crowd"))
        compare("scenario %d (%s), step %d: %s" % (self.index, self.family, self.steps, label), seen[0].view, seen[1].view, self.trail)
        self.last = seen[0].raw_files
        # the bus says a refusal of the monitor's notes once, and again only after a note that went well: with several notes
        # in one pass their order, which is the directory's, decides, and what is said later hangs on it
        self.spells = self.spells and not (mode == "crowd" and any(s.spoke for s in seen))
        if mode in ("crowd", "race") and all(w.link for w in self.worlds):
            self.read_twins()
        return seen

    def read_twins(self):
        """Read out each box that holds several messages of one second: which of them comes first is chance from here on."""
        for box in sorted({b for b, _ in self.mail()}):
            seconds = [self.a.order(self.a.resolve(m))[0] for _, m in self.mail(box)]
            if len(set(seconds)) < len(seconds):
                self.http("read what came in one second", "GET", "/inbox?id=" + box)

    def http(self, label, method, path, body=None, mode="strict", after=None, **kw):
        return self.play("%s %s %s" % (label, path[:80], "" if body is None else str(body)[:120]),
                         lambda w: w.ask(method, path, body, **kw), mode, after)

    def policy(self, **changes):
        self.pol.update(changes)
        for w in self.worlds:
            w.kernel.policy = json.loads(json.dumps(self.pol))

    def limits(self, **limits):
        for w in self.worlds:
            w.set_limits(**limits)

    @contextlib.contextmanager
    def impatient(self, name, all_stall=True):
        """A step in which the kernel does not answer: the bus's limit is short for it and for nothing else."""
        self.limits(**{name: 0.12 if all_stall else 0.6})
        yield
        self.limits(**{name: PATIENCE})

    def write(self, rel, text, mode=0o644, mtime=None):
        for w in self.worlds:
            p = w.path(*rel.split("/"))
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(text.encode("utf-8") if isinstance(text, str) else text)
            os.chmod(p, mode)
            if mtime is not None:
                w.stamped.add(int(mtime) * 10 ** 9)
                os.utime(p, ns=(int(mtime) * 10 ** 9,) * 2)

    def remove(self, rel):
        for w in self.worlds:
            with contextlib.suppress(OSError):
                os.unlink(w.path(*rel.split("/")))

    # -- the cast --------------------------------------------------------------------------------------------------------------
    def uuid(self, head=""):
        h = head + "%032x" % self.rng.getrandbits(128)
        return "%s-%s-%s-%s-%s" % (h[:8], h[8:12], h[12:16], h[16:20], h[20:32])

    def cast(self):
        r = self.rng
        self.now = r.choice([1772964000, 1773567000, 1782907190, 1793511000, 1777939199]) + 0.75   # two of them near a clock change
        names = r.sample(["web", "api", "docs", "infra-2", "notes", "Build_7", "ios"], r.randint(3, 5))
        self.sessions = []
        for n in names:
            self.sessions.append({"id": self.uuid(), "name": n, "state": r.choice(["idle", "idle", "working", "waiting", "asking", ""]),
                                  "dir": r.choice(["", "", "", git_dir("main"), git_dir("detached"), "/nonexistent"]), "bg": "#111111",
                                  "working": r.choice(["", "", "the login page \u2014 auth.py"]), "lastSid": self.uuid(),
                                  "backend": r.choice(["sdk", "sdk", "codex"])})
        s = self.sessions
        if r.random() < 0.5:                        # a comment thread, whose mail is off unless its flag says otherwise
            s.append(dict(s[0], id=self.uuid(), name=s[0]["name"] + "-thread", thread=True, parent=s[0]["id"], state="idle"))
            self.record(s[-1], threadOf=s[0]["id"])
        if r.random() < 0.35:                       # two of one name
            s.append(dict(s[1], id=self.uuid(), dir=""))
        if r.random() < 0.35:                       # two whose ids start alike
            s.append(dict(s[1], id=self.uuid(s[2]["id"][:8]), name="twin", dir=""))
        self.flags = {}
        self.gone = [{"id": self.uuid(), "name": "old-one"}, {"id": self.uuid(), "name": "left"}]
        self.record(self.gone[0], alive=True)
        self.write("names/%s" % self.gone[1]["id"], "left\t/x\t#111111\t#ffffff\n")
        for x in s:
            if r.random() < 0.8:
                self.write("names/%s" % x["id"], "%s\t/x\t#111111\t#ffffff\n" % x["name"])
        self.pol = {"sessions": s, "deliver": {}, "listing": "ok", "healthz": "ok", "notice": "ok"}
        if r.random() < 0.15:
            self.pol["known"] = [{"host": "box2", "trust": r.choice(["directed", "trusted", "isolated"])}]
        self.policy()

    def record(self, x, **more):
        self.write("names/%s" % x["id"], "%s\t/x\t#111111\t#ffffff\n" % x["name"])
        self.write("sdk/%s.json" % x["id"], json.dumps(dict({"sid": x["id"], "alive": True}, **more)))

    def text(self):
        """A body no other message of the scenario has."""
        r = self.rng
        self.serial += 1
        words = " ".join(r.choices(WORDS, k=r.randint(2, 30)))
        shape = r.choice(["%s"] * 8 + ["%s\n\nsecond part\n", "From: someone\n\n%s", "%s\r\nnext line\r\n", "\u00e9t\u00e9 \U0001F4EC %s \u2028 end", "  %s\n\n\n",
                                       "%s\t\x0btab\x85", "%s\x00\x1b[0m"])
        return "note %d: " % self.serial + shape % words

    def boot(self, file_limit=0, label="start"):
        for w in self.worlds:
            w.clock, w.steady = self.now, self.now + self.set_back
            w.limits = dict({k: PATIENCE for k in ("deliver", "listing", "healthz", "tunnels", "post", "body")}, **w.limits)
        for w in self.worlds:
            w.start(file_limit)
        ups = self.both(lambda w: w.finish_start())
        seen = self.play(label, lambda w: ["up" if ups[self.worlds.index(w)] else "ended with %s" % w.stop()], "grouped", after=1)
        if not all(ups):
            raise BusTrouble("neither bus came up: %s" % seen[0].view.get("log"))
        return True

    def options(self):
        """What a bus is started with, the same for both."""
        r = self.rng
        self.stuck, self.orphan = 600, 900
        if self.family == "script":                 # a script sets up what it needs
            return
        env = {"TZ": r.choice(["UTC", "America/Los_Angeles", "Asia/Kolkata", "Europe/London"]),
               "ROMP_POSTAL_WAKE_TIMEOUT": r.choice(["2", "3"])}     # a wake's tries may all stall; the scripts keep the bus's own 45
        if r.random() < 0.15:
            env["ROMP_POSTAL_PEERS"] = "0"
        if r.random() < 0.1:
            env.update(ROMP_POSTAL_STUCK_GRACE="120", ROMP_POSTAL_ORPHAN_GRACE="300", ROMP_POSTAL_HEARTBEAT_TTL="10")
        if self.family == "plain" and r.random() < 0.12:
            self.seam = True                        # the listing from a file, which also turns every call to the kernel off
            env["ROMP_SESSIONS_FILE"] = "<root>/state/sessions.json"
            for w in self.worlds:
                with open(os.path.join(w.root, "state", "sessions.json"), "w") as f:
                    json.dump(self.sessions, f)
        self.stuck, self.orphan = int(env.get("ROMP_POSTAL_STUCK_GRACE", 600)), int(env.get("ROMP_POSTAL_ORPHAN_GRACE", 900))
        self.beat = int(env.get("ROMP_POSTAL_HEARTBEAT_TTL", 90))
        for w in self.worlds:
            w.env.update(env)
        if r.random() < 0.08:
            for w in self.worlds:
                os.makedirs(os.path.join(w.home, ".claude"))
                open(os.path.join(w.home, ".claude", "romp-postal-nopush"), "w").close()
        if r.random() < 0.25:
            self.isolate()

    # -- reading the state the scenario has reached --------------------------------------------------------------------------------
    def mail(self, box=None, where="new"):
        """[(session id, name of the message)] in the first world."""
        out = []
        for path in sorted(self.last):
            parts = path.split(os.sep)
            if len(parts) == 5 and parts[1] == "mail" and parts[3] == where and self.last[path][0] == "file" and box in (None, parts[2]):
                out.append((parts[2], self.a.map(parts[4])))
        return out

    def one(self, dead=0.0):
        return self.rng.choice(self.gone if self.rng.random() < dead else self.sessions)

    # -- steps -----------------------------------------------------------------------------------------------------------------------
    def address(self, x):
        r = self.rng
        return r.choice([x["name"]] * 6 + [x["id"], x["id"], x["id"][:8], x["id"][:13], "%s:%s" % (HOST_NAME, x["name"]), "elsewhere:" + x["name"],
                                           x["name"].upper(), "nobody"])

    def send_body(self, x=None, frm=None, **more):
        r = self.rng
        frm = frm or self.one()
        x = x or r.choice([s for s in self.sessions if s["id"] != frm["id"]] or self.sessions)
        body = {"to": self.address(x), "from": frm["name"], "from_id": frm["id"], "body": self.text(), "kind": r.choice(KINDS + ["", "other", "Question "])}
        if r.random() < 0.08:
            body["to"] = r.choice([frm["name"], frm["id"], "", "old-one", "left", self.gone[0]["id"], "../x", "two words", "\u00fcber"])
        if r.random() < 0.2:
            body["tracked"] = r.choice([True, True, False, None, "yes", 1, {}, [], {"a": {"b": {"c": {"d": {"e": [1]}}}}, "l": [[[[["x"]]]]]}, {str(i): "v" * 70 for i in range(12)}])
        if r.random() < 0.2:
            body.update(kind="question", relayed=r.choice([True, True, True, "true", {"a": [1, 2]}]))
            if r.random() < 0.8:
                body["relayMarker"] = r.choice(["m:1", "m:2", "a b\n<c>", "x" * 90])
        if r.random() < 0.06:
            body["from"] = r.choice(["", "unknown", "a\nX-Park: 1", "\u00e9quipe"])
        if r.random() < 0.04:
            body["from_id"] = r.choice(["", "label", "../up", "ext:cron"])
        if r.random() < 0.05:
            body["body"] = ""
        body.update(more)
        return body

    def op_send(self):
        self.http("send", "POST", "/send", self.send_body())

    def op_send_plain(self, x=None, frm=None):
        x = x or self.one()
        frm = frm or self.rng.choice([s for s in self.sessions if s is not x])
        self.http("send", "POST", "/send", {"to": x["id"], "from": frm["name"], "from_id": frm["id"], "body": self.text(), "kind": self.rng.choice(KINDS)})

    def op_recall(self):
        r, frm, body = self.rng, self.one(), {}
        body["from_id"] = frm["id"]
        mine = self.mail()
        if mine and r.random() < 0.8:               # one that is there, by whoever sent it
            box, mid = r.choice(mine)
            text = self.last[os.path.join("postal", "mail", box, "new", self.a.resolve(mid))][2]
            m = re.search(r"^From-Id: (.*)$", text, re.M)
            body["from_id"] = m.group(1) if m and r.random() < 0.85 else frm["id"]
            if r.random() < 0.6:
                body["id"] = mid
            if r.random() < 0.5:
                x = next((s for s in self.sessions + self.gone if s["id"] == box), self.one())
                body["to"] = r.choice([x["name"], x["name"], x["id"], x["id"][:8], HOST_NAME + ":" + x["name"], "elsewhere:" + x["name"]])
        elif r.random() < 0.3:
            body = r.choice([{}, {"from_id": ""}, {"from_id": frm["id"], "id": "nope"}])
        self.http("recall", "POST", "/recall", body, "grouped")

    def op_read(self):
        r = self.rng
        waiting = [b for b, _ in self.mail()]
        sid = r.choice(waiting) if waiting and r.random() < 0.7 else self.one(0.1)["id"]
        self.http("read", "GET", r.choice(["/inbox?id=%s", "/drain?id=%s", "/inbox?id=%s&peek=1", "/drain?id=%s", "/inbox?peek=0&id=%s", "/inbox?id=%s&id=x"]) % sid)

    def op_sent(self):
        self.http("receipts", "GET", "/sent?id=" + self.one()["id"])

    def op_agents(self):
        self.http("agents", "GET", self.rng.choice(["/agents", "/agents?me=web", "/agents?me=a%20b%C3%A9"]))

    def op_look(self):
        self.http("look", "GET", self.rng.choice(["/ping", "/peers", "/quarantine", "/nothing", "/", "/inbox", "/drain?id=", "/sent?id=..%2Fx", "/ping?a=b",
                                                  "/inbox?id=a/b", "//ping", "/send"]))

    def op_post_small(self):
        r = self.rng
        self.http("post", "POST", *r.choice([
            ("/quarantine/act", {"mid": "nope", "action": "approve"}), ("/quarantine/act", {"mid": "../x", "action": "deny", "sid": self.one()["id"]}),
            ("/quarantine/act", {"mid": "m1", "action": "deny", "sid": "not-here"}), ("/nothing", {}), ("/ping", {}),
            ("/peer", {"host": "box3", "trust": "directed", "originOnly": True}), ("/peer", {"host": "box3", "trust": "odd", "originOnly": True}),
            ("/peer", {"host": "box3"}), ("/peer", {"host": "box3", "port": 1234, "up": False, "trust": "trusted"}), ("/peer", {"host": "box3", "port": 1234, "up": "no"}),
            ("/peer", {"host": "", "port": 7}), ("/peer", {"host": "box3", "port": True}), ("/wake", {}), ("/wake", {"id": "../x"}), ("/restore", {}), ("/restore", {"id": "a", "mids": []}),
            ("/restore", {"id": self.one()["id"], "mids": ["m1", 3]})]))

    def op_wake(self):
        waiting = [b for b, _ in self.mail()]
        sid = self.rng.choice(waiting) if waiting else self.one(0.2)["id"]
        self.http("wake", "POST", "/wake", {"id": sid})
        self.quiet()

    def op_beat(self):
        r = self.rng
        far = {"id": r.choice(["far-1", "far-2"]), "name": r.choice(["laptop", "web"])}
        self.http("heartbeat", "POST", "/heartbeat", r.choice([far, far, {"id": self.one()["id"], "name": "x"}, {"id": "../x", "name": "y"}, {}, {"id": "far-3"}]))
        if r.random() < 0.5:
            self.http("send", "POST", "/send", self.send_body(to=r.choice(["laptop", "far-1"])))

    def op_restore(self):
        cur, r = self.mail(where="cur"), self.rng
        if not cur:
            return self.op_send_plain()
        sid = r.choice(cur)[0]
        mids = [m for b, m in cur if b == sid][-r.randint(1, 3):] + r.choice([[], [], ["1700000000.1_" + "0" * 32 + ".testhost"], ["../x"]])
        self.http("restore", "POST", "/restore", {"id": sid, "mids": mids})
        self.quiet()

    def op_people(self):
        """The cast changes: a state, a name, one gone, one new."""
        r, s = self.rng, self.sessions
        x = self.one()
        what = r.choice(["state", "state", "state", "name", "gone", "new", "odd"])
        if what == "state":
            x["state"] = r.choice(["idle", "working", "waiting", "asking", ""])
        elif what == "name":
            x["name"] = r.choice(["renamed-%d" % self.steps, s[0]["name"]])
        elif what == "gone" and len(s) > 3:
            s.remove(x)
            self.gone.append(x)
        elif what == "new":
            s.append({"id": self.uuid(), "name": "new-%d" % self.steps, "state": "idle"})
        elif what == "odd":
            s.append(r.choice([{"id": self.uuid(), "name": ""}, {"id": self.uuid(), "name": None, "state": "idle"}, {"name": "no-id"}]))
            self.policy()
            self.op_agents()
            s.pop()
        self.policy()

    def isolate(self):
        r, x = self.rng, self.one()
        self.flags[x["id"]] = r.choice([{"postalServiceOff": True}, {"postalOff": True}, {"postalServiceOff": False}, {"threadMail": True}, {}])
        self.write("session-flags.json", json.dumps(self.flags))

    def op_isolation(self):
        r = self.rng
        what = r.choice(["flags", "flags", "flags", "torn", "moved", "registry", "sentinel", "thread"])
        if what == "flags":
            self.isolate()
        elif what == "thread":
            t = [x for x in self.sessions if x.get("thread")]
            if t:
                self.flags[t[0]["id"]] = {"threadMail": r.random() < 0.6}
                self.write("session-flags.json", json.dumps(self.flags))
        elif what == "torn":
            self.write("session-flags.json", r.choice(['{"x": ', "[1]", ""]))
        elif what == "moved":
            self.remove("session-flags.json")
            if r.random() < 0.5:
                self.write("session-flags.json.corrupt-1", "x")
        elif what == "registry":
            self.write("sdk/%s.json" % self.one()["id"], r.choice(["{torn", "[]", '{"alive": true}']))
        else:
            for w in self.worlds:
                os.makedirs(os.path.join(w.home, ".claude"), exist_ok=True)
                p = os.path.join(w.home, ".claude", "romp-postal-off")
                os.unlink(p) if os.path.exists(p) else open(p, "w").close()
        for _ in range(r.randint(1, 3)):
            self.rng.choice([self.op_send, self.op_send, self.op_read, self.op_agents, self.op_retry])()
        if what in ("torn", "moved") and r.random() < 0.7:
            self.remove("session-flags.json.corrupt-1")
            self.write("session-flags.json", json.dumps(self.flags))

    def quiet(self):
        """Past the loop guard's window, after a step whose count of drains one could argue about."""
        self.now += 31

    def op_retry(self):
        self.play("retry pass", lambda w: w.cmd("retry"), "grouped")
        self.quiet()

    def op_monitor(self, mail=None):
        """The monitor's pass, some time later: at times to the second at which mail turns old."""
        r = self.rng
        jump = r.choice([5, 100, self.stuck - 60, self.stuck + 60, self.orphan + 60])
        if mail or r.random() < 0.5:
            mail = mail or self.mail()
        if mail:
            b, m = r.choice(mail)
            at = self.last[os.path.join("postal", "mail", b, "new", self.a.resolve(m))][3]
            grace = self.stuck if any(s["id"] == b for s in self.sessions) else self.orphan
            jump = max(1, at + grace + r.choice([-1, 0, 0, 1]) - self.now - 31)
        self.now += 31
        if self.monitor("monitor pass %g s later" % jump, jump):
            self.boot(label="start again")
        self.quiet()

    def monitor(self, label, after):
        """One pass of the monitor. True when it was the bus's last, which then has ended by itself.

        A note the pass writes is pushed at once, by a thread beside the pass, so what a kernel that refuses would leave, and
        whether a sender's own old mail is still there when the pass comes to its box, would be chance. With more than one old
        message about, the kernel takes all, and a sender with mail of its own cannot be pushed to in this pass."""
        for w in self.worlds:                       # files planted, directories opened or closed since the last step
            self.last = w.files()
            w.learn([], self.last)
        self.last = self.a.files()
        old, calm, held = [], self.pol["deliver"], []
        hidden = any(e[0] == "dir" and int(e[1], 8) & 0o500 != 0o500 for e in self.last.values())
        for box, mid in self.mail():
            text, at = self.last[os.path.join("postal", "mail", box, "new", self.a.resolve(mid))][2:4]
            if at <= self.now + after - min(self.stuck, self.orphan):
                old.append([m.group(1) for m in re.finditer(r"^From(?:-Id)?: (.*)$", text, re.M)])
        if hidden or len(old) > 1:
            self.policy(deliver={"*": ["take"]})
        for x in self.sessions:
            if any(x["id"] in who or x["name"] in who for who in old) and self.mail(x["id"]):
                held.append((x, x["state"]))
                x["state"] = "asking"

        def go(w):
            got = w.cmd("monitor")
            return "the bus ended by itself: %s" % self.gone_by_itself(w) if got == "ended" else got
        seen = self.play(label, go, "crowd" if hidden or len(old) > 1 else "grouped", after=after)
        for x, state in held:
            x["state"] = state
        self.policy(deliver=calm)
        return "ended by itself" in json.dumps(seen[0].view["replies"])

    def op_stale(self):
        """Mail nobody reads: its reader exits, or sits there and does not take it, until the bus tells the sender."""
        r = self.rng
        x = r.choice([s for s in self.sessions if not s.get("thread")])
        x["state"] = "asking"
        self.policy()
        for _ in range(r.randint(1, 2)):
            self.op_send_plain(x)
        waiting = self.mail(x["id"])
        if r.random() < 0.5 and len(self.sessions) > 3:
            self.sessions.remove(x)
            self.gone.append(x)
            if r.random() < 0.3:                    # so has the sender
                self.gone.append(self.sessions.pop(0))
            self.policy()
        else:
            x["state"] = r.choice(["idle", "waiting"])
            self.policy(deliver={x["id"]: ["no"]})
        for _ in range(r.randint(2, 3)):
            waiting = [m for m in waiting if m in self.mail(x["id"])]
            self.op_monitor(waiting)
        self.policy(deliver={})

    def op_burst(self):
        """More pushes to one session than the loop guard lets through."""
        x = self.one()
        x["state"] = "idle"
        self.policy(deliver={})
        frm = [s for s in self.sessions if s is not x][0]
        for _ in range(self.rng.randint(6, 9)):
            self.op_send_plain(x, frm)
        if self.rng.random() < 0.5:
            self.http("read", "GET", "/drain?id=" + x["id"])
        self.play("retry pass", lambda w: w.cmd("retry"), "grouped", after=self.rng.choice([1, 24, 29, 30, 31]))
        self.quiet()

    def op_not_taken(self):
        """The kernel does not take a banner, once or for good, and the passes that follow."""
        r, x = self.rng, self.one()
        x["state"] = r.choice(["idle", "working", "waiting"])
        doubt = r.random() < 0.6
        first = r.choice(IN_DOUBT if doubt else NOT_TAKEN)
        self.policy(deliver={x["id"]: [first]})
        if r.random() < 0.5:                        # more than one message waits when the post goes out
            x["state"] = "asking"
            self.policy()
            self.op_send_plain(x)
            self.op_send_plain(x)
            x["state"] = "idle"
            self.policy()
        stalls = first in Kernel.STALLS
        with self.impatient("deliver") if stalls else contextlib.nullcontext():
            self.op_send_plain(x)
        for _ in range(r.randint(1, 4)):
            then = r.choice([first, "take", "take"] + (IN_DOUBT if doubt else NOT_TAKEN))
            self.policy(deliver={x["id"]: [then]})
            with self.impatient("deliver") if then in Kernel.STALLS else contextlib.nullcontext():
                r.choice([self.op_retry, self.op_retry, self.op_retry, lambda: self.op_send_plain(x),
                          lambda: self.http("read", "GET", r.choice(["/drain?id=", "/inbox?id="]) + x["id"]), self.op_recall, self.op_restore])()
        self.policy(deliver={})
        if r.random() < 0.7:
            self.op_retry()

    def op_listing(self):
        """The listing is refused, is odd, or does not come."""
        r = self.rng
        how = r.choice(["drop", "garbage", "object", "short", "stall", (503, '{"error": "starting  up\\n now"}'), (500, "no \u00e9 json " * 60), (403, ""),
                        (503, '{"error": 5}'), "down", "down", "leaves", "leaves"])
        if how == "leaves":                         # there for the listing, gone for the post that follows
            x = self.one()
            x["state"] = "idle"
            self.policy(leaves=True, deliver={})
            self.op_send_plain(x)
            self.policy(leaves=False)
        elif how == "down":
            for w in self.worlds:
                w.kernel.down()
        else:
            self.policy(listing=how)
        with self.impatient("listing") if how == "stall" else contextlib.nullcontext():
            for _ in range(r.randint(1, 3)):
                r.choice([self.op_send, self.op_send, self.op_agents, self.op_beat, self.op_retry, self.op_monitor, self.op_sent])()
        self.policy(listing="ok")
        for w in self.worlds:
            w.kernel.up()

    # the wire
    def op_token(self):
        r = self.rng
        method, path, body = r.choice([("GET", "/agents", None), ("GET", "/drain?id=" + self.one()["id"], None), ("GET", "/ping", None), ("GET", "/nothing", None),
                                       ("POST", "/send", self.send_body()), ("POST", "/recall", {"from_id": self.one()["id"]})])
        token = r.choice([None, "", "wrong", TOKEN + "x", TOKEN.upper(), "\u00e9"])
        data = b"" if body is None else json.dumps(body).encode()
        head = "%s %s HTTP/1.1\r\nHost: x\r\n%s%s\r\n" % (method, path, "" if token is None else "x-romp-token: %s\r\n" % token,
                                                       "Content-Length: %d\r\n" % len(data) if data else "")
        if r.random() < 0.3:                        # the query's token, right or wrong
            q = r.choice([TOKEN, "no", ""])
            head = head.replace(path, path + ("&" if "?" in path else "?") + "token=" + q, 1)
            data, late = (data, b"") if q == TOKEN else (b"", data)
        else:                                       # refused before the body is read, so the body goes out after the answer
            data, late = b"", data
        self.play("token %r on %s %s" % (token, method, path), lambda w: w.raw(head.encode() + data, later=late))

    LENGTHS = ["-1", "+5", "1e3", "", " ", "0x10", "9" * 30, "5, 5", "\u0665", "1048577", "99999999"]

    def op_wire(self):
        r, good = self.rng, json.dumps(self.send_body(kind="question")).encode()
        t = "X-Romp-Token: %s\r\n" % TOKEN
        post = "POST /send HTTP/1.1\r\nHost: x\r\n" + t
        n = len(good)
        plain = lambda label, data, **kw: self.play(label, lambda w: w.raw(data if isinstance(data, bytes) else data.encode(), **kw))   # noqa: E731
        what = r.choice(["method", "method", "line", "json", "json", "json", "length", "length", "long", "exact", "chunked", "short", "hang-up", "slow", "form"])
        if what == "method":
            m = r.choice(["PUT", "DELETE", "HEAD", "OPTIONS", "PATCH", "get"])
            plain("method " + m, "%s /ping HTTP/1.1\r\nHost: x\r\n%s\r\n" % (m, t))
        elif what == "line":
            line = r.choice(["GARBAGE", "GET /ping HTTP/9.9", "GET /ping HTTP/x", "GET /ping HTTP/1.0", "GET", "GET /a b HTTP/1.1", "GET /p\u00eeng HTTP/1.1"])
            plain("request line " + line, line + "\r\n\r\n")
        elif what == "json":
            bad = r.choice([b"{", b"[]", b"[1, 2, 3, 4, 5, 6, 7, 8, 9, 10]", b"null", b'"text"', b"17", b"\xff\xfe\xfa", good[:-1], good + b"x", b'{"to": "\xe9"}', b"  ", b"tru",
                            json.dumps({"a": ["b" * 300]}).encode()[8:-1], good.decode().encode("utf-16"), b"\xef\xbb\xbf" + good, b'{"to": "a", "to": NaN, "from_id": ""}'])
            path = r.choice(["/send", "/send", "/recall", "/wake", "/heartbeat", "/restore", "/peer", "/nothing"])
            self.http("body %r" % bad[:40], "POST", path, bad)
        elif what == "length":
            cl = r.choice(self.LENGTHS)
            plain("Content-Length %r" % cl, post + "Content-Length: %s\r\n\r\n" % cl, later=good)
        elif what == "long":
            plain("two lengths", post + "Content-Length: %d\r\nContent-Length: %d\r\n\r\n" % (n, n), later=good)
        elif what == "exact":
            size = r.choice([1048576, 1048577])
            data = good + b" " * (size - n)
            head = (post + "Content-Length: %d\r\n\r\n" % size).encode()
            plain("a body of %d bytes" % size, head + data) if size == 1048576 else plain("a body of %d bytes" % size, head, later=data[:100])
        elif what == "chunked":
            plain("chunked", post + "Transfer-Encoding: chunked\r\n\r\n", later=b"5\r\nhello\r\n0\r\n\r\n")
        elif what == "short":
            cut = r.randrange(0, n)
            plain("a body cut at %d of %d" % (cut, n), (post + "Content-Length: %d\r\n\r\n" % n).encode() + good[:cut], half=True)
        elif what == "hang-up":
            cut = r.randrange(0, n)
            data = r.choice([(post + "Content-Length: %d\r\n\r\n" % n).encode() + good[:cut], post.encode()[:r.randrange(1, 40)]])
            self.play("a client that leaves in the middle", lambda w: [w.raw(data, hang_up=True), w.ask("GET", "/ping")])
        elif what == "slow":
            self.limits(body=0.2)
            plain("a body that stops coming", (post + "Content-Length: %d\r\n\r\n" % n).encode() + good[: n // 2])
            self.limits(body=PATIENCE)
        else:
            plain("header forms", "POST /send?x=1 HTTP/1.0\r\nx-romp-TOKEN:   %s  \r\ncontent-length:%d\r\nConnection: keep-alive\r\n\r\n" % (TOKEN, n) + good.decode())

    def op_types(self):
        """Fields of a type nobody sends. Python hangs up on some of them; so must the other bus, and go on living."""
        r = self.rng
        body = self.send_body(self.one())
        body[r.choice(["to", "from", "from_id", "body", "kind", "relayMarker"])] = r.choice([None, 5, True, ["a"], {"a": 1}, "\ud800x", 1.5])
        if r.random() < 0.3:
            path, body = r.choice([("/recall", {"from_id": 5}), ("/recall", {"from_id": self.one()["id"], "to": 5}), ("/wake", {"id": 5}), ("/heartbeat", {"id": 5, "name": 5}),
                                   ("/restore", {"id": 5, "mids": ["a"]}), ("/recall", {"from_id": self.one()["id"], "id": 5})])
        else:
            path = "/send"
        self.http("odd types", "POST", path, body)
        self.http("alive", "GET", "/ping")

    # sizes
    def op_big(self):
        r = self.rng
        x, frm = r.sample([s for s in self.sessions if not s.get("thread")], 2)
        x["state"], frm["state"] = r.choice(["idle", "asking"]), r.choice(["asking", "idle"])
        self.policy(deliver={x["id"]: [r.choice(["take", "take", "take", "no", (413, "{}")])]})
        wide = r.random() < 0.3
        for _ in range(r.randint(1, 3)):
            n = r.choice([920000, 921000, 921600 - 460, 922000, 460000, 700000, 1000000])
            body = {"to": x["id"], "from": frm["name"], "from_id": r.choice([frm["id"]] * 4 + ["label"]), "kind": r.choice(["", "question"]),
                    "body": "%s %d " % (self.text()[:8], n) + ("\u00e9" * (n // 6) if wide else "a" * n)}
            self.http("send %d bytes" % n, "POST", "/send", json.dumps(body, ensure_ascii=not wide).encode())
        x["state"] = "idle"
        self.policy()
        self.op_retry()
        self.op_retry()
        self.http("read", "GET", "/inbox?id=" + frm["id"])
        if r.random() < 0.5:
            self.http("read", "GET", "/drain?id=" + x["id"])

    # files
    def foreign_id(self, i):
        return "%d.77_%032x.%s" % (int(self.now) - 40 + i, self.rng.getrandbits(128), HOST_NAME)

    def op_plant(self):
        """Mail and leftovers no request of this scenario made: another version's, a person's, a crash's."""
        r = self.rng
        x, frm = self.one(0.2), self.one()
        name = r.choice([self.foreign_id(r.randrange(9))] * 5 + ["odd name", ".hidden", "plain"])
        head = "From: %s\nFrom-Id: %s\nDate: 2026-03-01T10:%02d:00-0800\n" % (frm["name"], frm["id"], self.steps % 60)
        body = self.text()
        shape = r.choice([head + "X-Park: 1\nX-Kind: question\n\n" + body + "\n"] * 3 + [
            head + "\r\n\r\n" + body, (head + "\n" + body).replace("\n", "\r\n"), head.encode() + b"\n\xff\xfe caf\xe9 \xe2\x82\n", "", "\n\n", body, head, head + "\n",
            head + "X-Relayed: romp\nX-Relay-Marker: %s\n\n" % ("z" * 80) + body, "From:%s\n\n" % frm["name"] + body, head + "From: other\n\n" + body,
            "From: a\x85b\nFrom-Id: %s\n\n%s" % (frm["id"], body), head + "X-From-Host: box9\nX-Kind: \n\n" + body + "\n\n\n", "Date: soon\nFrom: %s\n\n%s\n" % (frm["name"], body)])
        self.write("postal/mail/%s/new/%s" % (x["id"], name), shape, mtime=self.now - r.choice([1, 200, 700, 1000]))
        if r.random() < 0.15:
            for w in self.worlds:
                os.makedirs(w.path("postal", "mail", x["id"], "new", "a-directory"), exist_ok=True)
                with contextlib.suppress(OSError):
                    os.symlink("nowhere", w.path("postal", "mail", x["id"], "new", "a-link"))
        if r.random() < 0.6:
            self.write("postal/mail-pending/" + x["id"], "")
        r.choice([self.op_retry, self.op_read, self.op_recall, self.op_monitor, lambda: self.http("read", "GET", "/inbox?id=" + x["id"]),
                  lambda: self.http("read", "GET", "/drain?id=" + x["id"])])()

    def op_torn(self):
        """What a stop in the middle of a write leaves, then a start over it."""
        r = self.rng
        self.end("kill")
        doubt = {}
        for i in range(r.randint(1, 4)):
            x, frm = self.one(0.2), self.one()
            left = r.choice(["tmp", "tmp new", "new", "cur", "tmp cur", "tmp row", "tmp new row", "cur row", "cur row doubt", "cur row held", "doubt", "held", *self.CUTS])
            mid = self.plant(x, frm, left, i, r.choice(["", "X-Kind: question\n", "X-Relayed: romp\nX-Relay-Marker: m:9\n", "X-Park: 1\n"]))
            if "row" in left:
                self.add_rows(r.choice(["", "", "not json\n", '{"t": 1, "ev": "exec", "id": "%s"}\n' % mid]))
            if "doubt" in left:
                doubt.setdefault(x["id"], []).append(mid + "\n" + r.choice(["", "", "", "../x\n", "gone-1\n", "\xff\x00\n", mid[:20] + "\n", "\x1c%s\r\n" % mid]))
        for sid, text in doubt.items():
            self.write("postal/mail-in-doubt/" + sid, "".join(text).encode("latin-1"), mtime=self.now - r.choice([5, 1000]))
        if r.random() < 0.3:
            self.add_rows('{"t": 5, "ev": "se')     # the last line cut
        if r.random() < 0.3:
            self.write("postal/mail-pending/" + self.one()["id"], "")
        self.boot(label="start over what a stop left")
        self.op_retry()
        if doubt and r.random() < 0.5:
            self.op_monitor()
            self.later(self.orphan)

    # What a stop leaves of a message between two of the bus's writes: where its file is ("recalled": in tmp/, under its recall's
    # name), the rows it has, and whether the record names it.
    CUTS = ("new row doubt", "cur row doubt", "cur row exec doubt", "new row exec doubt", "new row exec unexec doubt", "cur row exec unexec doubt",
            "cur row exec unexec bounced doubt", "row bounced doubt", "recalled row", "recalled row recall", "cur row exec held doubt", "new doubt", "cur doubt")

    def plant(self, x, frm, left, i=0, head="X-Kind: question\n", text=None):
        """A message with what `left` says there is of it, but for the record, which may name several. Its id."""
        mid, body = self.foreign_id(i), text or self.text()
        for part in left.split():
            if part in ("tmp", "new", "cur", "recalled"):
                box, name = ("tmp", mid + ".tmp-recalled") if part == "recalled" else (part, mid)
                self.write("postal/mail/%s/%s/%s" % (x["id"], box, name), "From: %s\nFrom-Id: %s\nDate: 2026-03-01T10:%02d:00+0530\n%s\n%s\n"
                           % (frm["name"], frm["id"], i, head, body), mtime=self.now - 5)
            elif part == "held":
                self.write("postal/mail-held/" + x["id"], mid + "\n" + self.rng.choice(["", "", "\xff\n"]))
            elif part != "doubt":
                row = {"t": int(self.now) - 40, "ev": "sent" if part == "row" else part, "id": mid}
                row.update({"from": frm["name"], "from_id": frm["id"], "to_id": x["id"], "body": body, "from_host": ""} if part == "row" else {"why": "x"} if part == "bounced" else {})
                self.add_rows(json.dumps(row) + "\n")
        return mid

    def doubt(self, x, mids, more=b"", age=5):
        self.write("postal/mail-in-doubt/" + x["id"], "".join(m + "\n" for m in mids).encode() + more, mtime=self.now - age)

    def add_rows(self, text):
        for w in self.worlds:
            os.makedirs(os.path.dirname(w.rows_file), exist_ok=True)
            with open(w.rows_file, "a") as f:
                f.write(text)

    def op_fault(self):
        """A directory or a file that cannot be written, read or listed; a few steps; then it can again."""
        r = self.rng
        waiting = [b for b, _ in self.mail()]
        x = next((s for s in self.sessions if s["id"] in waiting), None) or self.one()
        if r.random() < 0.7:
            for _ in range(2):                      # something to lose
                state, x["state"] = x["state"], "asking"
                self.policy()
                self.op_send_plain(x)
                x["state"] = state
            self.policy()
        box = "postal/mail/%s/" % x["id"]
        rel, mode = r.choice([(box + "new", 0o555), (box + "new", 0o555), (box + "new", 0o000), (box + "new", 0o333), (box + "cur", 0o000), (box + "cur", 0o000), (box + "cur", 0o555),
                              (box + "tmp", 0o555), ("timeline/messages.jsonl", 0o444), ("timeline/messages.jsonl", 0o444), ("postal/mail-pending", 0o000), ("postal/mail-in-doubt", 0o000),
                              ("postal/mail-pending", 0o555), ("mail", 0o644), ("postal/mail-held", 0o555), ("postal", 0o555)])
        if rel == "mail":
            mail = self.mail(x["id"])
            if not mail:
                return
            rel, mode = None, 0
        modes = {}
        for w in self.worlds:
            p = w.path(*rel.split("/")) if rel else w.path("postal", "mail", x["id"], "new", w.resolve(mail[0][1]))
            if not os.path.exists(p):
                if rel.endswith("jsonl"):
                    return
                os.makedirs(p, exist_ok=True)
            modes[p] = stat.S_IMODE(os.stat(p).st_mode)
            os.chmod(p, mode)
        self.trail.append("   mode %04o on %s" % (mode, rel or "a message of " + x["name"]))
        if r.random() < 0.4:
            self.policy(deliver={x["id"]: [r.choice(["no", "busy", "drop", "take"])]}, notice=r.choice(["ok", (500, "no"), "drop"]))
        for _ in range(r.randint(2, 4)):
            r.choice([lambda: self.op_send_plain(x), lambda: self.op_send_plain(x), self.op_retry, self.op_monitor, self.op_recall, self.op_restore, self.op_sent,
                      lambda: self.http("read", "GET", r.choice(["/drain?id=", "/inbox?id="]) + x["id"])])()
        if r.random() < 0.15:
            self.end("kill")
            self.boot(label="start with the fault standing")
        for p, was in modes.items():
            with contextlib.suppress(OSError):
                os.chmod(p, was)
        self.policy(deliver={}, notice="ok")
        self.trail.append("   mended")
        self.op_retry()
        self.op_send_plain(x)

    def op_full(self):
        """Files that may not grow past a size: a row or a message is cut in the middle of its write."""
        if len({len(str(w.proc.pid)) for w in self.worlds}) > 1:
            return                                  # an id is a digit longer in one world, and so is the cut
        self.end("kill")
        for w in self.worlds:
            w.start(file_limit=8192)
        if len({len(str(w.proc.pid)) for w in self.worlds}) > 1:
            self.both(lambda w: w.stop())
            return self.boot()
        ups = self.both(lambda w: w.finish_start())
        self.play("start with files of 8 KB at most", lambda w: "up" if ups[self.worlds.index(w)] else "no", "grouped", after=1)
        for _ in range(5):
            x = self.one()
            self.http("send", "POST", "/send", self.send_body(x, body=self.text() + "w" * self.rng.choice([10, 900, 3000, 9000]), to=x["id"]))
            if self.rng.random() < 0.3:
                self.op_read()
        self.end("kill")
        self.boot(label="start with room again")

    # stops
    def end(self, how):
        sig = {"kill": signal.SIGKILL, "term": signal.SIGTERM}[how]
        self.play("the bus is stopped (%s)" % how, lambda w: "ended with %s" % w.stop(sig), listening=False)

    def op_restart(self):
        self.end(self.rng.choice(["kill", "term"]))
        if self.rng.random() < 0.3:
            self.now += self.rng.choice([40, 700, 1000])
        self.boot(label="start again")

    def op_kill_at(self):
        """The bus is killed while the kernel has its question: between a claim and its answer, or before a publish."""
        r, x = self.rng, self.one()
        x["state"] = "idle"
        self.policy(deliver={x["id"]: [r.choice(["take", "no"])]})
        route, nth = r.choice([("/deliver", 1), ("/deliver", 1), ("/sessions", 1), ("/sessions", 2)])
        for w in self.worlds:
            left = [nth]

            def on_ask(method, target, w=w, left=left):
                if target.split("?")[0] == route:
                    left[0] -= 1
                    if left[0] == 0:
                        w.proc.kill()
                        w.proc.wait(PATIENCE)       # dead before its connection closes, or it would act on that
                        return True
                return False
            w.kernel.on_ask = on_ask
        frm = r.choice([s for s in self.sessions if s is not x])
        body = {"to": x["id"], "from": frm["name"], "from_id": frm["id"], "body": self.text(), "kind": "delegate"}

        def go(w):
            w.ask("POST", "/send", body)            # whether its answer got out before the kill is chance
            for _ in range(3):
                if w.cmd("settle") == "gone" or w.cmd("retry") == "gone":
                    break
            w.kernel.on_ask = None
            return "ended with %s" % w.stop()
        self.play("killed at %s number %d" % (route, nth), go, "grouped", listening=True)
        self.policy(deliver={})
        self.boot(label="start after the kill")
        self.op_retry()

    def op_kill_any(self):
        """One bus is killed at a chance moment of heavy traffic. Its files are checked by themselves, then both buses start
        over them, so each program is tried on what the other one leaves."""
        r = self.rng
        x = r.choice(self.worlds)
        said, stop = [], threading.Event()
        frm, *others = [s for s in self.sessions if not s.get("thread")]
        for s in others:
            s["state"] = "idle"
        self.policy(deliver={others[0]["id"]: ["no"]})
        bodies = [(o["id"], self.text()) for _ in range(120) for o in others]

        def traffic(part):
            for i, (to, body) in enumerate(part):
                if stop.is_set():
                    return
                got = x.ask("POST", "/send", {"to": to, "from": frm["name"], "from_id": frm["id"], "body": body, "kind": "question"})
                if got.startswith("HTTP/1.0 200"):
                    said.append(body)
                if i % 5 == 4:
                    x.ask("GET", r_path[i % len(r_path)] + to)
        r_path = ["/drain?id=", "/inbox?id=", "/sent?id="]
        threads = [threading.Thread(target=traffic, args=(bodies[i::2],)) for i in range(2)]
        x.set_clock(self.now + 1, self.now + 1 + self.set_back)
        for t in threads:
            t.start()
        time.sleep(random.Random(os.urandom(4)).uniform(0.002, 0.08))
        x.proc.kill()
        stop.set()
        for t in threads:
            t.join()
        self.now += 2
        for w in self.worlds:
            w.stop()
        self.kept(x, said)
        other = self.b if x is self.a else self.a
        x.stamp()
        x.learn(x.new_rows(), x.files())
        x.facts, x.kernel.asked = [], []
        other.adopt(x)
        x.new_log(), other.new_log()
        self.trail.append("   the %s bus killed after %d answered sends, its files given to both" % ("first" if x is self.a else "second", len(said)))
        self.policy(deliver={})
        self.boot(label="start over a killed bus's files")
        for o in others[:2]:
            self.op_send_plain(o, frm)
        self.op_retry()

    def kept(self, w, said):
        """No message that was answered for is missing from the files, and none is there twice."""
        found = {}
        for path, entry in w.files().items():
            parts = path.split(os.sep)
            if len(parts) == 5 and parts[1] == "mail" and parts[3] in ("new", "cur"):
                found.setdefault(parts[4], []).append((parts[3], entry[2].replace("\r\n", "\n")))
        bodies = "\0".join(t for places in found.values() for _, t in places)
        lost = [b for b in said if b.replace("\r\n", "\n") not in bodies]
        twice = [k for k, places in found.items() if len(places) > 1]
        if lost or twice:
            raise Difference("scenario %d (%s): after a kill of the %s bus: %d answered message(s) are in no file, %d are in two\n%s"
                             % (self.index, self.family, "first" if w is self.a else "second", len(lost), len(twice), (lost + twice)[:3]))

    # two clients
    def op_pair(self):
        """Two requests at once, chosen so that every order of them ends the same."""
        r = self.rng
        frm, x, *_ = r.sample([s for s in self.sessions if not s.get("thread")], 3)
        self.flags = {}
        self.write("session-flags.json", "{}")
        what = r.choice(["sends", "sends", "reads", "reads", "send and read"])
        x["state"] = "asking"
        self.policy(deliver={})
        if what == "reads":
            for _ in range(3):
                self.op_send_plain(x, frm)
        x["state"] = "idle" if what != "reads" and self.pushing() else "asking"
        self.policy()

        def send(w, i):
            return w.ask("POST", "/send", {"to": x["id"], "from": frm["name"], "from_id": frm["id"], "body": texts[i], "kind": "question"})

        def read(w, i):
            return w.ask("GET", paths[i % 2] + x["id"])
        paths = r.choice([("/drain?id=", "/drain?id="), ("/inbox?id=", "/inbox?id="), ("/drain?id=", "/inbox?id=")])
        texts = ["at once %d.%d" % (self.steps, i) for i in range(4)]
        jobs = {"sends": [send] * 4, "reads": [read] * 4, "send and read": [send, read, send, read]}[what]
        if what == "send and read" and x["state"] != "idle":
            jobs = [send] * 2

        self.quiet()
        self.play("two clients at once: " + what, lambda w: at_once([lambda i=i: jobs[i](w, i) for i in range(len(jobs))]), "race")
        self.quiet()
        self.play("retry pass", lambda w: w.cmd("retry"), "grouped")
        self.quiet()

    def pushing(self):
        return not any(os.path.exists(os.path.join(self.a.home, ".claude", n)) for n in ("romp-postal-off", "romp-postal-nopush"))

    def op_contest(self):
        """A recall against a reader: either may win, and each message is one's or the other's or still there, never both's.
        Ends the scenario, for the worlds may now differ."""
        frm, x, *_ = [s for s in self.sessions if not s.get("thread")]
        self.flags = {}
        self.write("session-flags.json", "{}")
        x["state"] = "asking"
        self.policy(deliver={})
        self.op_read()
        for _ in range(4):
            self.op_send_plain(x, frm)
        for w in self.worlds:
            before = [m for b, m in self.mail(x["id"])]
            got = at_once([lambda: w.ask("POST", "/recall", {"from_id": frm["id"]}), lambda: w.ask("GET", "/inbox?id=" + x["id"])])
            w.cmd("settle")
            taken = [w.map(i) for t in got for i in _ID_IN_JSON.findall(t)]
            left = [w.map(n) for n in os.listdir(w.path("postal", "mail", x["id"], "new"))]
            if sorted(taken + left) != sorted(before):
                raise Difference("scenario %d (%s): a recall against a reader on the %s bus: %s waited, %s were handed out, %s were left"
                                 % (self.index, self.family, "first" if w is self.a else "second", sorted(before), sorted(taken), sorted(left)))
        self.trail.append("%d. a recall against a reader" % self.steps)

    # the start and the end of a bus
    def op_idle(self):
        """No session and no kernel: the bus stops itself on the second such pass, and not before."""
        r, cast = self.rng, list(self.sessions)
        if r.random() < 0.4:
            self.op_monitor()                       # the bus has seen a listing, so a kernel that is only silent is no reason to stop
        del self.sessions[:]
        how = r.choice(["empty", "empty", "empty", "down", "refused"])
        self.policy(healthz=r.choice(["drop", (500, "")]), listing=(503, "{}") if how == "refused" else "ok")
        if how == "down":
            for w in self.worlds:
                w.kernel.down()
        if r.random() < 0.3:
            self.http("heartbeat", "POST", "/heartbeat", {"id": "far-1", "name": "laptop"})
        ended = False
        for i in range(4):
            ended = self.monitor("monitor pass with nobody there (%s)" % how, r.choice([30, 30, 95]))
            if ended:
                break
            if r.random() < 0.2:
                self.policy(healthz="ok")
        self.sessions.extend(cast)
        self.policy(healthz="ok", listing="ok")
        for w in self.worlds:
            w.kernel.up()
        if ended:
            self.boot(label="start again")

    @staticmethod
    def gone_by_itself(w):
        with contextlib.suppress(subprocess.TimeoutExpired):
            w.proc.wait(PATIENCE)
        return w.stop() if w.proc.poll() is not None else "nothing: it runs on; stopped with %s" % w.stop()

    def odd_start(self):
        """The ways a start can go other than well. True when a bus is up at the end."""
        r = self.rng
        for w in self.worlds:
            w.forked = False                        # these buses are started as programs, by their command line
        what = r.choice(["unmarked", "token file", "token file", "token file", "no token", "empty token", "token link", "second bus", "second bus", "stale record", "tunnels"])
        self.trail.append("   start: " + what)
        if what == "unmarked":                      # a port under a test that nobody called the test's own
            for w in self.worlds:
                w.env["ROMP_POSTAL_HERMETIC"] = None
                w.start()
                w.proc.wait(PATIENCE)
            self.play("a start on a port that is not the test's own", lambda w: "ended with %s" % w.stop(), listening=False)
            for w in self.worlds:
                del w.env["ROMP_POSTAL_HERMETIC"]
        elif "token" in what:
            for w in self.worlds:
                w.env["ROMP_SERVE_TOKEN"] = None
            if what == "token file":
                self.write("serve-token", TOKEN + r.choice(["", "\n"]), mode=r.choice([0o600, 0o600, 0o644, 0o400]))
            elif what == "empty token":
                self.write("serve-token", "", mode=0o600)
            elif what == "token link":
                for w in self.worlds:
                    w.start()                       # a bus that finds a link in the token's place does not start
                    w.stop()
                    w.new_log()
                    for d in ("postal", "timeline"):
                        shutil.rmtree(w.path(d), ignore_errors=True)
                    with contextlib.suppress(OSError):
                        os.unlink(w.path("serve-token"))
                    os.symlink("elsewhere", w.path("serve-token"))
                    w.start()
                    with contextlib.suppress(subprocess.TimeoutExpired):
                        while w._link_up(w.proc):
                            break
                        w.proc.wait(PATIENCE)
                codes = self.both(lambda w: w.stop())
                logs = self.both(lambda w: [w.map(ln) for ln in w.new_log()][-1:])
                if codes[0] != codes[1] or logs[0] != logs[1]:
                    raise Difference("scenario %d: a start with a linked token: %s %s" % (self.index, codes, logs))
                return False
            for w in self.worlds:
                w.clock, w.steady = self.now, None
                w.limits = {k: PATIENCE for k in ("deliver", "listing", "healthz", "tunnels", "post", "body")}
                w.start()
            for w in self.worlds:
                w.up = w.finish_start()
                with contextlib.suppress(OSError), open(w.path("serve-token")) as f:
                    w.token = f.read().strip()
            self.play("start", lambda w: "up" if w.up else "ended with %s" % w.stop(), "grouped", after=1)
            self.http("agents with the file's token", "GET", "/agents", token=None)
            self.play("agents with the file's token", lambda w: w.ask("GET", "/agents", token=w.token))
            if what != "token file":
                return False                        # the token is not this scenario's: nothing more to ask with it
            return True
        elif what == "stale record":
            self.write("postal/postal-port", '{"port": 1, "pid": 1, "tok": "x"}')
            self.write("postal/server.pid", "1")
            self.write("postal/remote-sids.tmp", "x")
            self.write("postal/local-presence-good.json", json.dumps([{"id": "a", "name": "b"}]))
        elif what == "tunnels":
            self.policy(tunnels=r.choice(["drop", "garbage", (500, "x"), "short"]))
        up = self.boot()
        if what == "second bus" and up:
            self.op_send()

            def again(w):
                p = w.spawn()
                keep, w.link, w.lines = (w.link, w.lines), None, None
                try:
                    if w._accept(p):
                        with contextlib.suppress(ConnectionError):
                            for line in ("clock %r" % w.clock, "go"):
                                w._say(line)
                    return "a second one ended with %s" % p.wait(PATIENCE)
                finally:
                    if p.poll() is None:
                        p.kill()
                        p.wait()
                    if w.link:
                        w.link.close()
                    w.link, w.lines = keep
            self.play("a second bus on the same port", again, "grouped")
        return up

    # -- scripts: the branches chance seldom reaches, each reached on purpose --------------------------------------------------------
    @contextlib.contextmanager
    def closed(self, rel, mode, under="state"):
        """A path of both worlds under another mode for a while. `<id3>` in it is each world's own id."""
        was = {}
        for w in self.worlds:
            p = os.path.join(w.state if under == "state" else w.home, *w.resolve(rel).split("/"))
            if not os.path.lexists(p):
                os.makedirs(p)
            was[p] = stat.S_IMODE(os.stat(p).st_mode)
            os.chmod(p, mode)
        self.trail.append("   mode %04o on %s" % (mode, rel))
        yield
        for p, m in was.items():
            with contextlib.suppress(OSError):
                os.chmod(p, m)
        self.trail.append("   %s mended" % rel)

    def during(self, route, fn):
        """`fn(world)` while the kernel has its next question on `route`, before it answers."""
        for w in self.worlds:
            def on_ask(method, target, w=w):
                if target.split("?")[0] == route:
                    w.kernel.on_ask = None
                    fn(w)
                return False
            w.kernel.on_ask = on_ask

    def people(self, *states):
        """That many of the cast, no threads and no two of one name, in these states and with a kernel that takes all."""
        seen, out = set(), []
        for x in self.sessions:
            if not x.get("thread") and x["name"] not in seen:
                seen.add(x["name"])
                out.append(x)
        for x, state in zip(out, states):
            x["state"] = state
        self.policy(deliver={})
        return out[:len(states)]

    def deliver_as(self, x, *modes):
        self.policy(deliver={x["id"]: list(modes)})

    def newest(self):
        return "<id%d>" % len(self.a.names)

    def ask_all(self, *asks):
        """Requests as "METHOD path" or (path, body), one step each."""
        for q in asks:
            self.http("ask", *(q.split(" ", 1) if isinstance(q, str) else ("POST",) + q), mode="grouped")

    def pass_(self):
        self.play("retry pass", lambda w: w.cmd("retry"), "grouped", after=31)

    def later(self, seconds):
        self.monitor("monitor pass %d s later" % seconds, seconds)
        self.quiet()

    def s_log_closed(self):
        x, y = self.people("asking", "idle")
        self.op_send_plain(x, y)
        with self.closed("timeline/messages.jsonl", 0o444):
            self.op_send_plain(x, y)
            self.op_send_plain(y, x)
            self.ask_all(("/recall", {"from_id": y["id"]}), "GET /drain?id=" + x["id"])
            self.pass_()
        self.op_send_plain(x, y)
        self.ask_all("GET /sent?id=" + y["id"], "GET /inbox?id=" + x["id"])

    def s_inbox_closed(self):
        x, y = self.people("asking", "asking")
        self.op_send_plain(x, y)
        self.op_send_plain(y, x)
        self.policy(notice=self.rng.choice([(500, "no"), "drop"]))
        with self.closed("postal/mail/%s/new" % x["id"], 0o555), self.closed("postal/mail/%s/new" % y["id"], 0o555):
            self.op_send_plain(x, y)
            self.op_send_plain(x, y)                # the second refusal of one spell is only logged
            self.policy(notice="ok")
            self.op_send_plain(y, x)
            self.ask_all("GET /inbox?id=" + x["id"], ("/recall", {"from_id": y["id"]}))
        self.op_send_plain(x, y)
        with self.closed("postal/mail/%s/tmp" % x["id"], 0o555):
            self.op_send_plain(x, y)
        with self.closed("postal/mail/%s/new" % x["id"], 0):
            self.ask_all("GET /inbox?id=" + x["id"], "GET /drain?id=" + x["id"], ("/recall", {"from_id": y["id"], "to": x["id"]}))
            x["state"] = "idle"
            self.policy()
            self.pass_()
            self.op_send_plain(x, y)
            self.later(self.stuck)
        self.pass_()

    def s_mail_unreadable(self):
        x, y = self.people("asking", "asking")
        box = "postal/mail/%s/new/" % x["id"]
        for how in ("GET /inbox?id=", "GET /drain?id=", "push"):
            x["state"] = "asking"
            self.policy(notice=self.rng.choice(["ok", (500, "no")]))
            self.op_send_plain(x, y)
            with self.closed(box + self.newest(), 0):
                x["state"] = "idle" if how == "push" else "asking"
                self.policy()
                self.pass_() if how == "push" else self.ask_all(how + x["id"])
        x["state"] = "asking"
        self.policy()
        self.op_send_plain(x, y)
        with self.closed(box + self.newest(), 0), self.closed(box[:-1], 0o555):
            self.ask_all("GET /inbox?id=" + x["id"], "GET /inbox?id=" + x["id"], ("/recall", {"from_id": y["id"]}))
            self.end("kill")
            self.boot(label="start with a mail that cannot be read")
        self.op_send_plain(x, y)
        with self.closed(box + self.newest(), 0):
            self.sessions.remove(x)
            self.gone.append(x)
            self.policy()
            self.later(self.orphan + 5)
        self.ask_all("GET /sent?id=" + y["id"])

    def s_claims_closed(self):
        x, y = self.people("asking", "idle")
        cur = "postal/mail/%s/cur" % x["id"]
        for mode in (0, 0o555):
            self.op_send_plain(x, y)
            mid = self.newest()
            self.ask_all("GET /inbox?id=" + x["id"])
            with self.closed(cur, mode):
                self.ask_all(("/restore", {"id": x["id"], "mids": [mid, "not-there"]}))
                self.pass_()
                self.ask_all("GET /inbox?id=" + x["id"], "GET /sent?id=" + y["id"])
            self.pass_()
            self.ask_all("GET /drain?id=" + x["id"], ("/restore", {"id": x["id"], "mids": [mid, "not-there", "../x"]}), "GET /drain?id=" + x["id"])
        with self.closed("postal/mail-held", 0o555), self.closed(cur, 0):
            self.ask_all(("/restore", {"id": x["id"], "mids": [mid]}))

    def s_lost_while_asked(self):
        """The claimed file changes while the kernel has the banner."""
        x, y = self.people("asking", "asking")
        cur = "postal/mail/%s/cur" % x["id"]

        def shut(w):
            os.chmod(w.path(*cur.split("/")), 0)

        def take_away(w):
            for n in os.listdir(w.path(*cur.split("/"))):
                os.unlink(w.path(*cur.split("/"), n))
        for change in (shut, take_away, take_away):
            self.write("postal/mail/%s/new/%s" % (x["id"], self.foreign_id(1)), "From: %s\nFrom-Id: %s\nDate: 2026-03-01T10:00:00-0800\nX-Park: 1\nX-Kind: question\n"
                       "X-From-Host: box9\nX-Relayed: romp\n\n%s\n" % (y["name"], y["id"], self.text()), mtime=self.now - 5)
            self.op_send_plain(x, y)
            x["state"] = "idle"
            self.deliver_as(x, self.rng.choice(["no", (503, "x")]))
            self.during("/deliver", change)
            self.ask_all(("/wake", {"id": x["id"]}))
            self.pass_()
            for w in self.worlds:
                os.chmod(w.path(*cur.split("/")), 0o755)
            self.pass_()
            self.deliver_as(x, "take")
            self.pass_()
            x["state"] = "asking"
        x["state"] = "idle"
        for change, back in ((shut, True), (take_away, False)):
            self.deliver_as(x, "drop-taken")
            self.op_send_plain(x, y)
            self.both(change)
            self.deliver_as(x, "take")
            self.pass_()
            if back:
                for w in self.worlds:
                    os.chmod(w.path(*cur.split("/")), 0o755)
                self.pass_()

    def s_doubt_record(self):
        x, y = self.people("idle", "asking")
        lost = lambda: self.deliver_as(x, self.rng.choice(["drop", "drop-taken", "busy"]))      # noqa: E731
        lost()
        self.op_send_plain(x, y)
        with self.closed("postal/mail-in-doubt/" + x["id"], 0):
            self.pass_()
            self.op_send_plain(x, y)
        self.deliver_as(x, "take")
        self.pass_()
        lost()
        with self.closed("postal/mail-in-doubt", 0o555):
            self.op_send_plain(x, y)
        self.deliver_as(x, "take")
        self.pass_()
        x["state"] = "asking"                       # three in one banner, then asked about one by one
        self.policy()
        for _ in range(3):
            self.op_send_plain(x, y)
        x["state"] = "idle"
        lost()
        self.pass_()
        self.deliver_as(x, *self.rng.choice([("take", "no", "take"), ("no", "no", "no"), ("take", "busy", "take"), ("take", "drop", "take"), ("no", (500, "x"), "take")]))
        self.pass_()
        self.pass_()
        lost()
        self.op_send_plain(x, y)
        for w in self.worlds:                       # pushes are switched off with mail in doubt
            os.makedirs(os.path.join(w.home, ".claude"), exist_ok=True)
            open(os.path.join(w.home, ".claude", "romp-postal-nopush"), "w").close()
        self.pass_()
        self.ask_all("GET /drain?id=" + x["id"])

    def s_recall_by(self):
        x, y, z = self.people("asking", "asking", "asking")
        for _ in range(2):
            self.op_send_plain(x, y)
            self.op_send_plain(z, y)
        self.op_send_plain(x, z)
        self.write("names/%s" % x["id"], x["name"] + "\t/x\t#111111\t#ffffff\n")
        whom = self.rng.sample([x["name"], x["id"], x["id"][:8], HOST_NAME + ":" + x["name"], "elsewhere:" + x["name"], "nobody", x["id"][:8].upper()], 3)
        self.ask_all(*[("/recall", {"from_id": y["id"], "to": to}) for to in whom])
        for to in (x["name"], x["id"][:9]):         # its reader is gone; the box is found by the name it had
            self.op_send_plain(z, y)
            if x in self.sessions:
                self.op_send_plain(x, y)
                self.op_send_plain(x, y)
                mid = self.newest()
                self.sessions.remove(x)
                self.policy()
                self.ask_all(("/recall", {"from_id": y["id"], "to": to, "id": mid}))
            else:
                self.ask_all(("/recall", {"from_id": y["id"], "to": to}))
        twin = self.uuid()                          # two boxes of one name, neither alive
        self.write("names/%s" % twin, x["name"] + "\t/x\t#111111\t#ffffff\n")
        self.write("postal/mail/%s/new/%s" % (twin, self.foreign_id(2)), "From: a\nFrom-Id: %s\n\nto a box of the same name\n" % y["id"], mtime=self.now)
        self.ask_all(("/recall", {"from_id": y["id"], "to": x["name"]}), ("/recall", {"from_id": y["id"]}), ("/recall", {"from_id": z["id"], "to": x["id"]}), "GET /sent?id=" + y["id"])

    def s_same_marker(self):
        x, y = self.people("asking", "idle")
        body = {"to": x["name"], "from": y["name"], "from_id": y["id"], "body": self.text(), "kind": "question", "relayed": True, "relayMarker": "q:77"}
        self.ask_all(("/send", body), ("/send", body), ("/send", dict(body, to="someone else")), ("/send", dict(body, relayMarker=" q:7\n7 ")), ("/send", dict(body, from_id=x["id"], to=y["id"])),
                     ("/send", dict(body, relayed=False, body=self.text())), ("/send", dict(body, kind="delegate", tracked=True, body=self.text())))
        self.add_rows('{"t": 5, "ev": "sent", "id": "px-1", "from_id": "%s", "to_id": "peer:box2", "toName": "box2:far", "relayed": true, "relayMarker": "q:88", "body": "b"}\nnot json\n' % y["id"])
        self.ask_all(("/send", dict(body, relayMarker="q:88")))
        self.add_rows('{"t": 6, "ev": "bounced", "id": "px-1", "notParked": true}\n{"t": 6, "ev": "sent", "id": "px-2", "from_id": "%s", "to_id": "peer:box2", "body": "b"}\n{"t": 7, "ev": "relayed", "id": "px-2"}\n' % y["id"])
        self.ask_all(("/send", dict(body, relayMarker="q:88", body=self.text())), ("/send", dict(body, relayMarker="", **{"from": "a\n\nb\u2028c"}, body=self.text())), "GET /sent?id=" + y["id"], "GET /inbox?id=" + x["id"])
        with self.closed("timeline/messages.jsonl", 0):
            self.ask_all(("/send", body))
            if self.rng.random() < 0.5:
                self.ask_all("GET /sent?id=" + y["id"])

    def s_flags_unknown(self):
        x, y = self.people("idle", "asking")
        try_all = lambda: (self.op_send_plain(x, y), self.ask_all("GET /agents", "GET /inbox?id=" + y["id"]))       # noqa: E731
        self.op_send_plain(y, x)
        self.end("kill")
        self.write("session-flags.json", self.rng.choice(["{torn", "[]", b"\xff"]))
        self.boot(label="start with flags that cannot be read")
        try_all()
        self.write("session-flags.json", json.dumps({x["id"]: {"postalServiceOff": True}}))
        try_all()
        self.write("session-flags.json", "{torn")
        try_all()
        self.remove("session-flags.json")
        self.write("session-flags.json.corrupt-9", "x")
        try_all()
        self.remove("session-flags.json.corrupt-9")
        try_all()
        self.write("session-flags.json", "{}")
        with self.closed("session-flags.json", 0):
            try_all()

    def s_held(self):
        """Mail in the box of a session whose mail is off: what its sender is told, by why it is off."""
        x, y = self.people("asking", "asking")
        for why in self.rng.sample(["thread", "unreadable", "isolation", "torn record", "none"], 3):
            self.op_send_plain(x, y)
            x["state"] = self.rng.choice(["idle", "waiting"])
            self.deliver_as(x, "no")
            if why == "thread":
                self.record(x, threadOf=y["id"])
            elif why == "torn record":
                self.write("sdk/%s.json" % x["id"], "{torn")
            elif why == "isolation":
                self.write("session-flags.json", json.dumps({x["id"]: {"postalOff": True}}))
            self.record(x) if why == "unreadable" else None
            with self.closed("sdk/%s.json" % x["id"], 0) if why == "unreadable" else contextlib.nullcontext():
                self.op_send_plain(x, y)
                self.op_send_plain(y, x)
                self.pass_()
                self.later(self.stuck + 5)
            self.record(x)
            self.write("session-flags.json", "{}")
            self.ask_all("GET /inbox?id=" + y["id"], "GET /drain?id=" + x["id"])
            x["state"] = "asking"
            self.policy()

    def s_too_large(self):
        x, y = self.people("asking", "asking")
        size = lambda n, frm, i="": self.ask_all(("/send", {"to": x["id"], "from": "cron", "from_id": frm, "body": "%s%d " % (i, n) + "a" * n}))   # noqa: E731
        for n, frm in ((950000, y["id"]), (950001, "ext:cron"), (500000, y["id"]), (500001, y["id"]), (100, y["id"]), (950002, x["id"])):
            size(n, frm)
        x["state"] = "idle"
        self.policy()
        self.pass_()
        self.pass_()
        self.ask_all("GET /inbox?id=" + y["id"], "GET /sent?id=" + y["id"], "GET /drain?id=" + x["id"])
        x["state"] = "asking"
        self.policy()
        size(950003, y["id"])
        x["state"] = "idle"
        self.policy()
        with self.closed("postal/mail/%s/new" % y["id"], 0o555):
            self.pass_()                            # the note cannot be written: the message goes back
        self.pass_()
        same = len({len(str(w.proc.pid)) for w in self.worlds}) == 1        # an id has its bus's pid in it
        for over in (0, 1) if same else ():        # to the byte: the largest banner that still goes, and one byte more
            head = {"id": x["id"], "text": "\n".join([BAR, "## \U0001F4EC from cron \u00b7 00:00", BAR, "", MARK + "0" * (len(self.a.resolve(self.newest()))) + " -->", BAR,
                    '(to reply, only if substantive: romp mail send --kind delegate|coordinate|question cron "...")'])}
            if x["backend"] == "codex":
                break
            self.ask_all(("/send", {"to": x["id"], "from": "cron", "from_id": y["id"], "body": "b" * (900 * 1024 - len(json.dumps(head)) + over)}))

    def s_orphans(self):
        x, y, z = self.people("asking", "asking", "asking")
        new = "postal/mail/%s/new" % x["id"]
        for i in range(2):
            self.op_send_plain(x, y)
        self.write("%s/%s" % (new, self.foreign_id(1)), "From: %s\nFrom-Id: %s\nX-Park: 1\n\nparked\n" % (y["name"], y["id"]), mtime=self.now - 5000)
        self.write("%s/%s" % (new, self.foreign_id(2)), "From: %s\n\nby name only, no id\n" % y["name"], mtime=self.now - 5000)
        self.write("%s/%s" % (new, self.foreign_id(3)), "From: nobody\nFrom-Id: %s\n\nits sender is gone\n" % self.uuid(), mtime=self.now - 5000)
        self.op_send_plain(z, y)
        self.sessions.remove(x)
        self.sessions.remove(z)
        self.policy()
        with self.closed(new, 0):
            self.later(self.orphan + 5)
        shut = self.rng.choice(["postal/mail/%s/new" % y["id"], "postal/mail/%s/tmp" % y["id"], "timeline/messages.jsonl"])
        with self.closed(shut, 0o444 if shut.endswith("jsonl") else 0o555):
            self.later(5)
            self.later(5)
        self.later(5)
        self.ask_all("GET /inbox?id=" + y["id"], "GET /sent?id=" + y["id"])
        self.later(5)

    def s_stuck(self):
        x, y = self.people("asking", "asking")
        self.op_send_plain(x, y)
        self.op_send_plain(x, x)
        x["state"] = "waiting"
        self.deliver_as(x, "no")
        with self.closed("postal/mail/%s/new" % y["id"], 0o555):
            self.later(self.stuck + 5)
        self.later(5)
        self.later(5)
        with self.closed("postal/mail/%s/new" % x["id"], 0):
            self.later(5)
        self.ask_all("GET /inbox?id=" + y["id"], "GET /drain?id=" + x["id"])
        self.later(5)                               # read at last: its marker goes
        self.op_send_plain(x, y)
        with self.closed("postal/warned-undelivered", 0o555):
            self.later(self.stuck + 5)
            self.later(5)
        with self.closed("postal/mail/%s/tmp" % y["id"], 0o555):
            self.op_send_plain(x, y)
            self.later(self.stuck + 5)

    def s_not_listed(self):
        """Sessions the kernel does not list just now though their records say they live."""
        x, y = self.people("idle", "idle")
        self.record(x)
        self.sessions.remove(x)
        self.policy()
        to = [x["name"], x["id"], x["id"][:8], x["id"][:8].upper(), HOST_NAME + ":" + x["name"], self.uuid(), self.uuid()[:8]]
        ask = lambda t: ("/send", {"to": t, "from": y["name"], "from_id": y["id"], "body": self.text(), "kind": "question"})        # noqa: E731
        self.ask_all(*map(ask, to))
        self.record(x, alive=False)
        self.ask_all(*map(ask, to[:3]))
        self.write("sdk/%s.json" % x["id"], "{torn")
        self.ask_all(ask(x["name"]))
        with self.closed("names", 0):
            self.ask_all(ask(x["name"]))
        for how in ("drop", (503, '{"error": "still  reading"}'), (500, "text"), (403, ""), "object", "garbage"):
            self.policy(listing=how)
            self.ask_all(ask(self.rng.choice(to)))
        self.policy(listing="ok")
        self.ask_all(ask(y["id"][:7]))

    def s_switch_closed(self):
        """The files that switch pushes off cannot be seen."""
        x, y = self.people("idle", "asking")
        flip = self.rng.random() < 0.5
        if flip:
            self.op_send_plain(x, y)
        with self.closed(".claude", 0, under="home"):
            if not flip:
                self.end("kill")
                self.boot(label="start with ~/.claude closed")
            self.op_send_plain(x, y)
            self.pass_()
        self.pass_()

    def s_receipts(self):
        x, y = self.people("asking", "idle")
        for _ in range(5):
            self.op_send_plain(x, y)
        ids = ["<id%d>" % n for n in range(1, 6)]
        self.ask_all("GET /sent?id=" + y["id"], ("/recall", {"from_id": y["id"], "id": ids[0]}), "GET /drain?id=" + x["id"], ("/restore", {"id": x["id"], "mids": ids[1:3]}), "GET /sent?id=" + y["id"])
        self.sessions.remove(x)
        self.policy()
        self.later(self.orphan + 5)
        self.ask_all("GET /sent?id=" + y["id"], "GET /sent?id=nobody")
        self.remove("timeline/messages.jsonl")
        for w in self.worlds:
            w.rows_seen = b""
        self.ask_all("GET /sent?id=" + y["id"], ("/recall", {"from_id": y["id"]}))

    def s_listing_file(self):
        x, y = self.people("idle", "idle")
        self.op_send_plain(x, y)
        self.end("term")
        for w in self.worlds:
            w.env["ROMP_SESSIONS_FILE"] = "<root>/state/sessions.json"
        for text in (json.dumps(self.sessions), "{torn", "{}"):
            for w in self.worlds:
                with open(os.path.join(w.root, "state", "sessions.json"), "w") as f:
                    f.write(text)
            if text[1:2] != "t" and text != "{}":
                self.boot(label="start with the listing in a file")
            self.op_send_plain(x, y)
            self.ask_all("GET /agents", "GET /inbox?id=" + x["id"])
            self.pass_()
        for _ in range(2):
            if self.monitor("monitor pass with an empty listing file", 30):
                break

    def s_wake(self):
        x, y = self.people("asking", "asking")
        for w in self.worlds:
            w.env["ROMP_POSTAL_WAKE_TIMEOUT"] = "4"
        self.op_restart()
        for how in ("take", "no", "goes", "comes"):
            x["state"] = "asking"
            self.policy()
            self.op_send_plain(x, y)
            x["state"] = "asking" if how == "comes" else "idle"
            self.deliver_as(x, "take" if how in ("take", "comes") else "no")
            if how == "goes":
                self.during("/deliver", lambda w: w.kernel.policy.update(sessions=[]))
            if how == "comes":
                self.during("/sessions", lambda w: [r.update(state="idle") for r in w.kernel.policy["sessions"]])
            self.ask_all(("/wake", {"id": x["id"]}))
            self.quiet()
        self.ask_all(("/wake", {"id": self.uuid()}), ("/wake", {"id": y["id"]}))

    def s_wire(self):
        """Every way a body can be announced wrong or not come whole, and what is refused before it is read."""
        x, y = self.people("asking", "asking")
        good = json.dumps({"to": x["id"], "from": y["name"], "from_id": y["id"], "body": self.text(), "kind": "delegate"}).encode()
        head = "POST /send HTTP/1.1\r\nHost: x\r\nX-Romp-Token: %s\r\n" % TOKEN
        send = lambda label, more, body=b"", **kw: self.play(label, lambda w: w.raw((head + more + "\r\n").encode() + body, **kw))        # noqa: E731
        for cl in self.LENGTHS:
            send("Content-Length %r" % cl, "Content-Length: %s\r\n" % cl, later=good)
        send("no length", "", later=good)
        send("chunked", "Transfer-Encoding: chunked\r\n", later=b"0\r\n\r\n")
        send("chunked and a length", "Transfer-Encoding: identity\r\nContent-Length: %d\r\n" % len(good), later=good)
        send("two lengths", "Content-Length: 5\r\nContent-Length: 5\r\n", later=good)
        send("a body of the largest size", "Content-Length: 1048576\r\n", good + b" " * (1048576 - len(good)))
        send("a body cut short", "Content-Length: %d\r\n" % len(good), good[:-9], half=True)
        send("an empty body cut short", "Content-Length: %d\r\n" % len(good), half=True)
        self.limits(body=0.2)
        send("a body that stops coming", "Content-Length: %d\r\n" % len(good), good[:20])
        self.limits(body=PATIENCE)
        for path in ("/send", "/recall", "/restore", "/heartbeat", "/wake", "/peer", "/quarantine/act", "/nothing"):
            for token in ("wrong", None):
                self.ask_all(("/ping", {}))
                self.play("%s with token %s" % (path, token), lambda w: w.raw(("POST %s HTTP/1.1\r\nHost: x\r\n%sContent-Length: %d\r\n\r\n" % (
                    path, "X-Romp-Token: %s\r\n" % token if token else "", len(good))).encode(), later=good))
        for path in ("/agents", "/peers", "/sent?id=" + x["id"], "/inbox?id=" + x["id"], "/drain?id=" + x["id"], "/quarantine", "/ping", "/nothing"):
            self.http("no token", "GET", path, token=None)

    def s_no_record(self):
        """The bus cannot write beside its mailboxes, and mail with no date of its own is pushed."""
        x, y = self.people("asking", "idle")
        self.op_send_plain(x, y)
        self.end("kill")
        with self.closed("postal", 0o555):
            self.boot(label="start with nothing writable beside the mailboxes")
            self.op_send_plain(x, y)
            self.op_send_plain(y, x)
            self.ask_all("GET /drain?id=" + x["id"], ("/heartbeat", {"id": "far-1", "name": "laptop"}))
            self.later(5)
        for head in ("From: %s\n\nno date\n" % x["name"], "From-Id: %s\nDate: 2026-03-01 10:00\n\na date of another form\n" % x["id"], "no head"):
            self.write("postal/mail/%s/new/%s" % (y["id"], self.foreign_id(3)), head, mtime=self.now)
            self.write("postal/mail-pending/" + y["id"], "")
            self.pass_()

    def s_cut_claims(self):
        """A start over every state a stop between two writes can leave, for a session that takes its mail, one that does not, and one
        that is gone; then the same start again with the message log gone or closed."""
        x, y, z = self.people("idle", "asking", "asking")
        for log in ("there", self.rng.choice(["gone", "closed"])):
            self.end("kill")
            for who in (x, z, self.gone[1]):
                mids = [(self.plant(who, y, left, i), left) for i, left in enumerate(self.CUTS)]
                self.doubt(who, [m for m, left in mids if "doubt" in left] + ["1700000000.1_" + "0" * 32 + ".testhost"])
            if log == "gone":
                self.remove("timeline/messages.jsonl")
                for w in self.worlds:
                    w.rows_seen = b""
            self.deliver_as(x, *self.rng.choice([("take",), ("no",), ("busy", "take"), ("take", "drop-taken", "take"), ("take", "no", "take")]))
            with self.closed("timeline/messages.jsonl", 0) if log == "closed" else contextlib.nullcontext():
                self.boot(label="start over cut claims, the message log " + log)
                self.pass_()
            self.pass_()
            self.ask_all("GET /inbox?id=" + x["id"], "GET /drain?id=" + z["id"], "GET /sent?id=" + y["id"])
            z["state"] = "idle"
            self.policy(deliver={})
            self.pass_()
            self.later(5)
            self.later(self.orphan)
            self.ask_all("GET /inbox?id=" + y["id"], "GET /sent?id=" + y["id"])

    def s_damaged_record(self):
        x, y = self.people("asking", "asking")
        shapes = [b"\xff\xfe\xfa\n", b"\x00" * 40, b"../x\n\n  \n", b"\xe2\x82\n1772963960.77_00", b"a" * 300 + b"\n", b"\x1c.hidden\x85\xc2\x85\xc2\xa0x/y\r", b""]
        self.rng.shuffle(shapes)
        for shape in shapes[:4]:
            mids = [self.plant(x, y, "cur row exec doubt", i) for i in range(2)]
            self.doubt(x, mids, shape)
            self.pass_()                            # a session that takes nothing now: said, and it stays
            self.op_send_plain(x, y)
            self.ask_all("GET /inbox?id=" + x["id"])
            if self.rng.random() < 0.5:
                self.op_restart()
            x["state"] = "idle"
            self.deliver_as(x, *self.rng.choice([("take",), ("no",), ("take", "no")]))
            self.pass_()
            self.pass_()
            x["state"] = "asking"
            self.policy()
        self.write("postal/mail-in-doubt/" + x["id"], b"\xff\n")     # nothing else on it: it stays, and is said once
        self.write("postal/mail-held/" + x["id"], b"\xff\n" + self.foreign_id(1).encode() + b"\n")
        self.pass_()
        self.pass_()
        self.op_restart()

    def s_refused_long(self):
        """The kernel refuses the question about mail in doubt, for longer than the bus has patience."""
        x, y = self.people("asking", "asking")
        turn = lambda after, *modes: (self.deliver_as(x, *modes), self.play("retry pass", lambda w: w.cmd("retry"), "grouped", after=after))     # noqa: E731
        for between in self.rng.sample(["nothing", "drop", "busy", "take", "the clock set back", "the clock set back"], 3):
            x["state"] = "asking"
            self.policy()
            for _ in range(3):
                self.op_send_plain(x, y)
            x["state"] = "idle"
            turn(31, self.rng.choice(["drop", "drop-taken"]))
            no = (self.rng.choice([500, 403, 400]), "{}")
            turn(5, no)
            self.op_send_plain(x, y)                # newer mail waits behind it
            if between == "the clock set back":
                self.now -= 3600
                self.set_back += 3600
            elif between != "nothing":
                turn(9, between, no)
            turn(29, no)
            turn(60 - 29 - (9 if between in ("drop", "busy", "take") else 0) - self.rng.choice([3, 4]), no)
            turn(1, no)
            turn(1, no)
            turn(1, no)
            turn(1, no)
            self.ask_all("GET /sent?id=" + y["id"])
            turn(70, no)
            turn(1, "take")
            turn(31, "take")
            self.ask_all("GET /inbox?id=" + x["id"])

    def s_gone_in_doubt(self):
        """Mail in doubt of sessions nobody lists any more, for good or for a moment, or that run elsewhere."""
        x, y, z = self.people("idle", "asking", "asking")
        pass_ = lambda after: self.monitor("monitor pass %g s later" % after, after)        # noqa: E731
        self.deliver_as(x, "drop-taken")
        self.op_send_plain(x, y)
        self.op_send_plain(x, z)
        x["state"] = "asking"                       # so nobody asks about its mail, and its record grows old
        self.policy()
        far, left = {"id": "far-1", "name": "laptop"}, self.gone[1]
        self.http("heartbeat", "POST", "/heartbeat", far)
        self.doubt(far, [self.plant(far, y, "cur row exec doubt", 1)], age=5000)
        mids = [self.plant(left, frm, "%s row exec doubt" % where, i, *more) for i, (frm, where, *more) in enumerate([
            (y, "cur"), (z, "cur", "", "two\n\nparts " * 40), (y, "cur", "X-Park: 1\n"), (self.gone[0], "cur"), (y, ""), ({"id": "", "name": y["name"]}, "cur")])]
        self.doubt(left, mids, age=5000)
        for listed, after in ((True, 5), (False, 30), (True, self.orphan), (False, 30), (False, self.orphan - 100)):       # missed for a moment, and once more
            if listed != (x in self.sessions):
                self.sessions.append(x) if listed else self.sessions.remove(x)
                self.policy()
            pass_(after)
        if self.rng.random() < 0.5:
            self.now -= 3600
            self.set_back += 3600
        shut = self.rng.choice(["postal/mail/%s/new" % z["id"], "timeline/messages.jsonl", "postal/mail/%s/cur" % x["id"]])
        with self.closed(shut, 0 if shut.endswith("cur") else 0o444 if shut.endswith("jsonl") else 0o555):
            pass_(99)
            self.http("heartbeat", "POST", "/heartbeat", far, after=0)
            pass_(1)
            pass_(5)
        pass_(5)
        pass_(self.orphan)
        self.ask_all("GET /inbox?id=" + y["id"], "GET /sent?id=" + y["id"], "GET /sent?id=" + z["id"])
        self.sessions.append(dict(x, state="idle"))     # and both are back, one with its parked mail
        self.sessions.append(dict(left, state="idle"))
        self.policy(deliver={})
        self.pass_()

    def s_in_hand(self):
        """The bus is asked for more while the kernel has mail of the same session."""
        x, y = self.people("idle", "asking")
        for how in self.rng.sample(["take", "no", "busy", "drop-taken"], 3):
            self.deliver_as(x, how, "take")
            texts = [self.text(), self.text()]
            send = lambda w, i: w.ask("POST", "/send", {"to": x["id"], "from": y["name"], "from_id": y["id"], "body": texts[i], "kind": "question"})        # noqa: E731,B023
            asks = self.rng.sample(["/drain?id=", "/inbox?id=", "/sent?id="], 2)

            def go(w):
                has, may = threading.Event(), threading.Event()

                def on_ask(method, target):
                    if target == "/deliver":
                        w.kernel.on_ask = None
                        has.set()
                        may.wait(PATIENCE)
                w.kernel.on_ask = on_ask
                got = [send(w, 0)]                  # noqa: B023
                if not has.wait(PATIENCE):
                    raise BusTrouble("the kernel was not asked")
                try:
                    got += [w.cmd("retry")] + [w.ask("GET", q + (y if "sent" in q else x)["id"]) for q in asks]     # noqa: B023
                    got += [send(w, 1), w.ask("POST", "/restore", {"id": x["id"], "mids": ["nobody"]}), w.cmd("retry")]     # noqa: B023
                finally:
                    may.set()
                return got
            self.play("a retry pass, readers and a second send while the kernel has the first (%s)" % how, go, "crowd")
            self.quiet()
            self.pass_()
            self.pass_()

    def s_cut_row(self):
        """A row that a full disk cut short stands at the end of the log."""
        x, y = self.people("asking", "idle")
        cut = '{"t": 5, "ev": "sent", "id": "px-9", "from_id": "%s", "bo' % y["id"]
        for do in self.rng.sample([lambda: self.op_send_plain(x, y), lambda: self.ask_all("GET /inbox?id=" + x["id"]), lambda: self.ask_all(("/recall", {"from_id": y["id"]})),
                                   lambda: (self.end("kill"), self.boot(label="start over a cut row"))], 4):
            self.op_send_plain(x, y)
            self.add_rows(self.rng.choice([cut, cut, "x", cut + '\n{"t"']))
            do()
            self.ask_all("GET /sent?id=" + y["id"])

    def s_recall_cut(self):
        """A recall whose row cannot be written, or that finds no place to put the message."""
        x, y = self.people("asking", "asking")
        self.op_send_plain(x, y)
        with self.closed("postal/mail/%s/tmp" % x["id"], 0o555):
            self.ask_all(("/recall", {"from_id": y["id"]}))
        self.op_send_plain(x, y)
        with self.closed("timeline/messages.jsonl", 0o444):
            self.ask_all(("/recall", {"from_id": y["id"], "id": self.newest()}))
            if self.rng.random() < 0.5:
                self.end("term")
                self.boot(label="start with the message log still closed")
        self.ask_all("GET /sent?id=" + y["id"], "GET /inbox?id=" + x["id"])
        self.op_restart()
        self.ask_all("GET /sent?id=" + y["id"])

    def shut(self, *rels):
        """What a full disk refuses, by a mode on its directories: nothing moves and nothing new is made there. For `during`."""
        def change(w):
            for rel in rels:
                p = w.path(*rel.split("/"))
                os.makedirs(p, exist_ok=True)
                os.chmod(p, 0o555)
        return change

    def mend(self, *rels):
        for w in self.worlds:
            for rel in rels:
                os.chmod(w.path(*rel.split("/")), 0o755)
        self.trail.append("   room again")

    def in_the_way(self, box, mid):
        """A directory under the name a message would take: this one cannot be moved, and every other can."""
        for w in self.worlds:
            os.makedirs(os.path.join(w.path("postal", "mail"), box, w.resolve(mid), "x"))
        return lambda: [shutil.rmtree(os.path.join(w.path("postal", "mail"), box, w.resolve(mid))) for w in self.worlds]

    def s_no_room(self):
        """A full disk: mail that can be neither put back nor noted, with a record of it and without, and claims that fail part way."""
        x, y = self.people("asking", "asking")
        new, held, doubt, seen = "postal/mail/%s/new" % x["id"], "postal/mail-held", "postal/mail-in-doubt", []
        for has_record in self.rng.sample([True, False], 2):
            for _ in range(2):                      # one read long ago, which the kernel hands back below
                self.op_send_plain(x, y)
                seen.append(self.newest())
                self.ask_all("GET /inbox?id=" + x["id"])
            texts = [self.text() for _ in range(3)] + (["b" * 950000] if self.rng.random() < 0.5 else [])
            self.ask_all(*[("/send", {"to": x["id"], "from": "cron", "from_id": "ext:cron", "body": text}) for text in texts])
            stuck = self.newest()
            x["state"] = "idle"
            self.deliver_as(x, self.rng.choice(["no", (503, "x")]), *self.rng.choice([("no", "take"), ("take",), ("drop-taken", "take"), ("busy", "no")]))
            with contextlib.nullcontext() if has_record else self.closed(doubt, 0o555):
                self.during("/deliver", self.shut(new, held))
                self.pass_()                        # nowhere to put it
                self.ask_all("GET /sent?id=" + y["id"], *[("/restore", {"id": x["id"], "mids": mids}) for mids in ([stuck], seen[-1:], ["not-there", stuck, seen[-2]])])
                self.pass_()                        # and asked about all the same
                self.mend(new, held)
                self.deliver_as(x, "take")
                self.pass_()
                self.pass_()
            x["state"] = "asking"
            self.policy()
            back = self.in_the_way(x["id"] + "/new", seen[-1])
            with self.closed(held, 0o555):          # one of two goes back, and the other is on no file: the kernel keeps both
                self.ask_all(("/restore", {"id": x["id"], "mids": seen[-2:]}))
            back()
            self.ask_all(("/restore", {"id": x["id"], "mids": seen[-2:]}), "GET /drain?id=" + x["id"])
        for has_record in self.rng.sample([True, False], 2):
            mids = []
            for _ in range(3):
                self.op_send_plain(x, y)
                mids.append(self.newest())
            back = self.in_the_way(x["id"] + "/cur", mids[1])
            with contextlib.nullcontext() if has_record else self.closed(doubt, 0o555):
                self.ask_all(self.rng.choice(["GET /drain?id=", "GET /inbox?id="]) + x["id"], "GET /sent?id=" + y["id"])
                x["state"] = "idle"
                self.policy()
                self.pass_()
                x["state"] = "asking"
                self.policy()
            back()
            self.ask_all("GET /inbox?id=" + x["id"])

    def s_notes(self):
        """mail-held: a note of which one message goes back and another cannot, in a directory that takes no new file and in one that does;
        and mail in doubt, which is not noted as well."""
        x, y = self.people("asking", "asking")
        mids = []
        for _ in range(3):
            self.op_send_plain(x, y)
            mids.append(self.newest())
        self.ask_all("GET /inbox?id=" + x["id"])
        with self.closed("postal/mail/%s/cur" % x["id"], 0):
            self.ask_all(("/restore", {"id": x["id"], "mids": mids}))
            self.pass_()
        back = self.in_the_way(x["id"] + "/new", mids[self.rng.randrange(3)])
        with self.closed("postal/mail-held", 0o555):
            self.pass_()                            # the note cannot be written anew, and stands as it was
        self.pass_()
        self.write("postal/mail-held/.%s.tmp" % x["id"], mids[0] + "\n")     # what a stop left of one
        self.pass_()
        back()
        self.pass_()
        self.ask_all("GET /drain?id=" + x["id"])
        x["state"] = "idle"
        self.deliver_as(x, "drop-taken")
        self.op_send_plain(x, y)
        mid = self.newest()
        x["state"] = "asking"
        self.policy()
        with self.closed("postal/mail/%s/cur" % x["id"], self.rng.choice([0, 0o555])):
            self.ask_all(("/restore", {"id": x["id"], "mids": [mid, mids[0]]}))
        x["state"] = "idle"
        self.policy(deliver={})
        self.pass_()
        self.ask_all("GET /inbox?id=" + x["id"], "GET /sent?id=" + y["id"])

    def s_one_fault(self):
        """One message, one box or one sender that cannot be dealt with, among others that can."""
        x, y, z = self.people("idle", "asking", "asking")
        cur = "postal/mail/%s/cur/" % x["id"]
        for modes in (("take",), ("no",)):
            mids = [self.plant(x, y, "cur row exec doubt", i) for i in range(3)]
            self.doubt(x, mids)
            odd = self.rng.choice(mids)
            with self.closed(cur + odd, 0):
                self.deliver_as(x, *modes)
                self.pass_()
                self.op_send_plain(x, y)            # newer mail does not wait for the one that cannot be read
                self.deliver_as(x, "take")
                self.pass_()
                self.pass_()
            self.pass_()
        gone = [{"id": self.uuid(), "name": "old-%d" % i} for i in range(3)]
        for i, who in enumerate(gone):              # mail in doubt of three that have ended, from two senders
            self.doubt(who, [self.plant(who, (y, z, y)[i], "cur row exec doubt", i)])
        bad = {"id": self.uuid(), "name": "bad"}
        for i, who in enumerate((bad, gone[1])):    # and mail that nobody read, in two boxes
            self.write("postal/mail/%s/new/%s" % (who["id"], self.foreign_id(5 + i)), "From: %s\nFrom-Id: %s\n\nto one that has ended %d\n" % (y["name"], y["id"], i), mtime=self.now - 5000)
        x["state"] = "asking"
        self.policy()
        with self.closed("postal/mail/" + bad["id"], 0), self.closed("postal/mail/%s/tmp" % z["id"], 0o555):
            for after in (5, self.orphan, 5, 5):
                self.monitor("monitor pass %d s later" % after, after)
        self.later(5)
        self.later(5)
        self.ask_all("GET /inbox?id=" + y["id"], "GET /inbox?id=" + z["id"], "GET /sent?id=" + z["id"])

    def s_room_again(self):
        """A record that could not be written, for mail that went nowhere, and then everything can be written again: the session waits at a
        question, the bus is stopped long after, and nothing is lost."""
        x, y = self.people("asking", "asking")
        new, held, doubt = "postal/mail/%s/new" % x["id"], "postal/mail-held", "postal/mail-in-doubt"
        for _ in range(2):
            self.op_send_plain(x, y)
        x["state"] = "idle"
        self.deliver_as(x, "no", "take")
        with self.closed(doubt, 0o555):
            self.during("/deliver", self.shut(new, held))
            self.pass_()
            x["state"] = "asking"
            self.policy(deliver={})
            for _ in range(2):
                self.pass_()                        # still no room, and said once
        self.mend(new, held)
        self.pass_()                                # nobody asks about it, but now a file names it
        self.op_send_plain(x, y)
        if self.rng.random() < 0.5:
            self.op_monitor()
        self.op_restart()
        x["state"] = "idle"
        self.policy(deliver={})
        self.pass_()
        self.pass_()
        self.ask_all("GET /sent?id=" + y["id"], "GET /inbox?id=" + x["id"])

    def s_unclaimed(self):
        """Mail that cannot be claimed: one message among others, then all of an inbox. It stays unread, holds up nothing, and is said once."""
        x, y = self.people("asking", "asking")
        turn = lambda after: self.play("retry pass", lambda w: w.cmd("retry"), "grouped", after=after)       # noqa: E731
        for _ in range(3):
            self.op_send_plain(x, y)
        back = self.in_the_way(x["id"] + "/cur", "<id%d>" % (len(self.a.names) - self.rng.randrange(3)))
        self.ask_all(self.rng.choice(["GET /drain?id=", "GET /inbox?id="]) + x["id"], "GET /sent?id=" + y["id"])
        self.quiet()
        x["state"] = "idle"
        self.policy()
        for _ in range(8):                          # more than the loop guard lets through, had they brought anything
            turn(3)
        self.op_send_plain(x, y)
        self.ask_all("GET /drain?id=" + x["id"], "GET /inbox?peek=1&id=" + x["id"])
        back()
        self.pass_()
        self.quiet()
        for mode in (0o555, 0o555, 0):
            for _ in range(2):
                x["state"] = "asking"
                self.policy()
                self.op_send_plain(x, y)
            with self.closed("postal/mail/%s/cur" % x["id"], mode):
                self.ask_all("GET /inbox?id=" + x["id"], "GET /drain?id=" + x["id"], "GET /inbox?peek=1&id=" + x["id"])
                x["state"] = "idle"
                self.policy()
                turn(3)
                turn(3)
            self.pass_()
            self.quiet()
        # and the minute of patience beside one that cannot be read in cur/
        mids = [self.plant(x, y, "cur row exec doubt", i) for i in range(2)]
        self.doubt(x, mids)
        with self.closed("postal/mail/%s/cur/%s" % (x["id"], mids[0]), 0):
            self.deliver_as(x, (500, "{}"))
            turn(5)
            self.ask_all(("/restore", {"id": x["id"], "mids": [mids[1]]}))
            self.deliver_as(x, "take")
            turn(31)
            turn(700)
            self.deliver_as(x, "drop-taken")
            self.op_send_plain(x, y)
            self.deliver_as(x, (500, "{}"))
            turn(5)
            turn(59)
            turn(1)
        self.policy(deliver={})
        self.pass_()
        self.ask_all("GET /inbox?id=" + x["id"])

    def s_untold(self):
        """Senders who cannot be told that their mail did not arrive, beside others who can, and a bounce that cannot be brought to its end."""
        x, y, z = self.people("asking", "asking", "asking")
        sweep = lambda after=5: self.monitor("monitor pass %d s later" % after, after)       # noqa: E731
        gone = {"id": self.uuid(), "name": "old-9"}
        for i, frm in enumerate((y, z, y)):
            self.write("postal/mail/%s/new/%s" % (gone["id"], self.foreign_id(i)), "From: %s\nFrom-Id: %s\n\nnever read %d\n" % (frm["name"], frm["id"], i), mtime=self.now - 5000)
        self.doubt(gone, [self.plant(gone, frm, "cur row exec doubt", 4 + i) for i, frm in enumerate((y, z, y, z))])
        with self.closed("postal/mail/%s/tmp" % y["id"], 0o555):
            for after in (5, self.orphan, 5, 5):
                sweep(after)
        self.ask_all("GET /inbox?id=" + z["id"])
        with self.closed("postal/mail/%s/new" % gone["id"], 0o555):       # told, and on record, but there it stays
            for _ in range(3):
                sweep()
            self.ask_all("GET /inbox?id=" + y["id"])
            if self.rng.random() < 0.3:
                self.op_restart()                   # which forgets who was told
                sweep()
        sweep()
        sweep(self.orphan)
        self.ask_all("GET /inbox?id=" + y["id"], "GET /inbox?id=" + z["id"], "GET /sent?id=" + y["id"], "GET /sent?id=" + z["id"])

    SCRIPTS = ("log_closed cut_claims inbox_closed mail_unreadable refused_long claims_closed lost_while_asked doubt_record gone_in_doubt recall_by same_marker flags_unknown "
               "held damaged_record too_large orphans in_hand stuck not_listed switch_closed cut_row receipts listing_file wake recall_cut no_record wire no_room notes one_fault room_again unclaimed untold").split()

    # -- the whole ------------------------------------------------------------------------------------------------------------
    MIX = {
        "plain": "send send send send recall read read read sent agents look post_small wake beat restore people retry monitor isolation not_taken restart",
        "kernel": "not_taken not_taken not_taken not_taken listing listing send read people retry recall sent monitor",
        "time": "burst stale stale stale monitor monitor send send_plain send_plain people beat agents read retry not_taken",
        "wire": "token token wire wire wire wire types types send look post_small read",
        "isolation": "isolation isolation isolation send people monitor retry agents recall",
        "foreign": "plant plant plant torn torn send sent recall monitor read",
        "faults": "fault fault fault full send read",
        "big": "big big send read sent",
        "race": "pair pair pair pair send read recall",
        "crash": "kill_at kill_at kill_any send read not_taken restart",
        "idle": "idle idle send monitor",
        "start": "send read look retry restart",
        "script": "send read retry",
    }
    STEPS = {"plain": (9, 15), "kernel": (4, 7), "time": (6, 10), "wire": (10, 18), "isolation": (5, 8), "foreign": (5, 8), "faults": (3, 5), "big": (1, 2), "race": (6, 9),
             "crash": (4, 6), "idle": (3, 4), "start": (3, 6), "script": (0, 2)}

    def run(self):
        try:
            self.cast()
            self.options()
            for w in self.worlds:
                w.kernel.up()
            up = self.odd_start() if self.family == "start" else self.boot()
            if up:
                if self.family == "script" and os.geteuid() != 0:
                    name = self.SCRIPTS[self.nth_script % len(self.SCRIPTS)]
                    self.trail.append("   script " + name)
                    getattr(self, "s_" + name)()
                ops = self.MIX[self.family].split()
                if os.geteuid() == 0:               # nothing is closed to root
                    ops = [o for o in ops if o != "fault"] or ["send"]
                for _ in range(self.rng.randint(*self.STEPS[self.family])):
                    getattr(self, "op_" + self.rng.choice(ops))()
                self.last_look()
                if self.family == "race":
                    self.op_contest()
        finally:
            self.close()
        return self

    def close(self):
        """End both buses and remove all of it. Done again by close_kit for a run that was told to stop in the middle of this."""
        for w in self.worlds:
            w.close()
            w.heal()
        shutil.rmtree(self.dir, ignore_errors=True)
        _LIVE.discard(self)

    def last_look(self):
        """Every reader's view of where it ended, and the limits each bus would keep by itself."""
        for x in self.sessions[:3]:
            self.http("receipts", "GET", "/sent?id=" + x["id"])
        first, second = (dict(kv.split("=") for kv in w.cmd("limits").split()[1:]) for w in self.worlds)
        if self.b.programs[-1:] == ["python"]:      # it names the limits it has met, and after a race the two may have met others
            first = {k: v for k, v in first.items() if k in second}
        wrong = {k: (v, second.get(k)) for k, v in first.items() if second.get(k) != v}
        if wrong:
            raise Difference("scenario %d (%s): limits differ (first, second): %s" % (self.index, self.family, wrong))


_ID_IN_JSON = re.compile(r'"id": "([^"]+)"')


# ---------------------------------------------------------------------------------------------------------------------
# Runs of many.
# ---------------------------------------------------------------------------------------------------------------------
_KIT, _LIVE = {}, set()                         # what is shared, and the scenarios not yet closed


def _kit():
    """What all scenarios of this process share: the launcher of the driven Python bus, its bytecode, two git checkouts."""
    if not _KIT:
        base = os.path.realpath(tempfile.mkdtemp(prefix="rmb-kit-"))
        launcher = os.path.join(base, "romp-postal-service")
        with open(launcher, "w") as f:
            f.write("#!/bin/sh\nexec %s -S -c 'import sys; sys.path.insert(0, sys.argv.pop(1)); import romp_mail_bus_harness as h; h.python_bus(sys.argv[1:])' %s \"$@\"\n"
                    % (shlex.quote(sys.executable), shlex.quote(HERE)))
        os.chmod(launcher, 0o755)
        _KIT.update(base=base, launcher=launcher)
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        for name in ("main", "detached"):
            d = os.path.join(base, name)
            git = ["git", "-C", d, "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
            subprocess.run(["git", "init", "-q", "-b", "main", d], check=True, env=env)
            subprocess.run(git + ["commit", "-q", "--allow-empty", "-m", "x"], check=True, env=env)
            if name == "detached":
                subprocess.run(git + ["checkout", "-q", "--detach"], check=True, env=env)
    return _KIT


def _nursery():
    kit = _kit()
    if "nursery" not in kit:
        ours, theirs = socket.socketpair()
        env = {"PATH": os.environ.get("PATH", ""), "HOME": kit["base"], "LANG": "en_US.UTF-8" if sys.platform == "darwin" else "C.UTF-8",
               "TMPDIR": os.path.realpath(tempfile.gettempdir()), "PYTHONPYCACHEPREFIX": PYC()}
        with theirs:
            kit["nursery process"] = subprocess.Popen(
                [sys.executable, "-S", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import romp_mail_bus_harness as h; h.nursery(int(sys.argv[2]))",
                 HERE, str(theirs.fileno())], pass_fds=[theirs.fileno()], env=env, stdin=subprocess.DEVNULL)
        kit["nursery"] = {"line": ours, "text": b"", "started": None, "ended": {}, "lock": threading.Lock()}
    return kit["nursery"]


def python_program():
    return _kit()["launcher"]


def PYC():
    return os.path.join(_kit()["base"], "pyc")


def git_dir(name):
    return os.path.join(_kit()["base"], name)


def close_kit():
    for s in list(_LIVE):
        s.close()
    if "nursery" in _KIT:
        _KIT.pop("nursery")["line"].close()         # which ends it, and any bus it still has
        _KIT.pop("nursery process").wait(PATIENCE)
    if _KIT:
        shutil.rmtree(_KIT.pop("base"), ignore_errors=True)
        _KIT.clear()


def second_command():
    """The program under comparison: ROMP_BUS_SECOND, a command line without `serve`, or None for Python against itself."""
    words = shlex.split(os.environ.get("ROMP_BUS_SECOND", ""))
    return [os.path.abspath(words[0])] + words[1:] if words else None


def run_one(job):
    """(index, family, what went wrong or "", steps, seconds, what the second bus's starts ran) for one scenario; for a pool."""
    index, opts = job
    s, t0 = Scenario(index, **opts), time.monotonic()
    try:
        s.run()
        bad = ""
    except Difference as e:
        bad = str(e)
    except Exception as e:                          # the harness's own trouble is told apart from a difference, and fails too
        import traceback
        bad = "HARNESS: scenario %d (%s): %s\n    %s\n%s" % (index, s.family, e, "\n    ".join(s.trail[-8:]), traceback.format_exc())
    return index, s.family, bad, s.steps, time.monotonic() - t0, s.b.programs


def run_many(indices, jobs=1, stop_at_first=False, **opts):
    """Results of many scenarios, in the order they end; with more than one job, from that many processes of this file."""
    indices = list(indices)
    if jobs <= 1:
        for i in indices:
            r = run_one((i, opts))
            yield r
            if r[2] and stop_at_first:
                return
        return
    results = queue.Queue()

    def listen(p):
        for line in p.stdout:
            results.put(json.loads(line))
        results.put(p.wait())
    workers = [subprocess.Popen([sys.executable, os.path.abspath(__file__), "--worker", json.dumps([indices[k::jobs], opts])], stdout=subprocess.PIPE)
               for k in range(jobs)]
    for p in workers:
        threading.Thread(target=listen, args=(p,), daemon=True).start()
    try:
        left = jobs
        while left:
            r = results.get()
            if isinstance(r, int):
                left -= 1
                if r:
                    raise BusTrouble("a worker ended with status %d" % r)
                continue
            yield r
            if r[2] and stop_at_first:
                return
    finally:
        for p in workers:
            p.terminate()
        for p in workers:
            p.wait()


def _worker(indices, opts):
    signal.signal(signal.SIGTERM, _leave)
    try:
        for i in indices:
            print(json.dumps(run_one((i, opts))), flush=True)
    finally:
        close_kit()


def _leave(*_):
    """A run that is told to stop ends its buses and removes its directories on the way out."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)   # told twice (its group, then its parent), it still finishes that
    sys.exit(143)


def main(argv=None):
    import argparse
    p = argparse.ArgumentParser(description="Play seeded scenarios to two mail buses and compare all they do.")
    p.add_argument("--count", type=int, default=330)
    p.add_argument("--start", type=int, default=0)
    p.add_argument("--only", type=int, action="append", help="this scenario (again for more)")
    p.add_argument("--family", choices=sorted(set(FAMILIES)))
    p.add_argument("--round", type=int, default=0, help="another set of scenarios under the same numbers")
    p.add_argument("--jobs", type=int, default=1)
    p.add_argument("--mutant", choices=sorted(MUTANTS), help="run the second Python bus with this mistake planted")
    p.add_argument("--first", action="store_true", help="stop at the first difference")
    p.add_argument("--show", action="store_true", help="print each step")
    p.add_argument("--quiet", action="store_true", help="the first line of each difference only")
    a = p.parse_args(argv)
    signal.signal(signal.SIGTERM, _leave)
    t0, bad, steps, n, slow, ran = time.monotonic(), [], 0, 0, [], []
    indices = a.only or range(a.start, a.start + a.count)
    opts = dict(round_=a.round, second=second_command(), mutant_=a.mutant, family=a.family, show=a.show)
    for index, family, wrong, took, secs, programs in run_many(indices, a.jobs, a.first, **opts):
        n, steps = n + 1, steps + took
        slow.append((secs, index, family))
        ran += programs
        if wrong:
            bad.append(index)
            print(wrong.split("\n")[0] if a.quiet else wrong, flush=True)
    print("%d scenarios, %d steps, %d with a difference%s, %.1f s (slowest %s)"
          % (n, steps, len(bad), " %s" % sorted(bad)[:40] if bad else "", time.monotonic() - t0, ", ".join("%.1f s #%d %s" % s for s in sorted(slow)[-3:][::-1])))
    print("the second bus started %d times: %s" % (len(ran), ", ".join("%d %s" % (ran.count(p), p) for p in sorted(set(ran)))))
    close_kit()
    return 1 if bad else 0


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        sys.exit(_worker(*json.loads(sys.argv[2])))
    sys.exit(main())

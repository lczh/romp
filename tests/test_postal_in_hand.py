#!/usr/bin/env python3
"""A bus stopped while it hands mail over loses none of it (2026-12-25).

The bus takes a message (new/ -> cur/) and then hands it on: posts it to the kernel, or answers /drain or /inbox with it. A
bus stopped in between, and every restart is a SIGTERM, left it in cur/, where no start looks: nobody got it and its sender
read "pending" or "read" for good. Now mail-in-doubt/<sid> names it from before it leaves new/ until it is handed over, and
the next bus asks the kernel about what it finds there. StoppedAtEveryStep stops the bus before each of its writes in turn,
for every road mail takes, and starts another over what is left.

The rest of the file is what that leans on (who has a message in hand, a client that is gone, a record that cannot be
written) and five neighbors: a recall and a read of the same instant, a doubt the kernel refuses to answer, the pending
marker crossing a send, a row after one a full disk cut short, a recall stopped before its row.

SYNTHETIC fixtures only: invented text, private placeholder uuids, the notes-api demo's web and api sessions."""
import collections
import contextlib
import errno
import io
import json
import os
import re
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock
from romp_load import load_source

HERE = os.path.dirname(os.path.realpath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin")
# Hermetic state BEFORE the load: the module resolves its state root at import time.
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()
os.environ.pop("ROMP_STATE_DIR", None)  # a live kernel's export outranks the XDG floor
pm = load_source("romp_postal_in_hand", os.path.join(BIN, "romp-postal-service"))

WEB = "3b1f7a52-6c0d-4e98-a1b7-52d8e4c90f13"     # the recipient (web), private to this module
PEER = "4c208b63-7d1e-4fa9-b2c8-63e9f5da1024"    # the sender (api)
GONE = "5d319c74-8e2f-4ab0-83d9-74fa06eb2135"    # a session no listing names any more (tests)
ROW = {"id": WEB, "name": "web", "state": "idle"}
MARKER = re.compile(r"<!-- romp-msg-id: (\S+) -->")


class Stopped(BaseException):
    """kill -9: nothing in the bus catches it, and no write follows it."""


class _Killer:
    """Lets `left` more effects of the bus happen, then stops it: every later one raises too, so that no cleanup of the
    dying bus reaches the disk. The effects under the state root come from the interpreter's own audit events, whichever
    call makes them; what a stub hands over counts itself (effect)."""
    left = None                                  # None: not armed

    def effect(self):
        if self.left is not None:
            self.left -= 1
            if self.left < 0:
                raise Stopped()

    def hook(self, event, args):
        if self.left is None:
            return
        if event == "open" and not (isinstance(args[2], int) and args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)):
            return
        if event in ("open", "os.rename", "os.remove", "os.link") and str(args[0]).startswith(str(pm.STATE.parent)):
            self.effect()


KILLER = _Killer()
sys.addaudithook(KILLER.hook)                    # an audit hook cannot be taken out again: idle but for the runs below


class _World(unittest.TestCase):
    """The bus's own functions over a real state root; the kernel is a stub that knows what it took, as the real one does."""

    def setUp(self):
        self._seam = os.environ.pop("ROMP_SESSIONS_FILE", None)
        self.logged, self.handed, self.taken, self.answers = [], collections.Counter(), set(), []
        self.posted = []
        for name, value in (("_kernel_post", self._post), ("_push_disabled", lambda: False), ("_log", self.logged.append),
                            ("local_agents", lambda threads=False: [dict(ROW)]), ("_refused_notice", self.logged.append)):
            p = mock.patch.object(pm, name, value)
            p.start()
            self.addCleanup(p.stop)
        self._wipe()

    def tearDown(self):
        KILLER.left = None
        self._wipe()
        if self._seam is not None:
            os.environ["ROMP_SESSIONS_FILE"] = self._seam

    def _forget(self):
        """The bus's memory, gone with its process."""
        for held in (pm._IN_HAND, pm._DOUBT_ASKING, pm._DOUBT_UNSAVED, pm._PUSH_UNLANDED, pm._DOUBT_REFUSED, pm.STREAKS, pm.HEARTBEATS,
                     pm._GIVEN_UP, pm._FAULT_SAID):
            held.clear()

    def _wipe(self):
        self._forget()
        for d in (pm.MAILROOT, pm.MAILDOUBT, pm.MAILPENDING, pm.MAILHELD, pm.OUTBOX, pm.TLDIR):
            shutil.rmtree(d, ignore_errors=True)
        self.handed.clear()
        self.taken.clear()

    def _post(self, path, body, timeout=2):
        """The kernel. `answers`: what it says to the next posts ("no", "late": it took it and its answer is lost, or a
        response as _kernel_post gives one); then it takes everything."""
        if path != "/deliver":
            return None
        KILLER.effect()
        mids = MARKER.findall(body["text"])
        self.posted.append(mids)
        said = self.answers.pop(0) if self.answers else "take"
        if isinstance(said, dict):
            return said
        if not set(mids) <= self.taken:
            if said == "no":
                return {"ok": True, "injected": False}
            self.taken.update(mids)
            self.handed.update(mids)
        KILLER.effect()
        return {"ok": False, "unanswered": True} if said == "late" else {"ok": True, "injected": True}

    def _client(self, broken=False):
        """The handler of a /drain or /inbox whose client gets the whole answer, or is gone before it."""
        world = self

        class Client(pm.Handler):
            def __init__(self):
                pass

            def _send(self, obj, code=200, close=False):
                KILLER.effect()
                if broken:
                    raise BrokenPipeError(errno.EPIPE, "gone")
                world.handed.update(m["id"] for m in obj["messages"])
        return Client()

    def _drain(self, broken=False):
        self._client(broken)._send_mail(WEB, pm._drain(WEB))

    def _send(self, body="please run the notes-api migration", to=WEB):
        return pm.deliver(to, "api", PEER, body, kind="question")

    def _start_again(self):
        self._forget()
        pm._reconcile_markers()
        pm._sweep_unfinished_writes()
        pm._undo_cut_claims()
        for _ in range(2):
            pm._retry_pending()

    def _box(self, where, sid=WEB):
        d = pm.MAILROOT / sid / where
        return sorted(f.name for f in d.iterdir()) if d.is_dir() else []

    def _record(self, sid=WEB):
        return pm._doubt_read(sid)

    def _left_in_hand(self, sid=WEB, n=1):
        """`n` messages a bus claimed and was stopped before it handed them over, in the record's order."""
        mids = sorted(self._send("message %d" % i, to=sid) for i in range(n))
        pm.read_box(sid, consume=True)
        self._forget()
        self.assertEqual(self._record(sid), mids)
        return mids

    def _asks(self, path):
        """A client that asked and waits, and the thread that answers it."""
        srv = socketserver.TCPServer(("127.0.0.1", 0), pm.Handler)
        self.addCleanup(srv.server_close)
        s = socket.create_connection(srv.server_address[:2])
        s.sendall(("GET %s%sid=%s HTTP/1.1\r\nX-Romp-Token: %s\r\n\r\n" % (path, "&" if "?" in path else "?", WEB, pm.SERVE_TOKEN)).encode())
        t = threading.Thread(target=srv.handle_request)
        return s, t

    def _live(self, *rows):
        p = mock.patch.object(pm, "local_agents", lambda threads=False: [dict(r) for r in rows])
        p.start()
        self.addCleanup(p.stop)

    def _rows(self, mid):
        out = []
        for line in (pm.TLDIR / "messages.jsonl").read_text().splitlines():
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if o.get("id") == mid:
                out.append(o["ev"])
        return out

    def _receipt(self, mid):
        r = next(r for r in pm._sent_receipts(PEER) if r["id"] == mid)
        return "recalled" if r["recalled"] else "read" if r["exec"] else "pending"


class StoppedAtEveryStep(_World):
    """`act` with the bus stopped before its n-th effect, for every n, and another started over what is left. At each stop
    every message in cur/ was handed over or is named in the record; in the end each has reached the session."""

    def _every_step(self, setup, act, kernel_forgets=False):
        """How often each step's messages were handed over in the end, one list per step."""
        seen, n = [], 0
        while True:
            self._wipe()
            mids = setup()
            before = len(self.logged)
            KILLER.left = n
            try:
                act()
                stopped = False
            except Stopped:
                stopped = True
            KILLER.left = None
            self.assertFalse([ln for ln in self.logged[before:] if "error" in ln], "step %d" % n)
            for mid in self._box("cur"):
                self.assertTrue(self.handed[mid] or mid in self._record(), "step %d: %s in cur/, unnamed" % (n, mid))
            if not stopped:
                self.assertEqual(self._record(), [], "the record is dropped once the mail is settled")
                return seen
            if kernel_forgets:
                self.taken.clear()
            self._start_again()
            self.assertEqual((self._record(), self._box("new")), ([], []), "step %d: settled by the next bus" % n)
            for mid in mids:
                self.assertGreaterEqual(self.handed[mid], 1, "step %d: lost" % n)
                self.assertEqual(self._receipt(mid), "read", "step %d" % n)
            seen.append([self.handed[mid] for mid in mids])
            n += 1

    def _two(self):
        return [self._send("please run the notes-api migration"), self._send("and rebuild the notes-api index")]

    def test_a_push(self):
        seen = self._every_step(self._two, lambda: pm._push(WEB, dict(ROW)))
        self.assertGreater(len(seen), 8)
        self.assertEqual(set(map(tuple, seen)), {(1, 1)}, "the kernel knows what it took: once each, wherever the stop falls")

    def test_a_push_with_the_kernel_started_anew_as_well(self):
        seen = self._every_step(self._two, lambda: pm._push(WEB, dict(ROW)), kernel_forgets=True)
        self.assertEqual([s for s in seen if s != [1, 1]], [[2, 2], [2, 2]],
                         "twice only where both stop between the kernel's taking it and the record's drop")
        self.assertEqual(seen[-2:], [[2, 2], [2, 2]])

    def test_a_push_the_session_does_not_take(self):
        def act():
            self.answers = ["no"]
            pm._push(WEB, dict(ROW))
        seen = self._every_step(self._two, act)
        self.assertEqual(set(map(tuple, seen)), {(1, 1)})

    def test_a_drain_and_an_inbox(self):
        def inbox():
            self._client()._send_mail(WEB, {"messages": pm.read_box(WEB, consume=True)})
        for act in (self._drain, inbox):
            seen = self._every_step(self._two, act)
            self.assertGreater(len(seen), 8)
            self.assertEqual([s for s in seen if s != [1, 1]], [[2, 2]], "twice only between the answer's last byte and the "
                             "record's drop: the bus cannot know that the client has it")
            self.assertEqual(seen[-1], [2, 2])

    def test_a_doubt_asked_again(self):
        def in_doubt():
            mids = [self._send()]
            self.answers = ["late"]
            self.assertFalse(pm._push(WEB, dict(ROW)))
            self.assertEqual(self._record(), mids)
            return mids
        seen = self._every_step(in_doubt, lambda: pm._push(WEB, dict(ROW)))
        self.assertEqual(set(map(tuple, seen)), {(1,)})

    def test_a_recall(self):
        for n in range(20):
            self._wipe()
            mid = self._send()
            KILLER.left = n
            try:
                pm._recall(PEER, "", mid)
                stopped = False
            except Stopped:
                stopped = True
            KILLER.left = None
            if not stopped:
                break
            withdrawn = mid not in self._box("new")
            self._start_again()
            self.assertEqual((self.handed[mid], self._receipt(mid)), (0, "recalled") if withdrawn else (1, "read"),
                             "step %d: gone from the inbox is recalled to its sender, never pending for good" % n)
        self.assertGreater(n, 3)
        self.assertEqual((self._receipt(mid), self._box("tmp")), ("recalled", []))

    def test_a_recall_of_parked_mail(self):
        for n in range(20):
            self._wipe()
            pm._tl_append("messages.jsonl", {"t": 1, "ev": "sent", "id": "px-1", "from_id": PEER, "to_id": "peer:box2",
                                             "toName": "box2:web", "body": "hello"})
            self.assertTrue(pm.outbox_put("box2", {"mid": "px-1", "to": "web", "frm_id": PEER, "body": "hello"}))
            KILLER.left = n
            try:
                pm._recall(PEER, "", "px-1")
                stopped = False
            except Stopped:
                stopped = True
            KILLER.left = None
            withdrawn = not pm.outbox_get("box2", "px-1")
            self._start_again()
            self.assertEqual(self._receipt("px-1"), "recalled" if withdrawn else "pending", "step %d" % n)
            self.assertEqual(len(list((pm.OUTBOX / "box2").iterdir())), 0 if withdrawn else 1)
            if not stopped:
                break
        self.assertGreater(n, 2)


class InHand(_World):
    """Who has a message in hand, and what the retry pass makes of the record meanwhile."""

    def test_the_retry_pass_leaves_a_drain_under_way_alone(self):
        mid = self._send()
        res = pm._drain(WEB)                                   # claimed; its client is still reading
        self.assertEqual((self._record(), [m["id"] for m in res["messages"]]), ([mid], [mid]))
        with mock.patch.object(pm, "local_agents", side_effect=AssertionError("nothing is in doubt: no GET /sessions")):
            pm._retry_pending()
        self.assertEqual(self.posted, [])
        self._client()._send_mail(WEB, res)
        self.assertEqual((self._record(), self.handed[mid]), ([], 1))

    def test_the_retry_pass_with_the_push_turned_off_leaves_it_alone_too(self):
        self._send()
        pm._drain(WEB)
        with mock.patch.object(pm, "_push_disabled", lambda: True):
            pm._retry_pending()
        self.assertEqual(self._box("new"), [], "not put back beside the answer that carries it")

    def test_the_retry_pass_leaves_a_push_under_way_alone_and_newer_mail_goes_out(self):
        first, posting, go = self._send(), threading.Event(), threading.Event()
        real = self._post

        def slow(path, body, timeout=2):
            if first in body.get("text", ""):
                posting.set()
                go.wait(10)
            return real(path, body, timeout)
        with mock.patch.object(pm, "_kernel_post", slow):
            t = threading.Thread(target=pm._push, args=(WEB, dict(ROW)))
            t.start()
            self.assertTrue(posting.wait(10))
            second = self._send("and rebuild the notes-api index")
            pm._retry_pending()
            self.assertEqual(self.posted, [[second]])
            self.assertEqual(self._record(), [first], "the first is still in hand, the second is settled")
            go.set()
            t.join(10)
        self.assertEqual((dict(self.handed), self._record()), ({first: 1, second: 1}, []))

    def test_a_client_that_goes_away_during_its_answer_leaves_the_mail_to_the_next_pass(self):
        mid = self._send()
        with self.assertRaises(BrokenPipeError):
            self._drain(broken=True)
        self.assertEqual((self._record(), self._box("cur")), ([mid], [mid]))
        pm._retry_pending()
        self.assertEqual((self.handed[mid], self._record()), (1, []))

    def test_a_message_put_back_and_taken_again_is_its_last_takers(self):
        # A push takes it, the kernel says no and it is put back; a drain takes it before the push drops its name from the
        # record, and its client goes away, before that drop or after it. The drop must not cost the drain's name.
        for early in (True, False):
            self._wipe()
            mid = self._send()
            self.answers = ["no"]
            real, claimed, gone, threads = pm._put_back, threading.Event(), threading.Event(), []

            def drain():
                res = pm._drain(WEB)
                claimed.set()
                gone.wait(10)
                self.assertRaises(BrokenPipeError, self._client(broken=True)._send_mail, WEB, res)

            def put_back(sid, msgs):
                out = real(sid, msgs)
                threads.append(threading.Thread(target=drain))
                threads[0].start()
                claimed.wait(10)
                if early:
                    gone.set()
                    threads[0].join(10)
                return out
            with mock.patch.object(pm, "_put_back", put_back):
                self.assertFalse(pm._push(WEB, dict(ROW)))
            self.assertEqual((self._box("cur"), self._record()), ([mid], [mid]), "early" if early else "late")
            if not early:
                pm._retry_pending()
                self.assertEqual(self.handed[mid], 0, "the drain still has it in hand")
                gone.set()
                threads[0].join(10)
            pm._retry_pending()
            self.assertEqual((self.handed[mid], self._record()), (1, []))

    def test_a_claim_is_one_step_to_every_other_reader(self):
        # Two readers list the same message. One claims it between the other's writing it down and the other's claim, which
        # fails; the other then drops the name, and with it the claimer's. So the listing, the record and the claims are one
        # hold of _lock, /inbox's too.
        mid = self._send()
        real, wrote, claimed, out = pm._take, threading.Event(), threading.Event(), {}

        def take(sid, mids):
            real(sid, mids)
            if threading.current_thread() is other:
                wrote.set()
                claimed.wait(10)
            else:
                other.start()
                wrote.wait(0.5)                                # it does not get this far while the claim holds the lock

        def read(who):
            out[who] = [m["id"] for m in pm.read_box(WEB, consume=True)]
        other = threading.Thread(target=read, args=("other",))
        with mock.patch.object(pm, "_take", take):
            read("one")
            claimed.set()
            other.join(10)
        self.assertEqual((out, self._record()), ({"one": [mid], "other": []}, [mid]))

    def test_a_drain_that_takes_a_named_message_first_has_it(self):
        # The last bus wrote the name down and was stopped before the claim: the message is in new/. A drain takes it between
        # the retry pass's look at the record and its look at the message.
        mid = self._send()
        self.assertTrue(pm._doubt_add(WEB, [mid]))
        real, res = pm._claimed_mail, []

        def claimed_mail(sid, mid_):
            t = threading.Thread(target=lambda: res.append(pm._drain(WEB)))
            t.start()
            t.join(10)
            return real(sid, mid_)
        with mock.patch.object(pm, "_claimed_mail", claimed_mail):
            pm._retry_pending()
        self.assertEqual(([m["id"] for m in res[0]["messages"]], self.posted), ([mid], []), "in the drain's hands, not posted beside it")
        self.assertEqual(self._record(), [mid], "and still named for it")

    def test_with_the_push_turned_off_what_a_stop_left_goes_back(self):
        mids = self._left_in_hand(n=2)
        with mock.patch.object(pm, "_push_disabled", lambda: True):
            pm._retry_pending()
        self.assertEqual((self._box("new"), self._record(), pm._IN_HAND), (mids, [], {}))

    def test_a_fault_while_it_goes_back_keeps_nothing_in_hand(self):
        mids = self._left_in_hand()
        with mock.patch.object(pm, "_push_disabled", lambda: True):
            with mock.patch.object(pm, "_put_back", side_effect=pm.DeliveryNotRecorded("full disk")):
                for _ in range(3):
                    pm._retry_pending()
            self.assertEqual((self._record(), pm._IN_HAND), (mids, {}))
            self.assertEqual(len([ln for ln in self.logged if "full disk" in ln]), 1, "one line per cause, not per pass")
            pm._retry_pending()
        self.assertEqual(self._box("new"), mids)

    def _not_to_be_claimed(self, *mids, why=(errno.EPERM, "Operation not permitted")):
        """These cannot be moved out of new/ (somebody pinned the file)."""
        real = pm.Path.rename

        def rename(self_, target):
            if self_.name in mids and self_.parent.name == "new":
                raise OSError(*why, str(self_), None, str(target))
            return real(self_, target)
        return mock.patch.object(pm.Path, "rename", rename)

    def test_a_message_that_cannot_be_claimed_stays_unread_and_holds_up_no_other(self):
        first, pinned, last = sorted(self._send("message %d" % i) for i in range(3))
        said = lambda: [ln for ln in self.logged if "cannot be claimed" in ln]
        with self._not_to_be_claimed(pinned):
            res = pm._drain(WEB)
            self.assertEqual(([m["id"] for m in res["messages"]], self._record()), ([first, last], [first, last]), "its name is not on the record")
            self._client()._send_mail(WEB, res)
            for _ in range(20):                                # far more than the loop guard lets through
                pm._retry_pending()
            self.assertEqual((self._box("new"), self._rows(pinned), self._record(), pm._IN_HAND), ([pinned], ["sent"], [], {}))
            self.assertEqual([len(self._rows(mid)) for mid in (first, last)], [2, 2])
            self.assertEqual(len(said()), 1, self.logged)
            self.assertIn("inbox %s: %s cannot be claimed (errno 1: Operation not permitted)" % (WEB, pinned), said()[0])
            later = self._send("message 3")
            self.assertTrue(pm._push(WEB, dict(ROW)), "the passes that brought nothing do not pause the session")
            self.assertEqual(dict(self.handed), {first: 1, last: 1, later: 1})
        pm._retry_pending()
        self.assertEqual((self.handed[pinned], self._record(), pm._FAULT_SAID), (1, [], {}))
        again = self._send("message 4")
        with self._not_to_be_claimed(again):
            pm._retry_pending()
        self.assertEqual(len(said()), 2, "another spell")

    def test_an_inbox_in_which_nothing_can_be_claimed_is_a_fault_and_said_in_one_line(self):
        mids = sorted(self._send("message %d" % i) for i in range(5))
        first, late = mids[0], [mids.pop(), mids.pop()]
        for mid in late:                                       # these come later, while it goes on
            os.rename(pm.MAILROOT / WEB / "new" / mid, pm.MAILROOT / WEB / mid)
        with self._not_to_be_claimed(*mids, *late, why=(errno.ENOSPC, "No space left on device")):
            for i in range(8):
                if i > 5:
                    mids.append(late.pop())
                    os.rename(pm.MAILROOT / WEB / mids[-1], pm.MAILROOT / WEB / "new" / mids[-1])
                pm._retry_pending()
                with self.assertRaises(pm.InboxUnreadable) as e:
                    pm.read_box(WEB, consume=True)
                self.assertEqual(pm._drain(WEB), {"messages": [], "paused": True}, "the Stop hook would make a turn of a fault's words, every time")
            s, t = self._asks("/inbox")
            t.start()
            said = b"".join(iter(lambda: s.recv(65536), b"")).decode()
            t.join(10)
            self.assertTrue(said.startswith("HTTP/1.0 503 "), said)
            err = pm.BusError(json.loads(said.partition("\r\n\r\n")[2])["error"])
            err.status = 503
            self.assertEqual(str(err), str(e.exception))
            self.assertTrue(pm._inbox_fault(err), "never \"no new messages\" where mail sits unread")
            self.assertEqual(len(pm.read_box(WEB, consume=False)), 5, "a look shows it")
        self.assertEqual((self._box("new"), self._box("cur"), self._record()), (mids, [], []))
        self.assertEqual([self._rows(mid) for mid in mids], [["sent"]] * 5)
        (line,) = [ln for ln in self.logged if "claimed" in ln or "No space" in ln]
        self.assertIn("%s cannot be claimed (errno 28: No space left on device)" % first, line)
        pm._retry_pending()
        self.assertEqual(dict(self.handed), dict.fromkeys(mids, 1))

    def test_a_claim_that_ends_in_a_fault_strands_nothing(self):
        first, second = sorted([self._send(), self._send()])
        real = pm.Path.is_file

        def is_file(self_):
            if self_.name == second:
                raise PermissionError(errno.EACCES, "denied")
            return real(self_)
        with mock.patch.object(pm.Path, "is_file", is_file), self.assertRaises(PermissionError):
            pm.read_box(WEB, consume=True)
        self.assertEqual((self._box("cur"), self._box("new"), self._record(), pm._IN_HAND), ([], [first, second], [], {}))
        self.assertEqual(self._rows(first), ["sent", "exec", "unexec"])
        pm._retry_pending()
        self.assertEqual(dict(self.handed), {first: 1, second: 1})

    def test_a_record_that_cannot_be_written_stops_no_mail_and_is_said_once(self):
        real = os.replace

        def full(src, dst):
            if pm.MAILDOUBT in pm.Path(dst).parents:
                raise OSError(errno.ENOSPC, "no space")
            return real(src, dst)
        self.addCleanup(pm._DOUBT_UNWRITTEN.__setitem__, 0, False)
        with mock.patch.object(os, "replace", full):
            mids = [self._send()]
            self.assertTrue(pm._push(WEB, dict(ROW)))
            mids.append(self._send())
            self._drain()
            self.assertEqual(dict(self.handed), dict.fromkeys(mids, 1))
            mid = self._send()
            self.answers = ["late"]
            self.assertFalse(pm._push(WEB, dict(ROW)))
            self.assertEqual(self._box("new"), [mid], "an unanswered post with no record goes back, as before")
        self.assertEqual(len([ln for ln in self.logged if "could not be written" in ln]), 1, self.logged)

    def test_a_damaged_record_is_passed_over(self):
        mid = self._send()
        pm.MAILDOUBT.mkdir(parents=True, exist_ok=True)
        (pm.MAILDOUBT / GONE).write_bytes(b"1700\xff\xfe\n")
        (pm.MAILDOUBT / WEB).write_bytes(b"\xff\xfe\n../../etc\n")
        pm.MAILHELD.mkdir(parents=True, exist_ok=True)
        (pm.MAILHELD / GONE).write_bytes(b"1700\xff\xfe\n")
        for _ in range(3):
            pm._retry_pending()
        self.assertEqual(self.handed[mid], 1)
        self.assertEqual(len([ln for ln in self.logged if GONE in ln and "no message ids" in ln]), 1, self.logged)
        pm._undo_cut_claims()

    def test_one_records_fault_is_not_the_others(self):
        self._left_in_hand(GONE)
        mid, real = self._left_in_hand()[0], pm._doubt_read

        def doubt_read(sid):
            if sid == GONE:
                raise ValueError("a fault nobody thought of")
            return real(sid)
        with mock.patch.object(pm, "_doubt_read", doubt_read):
            for _ in range(3):
                pm._retry_pending()
        self.assertEqual(self.handed[mid], 1)
        self.assertEqual(len([ln for ln in self.logged if "nobody thought of" in ln]), 1, self.logged)

    def test_a_message_that_cannot_be_read_holds_up_no_other(self):
        first, second = self._left_in_hand(n=2)
        later, real = self._send("message 2"), pm._claimed_mail
        with mock.patch.object(pm, "_claimed_mail", lambda sid, mid: ("unreadable", None) if mid == first else real(sid, mid)):
            for _ in range(3):
                pm._retry_pending()
        self.assertEqual((dict(self.handed), self._record()), ({second: 1, later: 1}, [first]))
        self.assertEqual(len([ln for ln in self.logged if first in ln and "cannot be read" in ln]), 1, self.logged)
        pm._retry_pending()
        self.assertEqual((self.handed[first], self._record()), (1, []), "it waited in doubt")

    def test_a_drain_too_large_to_push_goes_back_for_the_next_drain(self):
        mid = self._send("x" * pm._PUSH_MAX_BYTES)
        pm._drain(WEB)
        self._forget()                                         # the bus is stopped before the answer
        pm._retry_pending()
        self.assertEqual((self.posted, self._box("new"), self._record()), ([], [mid], []), "no post can carry it")


class NoRoom(_World):
    """A full disk (as APFS has it: a rename needs room too, an unlink does not) loses no mail while the bus lives. What can be
    neither put back nor noted in mail-held stays in doubt; without a record, the bus itself remembers it."""

    def setUp(self):
        super().setUp()
        self.addCleanup(pm._DOUBT_UNWRITTEN.__setitem__, 0, False)

    @contextlib.contextmanager
    def _full(self, after=0, record=True):
        """No room for a rename or a new file of the mail's, once `after` messages have been moved. `record`: False when there
        was none for mail-in-doubt before that either."""
        rename, mkdir, replace, left = pm.Path.rename, pm.Path.mkdir, os.replace, [after]

        def room(path, always=False):
            if left[0] <= 0 or always:
                raise OSError(errno.ENOSPC, "No space left on device", str(path))

        def full_rename(self_, target):
            room(target)
            left[0] -= 1
            return rename(self_, target)

        def full_mkdir(self_, *a, **kw):
            if not self_.exists():
                room(self_)
            return mkdir(self_, *a, **kw)

        def full_replace(src, dst):
            room(dst, not record and pm.MAILDOUBT in pm.Path(dst).parents)
            return replace(src, dst)
        with mock.patch.object(pm.Path, "rename", full_rename), mock.patch.object(pm.Path, "mkdir", full_mkdir), \
                mock.patch.object(os, "replace", full_replace):
            yield

    def _is_kept_in_doubt(self, mids):
        self.assertEqual((self._box("cur"), self._record(), pm._IN_HAND), (mids, mids, {}))
        self.assertEqual((pm.MAILDOUBT / WEB).read_text().split(), mids, "on file")
        self.assertFalse((pm.MAILHELD / WEB).exists())

    def test_a_push_the_kernel_does_not_take(self):
        mids = sorted(self._send("message %d" % i) for i in range(2))
        self.answers = ["no"] * 3
        with self._full(after=2):
            self.assertFalse(pm._push(WEB, dict(ROW)))
            self._is_kept_in_doubt(mids)
            pm._retry_pending()                                # asked, not taken, and still no room
            self._is_kept_in_doubt(mids)
        for _ in range(2):
            pm._retry_pending()
        self.assertEqual((dict(self.handed), self._record()), (dict.fromkeys(mids, 1), []))

    def test_a_message_too_large_to_push(self):
        big, small = pm.deliver(WEB, "script", "ext:script", "x" * pm._PUSH_MAX_BYTES), self._send()
        with self._full(after=2):
            pm._push(WEB, dict(ROW))
            self.assertEqual((dict(self.handed), self._record()), ({small: 1}, [big]), "the other one landed")
        pm._retry_pending()
        self.assertEqual((self._box("new"), self._record(), dict(self.handed)), ([big], [], {small: 1}))

    def test_with_the_push_turned_off(self):
        mids = self._left_in_hand(n=2)
        with mock.patch.object(pm, "_push_disabled", lambda: True):
            with self._full():
                pm._retry_pending()
                self._is_kept_in_doubt(mids)
            pm._retry_pending()
        self.assertEqual((self._box("new"), self._record()), (mids, []))

    def test_a_client_that_left(self):
        mids = sorted(self._send("message %d" % i) for i in range(2))
        res = pm._drain(WEB)
        client = self._client()
        client._client_left = lambda sid: True
        with self._full():
            client._send_mail(WEB, res)
            self._is_kept_in_doubt(mids)
        pm._retry_pending()
        self.assertEqual((dict(self.handed), self._record()), (dict.fromkeys(mids, 1), []))

    def test_the_kernel_keeps_what_the_bus_can_neither_put_back_nor_note(self):
        mids = sorted(self._send("message %d" % i) for i in range(2))
        self.assertTrue(pm._push(WEB, dict(ROW)))
        with mock.patch.object(pm, "_wake_when_ready", lambda sid: None):
            with self._full(after=1):
                res, code = pm.restore_stranded({"id": WEB, "mids": mids})
                self.assertEqual((code, res["ok"], res["restored"], res["unknown"]), (503, False, mids[:1], mids[1:]))
            self.assertEqual(self._rows(mids[1]), ["sent", "exec"], "the kernel's own copy is still to be read")
            self.assertEqual((self._box("new"), self._box("cur")), (mids[:1], mids[1:]))
            res, code = pm.restore_stranded({"id": WEB, "mids": mids})         # the same banner stranded again, with room
            self.assertEqual((code, res["restored"], res["missing"]), (200, mids[1:], mids[:1]))
        self.assertEqual((self._box("new"), self._box("cur")), (mids, []), "one of each: no copy under another id")

    def test_a_claim_that_ends_in_a_fault_with_no_record_of_it(self):
        mids = sorted(self._send("message %d" % i) for i in range(3))

        def receipt(meta, unread=False, dmid=""):
            if dmid == mids[0]:
                raise ValueError("a fault nobody thought of")
        with mock.patch.object(pm, "_queue_read_receipt", receipt):
            with self._full(after=9, record=False), self.assertRaises(ValueError):
                pm._drain(WEB)
            self.assertEqual((self._box("new"), self._record(), pm._DOUBT_UNSAVED), (mids, [], {}), "there was room for the way back")
            with self._full(after=1, record=False):
                with self.assertRaises(ValueError):
                    pm._drain(WEB)
                self.assertEqual((self._box("cur"), self._record(), pm._IN_HAND), (mids[:1], mids[:1], {}))
                self.assertFalse((pm.MAILDOUBT / WEB).exists())
        pm._retry_pending()
        self.assertEqual((dict(self.handed), self._record(), pm._DOUBT_UNSAVED), (dict.fromkeys(mids, 1), [], {}), "the bus remembered it")

    def _known_to_the_bus_alone(self):
        """Two messages in doubt with no record of them; the session sits at a question, so nobody asks about them."""
        self._live(dict(ROW, state="permission"))
        mids = sorted(self._send("message %d" % i) for i in range(2))
        with self._full(after=2, record=False):
            pm.read_box(WEB, consume=True)
            pm._settle(WEB, mids, doubt=mids)
            pm._retry_pending()
        self.assertEqual((pm._DOUBT_UNSAVED, (pm.MAILDOUBT / WEB).exists()), ({WEB: mids}, False))
        return mids

    def test_what_only_the_bus_knows_is_written_down_by_the_next_retry_pass(self):
        mids = self._known_to_the_bus_alone()
        pm._retry_pending()
        self.assertEqual(((pm.MAILDOUBT / WEB).read_text().split(), pm._DOUBT_UNSAVED, self.posted), (mids, {}, []))
        self._live(dict(ROW))
        self._start_again()
        self.assertEqual((dict(self.handed), self._record()), (dict.fromkeys(mids, 1), []), "and a stop long after loses nothing")

    def test_what_only_the_bus_knows_is_written_down_before_it_starts_itself_anew(self):
        mids, named = self._known_to_the_bus_alone(), []
        with mock.patch.object(os, "execv", lambda *a: named.append((pm.MAILDOUBT / WEB).read_text().split())):
            with self._full(record=False):
                for _ in range(3):                             # still no room: it stays as it is, and says so once
                    pm._restart_self()
            self.assertEqual((named, len([ln for ln in self.logged if "staying on the old code" in ln])), ([], 1), self.logged)
            self.assertFalse([ln for ln in self.logged if "re-exec'ing" in ln])
            pm._restart_self()
        self.assertEqual(named, [mids])

    def test_one_record_that_can_never_be_written_is_not_said_at_every_pass(self):
        self._known_to_the_bus_alone()
        tmp = pm.MAILDOUBT / (".%s.tmp" % WEB)
        tmp.unlink()
        tmp.mkdir()                                            # in the way of the temporary file
        self.addCleanup(shutil.rmtree, pm.MAILDOUBT, True)
        for _ in range(4):
            pm._retry_pending()
            pm._take(GONE, ["1700000000.1_x.h"])               # another session's record is written meanwhile
            pm._settle(GONE, ["1700000000.1_x.h"])
        self.assertEqual(len([ln for ln in self.logged if "could not be written" in ln]), 1, self.logged)

    def test_what_the_bus_remembers_goes_into_the_file_when_it_can_and_settles_without_it(self):
        mids = sorted(self._send("message %d" % i) for i in range(2))
        with self._full(after=2, record=False):
            pm.read_box(WEB, consume=True)
            self.assertEqual((self._record(), pm._doubt_sids()), (mids, []), "in hand: nobody's to ask about")
            pm._settle(WEB, mids, doubt=mids)
            self.assertEqual((pm._doubt_sids(), (pm.MAILDOUBT / WEB).exists()), ([WEB], False))
        later = self._send("message 2")
        pm._take(WEB, [later])
        self.assertEqual(((pm.MAILDOUBT / WEB).read_text().split(), pm._DOUBT_UNSAVED), (mids + [later], {}))
        with self._full():
            pm._settle(WEB, [later])                           # the file cannot be made to say it, and nobody asks again all the same
            self.assertEqual(self._record(), mids)
        self.assertEqual((pm.MAILDOUBT / WEB).read_text().split(), mids + [later])


class HeldClaims(_World):
    """mail-held/<sid>, the note of claims that could not be put back."""

    def setUp(self):
        super().setUp()
        self.note, self.rename = pm.MAILHELD / WEB, pm.Path.rename
        self._three_read()
        p = mock.patch.object(pm, "_wake_when_ready", lambda sid: None)
        p.start()
        self.addCleanup(p.stop)

    def _three_read(self):
        self._stuck([])
        self.mids = sorted(self._send("message %d" % i) for i in range(3))
        pm.read_box(WEB, consume=True)
        pm._settle(WEB, self.mids)
        self._stuck(self.mids)

    def _stuck(self, mids):
        """These cannot leave cur/ until the next call."""
        def rename(self_, target):
            if self_.name in mids and self_.parent.name == "cur":
                raise OSError(errno.EIO, "Input/output error")
            return self.rename(self_, target)
        p = mock.patch.object(pm.Path, "rename", rename)
        p.start()
        self.addCleanup(p.stop)

    def _restore(self, *mids):
        return pm.restore_stranded({"id": WEB, "mids": list(mids)})

    def test_a_claim_noted_during_a_retry_pass_is_kept(self):
        first, second = self.mids[:2]
        self.assertEqual(self._restore(first)[0]["unknown"], [first])
        self._stuck([second])
        real, asked = pm.restore, []

        def restore(sid, mid):                                 # the pass has read the note; the kernel hands another back now
            r = real(sid, mid)
            if mid == first and not asked:
                asked.append(threading.Thread(target=self._restore, args=(second,)))
                asked[0].start()
                asked[0].join(0.3)
                self.assertTrue(asked[0].is_alive(), "it waits for the pass")
            return r
        with mock.patch.object(pm, "restore", restore):
            pm._retry_held_claims()
        asked[0].join(10)
        self.assertEqual((self.note.read_text().split(), self._box("new")), ([second], [first]))
        self._stuck([])
        pm._retry_held_claims()
        self.assertEqual((self.note.exists(), self._box("new")), (False, [first, second]))

    def test_the_note_is_whole_wherever_a_pass_is_stopped_and_untouched_when_nothing_changed(self):
        self._restore(*self.mids)
        was = self.note.stat()
        pm._retry_held_claims()
        self.assertEqual((self.note.stat().st_ino, self.note.stat().st_mtime_ns), (was.st_ino, was.st_mtime_ns))
        for n in range(20):
            self._wipe()
            self._three_read()
            self._restore(*self.mids)
            self._stuck(self.mids[1:])
            was = self.note.stat().st_ino
            KILLER.left = n
            try:
                pm._retry_held_claims()
                stopped = False
            except Stopped:
                stopped = True
            KILLER.left = None
            self.assertLessEqual(set(self._box("cur")), set(self.note.read_text().split()), "step %d" % n)
            if not stopped:
                break
        self.assertGreater(n, 4)
        self.assertNotEqual(self.note.stat().st_ino, was, "another file under the name, not the old one written over")
        self.assertEqual(self.note.read_text().split(), self.mids[1:])
        self._stuck([])
        pm._retry_held_claims()
        self.assertEqual((self._box("new"), os.listdir(pm.MAILHELD)), (self.mids, []))

    def test_what_is_in_doubt_is_not_noted_as_well(self):
        first, second = self.mids[:2]
        pm._doubt_add(WEB, [first, second])
        with pm._lock:
            pm._IN_HAND[(WEB, second)] = -1                    # another thread's, which will settle it: a note is all that would name it
        res, code = self._restore(first, second)
        self.assertEqual((code, res["unknown"], self.note.read_text().split()), (200, [first, second], [second]))
        pm._IN_HAND.clear()


class Clients(_World):
    """What the handler does around a claim. The socket of a client that has closed takes the answer without a fault, so it is
    asked whether it is still there."""

    def test_mail_is_not_claimed_for_a_client_that_is_gone(self):
        for path in ("/drain", "/inbox"):
            mid = self._send()
            srv = socketserver.TCPServer(("127.0.0.1", 0), pm.Handler)   # answers in this thread
            self.addCleanup(srv.server_close)
            with socket.create_connection(srv.server_address[:2]) as s:
                s.sendall(("GET %s?id=%s HTTP/1.1\r\nX-Romp-Token: %s\r\n\r\n" % (path, WEB, pm.SERVE_TOKEN)).encode())
            srv.handle_request()
            self.assertEqual((self._box("new"), self._box("cur")), ([mid], []), path)
            self._wipe()

    def test_a_client_that_leaves_while_the_claim_waits_for_the_lock(self):
        for path in ("/drain", "/inbox"):
            mid = self._send()
            s, t = self._asks(path)
            with pm._lock:
                t.start()
                time.sleep(0.3)                                # the handler stands at the lock
                s.close()
            t.join(10)
            self.assertEqual((self._box("new"), self._box("cur")), ([mid], []), path)
            self._wipe()

    def test_a_client_that_leaves_during_the_claim_has_its_mail_put_back(self):
        for path, name in (("/drain", "_drain"), ("/inbox", "read_box")):
            mid = self._send()
            s, t = self._asks(path)
            real = getattr(pm, name)

            def claim(*a, **k):
                out = real(*a, **k)
                s.close()
                time.sleep(0.1)                                # its end is on the way
                return out
            with mock.patch.object(pm, name, claim):
                t.start()
                t.join(10)
            self.assertEqual((self._box("new"), self._box("cur"), self._record()), ([mid], [], []), path)
            self.assertEqual(self._receipt(mid), "pending", "unread, as it is")
            pm._retry_pending()
            self.assertEqual(self.handed[mid], 1)
            self._wipe()

    def test_no_question_to_the_kernel_while_a_claim_holds_the_lock(self):
        # Mail that cannot be read is moved aside and the user told: its session's name and the notice are two questions to
        # the kernel, seconds each when it is slow, and every other claim waited for them. The client's answer goes first.
        for path in ("/drain", "/inbox"):
            bad, good, asked, real = self._send(), self._send(), [], pm.Path.read_text
            s, t = self._asks(path)

            def read_text(self_, *a, **k):
                if self_.name == bad:
                    raise PermissionError(errno.EACCES, "denied")
                return real(self_, *a, **k)

            def kernel(what):
                asked.append((what, pm._lock._is_owned(), good.encode() in s.recv(65536, socket.MSG_PEEK)))
                return "web"
            with mock.patch.object(pm.Path, "read_text", read_text), mock.patch.object(pm, "_refused_notice", kernel), \
                    mock.patch.object(pm, "_name_for_id", lambda sid, rows=None: kernel("name")):
                t.start()
                t.join(10)
            s.close()
            self.assertEqual([(owned, answered) for _, owned, answered in asked], [(False, True)] * 2, path)
            self.assertIn("mail for web: %s could not be read" % bad, asked[1][0])
            self.assertEqual(self._rows(bad), ["sent", "bounced"])
            self._wipe()

    def test_a_push_says_what_it_could_not_read_and_strands_nothing_if_that_fails(self):
        for fails in (False, True):
            bad, good, real, said = self._send(), self._send(), pm.Path.read_text, []

            def read_text(self_, *a, **k):
                if self_.name == bad:
                    raise PermissionError(errno.EACCES, "denied")
                return real(self_, *a, **k)

            def notice(text):
                said.append((text, pm._lock._is_owned()))
                if fails:
                    raise TypeError("an answer that is no object")
            with mock.patch.object(pm.Path, "read_text", read_text), mock.patch.object(pm, "_refused_notice", notice):
                pm._push(WEB, dict(ROW))
            self.assertEqual([(bad in text, owned) for text, owned in said], [(True, False)])
            self.assertEqual((self.posted[-1], self._record(), pm._IN_HAND), ([good], [], {}))
            self._wipe()

    def test_a_look_at_the_box_claims_and_puts_back_nothing(self):
        mid = self._send()
        s, t = self._asks("/inbox?peek=1")
        s.close()
        t.start()
        t.join(10)
        self.assertEqual((self._box("new"), self._rows(mid)), ([mid], ["sent"]))

    def test_a_client_that_waits_gets_its_mail(self):
        mid = self._send()
        srv = socketserver.TCPServer(("127.0.0.1", 0), pm.Handler)
        self.addCleanup(srv.server_close)
        with socket.create_connection(srv.server_address[:2]) as s:
            s.sendall(("GET /drain?id=%s HTTP/1.1\r\nX-Romp-Token: %s\r\n\r\n" % (WEB, pm.SERVE_TOKEN)).encode())
            srv.handle_request()
            got = b"".join(iter(lambda: s.recv(65536), b""))
        self.assertEqual([m["id"] for m in json.loads(got.split(b"\r\n\r\n", 1)[1])["messages"]], [mid])
        self.assertEqual(self._record(), [])


class Neighbors(_World):
    def test_a_recall_waits_for_a_claim_under_way(self):
        # On macOS an unlink and a rename of one file at the same instant can both succeed.
        mid = self._send()
        out = []
        t = threading.Thread(target=lambda: out.append(pm._recall(PEER, "", mid)))
        with pm._lock:                                         # a reader is claiming the box
            t.start()
            t.join(0.3)
            self.assertEqual((self._box("new"), out), ([mid], []), "nothing is withdrawn beside a claim")
            got = [m["id"] for m in pm.read_box(WEB, consume=True)]
        t.join(10)
        self.assertEqual((got, out), ([mid], [[]]), "the recipient has it and its sender is told so")

    def _doubted(self):
        mid = self._send()
        self.answers = ["late"]
        self.assertFalse(pm._push(WEB, dict(ROW)))
        return mid

    def test_a_reader_waits_for_the_row_of_a_message_put_back(self):
        # The rename alone lets a reader in: its exec row came first, the unexec after it, and the mail it had read was "pending" for good.
        mid = self._send()
        pm.read_box(WEB, consume=True)
        real, reader = pm._tl_append, []

        def append(name, row):
            if row.get("ev") == "unexec":
                t = threading.Thread(target=pm.read_box, args=(WEB,), kwargs={"consume": True})
                t.start(); t.join(0.3); reader.append(t)
            return real(name, row)
        with mock.patch.object(pm, "_tl_append", append):
            pm.restore(WEB, mid)
        reader[0].join(10)
        self.assertEqual(self._rows(mid), ["sent", "exec", "unexec", "exec"])

    def test_a_retry_pass_that_fails_is_said_once_and_the_next_one_runs(self):
        passes = []

        def one():
            passes.append(1)
            if len(passes) < 4:
                raise ValueError("a fault nobody thought of")
            raise Stopped()
        with mock.patch.object(pm, "_retry_pending", one), mock.patch.object(pm, "RETRY_INTERVAL", 0), self.assertRaises(Stopped):
            pm._retry_loop()
        self.assertEqual((len(passes), len([ln for ln in self.logged if "nobody thought of" in ln])), (4, 1))

    def test_the_minute_goes_with_the_last_message_in_doubt(self):
        self._left_in_hand()
        self._asked_at(1000, self.REFUSED)
        self.assertIn(WEB, pm._DOUBT_REFUSED)
        pm._settle(WEB, pm._doubt_open(WEB, take=True))       # it was answered for some other way
        pm._push(WEB, dict(ROW))
        self.assertNotIn(WEB, pm._DOUBT_REFUSED, "a doubt of tomorrow has a minute of its own")

    def test_the_minute_does_not_run_on_beside_a_message_that_cannot_be_read(self):
        unread, asked = self._left_in_hand(n=2)
        real = pm.Path.read_text

        def read_text(self_, *a, **k):
            if self_.name == unread:
                raise PermissionError(errno.EACCES, "denied")
            return real(self_, *a, **k)
        with mock.patch.object(pm.Path, "read_text", read_text):
            self._asked_at(1000, self.REFUSED)
            pm._settle(WEB, [m for m in pm._doubt_open(WEB, take=True) if m == asked])      # answered for some other way
            pm._IN_HAND.clear()
            self._asked_at(1005)
            self.assertEqual((self._record(), pm._DOUBT_REFUSED), ([unread], {}))
            later = self._send("a doubt of tomorrow")
            self._asked_at(90000, {"ok": False, "unanswered": True})
            self.assertEqual(self._asked_at(90005, self.REFUSED), [[later]])
            self.assertEqual((self._record(), self._box("new")), ([unread, later], []), "it has a minute of its own")

    def test_a_refused_ask_is_no_word_about_the_first_post(self):
        mid = self._doubted()                                  # the kernel took it; only its answer was lost
        for status in (503, 500, 404):
            self.answers = [{"ok": False, "status": status}]
            pm._retry_pending()
            self.assertEqual((self._record(), self._box("new")), ([mid], []), "still in doubt after a %d" % status)
        newer = self._send("and rebuild the notes-api index")
        pm._retry_pending()
        self.assertEqual(dict(self.handed), {mid: 1, newer: 1}, "put back, it went out again in one banner with the newer mail")

    def _asked_at(self, now, *answers):
        """One push at the monotonic time `now`; what it posted."""
        self.answers, before = list(answers), len(self.posted)
        with mock.patch.object(pm.time, "monotonic", lambda: now):
            pm._push(WEB, dict(ROW))
        return self.posted[before:]

    REFUSED = {"ok": False, "status": 500}
    UNANSWERED = {"ok": False, "unanswered": True}

    def test_a_kernel_that_refuses_for_a_minute_gets_no_more_time_for_the_rest(self):
        mids = self._left_in_hand(n=3)
        self.assertEqual(self._asked_at(1000, self.REFUSED), [[mids[0]]])
        self._asked_at(1000 + pm.DOUBT_PATIENCE - 1, self.REFUSED)
        self.assertEqual((self._record(), self._box("new")), (mids, []))
        self.assertEqual(self._asked_at(1000 + pm.DOUBT_PATIENCE, self.REFUSED), [[mids[0]]])
        self.assertEqual((self._record(), self._box("new")), ([], mids), "one clock for the session: all of it is back")

    def test_a_timeout_between_two_refusals_does_not_start_the_minute_again(self):
        for between in (self.UNANSWERED, None):
            mid = self._left_in_hand()[0]
            self._asked_at(1000, self.REFUSED)
            with mock.patch.object(pm, "_kernel_post", lambda path, body, timeout=2: between):
                with mock.patch.object(pm.time, "monotonic", lambda: 1030):
                    pm._push(WEB, dict(ROW))
            self.assertEqual(self._record(), [mid])
            self._asked_at(1000 + pm.DOUBT_PATIENCE, self.REFUSED)
            self.assertEqual((self._record(), self._box("new")), ([], [mid]))
            self._wipe()

    def test_an_answer_about_the_mail_ends_the_minute(self):
        for answer in ("take", "no", {"ok": True, "injected": False, "busy": True}):
            self._left_in_hand()
            self._asked_at(1000, self.REFUSED)
            self._asked_at(1010, answer)
            pm._settle(WEB, pm._doubt_open(WEB, take=True))
            mid = self._left_in_hand_keeping_the_clock()
            self._asked_at(1000 + pm.DOUBT_PATIENCE + 5, self.REFUSED)
            self.assertEqual(self._record(), [mid], "its own minute has only begun")
            self._wipe()

    def _left_in_hand_keeping_the_clock(self):
        clock = dict(pm._DOUBT_REFUSED)
        shutil.rmtree(pm.MAILROOT / WEB, ignore_errors=True)
        mid = self._left_in_hand()[0]
        pm._DOUBT_REFUSED.update(clock)
        return mid

    def test_the_marker_of_a_send_that_crosses_a_reader_stands(self):
        self._send()
        pm.read_box(WEB, consume=False)
        real, crossed = pm._dir_empty, []

        def dir_empty(d):
            empty = real(d)
            if empty and not crossed:                          # the reader has looked and is about to remove the marker
                crossed.append(self._send("this one crosses it"))
            return empty
        with mock.patch.object(pm, "_dir_empty", dir_empty):
            self._drain()
        self.assertEqual(self._box("new"), crossed)
        self.assertTrue((pm.MAILPENDING / WEB).exists(), "without it no retry pass looks at the box")
        pm._retry_pending()
        self.assertEqual(self.handed[crossed[0]], 1)

    def test_the_row_after_one_a_full_disk_cut_short_is_kept(self):
        self._send()
        log = pm.TLDIR / "messages.jsonl"
        with open(log, "a") as f:
            f.write('{"t": 1, "ev": "sent", "id": "cut')
        mid = self._send()
        self.assertEqual(self._rows(mid), ["sent"])
        self.assertEqual(self._receipt(mid), "pending")
        self.assertTrue(log.read_text().endswith("}\n"))
        self.assertNotIn("\n\n", log.read_text())

    def test_retry_by_hand_leaves_the_mail_to_a_bus_that_is_up(self):
        for up, passes in ((True, 0), (False, 1)):
            out = io.StringIO()
            with mock.patch.object(pm, "ping", lambda: up), mock.patch.object(pm, "_retry_pending") as retry, contextlib.redirect_stdout(out):
                self.assertEqual(pm.main(["retry"]), 0)
            self.assertEqual((retry.call_count, "nothing done" in out.getvalue()), (passes, up))

    def test_a_recall_whose_row_does_not_fit_gets_it_at_the_next_start(self):
        mid = self._send()
        with mock.patch.object(pm, "_tl_append", lambda fname, obj: False):
            self.assertEqual([r["id"] for r in pm._recall(PEER, "", mid)], [mid])
        self._start_again()
        self.assertEqual((self._receipt(mid), self._box("tmp"), self.handed[mid]), ("recalled", [], 0))


class TheStart(_World):
    """serve(): what the last bus had in hand is sorted once the port is this bus's, and before it serves."""

    def _serve(self, bind=None):
        """serve() with everything around the port stubbed; the state when it begins to serve, or None."""
        world, seen = self, []

        class Server:
            server_address = ("127.0.0.1", 1)

            def __init__(self, *a):
                world.assertEqual(world._box("new"), [], "nothing is undone before the port is this bus's: another may be at work")
                if bind:
                    raise bind

            def serve_forever(self):
                seen.append((world._box("new"), world._box("cur"), world._record()))
        quiet = {n: mock.DEFAULT for n in ("_monitor", "_retry_loop", "_seed_peers_from_kernel", "_write_port_record", "_remove_port_record")}
        with mock.patch.object(pm, "_LoopbackServer", Server), mock.patch.object(pm, "_fixed_port_refusal", lambda: None), \
                mock.patch.multiple(pm, **quiet):
            self.assertEqual(pm.serve(), 0)
        return seen[0] if seen else None

    def _cut_before_its_row(self):
        mid = self._left_in_hand()[0]
        log = pm.TLDIR / "messages.jsonl"
        log.write_text("".join(ln for ln in log.read_text().splitlines(True) if '"exec"' not in ln))
        return mid

    def test_a_cut_claim_is_undone_after_the_bind_and_before_the_first_request(self):
        mid = self._cut_before_its_row()
        self.assertEqual(self._serve(), ([mid], [], []))
        self.assertTrue((pm.MAILPENDING / WEB).exists())

    def test_a_bus_that_does_not_get_the_port_undoes_nothing(self):
        mid = self._cut_before_its_row()
        self.assertIsNone(self._serve(bind=OSError(errno.EADDRINUSE, "in use")))
        self.assertEqual((self._box("cur"), self._record()), ([mid], [mid]), "it is in the live bus's hands")

    def test_a_fault_in_it_does_not_keep_the_bus_from_serving(self):
        with mock.patch.object(pm, "_undo_cut_claims", side_effect=ValueError("a fault nobody thought of")):
            self.assertIsNotNone(self._serve())
        self.assertEqual(len([ln for ln in self.logged if "nobody thought of" in ln]), 1)

    def test_a_bounced_message_is_not_asked_about(self):
        mid = self._left_in_hand()[0]
        pm._tl_append("messages.jsonl", {"t": 1, "ev": "bounced", "id": mid, "why": "too large"})
        self._start_again()
        self.assertEqual((self._record(), self.posted, self._box("cur")), ([], [], [mid]))

    def test_names_of_what_is_not_in_cur_are_dropped(self):
        cut, away = self._cut_before_its_row(), "1700000001.1_2.TESTHOST"
        pm._doubt_add(WEB, [away])
        pm._undo_cut_claims()
        self.assertEqual((self._record(), self._box("new")), ([], [cut]), "the one put back and the one that is nowhere")


class SessionsThatAreGone(_World):
    """Mail that was being handed over to a session no kernel question reaches: its sender is told what is known, once the
    orphan grace is over, and the record goes."""

    def setUp(self):
        super().setUp()
        self._live({"id": PEER, "name": "api", "state": "working"})   # not idle: the note's own push leaves it in new/
        p = mock.patch.object(pm, "_push", lambda sid, agent: False)
        p.start()
        self.addCleanup(p.stop)

    def _sweep(self, age):
        pm._DOUBT_GONE[GONE] = time.monotonic() - age              # since when no sweep has seen the session
        pm._sweep_orphans()

    def _notes(self):
        return [m["body"] for m in pm.read_box(PEER, consume=False)]

    def tearDown(self):
        shutil.rmtree(pm.MAILROOT / PEER, ignore_errors=True)
        super().tearDown()

    def test_the_sender_is_told_what_is_known_and_the_record_goes(self):
        mid = self._left_in_hand(GONE)[0]
        self._sweep(pm.ORPHAN_GRACE - 30)
        self.assertEqual((self._record(GONE), self._notes()), ([mid], []), "it may come back")
        self._sweep(pm.ORPHAN_GRACE + 1)
        self.assertEqual(self._record(GONE), [])
        self.assertFalse((pm.MAILDOUBT / GONE).exists(), "no pass asks for the listing on its account any more")
        (note,) = self._notes()
        self.assertIn(pm.WHY_CUT_AND_GONE, note)
        self.assertIn("ended while the message was being handed over; it may not have been read", note)
        self.assertIn("message 0", note)
        self.assertEqual(self._rows(mid), ["sent", "exec", "unexec", "bounced"])
        self.assertEqual(pm._sent_receipts(PEER)[0]["bouncedWhy"], pm.WHY_CUT_AND_GONE)
        pm._sweep_orphans()
        self.assertEqual(len(self._notes()), 1, "once")

    def test_a_session_missed_for_a_moment_keeps_its_mail_however_old_the_record(self):
        mid = self._left_in_hand(GONE)[0]                      # it sits at a question, so nobody asked the kernel about it
        os.utime(pm.MAILDOUBT / GONE, (time.time() - 9 * pm.ORPHAN_GRACE,) * 2)
        there, clock = {"id": GONE, "name": "tests", "state": "permission"}, [1000.0]
        with mock.patch.object(pm.time, "monotonic", lambda: clock[0]):
            for listed, after in ((True, 30), (False, 30), (True, 30), (False, pm.ORPHAN_GRACE - 1), (True, 30), (False, 30), (False, pm.ORPHAN_GRACE - 1)):
                self._live(*([there] if listed else []), {"id": PEER, "name": "api", "state": "working"})
                clock[0] += after
                pm._sweep_orphans()
                self.assertEqual((self._record(GONE), self._notes()), ([mid], []), (listed, clock))
            clock[0] += 1
            pm._sweep_orphans()
        self.assertEqual((self._record(GONE), len(self._notes())), ([], 1), "gone for the whole of the grace, at last")

    def test_a_session_on_another_host_is_not_said_to_have_ended(self):
        self._left_in_hand(GONE)
        pm.HEARTBEATS[GONE] = ("tests", time.time())
        self._sweep(pm.ORPHAN_GRACE + 1)
        (note,) = self._notes()
        self.assertIn("your message to 'tests': " + pm.WHY_CUT_AND_AFAR, note)
        self.assertNotIn("ended", note)
        self.assertEqual(self._record(GONE), [])

    def test_a_live_session_and_a_silent_kernel_are_left_alone(self):
        mid = self._left_in_hand(GONE)[0]
        self._live({"id": GONE, "name": "tests", "state": "permission"})
        self._sweep(pm.ORPHAN_GRACE + 1)
        self._live()                                           # what an unanswered listing reads as
        self._sweep(pm.ORPHAN_GRACE + 1)
        self.assertEqual((self._record(GONE), self._rows(mid)), ([mid], ["sent", "exec"]))

    def test_a_note_that_cannot_be_recorded_is_tried_again(self):
        mid = self._left_in_hand(GONE)[0]
        with mock.patch.object(pm, "deliver", side_effect=pm.DeliveryNotRecorded("full disk")):
            self._sweep(pm.ORPHAN_GRACE + 1)
        self.assertEqual((self._record(GONE), self._rows(mid), pm._IN_HAND), ([mid], ["sent", "exec"], {}))
        self._sweep(pm.ORPHAN_GRACE + 1)
        self.assertEqual((self._record(GONE), len(self._notes())), ([], 1))

    def test_one_sessions_fault_ends_its_own_turn_and_no_other(self):
        others = ["%d%s" % (i, GONE[1:]) for i in (6, 7)]
        self.addCleanup(lambda: [pm._DOUBT_GONE.pop(sid, None) for sid in others])
        mids = [self._left_in_hand(sid)[0] for sid in (GONE, *others)]
        for sid in others:
            pm._DOUBT_GONE[sid] = time.monotonic() - pm.ORPHAN_GRACE - 1
        real, box = pm._name_for_id, pm._sweep_box

        def name_for_id(sid, rows=None):
            if sid == others[0]:
                raise OSError(errno.EACCES, "not this one")
            return real(sid, rows=rows)

        def sweep_box(b, *a):
            if b.name == GONE:
                raise OSError(errno.EACCES, "nor this box")
            return box(b, *a)
        with mock.patch.object(pm, "_name_for_id", name_for_id), mock.patch.object(pm, "_sweep_box", sweep_box):
            for _ in range(3):
                self._sweep(pm.ORPHAN_GRACE + 1)
        self.assertEqual([self._record(sid) for sid in (GONE, *others)], [[], [mids[1]], []])
        self.assertEqual(len(self._notes()), 2)
        for text, times in (("could not be given up: [Errno 13] not this one", 1), ("could not finish with %s: [Errno 13] nor this box" % GONE, 1)):
            self.assertEqual(len([ln for ln in self.logged if text in ln]), times, self.logged)
        real_list = pm.Path.iterdir

        def iterdir(self_):
            if self_ == pm.MAILROOT:
                raise OSError(errno.EIO, "no mailbox can be listed")
            return real_list(self_)
        with mock.patch.object(pm.Path, "iterdir", iterdir), self.assertRaises(OSError):
            self._sweep(pm.ORPHAN_GRACE + 1)
        self.assertEqual((self._record(others[0]), len(self._notes())), ([], 3), "as soon as it works again, whatever becomes of the first half")

    @contextlib.contextmanager
    def _no_note_to(self, *sids, why=(errno.ENOSPC, "No space left on device")):
        """No file can be made in these mailboxes; everything else goes."""
        real = pm.Path.write_text

        def write_text(self_, text, *a, **k):
            if self_.parent.name == "tmp" and self_.parent.parent.name in sids:
                self_.touch()
                raise OSError(*why, str(self_))
            return real(self_, text, *a, **k)
        with mock.patch.object(pm.Path, "write_text", write_text):
            yield

    def _unread_and_old(self, n, frm=PEER):
        mids = sorted(pm.deliver(GONE, "api", frm, "unread %d" % i, kind="question") for i in range(n))
        for mid in mids:
            os.utime(pm.MAILROOT / GONE / "new" / mid, (time.time() - pm.ORPHAN_GRACE - 9,) * 2)
        return mids

    def test_unread_mail_whose_sender_cannot_be_told_is_kept(self):
        # On a full disk a note finds no room, a row still does and an unlink needs none: the mail was destroyed, and its sender never heard.
        mids = self._unread_and_old(3)
        with self._no_note_to(PEER):
            for _ in range(4):
                pm._sweep_orphans()
        self.assertEqual((self._box("new", GONE), [self._rows(m) for m in mids], self._notes()), (mids, [["sent"]] * 3, []))
        self.assertEqual([ln for ln in self.logged if "bounce to" in ln], ["bounce to api failed: [Errno 28] No space left on device; the mail stays for the next sweep"])
        self.assertEqual(self._box("tmp", PEER), [], "nothing of a failed write stays, or every sweep would leave more")
        pm._sweep_orphans()
        self.assertEqual((self._box("new", GONE), len(self._notes()), [self._rows(m) for m in mids]), ([], 3, [["sent", "bounced"]] * 3))

    def test_a_sender_who_was_told_is_not_told_again_when_the_rest_of_the_bounce_fails(self):
        (mid,), append, unlink = self._unread_and_old(1), pm._tl_append, pm.Path.unlink
        with mock.patch.object(pm, "_tl_append", lambda name, row: row["ev"] != "bounced" and append(name, row)):
            for _ in range(3):
                pm._sweep_orphans()
        self.assertEqual((self._box("new", GONE), len(self._notes()), self._rows(mid)), ([mid], 1, ["sent"]))

        def pinned(self_, missing_ok=False):
            if self_.name == mid:
                raise PermissionError(errno.EPERM, "Operation not permitted", str(self_))
            return unlink(self_, missing_ok=missing_ok)
        with mock.patch.object(pm.Path, "unlink", pinned):
            for _ in range(3):
                pm._sweep_orphans()
        self.assertEqual((self._box("new", GONE), len(self._notes()), self._rows(mid)), ([mid], 1, ["sent", "bounced"]))
        self.assertEqual(len([ln for ln in self.logged if "could not be removed: [Errno 1] Operation not permitted" in ln]), 1, self.logged)
        pm._sweep_orphans()
        self.assertEqual((self._box("new", GONE), len(self._notes()), self._rows(mid), pm._GIVEN_UP), ([], 1, ["sent", "bounced"], set()))
        cut = self._left_in_hand(GONE)[0]                      # the same for mail in doubt
        with mock.patch.object(pm, "_tl_append", lambda name, row: row["ev"] != "bounced" and append(name, row)):
            for _ in range(3):
                self._sweep(pm.ORPHAN_GRACE + 1)
        self.assertEqual((self._record(GONE), len(self._notes())), ([cut], 2))
        self._sweep(pm.ORPHAN_GRACE + 1)
        self.assertEqual((self._record(GONE), len(self._notes()), pm._GIVEN_UP), ([], 2, set()))

    def test_one_senders_fault_is_not_the_next_senders(self):
        self._live({"id": PEER, "name": "api", "state": "working"}, {"id": WEB, "name": "web", "state": "working"})
        mids = [pm.deliver(GONE, "x", frm, "message %d" % i, kind="question") for i, frm in enumerate((PEER, WEB, PEER, WEB))]
        pm.read_box(GONE, consume=True)
        self._forget()
        with self._no_note_to(PEER, why=(errno.EACCES, "Permission denied")):
            for _ in range(5):
                self._sweep(pm.ORPHAN_GRACE + 1)
        self.assertEqual(sorted(self._record(GONE)), sorted(mids[::2]))
        self.assertEqual((len(self._notes()), len(pm.read_box(WEB, consume=False))), (0, 2))
        self.assertEqual([ln for ln in self.logged if "given up" in ln],
                         ["mail in doubt for %s, which is gone, could not be given up: [Errno 13] Permission denied" % GONE], "once, though every try names another file")
        self._sweep(pm.ORPHAN_GRACE + 1)
        self.assertEqual((self._record(GONE), len(self._notes())), ([], 2))

    def test_mail_from_another_host_no_longer_reads_read_there(self):
        self.addCleanup(shutil.rmtree, pm.READBOX, True)
        mid = pm.deliver(GONE, "far", "8e602cb7-0f51-4de3-b60c-a72d38b5e468", "hello", from_host="box2", relay_mid="px-1", relay_via="box2")
        pm.read_box(GONE, consume=True)
        self._forget()
        receipt = lambda: json.loads((pm.READBOX / "box2" / "px-1.json").read_text())
        self.assertEqual((receipt()["dmid"], receipt().get("unread")), (mid, None))
        self._sweep(pm.ORPHAN_GRACE + 1)
        self.assertEqual((receipt()["mid"], receipt().get("unread"), self._record(GONE)), ("px-1", True, []))

    def test_mail_parked_for_a_revival_waits_for_it(self):
        mid = pm.deliver(GONE, "api", PEER, "for when you are back", park=True)
        pm.read_box(GONE, consume=True)
        self._forget()
        self._sweep(pm.ORPHAN_GRACE + 1)
        self.assertEqual((self._record(GONE), self._notes()), ([mid], []))


class OneRowAtATime(_World):
    def test_no_row_is_looked_at_while_it_is_written(self):
        """A row half written looks like one a full disk cut, and the next would begin with an empty line."""
        within, most, real = [], [], json.dumps

        def slow(obj, *a, **k):                      # between the look at the end and the write
            within.append(1)
            most.append(len(within))
            time.sleep(0.01)
            within.pop()
            return real(obj, *a, **k)
        with mock.patch.object(pm.json, "dumps", slow):
            ts = [threading.Thread(target=pm._tl_append, args=("messages.jsonl", {"ev": "exec", "id": "m%d" % i})) for i in range(8)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(10)
        self.assertEqual(max(most), 1)
        rows = (pm.TLDIR / "messages.jsonl").read_text().split("\n")
        self.assertEqual((sorted(json.loads(r)["id"] for r in rows[:-1]), rows[-1]), (["m%d" % i for i in range(8)], ""))


class ARealBus(unittest.TestCase):
    """The program itself: a drain whose client reads nothing, retry passes beside it, kill -9, and a start over the rest."""

    def test_a_killed_drain_reaches_the_session_once(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        took, rows = collections.Counter(), [dict(ROW, state="permission"), {"id": PEER, "name": "api", "state": "idle"}]

        class Kernel(BaseHTTPRequestHandler):
            def _say(self, obj):
                data = json.dumps(obj).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._say(rows if self.path.startswith("/sessions") else {"ok": True})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                took.update(MARKER.findall(body.get("text", "")))
                self._say({"ok": True, "injected": True})

            def log_message(self, *a):
                pass
        kernel = ThreadingHTTPServer(("127.0.0.1", 0), Kernel)
        threading.Thread(target=kernel.serve_forever, daemon=True).start()
        self.addCleanup(kernel.server_close)
        self.addCleanup(kernel.shutdown)
        with socket.create_server(("127.0.0.1", 0)) as s:
            port = s.getsockname()[1]
        env = {k: v for k, v in os.environ.items() if not k.startswith(("ROMP_", "CLAUDE", "CODEX"))}
        env.update(HOME=root, XDG_STATE_HOME=os.path.join(root, "state"), ROMP_POSTAL_PORT=str(port), ROMP_POSTAL_HERMETIC="1",
                   ROMP_KERNEL_PORT=str(kernel.server_address[1]), ROMP_SERVE_TOKEN="synthetic-token", ROMP_POSTAL_RETRY="1",
                   no_proxy="*", PYTHONDONTWRITEBYTECODE="1")
        doubt = os.path.join(root, "state", "romp", "postal", "mail-in-doubt", WEB)

        def ask(method, path, body=None):
            data = json.dumps(body).encode() if body is not None else b""
            s = socket.create_connection(("127.0.0.1", port), timeout=20)
            s.sendall(("%s %s HTTP/1.1\r\nX-Romp-Token: synthetic-token\r\nContent-Length: %d\r\n\r\n" % (method, path, len(data))).encode() + data)
            return s

        def start():
            bus = subprocess.Popen([sys.executable, os.path.join(BIN, "romp-postal-service"), "serve"], env=env,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self.addCleanup(bus.wait)
            self.addCleanup(bus.kill)
            self._until(lambda: self._up(port), "the bus is up")
            return bus
        bus = start()
        for i in range(8):                                     # more than the two sockets hold, so the answer stands half written
            with ask("POST", "/send", {"to": "web", "from": "api", "from_id": PEER, "kind": "question", "body": "%d" % i * 850000}) as s:
                self.assertIn(b" 200 ", s.recv(65536))
        with ask("GET", "/drain?id=" + WEB):
            self._until(lambda: os.path.exists(doubt), "the mail is claimed")
            rows[0]["state"] = "idle"
            time.sleep(2.5)                                    # two retry passes
            self.assertTrue(os.path.exists(doubt), "the answer stands")
            self.assertEqual(dict(took), {}, "nothing is posted beside the answer that carries it")
            bus.send_signal(signal.SIGKILL)
            bus.wait()
        start()
        self._until(lambda: len(took) == 8 and not os.path.exists(doubt), "all eight reach the session")
        time.sleep(1.2)
        self.assertEqual(set(took.values()), {1})

    @staticmethod
    def _up(port):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return True
        except OSError:
            return False

    def _until(self, fn, what):
        end = time.time() + 20
        while not fn():
            self.assertLess(time.time(), end, "timed out: " + what)
            time.sleep(0.05)


if __name__ == "__main__":
    unittest.main()

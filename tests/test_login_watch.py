#!/usr/bin/env python3
"""Logins only the user can renew (kernel/login_watch.py, `romp watch-login`, 2027-01-01): when the shared ssh connection ends the user
hears it once, a session refused by the host since then waits by name on its tab, and each of them is told once when it is back."""
import datetime
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

from romp_load import load_source

HERE = os.path.dirname(os.path.realpath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin")
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()
os.environ.pop("ROMP_STATE_DIR", None)
os.environ["ROMP_KERNEL_NO_OPEN"] = "1"
os.environ.setdefault("ROMP_SERVE_TOKEN", "testtok")
load_source("romp_event_model", os.path.join(BIN, "romp-event-model"))
load_source("romp_judge", os.path.join(BIN, "romp-judge"))
km = load_source("romp_kernel_login", os.path.join(BIN, "romp-kernel"))
lw = km.lgw
HOST, NAME, SOCK = "gate", "login.gate.example.org", "/home/u/.ssh/cm-u@login.gate.example.org:22"
GONE = "Control socket connect(%s): No such file or directory" % SOCK
NO = "u@%s: Permission denied (publickey,keyboard-interactive)." % NAME
A, B, C = ("%s1111111-2222-3333-4444-555555555555" % x for x in "abc")
T0 = int(time.time()) - 9000   # a file is written after every time told here, as a transcript is after its records


def iso(t):
    return datetime.datetime.fromtimestamp(t, datetime.timezone.utc).isoformat().replace("+00:00", "Z")


def claude(t, text):
    return {"type": "user", "timestamp": iso(t), "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x", "content": text}]}}


def codex(t, text):
    return {"type": "response_item", "timestamp": iso(t), "payload": {"type": "function_call_output", "call_id": "x", "output": text}}


class Ssh:
    """ssh as the module asks it: the config it prints, and whether the shared connection stands."""

    def __init__(self):
        self.pid, self.asked, self.sock, self.broken = 7, [], SOCK, None

    def __call__(self, argv, **kw):
        self.asked.append(argv)
        r = types.SimpleNamespace(returncode=0, stdout="", stderr="")
        if argv[1] == "-G":
            r.stdout = "user u\nhostname %s\ncontrolmaster auto\n%s" % (NAME, "controlpath %s\n" % self.sock if self.sock else "")
        elif self.broken == "hang":
            raise subprocess.TimeoutExpired(argv, 5)
        elif self.broken:
            r.returncode, r.stderr = 255, self.broken
        elif self.pid:
            r.stderr = "Master running (pid=%d)\r\n" % self.pid
        else:
            r.returncode, r.stderr = 255, GONE + "\n"
        return r


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(self.dir), True)
        self.ssh, self.now, self.told, self.alerts, self.redraws, self.takes = Ssh(), T0, [], [], 0, True
        self.paths = {s: str(self.dir / (s + ".jsonl")) for s in (A, B)}
        for s in self.paths:
            self.write(s, {"type": "user", "timestamp": iso(T0 - 50), "message": {"content": "hello"}})
        self.w = self.make()

    def make(self):
        return lw.LoginWatch(self.dir / "login-watch.json", run=self.ssh)

    def write(self, sid, *recs, tail=""):
        with open(self.paths[sid], "a") as f:
            f.write("".join(json.dumps(r) + "\n" for r in recs) + tail)

    def tell(self, sid, text):
        self.told.append((sid, text)) if self.takes else None
        return self.takes

    def drawn(self):
        self.redraws += 1

    def tick(self, dt=15):
        self.now += dt
        self.w.tick(self.now, lambda: dict(self.paths), self.tell, self.alerts.append, self.drawn)

    def waiting(self):
        return [s for s in (A, B, C) if self.w.waits(s)]


class Watch(Base):
    def setUp(self):
        super().setUp()
        self.assertIsNone(self.w.add(HOST)[1])
        self.tick()

    def test_a_login_that_ends_is_said_once_and_who_it_stops_is_told_once_when_it_is_back(self):
        self.assertEqual((self.alerts, self.told, self.waiting()), ([], [], []))
        self.ssh.pid = None
        self.tick()
        self.assertEqual((self.alerts, self.waiting()), ([HOST], []))            # nobody has needed it yet
        self.write(A, claude(self.now + 1, GONE + "\n" + NO))
        self.write(B, claude(self.now + 1, "all quiet"))
        drew = self.redraws
        self.tick()
        self.tick()
        self.assertEqual((self.alerts, self.waiting(), self.told), ([HOST], [A], []))
        self.assertEqual(self.redraws, drew + 1)                                 # once, for the one who began to wait
        self.assertEqual(self.w.listing(), [{"host": HOST, "up": False, "since": T0 + 30, "waiting": [A]}])
        self.ssh.pid = 8
        self.tick()
        self.assertEqual(([s for s, _ in self.told], self.waiting()), ([A], []))
        self.assertIn("gate", self.told[0][1])
        self.tick()
        self.tick()
        self.assertEqual((len(self.told), self.alerts), (1, [HOST]))

    def test_a_codex_session_waits_as_well(self):
        self.ssh.pid = None
        self.write(B, codex(self.now + 1, "Exit code: 255\n" + NO))
        self.tick()
        self.assertEqual(self.waiting(), [B])

    def test_a_refusal_just_before_the_end_was_seen_counts_and_one_of_an_earlier_end_does_not(self):
        self.write(A, claude(self.now - 3600, NO))                               # an old one, before the login was last seen standing
        self.write(B, claude(self.now + 2, NO))                                  # …and one before this pass found it ended
        self.ssh.pid = None
        self.tick()
        self.assertEqual(self.waiting(), [B])

    def test_talk_of_the_host_is_no_refusal(self):
        self.ssh.pid = None
        say = {"type": "assistant", "timestamp": iso(self.now + 1), "message": {"content": [{"type": "text", "text": NO}]}}
        typed = {"type": "user", "timestamp": iso(self.now + 1), "message": {"content": NO}}
        self.write(A, say, typed, claude(self.now + 1, "ssh gate\nPermission denied (publickey)."),      # two lines, no one of them both
                   claude(self.now + 1, "u@elsewhere.org: Permission denied (publickey)."), claude(self.now + 1, "%s is up" % NAME))
        self.tick()
        self.assertEqual(self.waiting(), [])

    def test_a_line_still_being_written_is_read_on_the_next_pass(self):
        self.ssh.pid = None
        self.tick()
        line = json.dumps(claude(self.now + 1, NO))
        self.write(A, tail=line[:40])
        self.tick()
        self.assertEqual(self.waiting(), [])
        self.write(A, tail=line[40:] + "\n")
        self.tick()
        self.assertEqual(self.waiting(), [A])

    def test_a_long_transcript_is_read_from_its_newest_end(self):
        self.ssh.pid = None
        with mock.patch.object(lw, "READ_MAX", 4000):
            self.write(A, *[claude(self.now + 1, "x" * 100) for _ in range(200)], claude(self.now + 2, NO))
            self.tick()
            self.assertEqual(self.waiting(), [A])

    def test_it_ended_and_came_back_between_two_passes(self):
        self.write(A, claude(self.now + 2, NO))
        self.ssh.pid = 99
        self.tick()
        self.assertEqual(([s for s, _ in self.told], self.alerts, self.waiting()), ([A], [], []))

    def test_a_check_that_says_nothing_changes_nothing(self):
        for word in ("hang", "ssh: something else went wrong"):
            self.ssh.broken = word
            self.tick()
            self.assertEqual((self.alerts, self.w.listing()[0]["up"]), ([], True))

    def test_a_restart_neither_repeats_the_notice_nor_forgets_who_waits(self):
        self.ssh.pid = None
        self.write(A, claude(self.now + 1, NO))
        self.tick()
        self.w = self.make()
        self.assertEqual(self.waiting(), [A])
        self.tick()
        self.assertEqual((self.alerts, self.waiting()), ([HOST], [A]))
        self.w = self.make()
        self.ssh.pid = 5
        self.tick()
        self.assertEqual([s for s, _ in self.told], [A])

    def test_an_end_while_romp_was_down_is_said_and_read(self):
        self.ssh.pid = None
        self.write(A, claude(self.now + 100, NO))
        self.w = self.make()
        self.tick(3000)
        self.assertEqual((self.alerts, self.waiting()), ([HOST], [A]))

    def test_a_message_not_taken_is_tried_again_and_an_end_before_it_is_taken_puts_it_back(self):
        self.ssh.pid = None
        self.write(A, claude(self.now + 1, NO))
        self.tick()
        self.ssh.pid, self.takes = 8, False
        self.tick()
        self.assertEqual((self.told, self.waiting()), ([], []))
        self.ssh.pid = None
        self.tick()
        self.assertEqual((self.waiting(), self.alerts), ([A], [HOST, HOST]))
        self.ssh.pid, self.takes = 9, True
        self.tick()
        self.tick()
        self.assertEqual([s for s, _ in self.told], [A])

    def test_a_message_never_taken_is_given_up_after_an_hour(self):
        self.ssh.pid = None
        self.write(A, claude(self.now + 1, NO))
        self.tick()
        self.ssh.pid, self.takes = 8, False
        self.tick()
        with mock.patch.object(sys, "stderr"):
            self.tick(lw.TELL_S + 60)
        self.takes = True
        self.tick()
        self.assertEqual(self.told, [])

    def test_a_closed_session_waits_no_more(self):
        self.ssh.pid = None
        self.write(A, claude(self.now + 1, NO))
        self.tick()
        del self.paths[A]
        self.tick()
        self.assertEqual(self.waiting(), [])

    def test_while_it_stands_no_transcript_is_opened(self):
        with mock.patch.object(lw, "failed_at", side_effect=AssertionError("read")):
            self.tick()
            self.tick()


class Naming(Base):
    def test_only_a_host_whose_connection_is_shared_can_be_watched(self):
        self.ssh.sock = None
        self.assertIn("ControlMaster", self.w.add(HOST)[1])
        for bad in ("-oProxyCommand=x", "", "a b", "x;y"):
            asked = len(self.ssh.asked)
            self.assertIn("not an ssh host name", self.w.add(bad)[1])
            self.assertEqual(len(self.ssh.asked), asked)                         # never handed to ssh
        self.assertEqual(self.w.listing(), [])

    def test_one_found_ended_when_first_named_is_no_news(self):
        self.ssh.pid = None
        self.w.add(HOST)
        self.tick()
        self.assertEqual((self.alerts, self.w.listing()[0]["up"]), ([], False))
        self.write(A, claude(self.now + 1, NO))
        self.tick()
        self.assertEqual(self.waiting(), [A])

    def test_named_twice_is_one_and_off_is_off(self):
        self.w.add(HOST)
        self.w.add(HOST)
        self.assertEqual(len(self.make().rows), 1)
        self.assertTrue(self.w.drop(HOST))
        self.assertFalse(self.w.drop(HOST))
        self.assertEqual(self.make().rows, [])

    def test_a_state_file_that_cannot_be_read_is_said(self):
        (self.dir / "login-watch.json").write_text("{")
        with mock.patch.object(sys, "stderr") as err:
            self.assertEqual(self.make().rows, [])
        self.assertIn("login-watch.json", "".join(c.args[0] for c in err.write.call_args_list))


class InTheKernel(Base):
    def setUp(self):
        super().setUp()
        p = mock.patch.object(km, "_logins", lambda: self.w)
        p.start()
        self.addCleanup(p.stop)
        self.w.add(HOST)
        self.tick()
        self.ssh.pid = None
        self.write(A, claude(self.now + 1, NO))
        self.tick()

    def chip(self, sid, tm=None, turns=()):
        return km._session_chip(sid, self.paths[sid], {"turns": list(turns)}, tm or {"state": "waiting", "since": T0}, self.now)

    def test_the_tab_says_it_and_a_session_at_work_says_it_works(self):
        self.assertEqual((self.chip(A), self.chip(B)), ("needsLogin", "ready"))
        with mock.patch.object(km, "_session_awaiting", lambda *a, **k: {"why": "a command"}):
            self.assertEqual((self.chip(A), self.chip(B)), ("needsLogin", "awaitingBg"))      # on the user before what it dispatched
        with mock.patch.object(km, "_session_working", lambda *a: True):
            self.assertEqual(self.chip(A), "working")
        self.assertEqual(self.chip(A, {"state": "permission"}), "needsInput")
        self.ssh.pid = 9
        self.tick()
        self.assertEqual(self.chip(A), "ready")

    def test_the_notice_obeys_the_bell_and_names_the_host(self):
        for on, n in ((True, 1), (False, 0)):
            with mock.patch.object(km, "_notify_all_on", lambda: on), mock.patch.object(km, "_system_notify") as desk, mock.patch.object(km, "_push_notify") as phone:
                km._login_alert(HOST)
                self.assertEqual((desk.call_count, phone.call_count), (n, n))
                if on:
                    self.assertEqual(desk.call_args.args[0], "Romp needs you: log in to gate")
                    self.assertEqual(phone.call_args.args[2], "")                # of no one session

    def test_the_message_goes_by_a_watchs_door_with_its_marks(self):
        with mock.patch.object(km, "_pr_watch_deliver", return_value=True) as door:
            self.assertTrue(km._login_tell(A, lw.back_text(HOST, 7300)))
        sid, text = door.call_args.args
        self.assertEqual(sid, A)
        self.assertTrue(text.startswith("[romp] The login to gate is back"))
        self.assertIn("2 h 01 min ago", text)
        self.assertTrue(text.endswith("<!-- romp-injected --><!-- romp-system --><!-- romp-tag: watch -->"))
        self.assertIn("romp-gist: ", text)

    def test_the_pass_asks_nothing_while_no_login_is_watched(self):
        self.w.drop(HOST)
        asked = len(self.ssh.asked)
        with mock.patch.object(km, "_live_map", side_effect=AssertionError("read")):
            km._login_tick(self.now + 15)
        self.assertEqual(len(self.ssh.asked), asked)


if __name__ == "__main__":
    unittest.main()

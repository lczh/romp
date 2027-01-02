#!/usr/bin/env python3
"""Logins only the user can renew (kernel/login_watch.py, `romp watch-login`, 2027-01-01): when the shared ssh connection ends the user
hears it once, a session refused by the host since then waits by name on its tab, and each of them is told once when it is back."""
import datetime
import json
import os
import pathlib
import random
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


def claude(t, text, call="x"):
    """A command's output as a transcript holds it."""
    return {"type": "user", "timestamp": iso(t), "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": call, "content": text}]}}


def runs(t, command, call="x"):
    return {"type": "assistant", "timestamp": iso(t), "message": {"role": "assistant", "content": [{"type": "tool_use", "id": call, "name": "Bash", "input": {"command": command}}]}}


def asks(t, text, **over):
    return {"type": "user", "timestamp": iso(t), "message": {"role": "user", "content": text}, **over}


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
        self.paths, self.forked = {s: str(self.dir / (s + ".jsonl")) for s in (A, B)}, {}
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
        self.w.tick(self.now, lambda: {s: (p, self.forked.get(s, 0)) for s, p in self.paths.items()}, self.tell, self.alerts.append, self.drawn)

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

    def test_a_refusal_just_before_the_end_was_seen_counts_and_one_of_an_earlier_end_does_not(self):
        self.write(A, claude(self.now - 3600, NO))                               # an old one, before the login was last seen standing
        self.write(B, claude(self.now + 2, NO))                                  # …and one before this pass found it ended
        self.ssh.pid = None
        self.tick()
        self.assertEqual(self.waiting(), [B])

    def heard(self, *recs):
        """Is the session waiting after these?"""
        self.write(A, *recs)
        self.tick()
        return self.waiting() == [A]

    def test_every_way_ssh_says_it_counts(self):
        for say in (GONE, NO, "ssh: connect to host %s port 22: Operation timed out" % NAME, "ssh: connect to host gate port 22: Network is unreachable",
                    "ssh: Could not resolve hostname %s: nodename nor servname provided, or not known" % NAME, "Timeout, server %s not responding." % NAME,
                    "Connection to %s closed by remote host." % NAME, "checking the queue\n  %s\nlost connection" % NO):
            self.setUp()
            self.ssh.pid = None
            self.assertTrue(self.heard(claude(self.now + 1, say)), say)

    def test_an_address_alone_counts_in_the_output_of_a_command_that_names_the_host(self):
        for say in ("kex_exchange_identification: read: Connection reset by peer\nConnection reset by 10.0.0.9 port 22", "Connection closed by 10.0.0.9 port 22",
                    "Connection to 10.0.0.9 port 22 timed out", "Received disconnect from 10.0.0.9 port 22:2: Too many authentication failures"):
            for command, counts in (("ssh gate squeue", True), ("rsync -a x u@%s:y" % NAME, True), ("ssh gateway squeue", False), ("git push", False)):
                self.setUp()
                self.ssh.pid = None
                self.assertEqual(self.heard(runs(self.now + 1, command), claude(self.now + 2, say)), counts, (command, say))
        self.setUp()                                                            # …also when the answer lands on a later pass
        self.ssh.pid = None
        self.assertFalse(self.heard(runs(self.now + 1, "ssh gate squeue")))
        self.assertTrue(self.heard(claude(self.now + 1, "Connection closed by 10.0.0.9 port 22")))

    def test_a_command_begun_while_the_login_stood_and_one_in_the_background_count_too(self):
        self.write(A, runs(self.now + 1, "until ssh gate test -f done; do sleep 30; done"))
        self.tick()
        self.tick()
        self.ssh.pid = None
        self.assertTrue(self.heard(claude(self.now + 1, "Connection reset by 10.0.0.9 port 22")))
        self.setUp()
        self.ssh.pid = None
        out = {"type": "assistant", "timestamp": iso(self.now + 2), "message": {"content": [{"type": "tool_use", "id": "y", "name": "TaskOutput", "input": {"task_id": "b1a"}}]}}
        self.assertFalse(self.heard(runs(self.now + 1, "ssh gate squeue"), claude(self.now + 1, "Command running in background with ID: b1a. Output is being written to: /tmp/x")))
        self.assertTrue(self.heard(out, claude(self.now + 3, "Connection closed by 10.0.0.9 port 22", call="y")))

    def test_talk_of_the_host_and_another_hosts_fault_are_no_refusal(self):
        self.ssh.pid = None
        said = {"type": "assistant", "timestamp": iso(self.now + 1), "message": {"content": [{"type": "text", "text": NO}]}}
        for rec in (said, asks(self.now + 1, NO), *(claude(self.now + 1, x + NO) for x in ("run.log:12:", "12:", "logs/a.out-", '"', "> ")), claude(self.now + 1, "    12\t%s" % NO), claude(self.now + 1, "2026-12-20 03:11 %s" % NO), claude(self.now + 1, "%s is up" % NAME),
                    claude(self.now + 1, "note: gate says Permission denied (publickey) when the login has ended"), claude(self.now + 1, "u@elsewhere.org: Permission denied (publickey)."),
                    claude(self.now + 1, "git@irongate.com: Permission denied (publickey)."), claude(self.now + 1, "ssh: connect to host gateway.org port 22: Connection refused")):
            self.assertFalse(self.heard(rec), rec)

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

    def test_a_message_never_taken_is_given_up_after_as_many_tries(self):
        self.ssh.pid = None
        self.write(A, claude(self.now + 1, NO))
        self.tick()
        self.ssh.pid, self.takes = 8, False
        with mock.patch.object(sys, "stderr") as err, mock.patch.object(lw, "TELL_TRIES", 5):
            for _ in range(4):
                self.tick(9000)                                                  # not by the clock: the Mac may have slept
            self.assertEqual(err.write.call_count, 0)
            self.tick()
            self.assertEqual(err.write.call_count, 1)
        self.takes = True
        self.tick()
        self.assertEqual(self.told, [])

    def test_while_it_stands_no_transcript_is_opened(self):
        with mock.patch.object(lw, "read_on", side_effect=AssertionError("read")):
            self.tick()
            self.tick()

    def test_the_word_goes_when_the_session_takes_up_something_else_and_it_is_still_told(self):
        self.ssh.pid = None
        self.assertTrue(self.heard(claude(self.now + 1, NO)))
        self.assertTrue(self.heard(asks(self.now + 1, "<task-notification>done</task-notification>"), asks(self.now + 1, "x", isMeta=True), asks(self.now + 2, "[Request interrupted by user]"),
                                   asks(self.now + 2, "[SYSTEM NOTIFICATION - NOT USER INPUT]\n<task-notification>x</task-notification>"), asks(self.now + 2, "done", origin={"kind": "task-notification"}),
                                   asks(self.now + 2, "A peer session sent a message: hello"), asks(self.now + 2, "hello", origin={"kind": "peer"}), asks(self.now + 2, "[Image: source: /x.png]"),
                                   asks(self.now + 2, "<command-name>/compact</command-name>"), asks(self.now + 2, "a summary", isCompactSummary=True)))
        drew = self.redraws
        self.assertFalse(self.heard(asks(self.now + 1, "leave the cluster, rename the variable")))
        self.assertEqual((self.redraws, self.w.listing()[0]["waiting"]), (drew + 1, [A]))
        self.assertTrue(self.heard(claude(self.now + 1, NO)))                    # refused again: stopped again
        self.assertFalse(self.heard(asks(self.now + 1, [{"type": "text", "text": "never mind"}])))
        for opens in (asks(self.now + 2, "a letter <!-- romp-msg-id: m1 -->", isMeta=True), asks(self.now + 2, "time to look", origin={"kind": "task-notification", "subkind": "scheduled-trigger"})):
            self.assertTrue(self.heard(claude(self.now + 1, NO)))
            self.assertFalse(self.heard(dict(opens, timestamp=iso(self.now + 1))), opens)
        self.ssh.pid = 9
        self.tick()
        self.assertEqual([x for x, _ in self.told], [A])

    def test_a_cleared_session_waits_no_more_and_one_that_only_moved_waits_on(self):
        self.ssh.pid = None
        self.write(A, claude(self.now + 1, NO))
        self.write(B, claude(self.now + 1, NO))
        self.tick()
        for sid in (A, B):
            old, self.paths[sid] = self.paths[sid], str(self.dir / (sid + ".new.jsonl"))
            if sid == B:
                shutil.copy(old, self.paths[sid])
            else:
                self.write(sid, asks(self.now - 9, "hello"))
        self.tick()
        self.assertEqual(self.waiting(), [B])

    def test_a_fork_does_not_wait_for_what_its_parent_was_refused(self):
        self.ssh.pid = None
        self.write(A, claude(self.now + 1, NO))
        shutil.copy(self.paths[A], self.paths[B])
        self.forked[B] = self.now + 5
        self.tick()
        self.assertEqual(self.waiting(), [A])

    def test_output_that_lands_after_the_return_is_told_then_and_once(self):
        self.ssh.pid = None
        self.write(B, claude(self.now + 1, NO))
        self.tick()
        self.ssh.pid = 9
        self.tick()
        self.assertEqual([x for x, _ in self.told], [B])
        self.write(A, claude(self.now + 1, NO))                                  # its command was refused before the return and ran on
        self.write(B, claude(self.now + 1, NO))                                  # …and this one has been told
        self.tick()
        self.assertEqual(([x for x, _ in self.told], self.waiting()), ([B, A], []))
        self.w = self.make()
        self.tick()
        self.tick(lw.LATE_S + 60)
        self.write(A, claude(self.now + 1, NO))                                  # long after: no word of a login that stands
        self.tick()
        self.assertEqual(len(self.told), 2)

    def test_what_landed_while_romp_was_off_for_the_rest_of_the_window_is_still_told(self):
        self.ssh.pid = None
        self.write(B, claude(self.now + 1, NO))
        self.tick()
        self.ssh.pid = 9
        self.tick()
        self.write(A, claude(self.now + 300, NO))
        self.w = self.make()
        self.tick(lw.LATE_S + 300)
        self.assertEqual([x for x, _ in self.told], [B, A])
        self.tick()
        self.assertEqual(len(self.told), 2)

    def test_a_second_answer_of_one_who_was_told_is_no_news_after_a_restart_and_a_second_end(self):
        self.ssh.pid = None
        self.write(A, claude(self.now + 1, NO))
        self.tick()
        self.ssh.pid = 9
        self.tick()
        self.write(A, claude(self.now + 20, NO, call="z"))
        self.tick(30)
        self.w, self.ssh.pid = self.make(), None
        self.tick()
        self.assertEqual(self.waiting(), [])
        self.ssh.pid = 10
        self.tick()
        self.assertEqual(len(self.told), 1)

    def test_taken_off_and_named_again_while_it_has_ended_who_waits_is_found_again(self):
        self.ssh.pid = None
        self.write(A, claude(self.now + 1, NO))
        self.tick()
        self.w.drop(HOST)
        self.assertEqual(self.waiting(), [])
        self.w.add(HOST)
        self.tick()
        self.assertEqual(self.waiting(), [A])

    def test_the_word_does_not_outlive_ssh_s_answers(self):
        self.ssh.pid = None
        self.write(A, claude(self.now + 1, NO))
        self.tick()
        self.ssh.broken = "ssh: no such option"
        with mock.patch.object(sys, "stderr"):
            self.tick(300)
            self.assertEqual(self.waiting(), [A])
            drew = self.redraws
            self.tick(600)
            self.assertEqual((self.waiting(), self.redraws), ([], drew + 1))
            self.w = self.make()
            self.tick(600)
            self.tick(700)
            self.assertEqual(self.waiting(), [])
        self.ssh.broken, self.ssh.pid = None, 9
        self.tick()
        self.assertEqual([x for x, _ in self.told], [A], "…and it is told all the same")

    def test_one_put_back_by_a_second_end_is_put_back_as_it_was(self):
        self.ssh.pid = None
        self.write(A, claude(self.now + 1, NO))
        self.write(A, asks(self.now + 2, "something else"))
        self.tick()
        self.ssh.pid, self.takes = 9, False
        self.tick()
        self.w, self.ssh.pid = self.make(), None
        self.tick()
        self.assertEqual((self.waiting(), self.w.listing()[0]["waiting"]), ([], [A]))

    def test_a_restart_does_not_take_what_an_old_end_refused_for_news(self):
        self.ssh.pid = None
        self.write(A, claude(self.now + 1, NO))
        self.tick()
        self.ssh.pid = 9
        for _ in range(4):
            self.tick(lw.LATE_S)
        self.w, self.ssh.pid = self.make(), None                                 # the Mac restarted: romp and the connection end together
        self.tick()
        self.assertEqual((self.waiting(), len(self.told)), ([], 1))

    def test_a_session_missing_from_a_list_keeps_its_wait(self):
        self.ssh.pid = None
        self.write(A, claude(self.now + 1, NO))
        self.tick()
        gone = self.paths.pop(A)
        self.tick()
        self.paths[A] = gone
        self.tick()
        self.ssh.pid = 9
        self.tick()
        self.assertEqual([x for x, _ in self.told], [A])

    def test_one_record_or_one_session_that_fails_stops_no_other(self):
        self.ssh.pid = None
        real = lw.read_on
        def some(path, *a):
            if path == self.paths[A]:
                raise TypeError("odd")
            return real(path, *a)
        self.write(A, {"type": "user", "timestamp": iso(self.now + 1), "message": NAME}, [NAME], claude(self.now + 1, NO))
        self.write(B, claude(self.now + 1, NO))
        with mock.patch.object(lw, "read_on", some), mock.patch.object(sys, "stderr") as err:
            self.tick()
            self.tick()
            self.assertEqual(self.waiting(), [B])
            self.assertEqual(sum("could not be read" in c.args[0] for c in err.write.call_args_list), 1)                       # said once
        self.w = self.make()
        self.tick()
        self.assertEqual(self.waiting(), [A, B])                                 # the odd records themselves are passed over
        boom = mock.Mock(side_effect=[RuntimeError("x"), True, True, True])
        self.ssh.pid = 9
        with mock.patch.object(self, "tell", boom), mock.patch.object(sys, "stderr"):
            self.tick()
            self.tick()
        self.assertEqual(boom.call_count, 3)                                     # the first again, the other not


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

    def test_one_named_when_it_has_ended_counts_who_was_stopped_since(self):
        self.ssh.pid = None
        self.write(A, claude(self.now - 20, NO))
        self.write(B, claude(self.now - lw.LOOKBACK_S - 600, NO))
        self.w.add(HOST)
        self.tick()
        self.assertEqual(self.waiting(), [A])

    def test_a_second_name_for_the_same_connection_is_refused(self):
        self.w.add(HOST)
        self.assertIn("same connection as gate", self.w.add("gate2")[1])
        self.w.drop(HOST)
        self.assertIsNone(self.w.add("gate2")[1])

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

    def test_a_state_file_of_an_odd_shape_takes_nothing_down(self):
        odd = [1, None, "x", {}, {"host": "-o"}, {"host": HOST, "up": False, "waiting": ["a"], "tell": "b", "told": 3, "floor": "x", "since": [1]},
               {"host": "b", "up": "yes", "waiting": {A: None, B: {"t": "x"}, C: {"t": 5}}, "tell": {A: 4, B: {"t": 1}}},
               {"host": "c", "up": True, "waiting": {C: {"t": 5}}}]
        for rows in (odd, {"host": HOST}, 7, None):
            (self.dir / "login-watch.json").write_text(json.dumps(rows))
            w = self.make()
            self.assertEqual([w.waits(s) for s in (A, B, C)], [None] * 3)
            self.assertEqual(len(w.listing()), 3 if rows is odd else 0)
        (self.dir / "login-watch.json").write_text(json.dumps(odd))
        self.w = self.make()
        with mock.patch.object(sys, "stderr") as err:
            self.tick()                                                          # …and its passes run
        self.assertEqual(([r["up"] for r in self.w.listing()], err.write.call_count), ([True] * 3, 0))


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

    def test_a_nudge_is_held_while_it_waits(self):
        s = {"sid": A, "path": self.paths[A]}
        self.assertEqual(km._auto_nudge_session(s, self.now, {}, {}, {}), "needs-login")
        self.assertNotEqual(km._auto_nudge_session(dict(s, sid=B), self.now, {}, {}, {}), "needs-login")

    def test_a_comment_thread_is_read_and_a_fork_from_its_own_moment(self):
        with mock.patch.object(km, "_live_map", lambda: {A: {}}), mock.patch.object(km.Sessions, "thread_live", staticmethod(lambda parents=None: {B: {"threadOf": A}})), \
                mock.patch.object(km, "_sessions", lambda now: [{"sid": A, "path": "/a"}, {"sid": C, "path": "/c"}]), mock.patch.object(km, "_path_of", lambda sid: "/thread"), \
                mock.patch.object(km, "_thread_reg", lambda sid: {"forkedFrom": {"t": 55}} if sid == B else {}):
            self.assertEqual(km._login_sessions(), {A: ("/a", 0), B: ("/thread", 55)})
            with mock.patch.object(km, "_thread_reg", lambda sid: {"forkOf": A, "forkedFrom": {"t": 55}} if sid == B else {}):
                self.assertEqual(km._login_sessions(), {A: ("/a", 0)})           # one not written to yet still has its parent's transcript

    def test_the_notice_obeys_the_bells_and_names_the_host(self):
        own = lambda sid: sid == B
        for master, flag, n in ((True, None, 1), (False, None, 0), (False, own, 1)):
            with mock.patch.object(km, "_notify_all_on", lambda: master), mock.patch.object(km, "_live_map", lambda: {A: {}, B: {}}), \
                    mock.patch.object(km, "_notify_session_effective", flag or (lambda sid: master)), mock.patch.object(km, "_system_notify") as desk, mock.patch.object(km, "_push_notify") as phone:
                km._login_alert(HOST)
                self.assertEqual((desk.call_count, phone.call_count), (n, n))
                if n:
                    self.assertEqual(desk.call_args.args[0], "Romp needs you: log in to gate")
                    self.assertEqual(phone.call_args.args[2], "")                # of no one session
                    self.assertEqual(phone.call_args.kwargs["kind"], "login:gate")

    def test_the_message_goes_by_a_watchs_door_with_its_marks(self):
        with mock.patch.object(km, "_pr_watch_deliver", return_value=True) as door:
            self.assertTrue(km._login_tell(A, lw.back_text(HOST, 7300)))
        sid, text = door.call_args.args
        self.assertEqual(sid, A)
        self.assertTrue(text.startswith("[romp] The login to gate is back"))
        self.assertIn("2 h 01 min ago", text)
        self.assertTrue(text.endswith("<!-- romp-injected --><!-- romp-system --><!-- romp-tag: watch -->"))
        self.assertIn("romp-gist: ", text)

    def test_no_fault_of_the_watch_reaches_a_tab(self):
        with mock.patch.object(km, "_logins", side_effect=ValueError("x")):
            self.assertEqual(self.chip(A), "ready")

    def test_the_pass_asks_nothing_while_no_login_is_watched(self):
        self.w.drop(HOST)
        asked = len(self.ssh.asked)
        with mock.patch.object(km, "_live_map", side_effect=AssertionError("read")):
            km._login_tick(self.now + 15)
        self.assertEqual(len(self.ssh.asked), asked)


class Orders(unittest.TestCase):
    """Ends, returns, refusals, late answers, restarts and messages not taken, in random order, against what should come of them (written by
    an independent reviewer of the first cut, who found with it the answers that land after a return)."""

    def one(self, r):
        d = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, str(d), True)
        ssh, t, sids = Ssh(), float(T0), (A, B, C)
        paths, log, told, alerts, falls, late = {s: str(d / s) for s in sids}, [], [], [], 0, []
        refused, takes, pid, owed = {s: [] for s in sids}, [True], 100, {}
        def write(s, rec):
            with open(paths[s], "a") as f:
                f.write(json.dumps(rec) + "\n")
        for s in sids:
            write(s, asks(t - 50, "hello"))
        def tell(s, text):
            if takes[0]:
                told.append((s, t))
            return takes[0]
        def tick():
            w.tick(t, lambda: {s: (p, 0) for s, p in paths.items()}, tell, alerts.append, lambda: None)
        w = lw.LoginWatch(d / "s.json", run=ssh)
        w.add(HOST)
        tick()
        for _ in range(60):
            t += r.randint(1, 15)
            e, s = r.random(), r.choice(sids)
            if e < .12:
                if ssh.pid:
                    ssh.pid, falls = None, falls + 1
                else:
                    pid += 1
                    ssh.pid = pid
                log.append((t, "back" if ssh.pid else "ends"))
            elif e < .4 and not ssh.pid:
                if r.random() < .3:
                    late.append((t + r.randint(5, 200), s))
                else:
                    write(s, claude(t, NO))
                    refused[s].append(t)
                log.append((t, "refused", s[0]))
            elif e < .45:
                takes[0] = not takes[0]
            elif e < .5:
                w = lw.LoginWatch(d / "s.json", run=ssh)
                log.append((t, "restart"))
            elif e < .55:
                write(s, asks(t, "something else"))
            for x in [x for x in late if x[0] <= t]:
                late.remove(x)
                write(x[1], claude(t, NO))
                refused[x[1]].append(t)
            if r.random() < .6:
                tick()
                log.append((t, "pass"))
        for x in late:
            write(x[1], claude(t, NO))
            refused[x[1]].append(t)
        takes[0], ssh.pid = True, ssh.pid or 999
        for _ in range(4):
            t += 15
            tick()
        for s in sids:
            heard = [x for n, x in told if n == s]
            if refused[s]:
                self.assertTrue(heard and heard[-1] >= refused[s][-1] - lw.LATE_S, ("never told", s[0], refused[s], heard, log))
            else:
                self.assertEqual(heard, [], ("told for nothing", s[0], log))
            self.assertLessEqual(len(heard), len([1 for x in log if x[1] == "back"]) + 1, ("told twice", s[0], heard, log))
        self.assertLessEqual(len(alerts), falls, log)
        t += lw.LATE_S + 60
        n = len(told)
        for _ in range(3):
            t += 400
            w = lw.LoginWatch(d / "s.json", run=ssh)
            tick()
        ssh.pid = None
        tick()
        self.assertEqual((w.listing()[0]["waiting"], len(told)), ([], n), ("old news", log))

    def test_random_orders(self):
        seed = int(os.environ.get("ROMP_FUZZ_SEED", "3"))
        for i in range(int(os.environ.get("ROMP_FUZZ_ROUNDS", "150"))):
            with self.subTest(seed=seed, run=i):
                self.one(random.Random(seed * 100000 + i))


if __name__ == "__main__":
    unittest.main()

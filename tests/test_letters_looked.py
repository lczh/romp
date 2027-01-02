#!/usr/bin/env python3
"""A letter marked read that is in no conversation goes back to unread, once (kernel.py _letters_tick, 2027-01-01). Synthetic only."""
import io
import json
import os
import tempfile
import threading
import time
import types
import unittest
from contextlib import redirect_stderr
from pathlib import Path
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
km = load_source("romp_kernel_letters", os.path.join(BIN, "romp-kernel"))
sb = load_source("romp_sdk_backend_letters", os.path.join(os.path.dirname(HERE), "kernel", "sdk_backend.py"))
A, B = "11111111-2222-3333-4444-555555555555", "99999999-2222-3333-4444-555555555555"
T = int(time.time())
SAID = "<!-- romp-msg-id: %s -->"


class Letters(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.log = km.jd.STATE / "timeline" / "messages.jsonl"
        self.log.parent.mkdir(parents=True, exist_ok=True)
        self.log.write_text("")
        (km.jd.STATE / "letters-looked.json").unlink(missing_ok=True)
        self.live = {A: {"state": "waiting", "backend": "sdk"}, B: {"state": "waiting", "backend": "sdk"}}
        self.back, self.holds, self.problems = [], True, []
        self.be = object.__new__(sb.SdkBackend)                # the backend's own answer (busy), over sessions at rest
        self.be.sessions = {x: types.SimpleNamespace(inflight=0, _pending=[], _untaken=None, _lock=threading.Lock(), _connected=threading.Event()) for x in (A, B)}
        [x._connected.set() for x in self.be.sessions.values()]
        km._letters_missed.clear()
        for name, fake in (("_live_map", lambda: self.live), ("_path_of", lambda sid: str(self.dir / (sid + ".jsonl"))), ("_bus_restore_mail", self.restore), ("_sdk_problem", self.problems.append), ("_name_of", lambda sid: "web")):
            p = mock.patch.object(km, name, fake)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(km.Sessions, "backend_for", lambda sid: self.be)
        p.start()
        self.addCleanup(p.stop)
        for s in (A, B):
            self.say(s, "hello")

    def restore(self, sid, mids):
        if self.holds is None:
            raise OSError("no mail server")
        self.back.append((sid, *mids))
        return set(mids) if self.holds else set()

    def say(self, sid, text, name=None):
        with open(self.dir / (name or sid + ".jsonl"), "a") as f:
            f.write(json.dumps({"type": "user", "message": {"content": text}}) + "\n")

    def mail(self, *rows):
        with open(self.log, "a") as f:
            f.write("".join(json.dumps(r) + "\n" for r in rows))

    def letter(self, mid, sid=A, t=T):
        self.mail({"t": t, "ev": "sent", "id": mid, "to_id": sid}, {"t": t, "ev": "exec", "id": mid})

    def look(self, later=km.LETTERS_LOOK_S + 60, twice=True):
        """A look, and the second one a minute later for what the first did not find."""
        km._letters_next[0] = 0.0
        with redirect_stderr(io.StringIO()) as err:
            km._letters_tick(T + later)
            if twice:
                km._letters_tick(T + later + km.LETTERS_AGAIN_S)
        return err.getvalue()

    def test_one_that_is_in_no_conversation_goes_back_to_unread_once_and_is_said(self):
        self.letter("m1")
        self.letter("m2")
        self.say(A, "Hello.\n" + SAID % "m1")
        self.assertIn("m2 was marked read by web", self.look())
        self.assertEqual((self.back, len(self.problems)), ([(A, "m2")], 1))
        self.look(3000)
        self.assertEqual(len(self.back), 1)
        self.mail({"t": T + 2000, "ev": "unexec", "id": "m2"}, {"t": T + 3000, "ev": "exec", "id": "m2"})       # read again, and again not there
        self.assertIn("put back once", self.look(5000))
        self.assertEqual(len(self.back), 1, "twice would be a loop")

    def test_one_missing_at_a_single_look_is_not_called_lost(self):
        self.letter("m1")
        self.assertEqual((self.look(twice=False), self.back), ("", []))
        self.say(A, SAID % "m1")                                    # its turn was between two others
        km._letters_tick(T + 2000)
        self.assertEqual(self.back, [])
        self.letter("m2")
        self.look(3000, twice=False)
        self.be.sessions[A].inflight = 1
        km._letters_tick(T + 3060)
        self.assertEqual(self.back, [], "at work by the second")

    def test_one_just_read_is_left_until_it_is_ten_minutes_old(self):
        self.letter("m1")
        self.look(km.LETTERS_LOOK_S - 5)
        self.assertEqual(self.back, [])
        self.look(km.LETTERS_LOOK_S + 5)
        self.assertEqual(self.back, [(A, "m1")])

    def test_a_letter_still_on_its_way_is_not_taken_for_lost(self):
        """Whatever its live row says: the row of a session whose queue is held, and of one not connected to yet, reads `waiting`."""
        letter = "From: manager\n" + SAID % "m1"
        ways = {"a turn is open": {"inflight": 1}, "in romp's queue, which is held": {"_pending": [letter]}, "the CLI holds it": {"_untaken": {"text": letter}}, "not begun to connect": None,
                "connecting, the host's count of open turns not heard": {"_connected": threading.Event()}}
        for why, state in ways.items():
            with self.subTest(why):
                self.setUp()
                self.letter("m1")
                rest = self.be.sessions[A]
                if state is None:
                    del self.be.sessions[A]
                else:
                    self.be.sessions[A] = types.SimpleNamespace(**{**vars(rest), **state})
                self.look()
                self.look(4000)
                self.assertEqual(self.back, [])
                self.be.sessions[A] = rest
                self.look(8000)
                self.assertEqual(self.back, [(A, "m1")])

    def test_one_an_agent_read_or_in_an_output_kept_beside_the_transcript_is_there(self):
        for i, where in enumerate(("subagents/agent-a1.jsonl", "subagents/workflows/wf_1/agent-a2.jsonl", "tool-results/b1.txt")):
            self.letter("m%d" % i)
            f = self.dir / A / where
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("a letter\n" + SAID % ("m%d" % i))
        self.look()
        self.assertEqual(self.back, [])

    def test_one_never_at_rest_is_given_up_after_a_day_and_said_and_one_that_is_gone_silently(self):
        self.letter("m1")
        self.letter("m2", B)
        self.be.sessions[A].inflight = 1
        del self.live[B]
        self.look()
        said = self.look(km.LETTERS_KEEP_S + 60)
        self.assertIn("could not be looked for", said)
        self.assertEqual(len(self.problems), 1)
        self.assertNotIn("m2", said)
        self.be.sessions[A].inflight = 0
        self.look(km.LETTERS_KEEP_S + 2000)
        self.assertEqual(self.back, [])

    def test_a_cleared_or_moved_conversation_still_holds_its_letters(self):
        self.letter("m1", t=T - 30)
        self.say(A, SAID % "m1", name="an-earlier-one.jsonl")
        self.look()
        self.assertEqual(self.back, [])

    def test_another_session_naming_the_letter_does_not_hide_its_loss(self):
        self.letter("m1")
        self.say(B, "Where is letter m1? It was marked read.")
        self.look()
        self.assertEqual(self.back, [(A, "m1")])

    def test_one_taken_back_or_unread_again_is_nobodys_loss_and_codex_is_left_alone(self):
        for i, ev in enumerate(("unexec", "bounced", "recall")):
            self.letter("m%d" % i)
            self.mail({"t": T + 5, "ev": ev, "id": "m%d" % i})
        self.live[B]["backend"] = "codex"
        self.letter("m9", B)
        self.look()
        self.assertEqual(self.back, [])

    def test_when_the_mail_server_does_not_answer_it_is_tried_at_the_next_look(self):
        self.letter("m1")
        self.holds = None
        self.assertIn("could not be put back", self.look())
        self.holds = False
        self.assertIn("no longer has it", self.look(3000))

    def test_an_unreadable_transcript_is_no_loss_and_an_odd_note_is_a_first_look(self):
        self.letter("m1")
        (self.dir / (A + ".jsonl")).unlink()
        self.look()
        self.assertEqual(self.back, [])
        self.say(A, "hello")
        self.look(3000)
        self.assertEqual(self.back, [(A, "m1")], "it is looked for again once it can be read")
        for odd in ("{", "[]", '{"t": 1}', '{"t": "x", "waiting": {}, "putBack": {}}', '{"t": 1, "waiting": {"m": 3}, "putBack": {}}'):
            (km.jd.STATE / "letters-looked.json").write_text(odd)
            self.look()

    def test_the_log_is_read_from_its_end_and_an_old_letter_is_not_looked_for(self):
        self.mail(*({"t": T - 9 * 86400 + i, "ev": "sent", "id": "old%d" % i, "to_id": A, "body": "x" * 400} for i in range(3000)))
        self.letter("m0", t=T - 7200)
        self.letter("m1")
        self.look()
        self.assertEqual(self.back, [(A, "m1")])
        self.assertEqual([r["id"] for r in km._tail_rows(self.log, T - 8000)], ["m0", "m0", "m1", "m1"])
        self.assertEqual(len(km._tail_rows(self.log, 0)), 3004)
        self.assertEqual(km._tail_rows(self.dir / "none", 0), [])

    def test_the_logins_thread_looks(self):
        once = mock.Mock(is_set=mock.Mock(side_effect=[False, True]))
        with mock.patch.object(km, "_LOOPS_STOP", once), mock.patch.object(km, "_login_tick"), mock.patch.object(km, "_letters_tick") as looked:
            km._login_loop()
        self.assertEqual(looked.call_count, 1)

    def test_it_looks_every_ten_minutes_and_no_more(self):
        km._letters_next[0] = 0.0
        with mock.patch.object(km, "_tail_rows", return_value=[]) as rows:
            for s in (0, 15, 30, km.LETTERS_LOOK_S - 1, km.LETTERS_LOOK_S + 1):
                km._letters_tick(T + s)
        self.assertEqual(rows.call_count, 2)


if __name__ == "__main__":
    unittest.main()

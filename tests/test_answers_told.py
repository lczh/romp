#!/usr/bin/env python3
"""A session whose question the user answered in another session is told so once (kernel.py _answers_tick, 2027-01-01): judge.py closes its card
and leaves a file; the jobs pass delivers it before any status check, and the card's check record starts afresh. Synthetic only."""
import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stderr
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
km = load_source("romp_kernel_told", os.path.join(BIN, "romp-kernel"))
jd = km.jd
A, B = "11111111-2222-3333-4444-555555555555", "99999999-2222-3333-4444-555555555555"


def news(n, top=A + ":g1"):
    return {"top": top, "question": "May tests run step %d?" % n, "where": "tests", "what": "the user said yes to step %d." % n}


class Told(unittest.TestCase):
    def setUp(self):
        self.mails, self.takes, self.alive = [], True, {A, B}
        km._answers_gone.clear()
        p = mock.patch.object(km, "_pr_watch_deliver", self.deliver)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(lambda: [f.unlink() for f in km._answers_owed()])
        with km._NUDGE_LOCK:
            km._write_auto_nudge({"enabled": True, "nudged": {A + ":g1": {"count": 1, "lastTurnId": "t"}, B + ":g1": {"count": 1, "lastTurnId": "t"}}})

    def deliver(self, sid, text):
        self.mails.append((sid, text)) if self.takes else None
        return self.takes

    def tick(self, later=0, on=True):
        km._answers_tick(time.time() + later, on, self.alive)

    def records(self):
        return sorted(km._auto_nudge_data()["nudged"])

    def test_it_is_told_once_in_one_message_and_the_check_starts_afresh(self):
        jd._answers_write(A, [news(1)])
        jd._answers_write(A, [news(2), news(3)])
        self.tick()
        self.tick()
        [(sid, text)] = self.mails
        self.assertEqual(sid, A)
        self.assertTrue(text.startswith("[romp] The user has answered 3 questions of yours in another session."))
        for n in (1, 2, 3):
            self.assertIn('You had asked: "May tests run step %d?" The user answered in the tests session: the user said yes to step %d.\n' % (n, n), text)
        self.assertIn("get the user's exact words from that session before you act", text)
        self.assertIn("romp-gist: ", text)
        self.assertTrue(text.endswith("<!-- romp-injected --><!-- romp-system --><!-- romp-tag: watch -->"))
        self.assertEqual((km._answers_owed(), self.records()), ([], [B + ":g1"]))

    def test_one_not_taken_waits_a_day_and_holds_the_status_check(self):
        jd._answers_write(A, [news(1)])
        self.takes = False
        self.tick()
        s = {"sid": A, "path": "/nowhere"}
        self.assertEqual(km._auto_nudge_session(s, 0, {}, {}, {}), "answer-owed")
        self.assertNotEqual(km._auto_nudge_session(dict(s, sid=B), 0, {}, {}, {}), "answer-owed")
        self.assertEqual(len(km._answers_owed()), 1)
        with redirect_stderr(io.StringIO()) as err:
            self.tick(km.ANSWERED_KEEP_S + 60)
        self.assertEqual(km._answers_owed(), [])
        self.assertIn("was not told", err.getvalue())

    def test_one_who_is_not_there_is_not_asked_and_each_word_has_its_own_day(self):
        jd._answers_write(A, [news(1)])
        os.utime(km._answers_owed()[0], (time.time() - km.ANSWERED_KEEP_S - 60,) * 2)
        jd._answers_write(A, [news(2)])
        self.alive = {B}
        with redirect_stderr(io.StringIO()):
            self.tick()
        self.assertEqual((self.mails, len(km._answers_owed())), ([], 1))
        self.alive = {A, B}
        self.tick()
        self.assertEqual(len(self.mails), 1)
        self.assertIn("step 2", self.mails[0][1])

    def test_one_the_user_stopped_is_told_after_their_next_word(self):
        jd._answers_write(A, [news(1)])
        with mock.patch.object(km, "_path_of", lambda sid: "/t"), mock.patch.object(jd, "parsed_session", lambda *a, **k: {"turns": [1]}):
            with mock.patch.object(km, "_interrupt_suppresses_nudge", lambda turns, sid, **k: sid == A):
                self.tick()
                self.assertEqual((self.mails, len(km._answers_owed())), ([], 1))
            with mock.patch.object(km, "_interrupt_suppresses_nudge", lambda *a, **k: False):
                self.tick()
        self.assertEqual(len(self.mails), 1)

    def test_a_file_that_cannot_be_removed_is_not_sent_again(self):
        jd._answers_write(A, [news(1)])
        jd._answers_write(B, [news(1, B + ":g1")])
        with mock.patch.object(type(jd.answered_dir()), "unlink", side_effect=PermissionError("no")), redirect_stderr(io.StringIO()) as err:
            for _ in range(4):
                self.tick()
        self.assertEqual(sorted(x for x, _ in self.mails), [A, B])
        self.assertLessEqual(err.getvalue().count("could not be removed"), 2)
        self.tick()
        self.assertEqual((km._answers_owed(), km._answers_gone, len(self.mails)), ([], set(), 2))

    def test_with_follow_ups_off_nothing_is_sent_and_nothing_waits(self):
        jd._answers_write(A, [news(1)])
        self.tick(on=False)
        self.assertEqual((self.mails, km._answers_owed()), ([], []))

    def test_a_file_that_does_not_read_is_dropped_and_stops_no_other(self):
        jd.answered_dir().mkdir(parents=True, exist_ok=True)
        for i, bad in enumerate(("{", "[]", '{"sid": 1}', '{"sid": "%s", "news": 7}' % B, '{"sid": "%s", "news": [3]}' % B)):
            (jd.answered_dir() / ("%s.%d.json" % (B, i))).write_text(bad)
        jd._answers_write(A, [dict(news(1), question="x" * 900, what="")])
        with redirect_stderr(io.StringIO()):
            self.tick()
        [(sid, text)] = self.mails
        self.assertEqual((sid, km._answers_owed()), (A, []))
        self.assertIn('x…" The user answered in the tests session.', text)
        self.assertLess(len(text), 900)

    def test_the_pass_tells_before_it_looks(self):
        src = open(os.path.join(os.path.dirname(HERE), "kernel", "kernel.py")).read()
        body = src[src.index("def _auto_nudge_pass("):]
        self.assertLess(body.index("_answers_tick(now, on, "), body.index("nudged = dict(snap.get(\"nudged\", {}))"))


if __name__ == "__main__":
    unittest.main()

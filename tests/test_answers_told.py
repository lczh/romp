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
        self.mails, self.takes = [], True
        p = mock.patch.object(km, "_pr_watch_deliver", self.deliver)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(lambda: [f.unlink() for f in km._answers_owed()])
        with km._NUDGE_LOCK:
            km._write_auto_nudge({"enabled": True, "nudged": {A + ":g1": {"count": 1, "lastTurnId": "t"}, B + ":g1": {"count": 1, "lastTurnId": "t"}}})

    def deliver(self, sid, text):
        self.mails.append((sid, text)) if self.takes else None
        return self.takes

    def records(self):
        return sorted(km._auto_nudge_data()["nudged"])

    def test_it_is_told_once_in_one_message_and_the_check_starts_afresh(self):
        jd._answers_write(A, [news(1)])
        jd._answers_write(A, [news(2), news(3)])
        km._answers_tick(time.time(), True)
        km._answers_tick(time.time(), True)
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
        km._answers_tick(time.time(), True)
        s = {"sid": A, "path": "/nowhere"}
        self.assertEqual(km._auto_nudge_session(s, 0, {}, {}, {}), "answer-owed")
        self.assertNotEqual(km._auto_nudge_session(dict(s, sid=B), 0, {}, {}, {}), "answer-owed")
        self.assertEqual(len(km._answers_owed()), 1)
        with redirect_stderr(io.StringIO()) as err:
            km._answers_tick(time.time() + km.ANSWERED_KEEP_S + 60, True)
        self.assertEqual(km._answers_owed(), [])
        self.assertIn("was not told", err.getvalue())

    def test_with_follow_ups_off_nothing_is_sent_and_nothing_waits(self):
        jd._answers_write(A, [news(1)])
        km._answers_tick(time.time(), False)
        self.assertEqual((self.mails, km._answers_owed()), ([], []))

    def test_a_file_that_does_not_read_is_dropped_and_stops_no_other(self):
        jd.answered_dir().mkdir(parents=True, exist_ok=True)
        for i, bad in enumerate(("{", "[]", '{"sid": 1}', '{"sid": "%s", "news": 7}' % B, '{"sid": "%s", "news": [3]}' % B)):
            (jd.answered_dir() / ("%s.%d.json" % (B, i))).write_text(bad)
        jd._answers_write(A, [dict(news(1), question="x" * 900, what="")])
        with redirect_stderr(io.StringIO()):
            km._answers_tick(time.time(), True)
        [(sid, text)] = self.mails
        self.assertEqual((sid, km._answers_owed()), (A, []))
        self.assertIn('x…" The user answered in the tests session.', text)
        self.assertLess(len(text), 900)

    def test_the_pass_tells_before_it_looks(self):
        src = open(os.path.join(os.path.dirname(HERE), "kernel", "kernel.py")).read()
        body = src[src.index("def _auto_nudge_pass("):]
        self.assertLess(body.index("_answers_tick(now, on)"), body.index("nudged = dict(snap.get(\"nudged\", {}))"))


if __name__ == "__main__":
    unittest.main()

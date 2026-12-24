#!/usr/bin/env python3
"""The quiet pace (STATE/quiet-pace, 2026-12-23): on a board where nothing runs both loops may rest longer than their half second,
and every event brings them back at once. Off by default. The loops' own rests are timed here with short numbers."""
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from romp_load import load_source

HERE = os.path.dirname(os.path.realpath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin")
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
os.environ["ROMP_KERNEL_NO_OPEN"] = "1"
os.environ.setdefault("ROMP_SERVE_TOKEN", "test-token-DO-NOT-USE")
km = load_source("romp_kernel_quiet_pace", os.path.join(BIN, "romp-kernel"))
jd = km.jd
RESTING = {"s1": {"state": "waiting", "subagents": [], "bgTasks": []}, "s2": {"state": "idle"}}


class Base(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        p = mock.patch.object(jd, "STATE", Path(td.name)); p.start(); self.addCleanup(p.stop)
        self.reset(); self.addCleanup(self.reset)

    def reset(self):
        km._QUIET.update(streak=0, touched=0.0, resting=False, key=(), pace=0.0, rests=0)
        km._pusher_wake.clear()

    def set(self, word):
        (jd.STATE / km.QUIET_PACE_FILE).write_text(word)
        km._QUIET["key"] = ()

    def quiet(self, n=None):
        for _ in range(km.QUIET_AFTER if n is None else n):
            km._quiet_note(True, RESTING)


class TheSetting(Base):
    def test_absent_it_is_off_and_nothing_rests_longer(self):
        self.quiet(100)
        self.assertEqual((km._quiet_pace(), km._loop_rest()), (0.0, km.LOOP_REST_S))

    def test_its_words(self):
        with mock.patch.object(km.sys, "stderr"):
            for word, pace in (("on\n", 2.0), ("3", 3.0), ("1.5", 1.5), ("off", 0.0), ("0", 0.0), ("no", 0.0), ("", 0.0), ("900", 5.0),
                               ("0.1", 0.5), ("-2", 0.0), ("nan", 0.0), ("soon", 0.0)):
                self.set(word)
                self.assertEqual(km._quiet_pace(), pace, repr(word))

    def test_a_flip_is_read_without_a_restart(self):
        self.set("2"); self.quiet()
        self.assertEqual(km._loop_rest(), 2.0)
        (jd.STATE / km.QUIET_PACE_FILE).unlink()
        self.assertEqual(km._loop_rest(), km.LOOP_REST_S)


class WhatIsQuiet(Base):
    def setUp(self):
        super().setUp()
        self.set("2")

    def test_it_takes_a_run_of_idle_cycles(self):
        self.quiet(km.QUIET_AFTER - 1)
        self.assertEqual(km._loop_rest(), km.LOOP_REST_S)
        self.quiet(1)
        self.assertEqual(km._loop_rest(), 2.0)

    def test_a_cycle_that_did_something_starts_the_count_over(self):
        self.quiet()
        km._quiet_note(False, RESTING)
        self.assertEqual(km._loop_rest(), km.LOOP_REST_S)

    def test_a_session_doing_anything_keeps_the_half_second(self):
        for row in ({"state": "working"}, {"state": "compacting"}, {"state": "retrying"}, {"state": "unheard of"}, {"state": "waiting", "spawning": True},
                    {"state": "waiting", "retryInfo": {"n": 1}}, {"state": "waiting", "subagents": [{}]}, {"state": "waiting", "bgTasks": [{}]}, None):
            self.assertFalse(km._board_quiet({**RESTING, "s3": row}), row)
        self.assertTrue(km._board_quiet(RESTING)); self.assertTrue(km._board_quiet({}))

    def test_a_pages_word_holds_the_half_second_for_a_while(self):
        self.quiet(); km._quiet_touch()
        self.assertEqual(km._loop_rest(), km.LOOP_REST_S)
        km._QUIET["touched"] -= km.QUIET_TOUCH_S + 1
        self.assertEqual(km._loop_rest(), 2.0)

    def test_messages_and_posts_are_a_pages_word(self):
        import inspect
        for f in (km.Handler._dispatch_ws, km.Handler.do_POST):
            src = inspect.getsource(f)
            self.assertLess(src.index("_quiet_touch()"), src.index("_drive(msg, client)" if "def _dispatch_ws" in src else "urlparse(self.path)"), f)


class TheRests(Base):
    def setUp(self):
        super().setUp()
        self.set("5"); self.quiet()

    def ends_after(self, rest, event, at=0.15):
        out = []
        t = threading.Thread(target=lambda: (rest(), out.append(time.monotonic())))
        t0 = time.monotonic(); t.start()
        time.sleep(at); event(); t.join(4)
        self.assertTrue(out, "still resting four seconds after the event")
        return out[0] - t0

    def test_an_event_ends_the_pushers_long_rest_at_once(self):
        self.assertLess(self.ends_after(km._pusher_rest, km._pusher_wake.set), 0.45)
        self.assertEqual(km._QUIET["streak"], 0, "and the count starts over")
        self.assertEqual(km._QUIET["rests"], 1)

    def test_a_click_ends_it_too(self):
        self.assertLess(self.ends_after(km._pusher_rest, km._quiet_touch), 0.45)

    def test_a_click_outside_a_long_rest_wakes_nothing(self):
        km._quiet_touch()
        self.assertFalse(km._pusher_wake.is_set())

    def test_the_jobs_loop_is_back_within_its_half_second(self):
        self.assertLess(self.ends_after(km._jobs_rest, km._quiet_touch, at=0.6), 1.3)

    def test_undisturbed_both_rest_the_pace(self):
        self.set("0.8")
        for rest in (km._pusher_rest, km._jobs_rest):
            t0 = time.monotonic(); rest()
            self.assertAlmostEqual(time.monotonic() - t0, 0.8, delta=0.25)

    def test_off_both_rest_the_half_second(self):
        self.set("off")
        for rest in (km._pusher_rest, km._jobs_rest):
            t0 = time.monotonic(); rest()
            self.assertAlmostEqual(time.monotonic() - t0, 0.5, delta=0.2)
        self.assertEqual(km._QUIET["rests"], 0)

    def test_the_loops_stop_ends_the_jobs_rest(self):
        self.addCleanup(km._LOOPS_STOP.clear)
        self.assertLess(self.ends_after(km._jobs_rest, km._LOOPS_STOP.set, at=0.6), 0.9)


if __name__ == "__main__":
    unittest.main()

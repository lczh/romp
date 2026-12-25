#!/usr/bin/env python3
"""The page warm runs on a thread of its own (kernel._warm_hand_over, _warm_loop): the pusher, which sends the chat, never waits for a
page. And the pace of the shared views (_rebuild_floor): half a second, more where a build costs more, two seconds at most."""
import os
import tempfile
import threading
import time
import unittest
from unittest import mock

from romp_load import load_source

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
km = load_source("romp_kernel_warm_beside", os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "bin", "romp-kernel"))


def until(f, s=5.0):
    end = time.monotonic() + s
    while time.monotonic() < end:
        if f():
            return True
        time.sleep(0.005)
    return bool(f())


class Beside(unittest.TestCase):
    def setUp(self):
        self.ran, self.gate = [], threading.Event()
        self.addCleanup(self.gate.set)
        for q in (mock.patch.object(km, "_warm_history_pages", self.render), mock.patch.dict(km._WARM_LAST, {"feed": None, "asks": -1, "t": 0.0}),
                  mock.patch.dict(km._WARM_MEMO, {"anchors": (("s", "u"),)}), mock.patch.object(km, "_WARM_ON", [False]), mock.patch.object(km, "_WARM_ASK", [None]),
                  mock.patch.object(km, "_WARM_GO", threading.Event()), mock.patch.object(km, "_READER_ASKS", [0]),
                  mock.patch.object(km, "_card_anchors", lambda feed: [("s", "u")] if feed else []), mock.patch.dict(km._PERF_STATS.pusher, {"cycle_ms_last": 20.0}),
                  mock.patch.object(km, "_live_shared", lambda: ({}, 1, 2.0))):      # the first real read loads the session backend: seconds, on a busy machine
            q.start(); self.addCleanup(q.stop)

    def render(self, feed, now, live_map=None):
        self.ran.append((feed, threading.current_thread().name, getattr(km._live_scope, "snapshot", None) is live_map))
        self.gate.wait(10)

    def loop(self):
        km._WARM_ON[0] = True
        t = threading.Thread(target=km._warm_loop, daemon=True, name="warm-pages"); t.start()

    def test_the_pusher_goes_on_while_a_page_renders(self):
        self.loop(); a, b, c = {"a": 1}, {"b": 1}, {"c": 1}
        t = time.monotonic(); km._warm_hand_over(a, 0, {})
        self.assertTrue(until(lambda: self.ran)); self.assertEqual(self.ran, [(a, "warm-pages", True)], "on its own thread, over one world")
        with mock.patch.object(km, "WARM_GAP_S", 0.0):
            km._warm_hand_over(b, 0, {}); km._warm_hand_over(c, 0, {})
        self.assertLess(time.monotonic() - t, 5, "none of the three waited for the render"); self.assertEqual(len(self.ran), 1, "one pass at a time")
        self.gate.set()
        self.assertTrue(until(lambda: len(self.ran) == 2)); self.assertIs(self.ran[1][0], c, "the newest board alone, not the one in between")

    def test_a_pass_that_raises_leaves_the_thread_running(self):
        self.gate.set(); self.loop()
        with mock.patch.object(km, "_warm_history_pages", side_effect=OSError("gone")) as bad, mock.patch.object(km.sys, "stderr"), mock.patch.object(km, "WARM_GAP_S", 0.0):
            km._warm_hand_over({"a": 1}, 0, {}); self.assertTrue(until(lambda: bad.call_count == 1))
        with mock.patch.object(km, "WARM_GAP_S", 0.0):
            km._warm_hand_over({"b": 1}, 0, {})
        self.assertTrue(until(lambda: self.ran))

    def test_when_it_is_asked(self):
        km._WARM_ON[0] = True; clock = [100.0]; asked = []
        go = mock.Mock(set=lambda: asked.append(clock[0])); a, b = {"a": 1}, {"b": 1}
        with mock.patch.object(km, "_WARM_GO", go), mock.patch.object(km.time, "monotonic", lambda: clock[0]):
            def at(t, feed):
                clock[0] = t; n = len(asked); km._warm_hand_over(feed, 0, {}); return len(asked) > n
            self.assertTrue(at(100.0, a)); self.assertFalse(at(100.3, a)); self.assertFalse(at(104.9, a), "the same board, nothing asked, nothing left")
            self.assertFalse(at(100.9, b), "a new board, but within a second of the last"); self.assertTrue(at(101.0, b))
            km._READER_ASKS[0] += 1
            self.assertTrue(at(102.1, b), "a reader has asked for a page since"); self.assertFalse(at(103.5, b))
            self.assertTrue(at(107.2, b), "five seconds, whatever happened")
            km._WARM_MEMO["anchors"] = ()
            self.assertTrue(at(108.3, b), "the last pass left windows undone")

    def test_a_board_with_nothing_to_warm_wakes_no_thread(self):
        km._WARM_ON[0] = True; km._WARM_MEMO["anchors"] = (); go = mock.Mock()
        with mock.patch.object(km, "_WARM_GO", go), mock.patch.object(km, "WARM_GAP_S", 0.0):
            for _ in range(5):
                km._warm_hand_over({}, 0, {})
        self.assertEqual(go.set.call_count, 0)

    def test_the_pass_reads_one_world_with_the_memos_a_cycle_opens(self):
        seen = {}

        def look(feed, now, live_map=None):
            seen.update({k: getattr(km._live_scope, k, None) for k in ("snapshot", "sessions", "paths", "names", "auth", "subagent_trees", "msgsum")})
        with mock.patch.object(km, "_warm_history_pages", look), mock.patch.object(km, "_live_shared", lambda: ({"s": {}}, 1, 2.0)):
            km._warm_pass({"a": 1})
        self.assertEqual([k for k, v in seen.items() if v is None], []); self.assertEqual(seen["snapshot"], {"s": {}})
        self.assertIsNone(getattr(km._live_scope, "snapshot", None), "and closed after")

    def test_a_pusher_over_its_budget_costs_the_pass_nothing(self):
        km._PERF_STATS.pusher["cycle_ms_last"] = km.WARM_SKIP_MS + 1; n = km._PAGE_STATS["warmSkipped"]
        with mock.patch.object(km, "_live_shared", side_effect=AssertionError("read")):
            km._warm_pass({"a": 1})
        self.assertEqual((self.ran, km._PAGE_STATS["warmSkipped"]), ([], n + 1))

    def test_nothing_starts_beside_an_exit(self):
        self.gate.set()
        with mock.patch.object(km, "_LOOPS_STOP", threading.Event()):
            t = threading.Thread(target=km._warm_loop, daemon=True); t.start()
            km._WARM_ASK[0] = {"a": 1}; km._LOOPS_STOP.set(); km._WARM_GO.set(); t.join(5)
        self.assertFalse(t.is_alive()); self.assertEqual(self.ran, [])

    def test_a_process_without_the_thread_renders_where_it_is_asked(self):
        self.gate.set(); km._warm_hand_over({"a": 1}, 0, {})
        self.assertEqual([x[1] for x in self.ran], [threading.current_thread().name])


class Pace(unittest.TestCase):
    def test_the_floor_follows_what_a_build_costs(self):
        f = km._rebuild_floor
        self.assertEqual([round(f(100.0, 100.0 + c), 3) for c in (0.0, 0.01, 0.03, 0.05, 0.1, 0.2, 1.6)], [0.2, 0.2, 0.3, 0.5, 1.0, 2.0, 2.0])
        self.assertEqual(f(100.0, 0.0), 0.2, "a build stored with no built-at is past any floor by its age")
        self.assertEqual(f(100.0, 99.0), 0.2, "a clock set back")

    def test_the_views_are_held_by_it(self):
        now = time.time()
        for cost, age, held in ((0.005, 0.1, True), (0.005, 0.3, False), (0.03, 0.2, True), (0.03, 0.4, False), (0.15, 0.7, True), (0.15, 1.7, False), (1.0, 1.7, True), (1.0, 2.2, False)):
            built = now - age; e = ["old", {"asks": []}, built, built - cost]
            with mock.patch.object(km, "_built_feed", list(e)), mock.patch.object(km, "_built_timeline", list(e)), mock.patch.object(km, "_dirty_since", lambda t: False), \
                    mock.patch.object(km, "_PACE_DUE", [0.0]):
                self.assertEqual((km._feed_servable("new", False), km._timeline_cache_fresh("new")), (held, held), (cost, age))
                self.assertTrue(km._feed_servable("old", False)); self.assertTrue(km._feed_servable("new", True), "a connect is served any build")


if __name__ == "__main__":
    unittest.main()

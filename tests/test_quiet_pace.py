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
        km._QUIET.update(streak=0, touched=0.0, resting=False, key=(), pace=0.0, rests=0, paced=0)
        km._PACE_DUE[0] = 0.0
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

    def test_a_standing_board_rests_the_jobs_loop_too_though_a_session_works(self):
        self.addCleanup(km._BOARD.__setitem__, "standing", False)
        self.set("1.2"); km._quiet_note(True, {"s1": {"state": "working"}})
        t0 = time.monotonic(); km._jobs_rest()
        self.assertAlmostEqual(time.monotonic() - t0, 0.5, delta=0.2, msg="something moved: the half second")
        km._BOARD["standing"] = True
        t0 = time.monotonic(); km._jobs_rest()
        self.assertAlmostEqual(time.monotonic() - t0, 1.2, delta=0.25)
        self.set("4")
        self.assertLess(self.ends_after(km._jobs_rest, lambda: km._BOARD.__setitem__("standing", False), at=0.6), 1.8, "it ends when the board moves")

    def test_the_loops_stop_ends_the_jobs_rest(self):
        self.addCleanup(km._LOOPS_STOP.clear)
        self.assertLess(self.ends_after(km._jobs_rest, km._LOOPS_STOP.set, at=0.6), 0.9)


class AHeldBackView(Base):
    """The feed and the timeline are built again only a while after their last build (_rebuild_floor). A change that came sooner waits, and no
    event says when it may be shown (2026-12-25: it waited for the pusher's next look, half a second on)."""
    def setUp(self):
        super().setUp()
        now = time.time()
        for name, slot in (("_built_feed", [("old",), {"cards": []}, now, now - 0.01]), ("_built_timeline", [("old",), {"lanes": []}, now, now - 0.01])):
            p = mock.patch.object(km, name, slot); p.start(); self.addCleanup(p.stop)
        p = mock.patch.object(km, "_dirty_since", lambda t: False); p.start(); self.addCleanup(p.stop)

    def rest(self):
        t = time.monotonic()
        self.assertFalse(km._pusher_rest())
        return time.monotonic() - t

    def test_the_pusher_is_back_when_it_may_be_built(self):
        for ask in (lambda sig: km._feed_servable(sig, False), km._timeline_cache_fresh):
            with mock.patch.object(km, "REBUILD_MIN_S", 0.2), mock.patch.object(km, "LOOP_REST_S", 1.0):
                for slot in (km._built_feed, km._built_timeline):
                    slot[2] = time.time(); slot[3] = slot[2] - 0.001
                self.assertTrue(ask(("new",)), "served as it was built, for now")
                self.assertLess(self.rest(), 0.4)
                self.assertFalse(ask(("new",)), "and now it is built")
                self.assertEqual(km._PACE_DUE[0], 0.0)
        self.assertEqual(km._QUIET["paced"], 2)

    def test_what_holds_nothing_back_leaves_the_rest_as_it_is(self):
        with mock.patch.object(km, "LOOP_REST_S", 0.3):
            self.assertTrue(km._feed_servable(("old",), False)); self.assertTrue(km._timeline_cache_fresh(("old",)))   # nothing moved
            self.assertTrue(km._feed_servable(("new",), True))                                                         # a connect takes what there is
            self.assertEqual(km._PACE_DUE[0], 0.0)
            self.assertGreaterEqual(self.rest(), 0.29)
            km._PACE_DUE[0] = time.time() + 5                                                                          # later than the next look
            self.assertLess(self.rest(), 0.5)
        self.assertEqual(km._QUIET["paced"], 0)

    def test_it_ends_the_long_rest_of_a_quiet_board(self):
        self.set("5"); self.quiet()
        with mock.patch.object(km, "REBUILD_MIN_S", 0.2):
            km._feed_servable(("new",), False)
            self.assertLess(self.rest(), 0.5)

    def test_the_first_of_two_counts(self):
        km._built_feed[2] -= km.REBUILD_MIN_S / 2
        for ask in (km._timeline_cache_fresh, lambda sig: km._feed_servable(sig, False)):
            ask(("new",))
        self.assertAlmostEqual(km._PACE_DUE[0], km._built_feed[2] + km.REBUILD_MIN_S, places=3)


class TheStandingBoard(Base):
    """A cycle no event started skips the push while nothing moved since a push that sent nothing (THE STANDING BOARD)."""

    def setUp(self):
        super().setUp()
        self.set("0.5")
        self.leaf = jd.STATE / "leaf.jsonl"; self.leaf.write_text("{}\n")
        self.tabs = [{"sid": "s1", "path": str(self.leaf), "anchor": ""}, {"sid": "s2", "path": str(jd.STATE / "none.jsonl"), "anchor": ""}]
        self.live, self.pushes, self.sends, self.listed = {k: dict(v) for k, v in RESTING.items()}, [], False, []
        for name, value in (("_chat_tab_sessions", lambda now, live: self.tabs), ("_sessions_listing_refresh", lambda now, live: self.listed.append(1)),
                            ("_push_all", self.push), ("_apply_pending_ops", lambda: None), ("_artifacts_signal", lambda now: None),
                            ("_turn_notify_tick", lambda now, live: None), ("_boot_row_backstop", lambda now: None),
                            ("_kernel_sample_tick", lambda now: None), ("_api_health_push", lambda f: None), ("_api_health_frame", lambda *a: {})):
            p = mock.patch.object(km, name, value); p.start(); self.addCleanup(p.stop)
        km._BOARD.update(print=None, at=0.0, standing=False, stood=0, full=0, tabStood=0, late=0, lateBy={}, tabLate={}); km._TAB_CHECKED.clear()
        km._QUIET["woke"] = False
        self.addCleanup(km._QUIET.__setitem__, "woke", True)

    def push(self, live_map=None):
        self.pushes.append(getattr(km._live_scope, "board_print", None))
        if self.sends:
            km._PERF_STATS.send(("feed",), "delta", 10)

    def cycle(self, n=1, page=True):
        before = len(self.pushes)
        for _ in range(n):
            km._pusher_cycle_jobs(int(time.time()), self.live, page)
        return len(self.pushes) - before

    def test_one_empty_push_stands_for_the_cycles_after_it(self):
        self.assertEqual(self.cycle(6), 1)
        self.assertEqual((km._BOARD["stood"], len(self.listed)), (5, 1), "and the listing with it")

    def test_a_push_that_held_a_view_back_is_not_an_empty_one(self):
        with mock.patch.object(km, "_push_all", lambda **k: (self.pushes.append(1), km._PACE_DUE.__setitem__(0, time.time() + 0.1))):
            self.cycle(3)
        self.assertEqual((len(self.pushes), km._BOARD["standing"]), (3, False))

    def test_a_push_that_sent_something_is_followed_by_another(self):
        self.sends = True
        self.assertEqual(self.cycle(3), 3)

    def test_with_the_pace_off_every_cycle_pushes(self):
        self.set("off")
        self.assertEqual(self.cycle(4), 4)

    def test_an_events_cycle_and_a_pages_word_check_everything(self):
        self.cycle(2)
        km._QUIET["woke"] = True
        self.assertEqual(self.cycle(2), 2)
        km._QUIET["woke"] = False
        self.assertEqual(self.cycle(3), 1)
        km._quiet_touch()
        self.assertEqual(self.cycle(2), 2)

    def test_it_never_stands_past_its_floor(self):
        self.cycle(2)
        km._BOARD["at"] -= km.BOARD_STAND_S + 0.1
        self.assertEqual(self.cycle(3), 1)

    def test_everything_in_the_print_ends_it(self):
        root = jd.STATE
        moves = {"a transcript grows": lambda: self.leaf.open("a").write("{}\n"),
                 "a session's state": lambda: self.live["s1"].update(state="working"),
                 "a session goes": lambda: self.live.pop("s2"),
                 "a tab opens": lambda: self.tabs.append({"sid": "s3", "path": "", "anchor": ""}),
                 "a goal store lands": lambda: ((root / "goals").mkdir(exist_ok=True), (root / "goals" / "x.json").write_text("{}")),
                 "a flag": lambda: (root / "session-flags.json").write_text("{}"),
                 "mail": lambda: ((root / "timeline").mkdir(exist_ok=True), (root / "timeline" / "messages.jsonl").write_text("{}\n")),
                 "the judges": lambda: km._judge_gen.__setitem__(0, km._judge_gen[0] + 1),
                 "a dirty view": lambda: km._views_dirty.__setitem__(0, time.time()),
                 "a parked op": lambda: km._pending_ops.__setitem__("s1", [("send", "x")]),
                 "an interrupt click": lambda: km._interrupt_clicked.__setitem__("s1", time.time())}
        self.addCleanup(km._pending_ops.pop, "s1", None); self.addCleanup(km._interrupt_clicked.pop, "s1", None)
        for what, move in moves.items():
            self.assertEqual(self.cycle(2) and self.cycle(1), 0, "standing before: " + what)
            move()
            self.assertEqual(self.cycle(3), 1, what)
        n = self.cycle(1)
        with mock.patch.object(km, "_clients", [{"app": "chat", "active": "s1"}]):
            self.assertEqual((n, self.cycle(3)), (0, 1), "a page arrives, or looks at another tab")

    def test_a_print_that_cannot_be_read_never_stands(self):
        with mock.patch.object(km, "_chat_tab_sessions", side_effect=OSError("no")):
            self.assertIsNone(km._board_print(self.live))
            self.assertEqual(self.cycle(3), 3)

    def test_what_the_floor_finds_under_a_still_print_is_counted(self):
        self.cycle(2)
        km._BOARD["at"] -= km.BOARD_STAND_S + 0.1
        self.sends = True
        self.cycle(1)
        self.assertEqual((km._BOARD["late"], km._BOARD["lateBy"]), (1, {"feed": 1}), "and by what it was")

    def test_a_tab_stands_on_its_own_part_alone(self):
        self.addCleanup(setattr, km._live_scope, "board_print", None)
        look = lambda: setattr(km._live_scope, "board_print", km._board_print(self.live))    # noqa: E731
        look()
        self.assertFalse(km._tab_stands("s1", False), "never checked")
        km._tab_checked("s1", True); km._tab_checked("s2", True)
        self.assertTrue(km._tab_stands("s1", False)); self.assertFalse(km._tab_stands("s1", True), "a page's first push checks it")
        self.leaf.open("a").write("{}\n"); look()
        self.assertFalse(km._tab_stands("s1", False)); self.assertTrue(km._tab_stands("s2", False), "the other session did not move")
        km._TAB_CHECKED["s2"] = (time.monotonic() - km.BOARD_STAND_S - 1,) + km._TAB_CHECKED["s2"][1:]
        self.assertFalse(km._tab_stands("s2", False), "its floor")
        km._live_scope.board_print = None
        self.assertFalse(km._tab_stands("s1", False), "an event's cycle has no print")

    def test_an_answer_a_tab_leaned_on_counts_from_when_it_was_given(self):
        """A background tab's answers may be CHAT_DEPS_REST_S old (_chat_sig_deps): what stands on them stands so much shorter."""
        self.addCleanup(setattr, km._live_scope, "board_print", None); self.addCleanup(setattr, km._live_scope, "deps_at", None)
        km._live_scope.board_print = km._board_print(self.live)
        now = time.monotonic()
        km._live_scope.deps_oldest, km._live_scope.deps_at = None, now - 1.5
        km._tab_checked("s1", True)
        km._live_scope.deps_at = now - 0.5
        km._tab_checked("s2", True)
        self.assertEqual((km._TAB_CHECKED["s1"][0], km._TAB_CHECKED["s2"][0], km._live_scope.deps_oldest), (now - 1.5, now - 0.5, now - 1.5))
        self.cycle(1)                                      # a push that leaned on nothing begins its own count
        self.assertGreater(km._BOARD["at"], now)
        leans = lambda sid, shown=False: self.stood.append(km._tab_stands(sid, shown))    # noqa: E731
        for push, stood, at in ((lambda live_map=None: setattr(km._live_scope, "deps_oldest", now - 1.5), [], now - 1.5),
                                (lambda live_map=None: (leans("s2"), leans("s1", True)), [True, False], now - 0.5),      # a tab that stands is as old as its answer
                                (lambda live_map=None: (leans("s1"), leans("s2")), [True, True], now - 1.5)):
            self.stood, km._BOARD["print"] = [], None
            with mock.patch.object(km, "_push_all", push):
                km._pusher_cycle_jobs(int(time.time()), self.live, True)
            self.assertEqual((self.stood, km._BOARD["at"]), (stood, at))
        # the push that is made because the board's time is up leans on nothing
        self.stood, km._BOARD["at"] = [], now - km.BOARD_STAND_S - 1
        with mock.patch.object(km, "_push_all", lambda live_map=None: (leans("s1"), self.stood.append(km._live_scope.board_floor))):
            km._pusher_cycle_jobs(int(time.time()), self.live, True)
        self.assertEqual((self.stood, km._live_scope.board_floor), ([False, True], False))

    def test_a_component_the_print_missed_is_named(self):
        self.addCleanup(setattr, km._live_scope, "board_print", None)
        km._live_scope.board_print = km._board_print(self.live)
        old = tuple(range(len(km._CHAT_SIG_LABELS))); new = old[:3] + ("moved",) + old[4:]
        km._tab_checked("s1", True)
        km._tab_checked("s1", False, old, new)
        self.assertEqual(km._BOARD["tabLate"], {km._CHAT_SIG_LABELS[3]: 1})


if __name__ == "__main__":
    unittest.main()

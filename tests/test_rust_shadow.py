#!/usr/bin/env python3
"""The Rust read side's shadow (kernel/rust_shadow.py, STATE/rust-shadow, 2026-12-24): off it touches nothing, on it hands each
derived part of the feed to a process and counts the answers, and whatever that process does the feed's bytes are the same. The
process here is a script that answers as told; the real one is compared by tools/rust-spike/check_shadow.py, and by the last class
where it is built."""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from romp_load import load_source

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
fm = load_source("rust_shadow_board", os.path.join(os.path.dirname(os.path.realpath(__file__)), "test_feed_session_memo.py"))   # its board
km, jd, NOW = fm.km, fm.jd, fm.NOW
rsh = km.rsh
REAL = Path(__file__).resolve().parent.parent / "rust" / "target" / "ext" / "romp-read"
FAKE = '''#!%s
import json, os, sys, time
how = %r
with open(%r, "a") as log:
    for line in sys.stdin:
        m = json.loads(line)
        log.write(line); log.flush()
        if how == "die":
            sys.exit(3)
        if how == "hang":
            time.sleep(600)
        if how == "noise":
            print("not json", flush=True); continue
        print(json.dumps({"id": m["id"], "tree": "same", "entry": how, "why": "" if how == "same" else "items[3].title: differs",
                          "ms": [1.5, 0.5], "held": 7}), flush=True)
'''


def until(fn, s=8.0):
    end = time.monotonic() + s
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(0.01)
    return False


def threads():
    return [t for t in threading.enumerate() if t.name == "rust-shadow"]


class _Shadowed(fm._Board):
    def setUp(self):
        super().setUp()
        self.addCleanup(super().tearDown)
        self.addCleanup(self.off)
        km._RUST_SHADOW[0] = None
        self.sh = km._rust_shadow()
        self.names = [(km, n) for n in (*rsh.RECORDED, "_captions")] + [(jd, "load_goals_shared"), (jd, "load_goals")]
        self.before = [getattr(m, n) for m, n in self.names]

    def tearDown(self):
        pass                                             # the board's own runs as a cleanup, after the shadow is off

    def off(self):
        sh = self.sh
        if sh.on:
            sh.uninstall()

        def gone():
            for t in threading.enumerate():
                if isinstance(t, threading.Timer) and getattr(t.function, "__name__", "") == "kill":
                    t.cancel(); t.function()             # a program that hangs ends now, not at its minute
            return not threads()
        self.assertTrue(until(gone), "its thread ends with it")
        km._RUST_SHADOW[0] = None

    def fake(self, how):
        d = Path(self.td.name)
        self.log = d / "asked.jsonl"
        p = d / "fake-read"
        p.write_text(FAKE % (sys.executable, how, str(self.log)))
        p.chmod(0o755)
        q = mock.patch.dict(os.environ, {"ROMP_READ_BIN": str(p)}); q.start(); self.addCleanup(q.stop)

    def word(self, w):
        (jd.STATE / rsh.SETTING).write_text(w)
        self.sh.looked = -9.0

    def feed(self, warm=True):
        if warm:                                         # the feed reads parses the chat made; without one there is no tree to compare
            for sid in fm.SIDS:
                km._parse(str(self.tpath[sid]), sid, NOW)
        fm._reset_memo()
        return fm._dump(self._build())


class Off(_Shadowed):
    def test_absent_the_setting_nothing_is_patched_and_no_thread_runs(self):
        self.feed()
        self.assertEqual([getattr(m, n) for m, n in self.names], self.before)
        self.assertEqual((self.sh.on, dict(self.sh.n), threads()), (False, {}, []))

    def test_only_the_word_on_turns_it_on(self):
        self.fake("same")
        for w in ("off", "", "1", "yes", "no"):
            self.word(w + " ")
            self.assertFalse(self.sh.enabled(), w)
        self.word(" ON\n")
        self.assertTrue(self.sh.enabled())

    def test_without_the_program_it_stays_off_and_says_so(self):
        with mock.patch.dict(os.environ, {"ROMP_READ_BIN": str(Path(self.td.name) / "absent")}):
            self.word("on")
            self.assertFalse(self.sh.enabled())
        self.assertIn("build-rust-ext.sh", self.sh.report()["why"])


class On(_Shadowed):
    def test_every_derived_part_is_asked_and_the_feed_is_the_same_bytes(self):
        want = self.feed()
        self.fake("same"); self.word("on")
        self.assertEqual(self.feed(), want)
        n = self.sh.n
        self.assertTrue(until(lambda: n["answered"] == len(fm.SIDS)), dict(n))
        self.assertEqual((n["derived"], n["tree same"], n["entry same"], n["skipped"], n["unsent"]), (3, 3, 3, 0, 0))
        asked = [json.loads(x) for x in self.log.read_text().splitlines()]
        self.assertEqual({m["sid"] for m in asked}, set(fm.SIDS))
        for m in asked:
            self.assertEqual(len(m["seen"]), len(m["files"]) + 1)
            self.assertEqual(json.loads(m["want"])["sid"] if "sid" in json.loads(m["want"]) else m["sid"], m["sid"])
            self.assertEqual(set(m["case"]["snapshot"]["sessions"]), {m["sid"]})
        self.assertEqual(self.sh.report()["heldBytes"], 7)

    def test_a_part_derived_before_any_parse_is_skipped(self):
        for sid in fm.SIDS:
            jd.parse_cache_drop(sid)
        self.fake("same"); self.word("on"); self.feed(warm=False)
        self.assertEqual((self.sh.n["skipped"], self.sh.report()["reasons"]), (3, {"skipped: no parse": 3}))

    def test_a_states_log_is_named_by_its_stamp_or_by_its_absence(self):
        sid = fm.SIDS[0]
        d = jd.STATE / "states"; d.mkdir(exist_ok=True)
        (d / (sid + ".jsonl")).write_text(json.dumps({"t": fm.T0, "state": "working"}) + "\n")
        self.fake("same"); self.word("on"); self.feed()
        self.assertTrue(until(lambda: self.sh.n["answered"] == 3))
        for m in map(json.loads, self.log.read_text().splitlines()):
            row = next(r for r in m["seen"] if r[0] == m["states"])
            self.assertEqual(row[1] is not None, m["sid"] == sid, m["seen"])

    def test_a_part_served_from_the_memo_is_not_asked(self):
        self.fake("same"); self.word("on"); self.feed()
        self._build()
        self.assertEqual(self.sh.n["derived"], 3)

    def test_off_again_puts_every_function_back(self):
        self.fake("same"); self.word("on"); self.feed()
        self.assertNotEqual([getattr(m, n) for m, n in self.names], self.before)
        self.word("off"); self.feed()
        self.assertEqual([getattr(m, n) for m, n in self.names], self.before)
        self.assertTrue(until(lambda: not threads()))

    def test_flipped_quickly_one_thread_is_left(self):
        self.fake("same")
        for _ in range(5):
            self.word("on"); self.assertTrue(self.sh.enabled())
            self.word("off"); self.assertFalse(self.sh.enabled())
        self.word("on"); self.feed()
        self.assertTrue(until(lambda: len(threads()) == 1))

    def test_a_difference_is_counted_and_logged_by_its_place(self):
        self.fake("diff"); self.word("on"); self.feed()
        self.assertTrue(until(lambda: self.sh.n["entry diff"] == 3))
        self.assertEqual(self.sh.report()["reasons"], {"items[].title: differs": 3})
        rows = [json.loads(x) for x in (jd.STATE / rsh.LOG).read_text().splitlines()]
        self.assertEqual({r["entry"] for r in rows}, {"diff"})
        self.assertFalse(any(fm.GOAL_OF[s] in (jd.STATE / rsh.LOG).read_text() for s in fm.SIDS))


class WhateverTheProcessDoes(_Shadowed):
    def broken(self, how):
        want = self.feed()
        self.fake(how); self.word("on")
        for _ in range(3):
            self.assertEqual(self.feed(), want)

    def test_one_that_dies_five_times_is_not_started_again_and_the_recorders_go(self):
        self.broken("die")
        self.assertTrue(until(lambda: self.sh.stopped), dict(self.sh.n))
        self.assertEqual((self.sh.n["lost"], self.sh.n["spawned"]), (5, 5))
        self.sh.looked = -9.0; self.feed()
        self.assertEqual([getattr(m, n) for m, n in self.names], self.before)
        self.assertIn("five failures", self.sh.report()["why"])
        self.word("on "); self.assertTrue(self.sh.enabled(), "a new write tries again")

    def test_noise_counts_as_lost(self):
        self.broken("noise")
        self.assertTrue(until(lambda: self.sh.n["lost"] >= 3))

    def test_one_that_never_answers_is_ended(self):
        with mock.patch.object(rsh, "ANSWER_S", 0.2):
            self.broken("hang")
            self.assertTrue(until(lambda: self.sh.n["lost"] >= 2))

    def test_a_full_queue_drops_the_oldest_and_never_waits(self):
        with mock.patch.object(rsh, "QUEUE", 2):
            self.fake("hang"); self.word("on")
            t = time.monotonic()
            for _ in range(4):
                self.feed()
            self.assertLess(time.monotonic() - t, 10)
        self.assertGreaterEqual(self.sh.n["dropped"], 12 - 2 - 1)
        self.assertLessEqual(self.sh.q.qsize(), 2)

    def test_a_recorder_that_fails_skips_the_part_only(self):
        want = self.feed()
        self.fake("same"); self.word("on")
        with mock.patch.object(rsh.Record, "answer", side_effect=ValueError):
            self.assertEqual(self.feed(), want)
        self.assertEqual((self.sh.n["skipped"], self.sh.n["answered"]), (3, 0))

    def test_a_message_that_cannot_be_made_is_counted_only(self):
        want = self.feed()
        self.fake("same"); self.word("on")
        with mock.patch.object(self.sh, "message", side_effect=KeyError("x")):
            self.assertEqual(self.feed(), want)
        self.assertEqual(self.sh.n["unsent"], 3)


class Reasons(unittest.TestCase):
    def test_equal_causes_read_the_same(self):
        self.assertEqual(rsh.generic("a[12].b[x-y].c: 41 against 7"), rsh.generic("a[3].b[z].c: 9 against 100"))
        self.assertNotEqual(rsh.generic("a[1].b"), rsh.generic("a[1].c"))


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class TheRealProgram(_Shadowed):
    def test_it_agrees_with_python_and_a_planted_change_is_caught(self):
        with mock.patch.dict(os.environ, {"ROMP_READ_BIN": str(REAL)}):
            self.word("on"); self.feed()
            n = self.sh.n
            self.assertTrue(until(lambda: n["answered"] == 3), dict(n))
            self.assertEqual((n["tree same"], n["entry same"]), (3, 3), self.sh.report())
            real = self.sh.message

            def lie(*a):
                m = real(*a)
                m["case"]["snapshot"]["alive"][0]["name"] = "renamed"
                return m
            with mock.patch.object(self.sh, "message", side_effect=lie):
                self.feed()
            self.assertTrue(until(lambda: n["answered"] == 6))
            self.assertEqual(n["entry diff"], 3, self.sh.report())


if __name__ == "__main__":
    unittest.main()

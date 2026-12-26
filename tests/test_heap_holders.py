#!/usr/bin/env python3
"""Who holds the memory (kernel/heap_holders.py, GET /perf/holders): every object counted once, at the first holder by name, in a
copy of the process that reads and changes nothing. SYNTHETIC modules."""
import gc
import json
import os
import sys
import threading
import time
import types
import unittest
import unittest.mock
import weakref

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
from romp_load import load_source  # noqa: E402

hh = load_source("romp_heap_holders", os.path.join(os.path.dirname(HERE), "kernel", "heap_holders.py"))
MB = 1_000_000


def _text(n):
    return "x" * n


class _Node:
    pass


def _module(name, **held):
    m = types.ModuleType(name)
    vars(m).update(held)
    return name, m


class Count(unittest.TestCase):
    def _names(self, d, part="globals"):
        return {r["name"]: r for r in d[part]["top"]}

    def test_an_object_counts_once_at_the_first_holder_and_alone_is_what_nothing_else_holds(self):
        shared, own = [_text(3 * MB)], [_text(2 * MB)]
        d = hh.census([_module("a", first=[shared, own]), _module("b", second={"k": shared}, third=[_text(MB)])])
        rows = self._names(d)
        self.assertAlmostEqual(rows["a.first"]["bytes"] / MB, 5, places=2)
        self.assertLess(rows["b.second"]["bytes"], 1000, "the shared text is counted at the first holder")
        self.assertAlmostEqual(rows["a.first"]["alone"] / MB, 2, places=2)
        self.assertAlmostEqual(rows["b.third"]["alone"] / MB, 1, places=2)
        self.assertAlmostEqual(d["globals"]["bytes"] / MB, 6, places=2)

    def test_another_name_for_the_same_thing_is_no_other_holder(self):
        cache = {"k": _text(2 * MB)}

        def reader(c=cache):
            return c
        d = hh.census([_module("a", cache=cache, again=cache, reader=reader)])
        self.assertAlmostEqual(self._names(d)["a.cache"]["alone"] / MB, 2, places=2)

    def test_what_a_class_a_default_and_a_closure_hold_is_the_codes(self):
        class Held:
            rows = [_text(3 * MB)]
        inner = [_text(2 * MB)]

        def closed():
            return inner

        def names():
            return space
        space = globals()                                  # a closure over a module's name table reaches everything: not walked
        d = hh.census([_module("a", Held=Held, closed=closed, names=names, x=[_text(MB)])])
        code = self._names(d, "code")
        self.assertAlmostEqual(code["a.Held"]["bytes"] / MB, 3, places=2)
        self.assertAlmostEqual(code["a.closed"]["bytes"] / MB, 2, places=2)
        self.assertLess(code.get("a.names", {"bytes": 0})["bytes"], 1000)

    def test_a_dead_cycle_is_garbage_and_a_live_object_without_a_name_is_not(self):
        gc.collect(); gc.disable()
        self.addCleanup(gc.enable)
        before = hh.census([_module("a", x=[1])])["elsewhere"]
        dead = _Node(); dead.me, dead.text = dead, _text(4 * MB)
        live = _Node(); live.me, live.text = live, _text(3 * MB)          # this frame holds it
        gone = weakref.ref(dead)
        del dead
        after = hh.census([_module("a", x=[1])])["elsewhere"]
        self.assertAlmostEqual((after["garbage"]["bytes"] - before["garbage"]["bytes"]) / MB, 4, delta=0.05)
        self.assertAlmostEqual((after["bytes"] - before["bytes"]) / MB, 7, delta=0.05)
        self.assertIsNotNone(gone(), "counted, not collected")
        self.assertIs(live.me, live)

    def test_the_keys_of_a_shape_many_share_are_named_and_a_rare_ones_are_not(self):
        d = hh.census([_module("a", rows=[{"uuid": i, "turn": i} for i in range(20000)], one=[{"private_name": 1} for _ in range(90)])])
        self.assertIn(["turn", "uuid"], [s["keys"] for s in d["shapes"]])
        self.assertNotIn("private_name", json.dumps(d))


class InACopy(unittest.TestCase):
    def test_the_copy_answers_and_this_process_is_as_it_was(self):
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        secret = "a-private-value"
        frozen = gc.get_freeze_count()
        mods = [_module("a", rows=[secret, _text(2 * MB)])]
        d = hh.run(mods)
        self.assertNotIn("error", d)
        self.assertEqual(d["globals"]["top"][0]["name"], "a.rows")
        self.assertNotIn(secret, json.dumps(d))
        self.assertGreaterEqual(d["forkMs"], 0)
        os.write(w, b"1"); os.close(w)
        self.assertEqual(os.read(r, 1), b"1", "the copy closed its own files, not these")
        self.assertEqual((gc.isenabled(), gc.get_freeze_count()), (True, frozen))
        with self.assertRaises(ChildProcessError):
            os.waitpid(-1, os.WNOHANG)                     # no process left behind

    def test_it_runs_from_a_thread_while_others_work_and_one_at_a_time(self):
        stop, beats, got = threading.Event(), [0], []

        def beat():
            while not stop.is_set():
                beats[0] += 1; time.sleep(0.001)
        rows = [{"n": i, "t": str(i)} for i in range(150000)]
        t = threading.Thread(target=beat); t.start()
        c = threading.Thread(target=lambda: got.append(hh.run([_module("a", rows=rows)]))); c.start()
        end = time.monotonic() + 5
        while not hh._ONE.locked() and time.monotonic() < end:
            time.sleep(0.001)
        n0 = beats[0]
        second = hh.run([_module("a", rows=rows)])
        c.join(); stop.set(); t.join()
        self.assertEqual(second, {"error": "a count is running already"})
        self.assertNotIn("error", got[0])
        self.assertGreater(beats[0] - n0, 20, "this process went on meanwhile")

    def test_a_count_that_takes_too_long_is_stopped_and_one_that_fails_says_why(self):
        real = hh.census
        self.addCleanup(setattr, hh, "census", real)
        hh.census = lambda modules: time.sleep(60)
        t = time.monotonic()
        self.assertIn("was stopped", hh.run([], limit=0.3)["error"])
        self.assertLess(time.monotonic() - t, 10)

        def broken(modules):
            raise ValueError("no luck")
        hh.census = broken
        self.assertEqual(hh.run([]), {"error": "ValueError: no luck", "forkMs": unittest.mock.ANY})
        hh.census = lambda modules: os._exit(3)
        self.assertEqual(hh.run([])["error"], "the copy ended without an answer")
        with self.assertRaises(ChildProcessError):
            os.waitpid(-1, os.WNOHANG)


if __name__ == "__main__":
    unittest.main()

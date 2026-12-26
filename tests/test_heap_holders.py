#!/usr/bin/env python3
"""Who holds the memory (kernel/heap_holders.py, GET /perf/holders): every object counted once, at the first holder by name, in a
copy of the process that reads and changes nothing. SYNTHETIC modules.

Each case counts every object of its process several times over, and a whole suite's process holds millions that other tests
left: so the cases run in a small process of their own (InAProcessOfItsOwn), under a second or two whatever ran before."""
import gc
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import unittest.mock
import weakref

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
from romp_load import load_source  # noqa: E402

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()          # hermetic before the load, as every module here
os.environ.pop("ROMP_STATE_DIR", None)                     # a live kernel's export outranks the XDG floor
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


ALONE = os.environ.get("ROMP_TEST_HEAP_HOLDERS") == "alone"
_Cases = unittest.TestCase if ALONE else object            # no cases of the suite's own process


class InAProcessOfItsOwn(unittest.TestCase):
    @unittest.skipIf(ALONE, "this is that process")
    def test_the_cases(self):
        r = subprocess.run([sys.executable, os.path.realpath(__file__)], capture_output=True, text=True, timeout=240,
                           env=dict(os.environ, ROMP_TEST_HEAP_HOLDERS="alone"))
        self.assertEqual(r.returncode, 0, r.stderr[-6000:])
        ran = re.search(r"^Ran (\d+) tests", r.stderr, re.M)
        self.assertGreaterEqual(int(ran.group(1)) if ran else 0, 19, r.stderr[-2000:])


class Count(_Cases):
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

    def _garbage(self, make):
        """What `make` leaves behind counts for: (garbage, elsewhere) in MB, over what there was before."""
        gc.collect(); gc.disable()
        self.addCleanup(gc.enable)
        cache = [{"n": i, "t": str(i)} for i in range(20000)]
        mods = [_module("a", cache=cache)]
        b = hh.census(mods)["elsewhere"]
        make(cache)
        a = hh.census(mods)["elsewhere"]
        gc.enable(); gc.collect()
        return (a["garbage"]["bytes"] - b["garbage"]["bytes"]) / MB, (a["bytes"] - b["bytes"]) / MB

    def test_a_dead_object_that_points_at_a_live_cache_makes_none_of_it_garbage(self):
        def make(cache):
            dead = _Node(); dead.me, dead.records, dead.names = dead, cache, globals()
        garbage, more = self._garbage(make)
        self.assertLess(garbage, 0.1)
        self.assertLess(more, 0.1)

    def test_garbage_that_hangs_on_a_function_a_frame_or_a_class_is_garbage(self):
        def closure(cache):
            rows = [_text(1000) + str(i) for i in range(4000)]

            def again(n):
                return again(n - 1) if n else rows
            again(1)

        def caught(cache):
            rows = [_text(1000) + str(i) for i in range(4000)]
            try:
                raise ValueError(len(rows))
            except ValueError as e:
                err = e                                    # exception, traceback, frame, exception
            return err and None

        def klass(cache):
            class Dead:
                rows = [_text(1000) + str(i) for i in range(4000)]
            Dead.me = Dead
        for make in (closure, caught, klass):
            with self.subTest(make.__name__):
                self.assertAlmostEqual(self._garbage(make)[0], 4.2, delta=0.3)

    def test_no_code_of_an_object_it_meets_runs(self):
        ran = []

        class Nosy:
            def __hash__(self):
                ran.append("hash"); return 7

            def __eq__(self, other):
                ran.append("eq"); return self is other

            def __sizeof__(self):
                ran.append("sizeof"); return 5000

            def __len__(self):
                ran.append("len"); return 1

            def __bool__(self):
                ran.append("bool"); return True

            def __getattr__(self, name):
                ran.append(name); raise AttributeError(name)
        rows = [{Nosy(): 1, Nosy(): 2} for _ in range(50)]
        ran.clear()
        d = hh.census([_module("a", rows=rows, one=Nosy())])
        self.assertEqual(ran, [])
        self.assertGreater(self._names(d)["a.rows"]["objects"], 150)

    def test_nor_a_metaclass_of_its_own(self):
        ran = []

        class Meta(type):
            def __eq__(cls, other):                        # and so no hash: a table keyed by the class would fail
                ran.append("eq"); return cls is other

            def __getattribute__(cls, name):
                ran.append(name); return type.__getattribute__(cls, name)
        one = Meta("One", (), {})()
        ran.clear()
        d = hh.census([_module("a", rows=[one] * 3)])
        self.assertEqual(ran, [])
        self.assertIn("One", [t["type"] for t in d["types"]])

    def test_an_object_that_makes_another_when_asked_does_not_keep_the_count_going(self):
        m = unittest.mock.MagicMock()                      # its __sizeof__, its hash and every other method make mocks
        d = hh.census([_module("a", m=m, rows=[{m: 1}, [m.child]])])
        self.assertLess(d["globals"]["objects"], 5000)

    def test_the_keys_of_a_shape_many_share_are_named_and_a_rare_ones_are_not(self):
        rows = [{"uuid": i, "turn": i} for i in range(20000)]
        blocks = sys.getallocatedblocks()
        d = hh.census([_module("a", rows=rows, one=[{"private_name": 1} for _ in range(90)])])
        self.assertIn({"first": ["uuid", "turn"], "dicts": 20000}, d["shapes"], "counted, not sampled")
        self.assertNotIn("private_name", json.dumps(d))
        self.assertLess(abs(d["blocks"] - blocks), 5000, "the heap's blocks, not this count's tables with them")


class InACopy(_Cases):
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

    def test_no_copy_is_made_where_the_free_memory_is_known_to_be_short(self):
        mods = [_module("a", x=[1])]
        with unittest.mock.patch.object(hh.os, "fork", side_effect=AssertionError("forked")):
            d = hh.run(mods, resident=1700 * MB, available=3000 * MB)
        self.assertIn("not enough free memory for a copy: 3000 MB free", d["error"])
        self.assertNotIn("error", hh.run(mods, resident=MB, available=1 << 40))
        self.assertNotIn("error", hh.run(mods, resident=1700 * MB, available=None), "not known: it goes ahead")

    def test_a_copy_that_grows_past_its_bound_gives_up(self):
        rows = [{"n": i} for i in range(300000)]
        real = hh._copy
        self.addCleanup(setattr, hh, "_copy", real)
        hh._copy = lambda w, modules, most: real(w, modules, 1 << 20)
        self.assertIn("MemoryError: the count passed 1 MB", hh.run([_module("a", rows=rows)])["error"])
        self.assertIsNone(hh._BOUND[0], "the copy's alone")

    def test_the_collector_is_off_over_the_fork_and_as_it_was_after(self):
        seen, real = [], os.fork

        def fork():
            seen.append(gc.isenabled()); return real()
        with unittest.mock.patch.object(hh.os, "fork", fork):
            hh.run([_module("a", x=[1])])
            self.assertTrue(gc.isenabled())
            gc.disable(); self.addCleanup(gc.enable)
            hh.run([_module("a", x=[1])])
            self.assertFalse(gc.isenabled(), "the kernel's exit turns it off on purpose")
        self.assertEqual(seen, [False, False])

    def test_the_answer_is_not_lost_to_a_walk_that_would_not_fit(self):
        t = [0.0]

        def clock():                                       # each look at the clock is 40 s on
            t[0] += 40.0; return t[0]
        d = hh.census([_module("a", x=[_text(MB)], y=[_text(MB)])], clock=clock)
        self.assertEqual(len(d["globals"]["top"]), 2)
        self.assertLess(sum("alone" in r for r in d["globals"]["top"]), 2)

    def test_a_refused_copy_leaves_no_file_open_and_says_why(self):
        def files():
            return len(os.listdir("/dev/fd"))
        n = files()
        with unittest.mock.patch.object(hh.os, "fork", side_effect=OSError(35, "Resource temporarily unavailable")):
            for _ in range(3):
                self.assertIn("could not be copied", hh.run([])["error"])
        with unittest.mock.patch.object(hh.os, "pipe", side_effect=OSError(24, "Too many open files")):
            self.assertIn("Too many open files", hh.run([])["error"])
        self.assertEqual(files(), n)
        self.assertFalse(hh._ONE.locked())

    def test_a_process_with_many_files_open_gets_its_answer(self):
        import resource
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        want = 1400 if hard == resource.RLIM_INFINITY else min(1400, hard)
        if want < 1200:
            self.skipTest("this account may not open enough files")
        resource.setrlimit(resource.RLIMIT_NOFILE, (max(want, soft), hard))
        self.addCleanup(resource.setrlimit, resource.RLIMIT_NOFILE, (soft, hard))
        held = [os.open(os.devnull, os.O_RDONLY) for _ in range(1100)]
        self.addCleanup(lambda: [os.close(f) for f in held])
        self.assertNotIn("error", hh.run([_module("a", x=[1])]))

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

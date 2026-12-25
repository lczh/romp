#!/usr/bin/env python3
"""The parsed transcript from the Rust side (kernel/rust_tree.py, rust/crates/romp-read/src/light.rs, STATE/rust-tree; rust/SPIKE.md, M3.1):
compared with the parse the kernel made, never used. The rows themselves are held to the event model's own document and whole parse over
random transcripts that grow, by tools/rust-spike/check_tree.py; here a small share of that, planted mistakes, and the hand-over."""
import collections
import contextlib
import gc
import itertools
import json
import os
import queue
import re
import shutil
import tempfile
import threading
import time
import types
import unittest
import weakref
from pathlib import Path
from unittest import mock

from romp_load import load_source

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
HERE = Path(os.path.realpath(__file__)).parent
shadowed = load_source("rust_shadow_for_tree", str(HERE / "test_rust_shadow.py"))
km, jd, fm, rsh, NOW, T0, REAL, until = shadowed.km, shadowed.jd, shadowed.fm, shadowed.rsh, shadowed.NOW, shadowed.T0, shadowed.REAL, shadowed.until
rtr, em = km.rtr, km.em


class _Trees(shadowed._Shadowed):
    def setUp(self):
        super().setUp()
        self.trees = self.sh.trees
        here = mock.patch.object(em, "_CKPT_DIR_FN", lambda: jd.STATE / "checkpoints")   # another test file may have left documents off
        here.start(); self.addCleanup(here.stop)
        self.addCleanup(lambda: self.assertTrue(until(lambda: self.running() == 0), "its thread ends with it"))
        self.addCleanup(self.off)
        jd.MESSAGES.parent.mkdir(parents=True, exist_ok=True)
        jd.MESSAGES.write_text("")
        os.utime(jd.MESSAGES, (NOW, NOW))
        for sid in fm.SIDS:
            jd.parse_cache_drop(sid)

    @staticmethod
    def running():
        return sum(t.name == "rust-tree" for t in threading.enumerate())

    def turn_on(self, word="on"):
        (jd.STATE / rtr.SETTING).write_text(word)
        self.word("on")
        return self.sh.enabled()

    def parse(self, *sids):
        """Each one parsed anew, and compared."""
        for sid in sids or fm.SIDS:
            jd.parse_cache_drop(sid)
            km._parse(str(self.tpath[sid]), sid, NOW)
            self.assertTrue(until(lambda: self.trees.slot is None, 30), self.sh.report())
        return {k[9:]: v for k, v in self.sh.n.items() if k.startswith("treeRows ")}

    def logged(self):
        p = jd.STATE / rsh.LOG
        return [json.loads(ln) for ln in p.read_text().splitlines()] if p.exists() else []


class Setting(_Trees):
    def test_it_is_off_without_its_word_and_without_the_shadow(self):
        self.fake("same")
        self.word("on"); self.sh.enabled()
        self.assertEqual((self.sh.on, self.trees.on, jd._PARSED_FN), (True, False, None))
        self.word("off"); (jd.STATE / rtr.SETTING).write_text("on"); self.sh.enabled()
        self.assertEqual((self.sh.on, self.trees.on, jd._PARSED_FN), (False, False, None))
        for w, want in (("off", False), (" ON\n", True), ("serve", False), ("on", True)):
            self.assertTrue(self.turn_on(w))
            self.assertEqual((self.trees.on, jd._PARSED_FN is not None), (want, want), w)
        self.word("off"); self.sh.enabled()
        self.assertEqual((self.trees.on, jd._PARSED_FN), (False, None))

    def test_one_a_second_and_none_while_a_part_that_is_served_is_made(self):
        self.fake("same"); self.turn_on()
        with mock.patch.object(self.trees, "wake", mock.Mock()):
            self.trees.offer("a", "l", [], ((), None), False, {})
            self.assertEqual((self.trees.slot[0], self.sh.n["treeRows skipped"]), ("a", 0))
            self.trees.slot = None
            self.trees.offer("b", "l", [], ((), None), False, {})
            self.assertEqual((self.trees.slot, self.sh.n["treeRows skipped"]), (None, 1), "within a second")
            self.trees.asked = -99.0
            self.trees.offer("b", "l", [], None, False, {})
            self.assertEqual((self.trees.slot, self.sh.n["treeRows skipped"]), (None, 2), "a parse no key names")
            self.sh.mode, self.sh.busy = "serve", True; self.sh.warm.add("b")
            self.trees.offer("b", "l", [], ((), None), False, {})
            self.assertEqual((self.trees.slot, self.sh.n["treeRows skipped"]), (None, 3), "the process is busy with a part")
            self.sh.busy = False
            self.trees.offer("b", "l", [], ((), None), False, {})
            self.assertEqual(self.trees.slot[0], "b")
            self.trees.slot, self.sh.busy = None, True
            self.trees.held["b"] = held = (7, [], 0, 0, 1)
            with mock.patch.object(rtr, "REST_S", 0):
                self.assertEqual(self.trees.one("b", "l", [], ((), None), False, {}, 0.0)[0], "skipped", "a part came meanwhile")
            self.assertIs(self.trees.held["b"], held)
            self.sh.mode = "on"
        said = self.sh.report()["tree"]
        self.assertEqual((said["sessions"], said["neverCompared"], said["mostMissed"]), (2, 2, 4), "parses of one session with none compared")

    def test_no_thread_waits_for_an_answer_nobody_will_give(self):
        self.fake("hang"); self.turn_on()
        km._parse(str(self.tpath[fm.WEB]), fm.WEB, NOW)
        self.assertTrue(until(lambda: self.sh.busy and self.trees.slot is not None))
        (jd.STATE / rtr.SETTING).write_text("off"); self.word("on"); self.sh.enabled()
        self.assertTrue(until(lambda: self.running() == 0, 4), "the setting taken back while the process hangs")

    def test_a_question_pushed_out_of_the_queue_is_answered_with_nothing(self):
        sh, got = self.sh, []
        sh.q = queue.Queue(2)                                # nobody takes from it
        t = threading.Thread(target=lambda: got.append(sh.ask_now("s", {})))
        t.start()
        self.assertTrue(until(lambda: sh.q.qsize() == 1))
        with mock.patch.object(sh, "message", lambda *a: {"want": None, "moved": {}}), mock.patch.object(sh, "share", lambda ctx: ""):
            for _ in range(2):
                sh.tl.rec = types.SimpleNamespace(sid="s")
                sh.offer({}, {"ps": {"turns": []}}, {})
        t.join(4)
        self.assertEqual((t.is_alive(), got, sh.n["dropped"]), (False, [None], 1))


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class Live(_Trees):
    def setUp(self):
        super().setUp()
        for q in (mock.patch.dict(os.environ, {"ROMP_READ_BIN": str(REAL)}), mock.patch.object(rtr, "TREE_S", -1.0)):
            q.start(); self.addCleanup(q.stop)
        self.assertTrue(self.turn_on())
        self.said, ask = [], self.sh.ask_now
        self.sh.ask_now = lambda sid, msg, *a: self.said.append((msg, ask(sid, msg, *a))) or self.said[-1][1]

    def add(self, sid, *recs):
        with self.tpath[sid].open("a") as fh:
            fh.writelines(json.dumps(r) + "\n" for r in recs)

    def test_every_parse_is_the_same_and_only_what_changed_is_said_again(self):
        self.assertEqual(self.parse(), {"same": 3}, self.sh.report())
        sid = fm.WEB
        self.add(sid, fm.uline(NOW - 60, "and one more thing", "n1", "a1"))
        self.assertEqual(self.parse(sid), {"same": 4}, self.sh.report())
        msg, a = self.said[-1]
        self.assertEqual((msg["have"], a["light"]["keep"], len(a["light"]["turns"])), (self.said[0][1]["light"]["version"], a["light"]["count"] - 1, 1))
        self.assertEqual(self.parse(sid), {"same": 5}, self.sh.report())
        self.assertEqual((self.said[-1][1]["light"]["turns"], self.said[-1][1]["rows"]), ([], b""), "nothing changed")
        self.assertEqual(set(self.sh.report()["tree"]), {"on", "thereMs", "hereMs", "meanBytes", "mostBytes", "sessions", "neverCompared", "mostMissed"})

    def test_no_parse_is_held_once_it_was_compared(self):
        class Turns(list):
            pass
        self.parse()
        seen, one = [], self.trees.one

        def spy(sid, leaf, files, key, sdk, session, since):
            seen.append(weakref.ref(session.setdefault("_probe", Turns())))
            return one(sid, leaf, files, key, sdk, session, since)
        self.trees.one = spy
        self.parse(fm.WEB)
        del self.trees.one
        jd.parse_cache_drop(fm.WEB)
        self.assertTrue(until(lambda: gc.collect() is not None and seen[0]() is None), "the tree went when the kernel let go of it")

    def test_the_thread_that_parsed_only_hands_over(self):
        offer, took = jd._PARSED_FN, []

        def timed(*a):
            t = time.perf_counter(); offer(*a); took.append(time.perf_counter() - t)
        jd._PARSED_FN = timed
        for _ in range(6):
            self.parse()
        self.assertLess(sorted(took)[len(took) // 2], 0.0002, took)

    def test_a_difference_is_named_by_its_place_and_once(self):
        self.parse()
        sid, light = fm.API, rtr.light

        def later(em, t):
            head, atoms = json.loads(light(em, t))
            return json.dumps([dict(head, end=head["end"] + ("n1" in head["uuids"])), atoms])
        self.add(sid, fm.uline(NOW - 60, "something said", "n1", "a1"))
        with mock.patch.object(rtr, "light", later):
            self.assertEqual(self.parse(sid), {"same": 3, "diff": 1}, self.sh.report())
            self.assertEqual(self.parse(sid), {"same": 3, "diff": 2}, "it differs as it did")
            self.add(sid, fm.aline(NOW - 50, "and an answer", "n2", "n1"))
            self.assertEqual(self.parse(sid), {"same": 3, "diff": 3}, "it is another turn's row now, and differs there")
        row, = self.logged()
        self.assertEqual((set(row), row["treeRows"], row["sid"], row["apart"]), ({"t", "sid", "treeRows", "apart", "why"}, "diff", sid, 1))
        self.assertRegex(row["why"], r"^turns\[\d+\]\.end: a int against a int$")
        self.assertEqual(self.parse(sid), {"same": 4, "diff": 3})
        self.assertEqual([(m["have"] is None, len(a["light"]["turns"])) for m, a in self.said[3:]], [(False, 1), (False, 0), (False, 1), (False, 0)], "nothing is said twice for it")

    def test_a_file_or_the_mail_log_that_moved_is_a_race(self):
        about = self.sh.about

        def moved(sid, *a):
            msg = about(sid, *a)
            self.add(sid, fm.aline(NOW - 30, "written meanwhile", "n2", "a1"))
            return msg
        with mock.patch.object(self.sh, "about", moved):
            self.assertEqual(self.parse(fm.WEB), {"raced": 1})
        os.utime(jd.MESSAGES)                               # mail this moment: the parse may not have read it
        self.assertEqual(self.parse(fm.API), {"raced": 2})
        self.assertEqual(self.logged(), [])

    def test_a_question_that_comes_to_nothing_takes_nothing_back(self):
        sid, about, stamp = fm.WEB, self.sh.about, itertools.count()
        self.assertEqual(self.parse(sid), {"same": 1})

        def moved(sid, *a):
            msg = about(sid, *a)
            self.add(sid, {"type": "mode", "n": next(stamp)})
            return msg
        with mock.patch.object(self.sh, "about", moved):
            self.assertEqual(self.parse(sid), {"same": 1, "raced": 1})
        with mock.patch.object(self.sh, "ask_now", lambda *a: None):
            self.assertEqual(self.parse(sid), {"same": 1, "raced": 1, "skipped": 1})
        self.assertEqual((self.sh.report()["tree"]["mostMissed"], self.sh.report()["tree"]["neverCompared"]), (2, 0))
        self.assertEqual(self.parse(sid), {"same": 2, "raced": 1, "skipped": 1})
        msg, a = self.said[-1]
        self.assertEqual((msg["have"], a["rows"]), (self.said[0][1]["light"]["version"], b""))

    def test_an_answer_of_another_shape_is_a_difference(self):
        def rows(change):
            return lambda a: put(a, change(rows_of(a)))
        shapes = {"a row with no number": rows(lambda r: [{k: v for k, v in x.items() if k != "i"} for x in r]), "a row too few": rows(lambda r: r[:-1]), "a row too many": rows(lambda r: r + r[-1:]),
                  "a place that is text": rows(lambda r: [dict(x, at=["7", 9]) for x in r]), "a turn without uuids": lambda a: a["light"]["turns"][0].pop("uuids"),
                  "a row without its fields": rows(lambda r: [{k: v for k, v in x.items() if k != "s"} for x in r]), "nothing of the texts": lambda a: a["light"].update(landed=None),
                  "a turn too few": lambda a: a["light"]["turns"].pop(), "more kept than there are": lambda a: a["light"].update(keep=3, count=4)}
        honest = self.sh.ask_now
        for n, (name, change) in enumerate(shapes.items(), 1):
            def ask(sid, msg, *a):
                got = honest(sid, msg, *a)
                change(got)
                return got
            self.trees.forget()
            with self.subTest(name), mock.patch.object(self.sh, "ask_now", ask):
                self.assertEqual(self.parse(fm.WEB), {"diff": n}, self.sh.report())
                self.assertEqual((self.logged()[-1]["treeRows"], len(self.logged()), fm.WEB in self.trees.held), ("diff", n, name == "a row without its fields"))
        self.trees.forget()
        self.assertEqual(self.parse(fm.WEB), {"diff": len(shapes), "same": 1})

    def test_every_session_has_its_old_turns_looked_at(self):
        """Comparisons are counted a session: with one count for all, two that take turns could miss theirs for good."""
        self.long(fm.WEB); self.long(fm.API)
        with mock.patch.object(rtr, "DEPTH", 0), mock.patch.object(rtr, "DEEP", 4):
            self.assertEqual(self.parse(fm.WEB, fm.API), {"same": 2})
            real = rtr.light

            def other(em, t):
                head, atoms = json.loads(real(em, t))
                if "u0" in head["uuids"]:
                    atoms[0]["s"]["author"] = 5
                return json.dumps([head, atoms])
            with mock.patch.object(rtr, "light", other):
                for _ in range(4):
                    self.parse(fm.WEB, fm.API)
        self.assertEqual({r["sid"] for r in self.logged()}, {fm.WEB, fm.API})
        self.assertEqual({r["why"] for r in self.logged()}, {"turns[0].atoms[0].s.author: a int against a str"})

    # ── a parse restored from a document ──
    def long(self, sid, turns=6):
        """A transcript of so many turns, each with a rest after it, and its states log."""
        recs, self.states = [], []
        for i in range(turns):
            recs += [fm.uline(T0 + 100 * i, "ask %d" % i, "u%d" % i, "a%d" % (i - 1) if i else None), fm.aline(T0 + 100 * i + 10, "did %d" % i, "a%d" % i, "u%d" % i)]
            self.states += [{"t": T0 + 100 * i + 20, "state": "idle"}, {"t": T0 + 100 * i + 60, "state": "working"}]
        self.tpath[sid].write_text("".join(json.dumps(r) + "\n" for r in recs))
        self.put_states(sid)

    def put_states(self, sid, but=None):
        d = jd.STATE / "states"; d.mkdir(exist_ok=True)
        (d / (sid + ".jsonl")).write_text("".join(json.dumps(r) + "\n" for r in self.states if r is not but))

    def document(self, sid):
        """Its document, written while the row that ends the second turn's rest had not landed; the next parse is restored from it."""
        self.put_states(sid, but=self.states[3])
        jd.parse_cache_drop(sid); em._ASM_CACHE.clear()
        with mock.patch.object(jd, "_PARSED_FN", None), mock.patch.object(em, "_ASM_FIRST_DOC_MIN", 0):
            tree = km._parse(str(self.tpath[sid]), sid, NOW)
            self.assertTrue(em.asm_checkpoint_write(str(self.tpath[sid]), sid, jd._parse_entry(sid)[3], tree=tree))
        self.put_states(sid); em._ASM_CACHE.clear()

    def test_a_restored_turn_that_differs_hides_no_other(self):
        sid, honest = fm.WEB, self.sh.ask_now
        self.long(sid); self.document(sid)
        self.assertEqual(self.parse(sid), {"restored": 1}, self.sh.report())
        cut = km._parse(str(self.tpath[sid]), sid, NOW)["cutTurn"]
        self.assertEqual([(r["treeRows"], r["cutTurn"], r["apart"], r["why"]) for r in self.logged()], [("restored", cut, 1, "turns[1].end: a int against a int (a restored turn)")])
        self.add(sid, fm.uline(NOW - 60, "more", "n1", "a5"))
        self.assertEqual(self.parse(sid), {"restored": 2})
        self.assertEqual(self.parse(sid), {"restored": 3})
        self.assertEqual([(m["have"] is None, len(a["light"]["turns"])) for m, a in self.said], [(True, 6), (False, 1), (False, 0)], "it is not sent again for it")
        self.assertEqual(len(self.logged()), 1, "it is written down once")
        em._ASM_CACHE.clear(); shutil.rmtree(jd.STATE / "checkpoints")
        self.assertEqual(self.parse(sid), {"restored": 3, "same": 1}, "parsed whole it is as the other side said all the while")
        self.assertEqual((len(self.said), self.said[-1][1]["rows"]), (4, b""))
        self.document(sid)
        self.assertEqual(self.parse(sid), {"restored": 4, "same": 1})
        self.assertEqual(len(self.logged()), 1, "it differs as it did")

        def ask(*a):                                         # a mistake in the last turn, the one being talked in
            got = honest(*a)
            self.assertTrue(PLANTS["a wrong text hash"](got))
            return got
        self.add(sid, fm.aline(NOW - 50, "and more", "n2", "n1"))
        with mock.patch.object(self.sh, "ask_now", ask):
            self.assertEqual(self.parse(sid), {"restored": 4, "same": 1, "diff": 1})
        self.assertEqual([(r["treeRows"], r["apart"], r["why"]) for r in self.logged()[1:]], [("diff", 2, "turns[6].atoms[1].lz.h: a str against a str")])

    def test_more_than_a_rest_apart_in_a_restored_turn_is_a_difference(self):
        """In the very turn whose rest ends otherwise in its document."""
        first = on_a_row(lambda r: r["s"].get("uuid") == "a1", lambda r: r["lz"].update(h="00000000"))
        for n, (plant, why) in enumerate(((first, "turns[1].atoms[1].lz.h: a str against a str"),
                                          (on_a_row(lambda r: r["s"].get("uuid") == "a1", lambda r: r.update(i=r["i"] + 1)), "turns[1].atoms[1]: its record's place"),
                                          (on_a_row(lambda r: r["s"].get("uuid") == "a1", lambda r: r.update(seq=1)), "turns[1].atoms[1]: its record's order"),
                                          (lambda a: a["light"]["turns"][1]["segs"][0].__setitem__(5, 9) is None, "turns[1].end: a int against a int"),
                                          (on_a_row(lambda r: r["s"].get("uuid") == "a3", lambda r: r.update(seq=1)), "turns[3].atoms[1]: its record's order")), 1):
            honest = self.sh.ask_now

            def ask(*a):
                got = honest(*a)
                self.assertTrue(plant(got))
                return got
            self.long(fm.WEB); self.document(fm.WEB); self.trees.forget()
            with self.subTest(why), mock.patch.object(self.sh, "ask_now", ask):
                self.assertEqual(self.parse(fm.WEB), {"diff": n})
                self.assertIn((why + " (a restored turn)", "diff"), [(r["why"], r["treeRows"]) for r in self.logged()])

    def test_a_turn_said_to_stand_that_a_document_changed_is_asked_for_again(self):
        sid = fm.WEB
        self.long(sid)
        self.assertEqual(self.parse(sid), {"same": 1})
        self.document(sid)
        self.assertEqual(self.parse(sid), {"same": 1, "restored": 1}, self.logged())
        self.assertEqual([(m["have"] is None, a["light"]["keep"]) for m, a in self.said], [(True, 0), (False, 6), (True, 0)])
        self.assertEqual([(r["treeRows"], r["why"]) for r in self.logged()], [("restored", "turns[1].end: a int against a int (a restored turn)")], "not as a prefix that is stale")
        self.assertEqual(self.parse(sid), {"same": 1, "restored": 2})
        self.assertEqual(len(self.said), 4, "and asked for once")

        ask, calls = self.sh.ask_now, []                     # where the file moves before it is said again, the next question settles it
        self.trees.forget(); em._ASM_CACHE.clear(); jd.parse_cache_drop(sid)
        shutil.rmtree(jd.STATE / "checkpoints")
        self.assertEqual(self.parse(sid), {"same": 2, "restored": 2})
        self.document(sid)
        with mock.patch.object(self.sh, "ask_now", lambda *a: calls.append(1) or (ask(*a) if len(calls) != 2 else {"tree": "raced"})):
            self.assertEqual(self.parse(sid), {"same": 2, "restored": 2, "raced": 1})
        self.assertEqual(self.parse(sid), {"same": 2, "restored": 3, "raced": 1})

    def test_a_turn_more_does_not_hide_the_others(self):
        sid = fm.WEB
        self.long(sid)
        parsed = jd._PARSED_FN

        def merged(sid, leaf, files, key, human, session):   # as where a document was cut inside what is one turn now
            t = session["turns"]
            whole = {**t[2], "atoms": t[2]["atoms"] + t[3]["atoms"], "end": t[3]["end"]}
            last = {**t[5], "end": t[5]["end"] + 1}
            return parsed(sid, leaf, files, key, human, {**session, "turns": [*t[:2], whole, t[4], last]})
        with mock.patch.object(jd, "_PARSED_FN", merged):
            self.assertEqual(self.parse(sid), {"diff": 1})
        self.assertEqual([r["why"] for r in self.logged()], ["turns[2].end: a int against a int", "turns[5].end: a int against a int", "turns: 5 items against 6, the same as far as turns[2]"])

    def test_what_the_port_does_not_answer_is_refused_and_no_difference(self):
        rec = fm.uline(NOW - 60, "an odd stamp", "n1", "a1")
        self.add(fm.WEB, dict(rec, timestamp="2026-06-10T09:00:00"))
        self.assertEqual(self.parse(fm.WEB), {"refused": 1}, self.sh.report())
        self.assertEqual(self.parse(fm.WEB), {"refused": 2})
        self.assertEqual([(r["treeRows"], r["why"]) for r in self.logged()], [("refused", "a timestamp in a spelling not ported")], "written down once")
        other = Path(self.td.name) / "other.jsonl"
        other.write_text(json.dumps(fm.uline(NOW - 60, "of an agent", "g1")) + "\n")
        self.parse(fm.API)
        jd.parsed_session(fm.API, [str(other)], NOW)
        self.assertTrue(until(lambda: self.trees.slot is None))
        self.assertEqual((self.sh.n["treeRows refused"], self.logged()[-1]["why"]), (3, "another transcript than the one held for this session"))

    @unittest.skipIf(os.geteuid() == 0, "root reads everything")
    def test_a_transcript_that_cannot_be_read_is_said_to_be_one_by_both(self):
        p = self.tpath[fm.TESTS]
        p.chmod(0); self.addCleanup(p.chmod, 0o644)
        self.assertEqual(self.parse(fm.TESTS), {"same": 1}, self.sh.report())
        self.assertEqual(self.said[-1][1]["light"]["readFailed"], "Permission denied")

    def test_after_the_process_ends_everything_is_said_again(self):
        spawn, born = self.sh.spawn, []
        self.sh.spawn = lambda: born.append(spawn()) or born[-1]
        self.parse(); self.assertEqual(self.parse()["same"], 6)
        self.assertEqual(self.said[-1][1]["light"]["turns"], [])
        born[-1].kill(); born[-1].wait()
        self.assertEqual(self.parse()["same"], 9, self.sh.report())
        self.assertEqual((len(born), self.said[-1][0]["have"] is None, self.said[-1][1]["light"]["keep"]), (2, False, 0), "a version of another process stands for nothing")


# ── the rows ──
def rows_of(a):
    return [json.loads(r) for r in a["rows"].split(b"\n")[:-1]]


def put(a, rows):
    a["rows"] = "".join(json.dumps(r) + "\n" for r in rows).encode()
    return True


def on_a_row(want, change):
    """A mistake in the last row that has what it takes."""
    def plant(a):
        rows = rows_of(a)
        r = next((r for r in reversed(rows) if want(r)), None)
        return bool(r) and (change(r), put(a, rows))[1]
    return plant


def on_a_turn(want, change):
    def plant(a):
        t = next((t for t in reversed(a["light"]["turns"]) if want(t)), None)
        return bool(t) and (change(t), True)[1]
    return plant


def lazy(k):
    return lambda r: k in r.get("lz", {})


def seg(i, v):
    return on_a_turn(lambda t: True, lambda t: t["segs"][-1].__setitem__(i, v(t["segs"][-1][i])))


def shifted(a):
    rows = rows_of(a)
    j = next((j for j in range(len(rows) - 1) if "at" in rows[j] and "at" in rows[j + 1]), None)
    if j is None:
        return False
    rows[j]["at"] = rows[j + 1]["at"]
    return put(a, rows)


def swapped(a):
    rows, at = rows_of(a), 0
    for t in a["light"]["turns"]:
        if len(t["uuids"]) > 1:
            rows[at], rows[at + 1] = rows[at + 1], rows[at]
            return put(a, rows)
        at += len(t["uuids"])
    return False


def too_many_stand(a):
    said = a["light"]
    if not said["keep"] or not said["turns"]:
        return False
    said["keep"] += 1
    return put(a, rows_of(a)[len(said["turns"].pop(0)["uuids"]):])


def cut(k):
    def plant(a):
        c = a["light"]["cut"]
        return isinstance(c, dict) and c[k] is not None and c.__setitem__(k, c[k] + 1) is None
    return plant


def of_the_answer(k):
    def plant(a):
        said = a["light"]
        got = said[k][1] if k == "landed" else said[k]
        return bool(got) and got.pop() is not None
    return plant


PLANTS = {
    "a wrong text hash": on_a_row(lambda r: r.get("lz", {}).get("nt"), lambda r: r["lz"].update(h="00000000")),
    "a missing mail id": on_a_row(lazy("mid"), lambda r: r["lz"]["mid"].pop()),
    "a missing tool id": on_a_row(lazy("tu"), lambda r: r["lz"]["tu"].pop()),
    "a missing tool result": on_a_row(lazy("tr"), lambda r: r["lz"].pop("tr")),
    "a stop not marked": on_a_row(lazy("ir"), lambda r: r["lz"].pop("ir")),
    "a structured result not marked": on_a_row(lazy("tur"), lambda r: r["lz"].pop("tur")),
    "romp's own words as a person's": on_a_row(lazy("mw"), lambda r: r["lz"].pop("mw")),
    "prose miscounted": on_a_row(lazy("pc"), lambda r: r["lz"].update(pc=r["lz"]["pc"] + 1)),
    "an author lost": on_a_row(lambda r: "author" in r["s"], lambda r: r["s"].pop("author")),
    "an idle span's end": on_a_row(lambda r: r["s"]["type"] == "idle", lambda r: r["s"].update(end=r["s"]["end"] + 1)),
    "a time that is no int": on_a_row(lambda r: isinstance(r["s"]["t"], int), lambda r: r["s"].update(t=float(r["s"]["t"]))),
    "an atom's place a line off": shifted,
    "a record's number off by one": on_a_row(lambda r: r["i"] >= 0, lambda r: r.update(i=r["i"] + 1)),
    "a wrong reading order": on_a_row(lambda r: r["i"] >= 0, lambda r: r.update(seq=r["i"] + 7)),
    "two atoms the wrong way round": swapped,
    "a segment said to have worked": seg(6, lambda v: 1 - v),
    "a segment said to be a person's": seg(8, lambda v: 1 - v),
    "a segment an atom short": seg(5, lambda v: v - 1),
    "a turn's end off by one": on_a_turn(lambda t: True, lambda t: t.update(end=t["end"] + 1)),
    "a turn said to be over": on_a_turn(lambda t: True, lambda t: t.update(ended=not t["ended"])),
    "a turn's trigger lost": on_a_turn(lambda t: t["triggerAt"] is not None, lambda t: t.update(triggerAt=None)),
    "a turn's tool lost": on_a_turn(lambda t: t["tools"], lambda t: t["tools"].pop()),
    "one turn too many said to stand": too_many_stand,
    "a landed text lost": of_the_answer("landed"),
    "a skill load lost": of_the_answer("skillLoads"),
    "a cut a record off": cut("seq"),
    "a cut a turn off": cut("turns"),
    "a cut elsewhere in the file": cut("at"),
}
# what the kernel's own parse does not say, so that only the document can: where it would cut now, and the number and the order of a record not
# yet in a document
UNSEEN_LIVE = {"a cut a record off", "a cut a turn off", "a cut elsewhere in the file", "a record's number off by one", "a wrong reading order"}


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class Rows(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        env = mock.patch.dict(os.environ, {"ROMP_RECORD_STORE": "off", "ROMP_READ_BIN": str(REAL)})
        env.start(); cls.addClassCleanup(env.stop)
        spike = HERE.parent / "tools" / "rust-spike"
        cls.ct = load_source("check_tree_for_tests", str(spike / "check_tree.py"))
        cls.em, cls.rt = cls.ct.load("romp_em_rows", HERE.parent / "kernel" / "event_model.py"), cls.ct.load("romp_rust_tree_rows", HERE.parent / "kernel" / "rust_tree.py")
        cls.em._ASM_FIRST_DOC_MIN = 0
        cls.dir = tempfile.mkdtemp()
        cls.addClassCleanup(shutil.rmtree, cls.dir, True)
        with contextlib.redirect_stderr(open(os.devnull, "w")):
            cls.ct.load("dump_graph_rows", spike / "dump_graph.py").fuzz(cls.em, cls.dir + "/cases", "tests", 260)
        cls.cases = [(cls.dir + "/cases", json.loads(ln)) for ln in open(cls.dir + "/cases/cases.jsonl")]

    def grow(self, **k):
        n, bad = collections.Counter(), []
        with contextlib.redirect_stderr(open(os.devnull, "w")):
            self.ct.grow(self.em, self.rt, self.cases, self.dir + "/w", n, bad, **k)
        return n, bad

    def test_every_state_of_growing_files_is_the_documents_and_the_whole_parses(self):
        n, bad = self.grow()
        self.assertEqual(bad, [])
        for k, least in (("trees", 1800), ("documents with turns", 200), ("document rows", 2000), ("turns kept", 1000), ("running same", 1800), ("running: bypass", 200), ("running: fold", 80),
                         ("running: restore", 30), ("asked for whole again", 1), ("python's running parse is not its whole one: restored", 2), ("cut back", 50), ("another file grew", 5),
                         ("who types flipped", 50), ("only the clock", 50), ("refused where python raises", 50)):
            self.assertGreaterEqual(n[k], least, (k, dict(n)))
        self.assertTrue(100 < n["sdk"] < n["trees"] - 100, "both readings of who types")

    def test_a_record_written_twice_hangs_on_one_past_the_cut(self):
        """Random files hardly make this one: the copy a later one stands for counts for the cut all the same."""
        d = Path(self.dir) / "twice"; d.mkdir(exist_ok=True)
        recs = [fm.uline(1, "first", "x", "z"), fm.uline(2, "first", "x"), fm.aline(3, "yes", "a1", "x"), fm.uline(4, "second", "u2", "a1"), fm.aline(5, "yes", "a2", "u2"),
                fm.uline(6, "third", "z", "a2"), fm.aline(7, "yes", "a3", "z"), fm.uline(8, "fourth", "u3", "a3")]
        for same, word in ((True, "reuse"), (False, None)):
            (d / "s.jsonl").write_text("".join(json.dumps(r) + "\n" for r in (recs if same else recs[1:])))
            s = {"leaf": str(d / "s.jsonl"), "sid": "s", "files": [str(d / "s.jsonl")], "states": str(d / "none"), "postal": str(d / "none"), "now": 9, "sdk": False, "cut": None}
            reader, kept, n = self.ct.Reader(), self.ct.Kept(), collections.Counter()
            self.addCleanup(reader.close)
            self.assertIsNone(self.ct.one(self.em, self.rt, self.ct.Python(self.em, self.dir), reader, s, kept, n))
            self.assertEqual((n["documents"], kept.said["cut"] if word else kept.said["cut"]["turns"]), (0, word) if word else (1, 2))

    def test_messages_absorbed_under_no_id_are_where_the_first_of_them_is(self):
        """To the writer. Its turns do not add up where a cut parts them, nor where two are the same but for their words: it writes none then."""
        def sent(t, words):
            return {"type": "attachment", "timestamp": fm.iso(t), "attachment": {"type": "queued_command", "prompt": words}}
        a, b, c = sent(2, "go on"), sent(2, "and on"), sent(8, "go on")
        d = Path(self.dir) / "bare"; d.mkdir(exist_ok=True)
        for name, before, after, turns in (("none", [], [], 1), ("before", [a], [], 1), ("after", [], [c], 1), ("on both sides", [a], [c], None), ("two at once", [a, b], [], None),
                                           ("two after", [], [c, sent(8, "and on")], 1)):
            recs = [fm.uline(1, "first", "u1"), *before, fm.aline(3, "yes", "a1", "u1"), fm.uline(5, "second", "u2", "a1"), *after, fm.aline(9, "yes", "a2", "u2"), fm.uline(20, "third", "u3", "a2")]
            p = d / (name.replace(" ", "-") + ".jsonl")
            p.write_text("".join(json.dumps(r) + "\n" for r in recs))
            s = {"leaf": str(p), "sid": "s", "files": [str(p)], "states": str(d / "none"), "postal": str(d / "none"), "now": 29, "sdk": False, "cut": None}
            reader, kept, n = self.ct.Reader(), self.ct.Kept(), collections.Counter()
            with self.subTest(name):
                self.assertIsNone(self.ct.one(self.em, self.rt, self.ct.Python(self.em, self.dir), reader, s, kept, n))
                self.assertEqual((n["documents"], kept.said["cut"]["turns"], kept.tree["turns"][0]["atoms"][-1]["uuid"]), (1, turns, "a1"))
            reader.close()

    def test_only_the_version_given_last_stands_for_anything(self):
        p = Path(self.dir) / "versions.jsonl"
        p.write_text("".join(json.dumps(r) + "\n" for r in (fm.uline(1, "first", "u1"), fm.aline(2, "yes", "a1", "u1"), fm.uline(3, "second", "u2", "a1"))))
        s = {"leaf": str(p), "sid": "s", "files": [str(p)], "states": str(p) + ".none", "postal": str(p) + ".none", "now": 9, "sdk": False, "cut": None}
        reader = self.ct.Reader(); self.addCleanup(reader.close)

        def ask(have):
            said = reader.ask(**self.ct.question(s), have=have)["light"]
            return said["version"], said["keep"], len(said["turns"]), said["landed"][0], len(said["landed"][1])
        first = ask(None); second = ask(first[0])
        self.assertEqual((first[1:], second[1:]), ((0, 2, 0, 1), (2, 0, 1, 0)))
        stale = ask(first[0])
        self.assertEqual((stale[1:], ask(stale[0])[1:]), ((0, 2, 0, 1), (2, 0, 1, 0)), "an older one of this very process")
        self.assertEqual(len({first[0], second[0], stale[0]}), 3)

    def test_planted_mistakes_are_seen(self):
        for name, plant in PLANTS.items():
            for side in ("rows", "glue"):
                reader, did = self.ct.Reader(), []
                honest = reader.ask

                def ask(**msg):
                    a = honest(**msg)
                    if a["light"] is not None and plant(a):
                        did.append(1)
                    return a
                reader.ask = ask
                unseen = side == "glue" and name in UNSEEN_LIVE
                _n, bad = self.grow(sides=(side,), reader=reader, most=1, every=(0, 4 if unseen else 1))
                with self.subTest(name=name, side=side):
                    self.assertTrue(did, "no answer it could be planted in")
                    self.assertEqual(bool(bad), not unseen, bad)
                    self.assertFalse(any(re.search(r"\bu\d+\b", b.split(": ", 1)[1]) for b in bad), "a place, no uuid")


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Lazy transcript records (kernel/record_store.py, 2026-12-21; rust/SPIKE.md, step M1): the reader with the record store on
answers what it answers with lists, over both scanners, and off it is the reader it was. The wider proof is the reader's own
suites run under tests/lazy_forced.py. SYNTHETIC fixtures only."""
import array
import json
import os
import random
import sys
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock
from romp_load import load_source

HERE = os.path.dirname(os.path.realpath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin")
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()
os.environ.pop("ROMP_STATE_DIR", None)
em = load_source("romp_event_model_recstore", os.path.join(BIN, "romp-event-model"))
rs = em._rs
NATIVE = rs.library() is not None       # the library is a build product: absent in a checkout that never built it

# Lines Python keeps, skips, or splits in ways a careless scanner gets wrong
ODD = [b'{"a":1}\n', b'\n', b'  {"b": 2}  \r\n', b'not json\n', b'{"a":1}\r{"c":3}\n', b'{"a":1}\rjunk\n', b'[1, 2]\n', b'"s"\n',
       b'{"n":NaN,"i":-Infinity}\n', b'{"a":1,"a":2}\n', b'{"t":"\\ud800 \\u00e9"}\n', b'{"x":"caf\xe9"}\n', b'caf\xe9\n',
       b'\x0b{"v":1}\x0c\n', b'{"v":\x0c1}\n', b'\xef\xbb\xbf{}\n', b'{"f":1e400,"g":0.1}\n', b'01\n', b'{"s":"a\x01b"}\n',
       "{\"u\":\"line\u2028sep\"}\n".encode(), b'null\n', b'\r\n', b'7' * 4301 + b'\n']


def body(rng, n):
    out = []
    for i in range(n):
        if rng.random() < 0.3:
            out.append(rng.choice(ODD))
        else:
            out.append(json.dumps({"uuid": "u%d" % i, "type": rng.choice(["user", "assistant"]), "text": "x" * rng.randrange(200)}).encode() + b"\n")
    return b"".join(out)


class Base(unittest.TestCase):
    MODE = "lazy-python"

    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.p = os.path.join(td.name, "t.jsonl")
        for k, v in (("MIN_BYTES", 2000), ("TAIL_KEEP", 500), ("TAIL_MAX", 1500), ("_BLOCK", 700)):
            p = mock.patch.object(rs, k, v)
            p.start(); self.addCleanup(p.stop)
        p = mock.patch.dict(os.environ, {"ROMP_RECORD_STORE": self.MODE})
        p.start(); self.addCleanup(p.stop)
        self.addCleanup(em._JSONL_CACHE.clear)

    def write(self, data, how="wb"):
        with open(self.p, how) as f:
            f.write(data)

    def plain(self):
        """What the list scanner answers for the file now: (records, offsets, consumed, crc)."""
        offs, crc = array.array("q"), [0]
        with open(self.p, "rb") as fh:
            recs, consumed, _ = em._scan_jsonl_stream(fh, 0, offs, limit=os.path.getsize(self.p), crc=crc)
        return recs, offs, consumed, crc[0]

    def check(self, ent):
        recs, offs, consumed, crc = self.plain()
        self.assertEqual(json.dumps(list(ent[4])), json.dumps(recs))      # as text: NaN is not equal to itself
        self.assertEqual((ent[2], ent[7], ent[10]), (consumed, offs, crc))
        return recs


class LazyReads(Base):
    def test_every_read_answers_as_the_list_scanner(self):
        rng = random.Random(7)
        for case in range(40):
            em._JSONL_CACHE.clear()
            self.write(body(rng, rng.randrange(20, 60)))
            gen = None
            for step in range(6):
                ent = em._read_jsonl_entry(self.p)
                recs = self.check(ent)
                gen = gen or ent[6]
                self.assertEqual(ent[6], gen, "appends keep the generation")
                self.assertEqual(len(ent[4]), len(recs))
                for i in (0, -1, len(recs) // 2):
                    self.assertEqual(json.dumps(ent[4][i]), json.dumps(recs[i]))
                a, b = sorted(rng.randrange(len(recs) + 1) for _ in range(2))
                self.assertEqual(json.dumps(list(ent[4][a:b])), json.dumps(recs[a:b]))
                self.write(body(rng, rng.randrange(1, 12)) + (b'{"torn":' if step % 2 else b""), "ab")
                if step % 2:
                    self.write(b' 1}\n', "ab")

    def test_old_records_are_on_file_and_the_newest_in_memory(self):
        self.write(b"".join(json.dumps({"n": i, "pad": "y" * 80}).encode() + b"\n" for i in range(100)))
        r = em._read_jsonl_entry(self.p)[4]
        self.assertIsInstance(r, rs.Records)
        self.assertGreater(r.frozen, 80)
        self.assertIs(r[-1], r[len(r) - 1], "the tail is decoded once")
        self.assertIsNot(r[0], r[0])
        self.assertEqual(r[0], r[0])
        grown = r
        for i in range(100, 200):
            self.write(json.dumps({"n": i, "pad": "y" * 80}).encode() + b"\n", "ab")
            grown = em._read_jsonl_entry(self.p)[4]
        self.assertEqual(len(r), 100, "a served list never changes")
        self.assertEqual([x["n"] for x in grown], list(range(200)))
        self.assertLess(len(grown.tail), 30, "appends are frozen as they gather")
        self.assertTrue(em._records_shared(grown, r))
        self.assertFalse(em._records_shared(r, grown))

    def test_a_list_that_grows_large_becomes_lazy(self):
        self.write(b'{"n":0}\n')
        self.assertIsInstance(em._read_jsonl_entry(self.p)[4], list)
        self.write(b'{"pad":"zzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"}\n' * 100, "ab")
        r = em._read_jsonl_entry(self.p)[4]
        self.assertIsInstance(r, rs.Records)
        self.check(em._read_jsonl_entry(self.p))

    def test_a_replaced_file_cannot_change_a_held_list(self):
        self.write(b"".join(b'{"old":%d}\n' % i for i in range(300)))
        r = em._read_jsonl_entry(self.p)[4]
        with open(self.p + ".new", "wb") as f:
            f.write(b"".join(b'{"newer":%d}\n' % i for i in range(300)))   # another size: one clock tick can stamp both files,
        os.replace(self.p + ".new", self.p)                             # and the reader knows a file by its stamp and size
        self.assertEqual(r[0], {"old": 0})
        self.assertEqual(em._read_jsonl_entry(self.p)[4][0], {"newer": 0})

    def test_a_rewrite_in_place_raises_and_never_answers_other_bytes(self):
        self.write(b"".join(b'{"old":%d}\n' % i for i in range(300)))
        r = em._read_jsonl_entry(self.p)[4]
        self.write(b"".join(b'{"new":%d}\n' % i for i in range(300)))
        for read in (lambda: r[0], lambda: list(r)):
            with self.assertRaises(rs.StaleRecord):
                read()
        self.assertIsNone(rs.peek(r, 0))
        self.check(em._read_jsonl_entry(self.p))

    def test_an_edit_the_guard_cannot_see_heals_at_the_next_read(self):
        lines = [b'{"n":%05d}\n' % (10000 + i) for i in range(1000)]
        self.write(b"".join(lines))
        ent = em._read_jsonl_entry(self.p)
        lines[5] = b'{"n":99999}\n'                       # the same length, deep in the frozen part, then an append: the reader's
        self.write(b"".join(lines) + b'{"n":1}\n')        #  test of the 64 bytes before its offset passes
        grown = em._read_jsonl_entry(self.p)
        self.assertEqual(grown[6], ent[6])
        with self.assertRaises(rs.StaleRecord):
            list(grown[4])
        healed = em._read_jsonl_entry(self.p)
        self.assertNotEqual(healed[6], ent[6], "a new generation: every fold steps the file again")
        self.assertEqual(self.check(healed)[5], {"n": 99999})

    def test_a_record_that_differs_from_the_file_is_not_dropped_from_memory(self):
        lines = [b'{"n":%05d}\n' % (10000 + i) for i in range(150)]
        self.write(b"".join(lines))                       # under the bound: a list
        self.assertIsInstance(em._read_jsonl_entry(self.p)[4], list)
        lines[5] = b'{"n":99999}\n'
        self.write(b"".join(lines) + b'{"n":1}\n' * 200)
        got = em._read_jsonl_entry(self.p)[4]
        self.assertIsInstance(got, list, "what is in memory and what is on file differ: nothing is frozen")
        self.assertEqual(got[5], {"n": 10005}, "as the list reader answers it")

    def test_a_file_cut_short_during_the_scan_is_read_as_a_list(self):
        self.write(b'{"a":1}\n' * 2000)
        for name in ("native_index", "python_index"):
            real = getattr(rs, name)

            def cut(*a, **k):
                got = real(*a, **k)
                if got is not None:
                    os.truncate(self.p, 8 * 100)
                return got
            em._JSONL_CACHE.clear()
            self.write(b'{"a":1}\n' * 2000)
            with mock.patch.object(rs, name, cut):
                ent = em._read_jsonl_entry(self.p)
            if ent is not None and type(ent[4]) is list:
                self.assertEqual(len(ent[4]), 100)
            else:
                self.assertIsNone({"native_index": None if self.MODE == "lazy-python" else 1, "python_index": 1 if self.MODE == "lazy-python" else None}[name])

    def test_no_descriptor_to_spare_reads_a_list(self):
        self.write(b'{"a":1}\n' * 2000)
        with mock.patch.object(rs.os, "dup", side_effect=OSError(24, "Too many open files")):
            self.assertIs(type(em._read_jsonl_entry(self.p)[4]), list)

    def test_a_count_inside_a_count_does_not_wait_for_itself(self):
        with rs._LOCK:
            rs._count(walked=0)

    def test_reads_from_the_file_are_booked_like_the_readers_own(self):
        self.write(b'{"a":1}\n' * 2000)
        r = em._read_jsonl_entry(self.p)[4]
        n = em._READ_BYTES.get(self.p, 0)
        list(r)
        self.assertEqual(em._READ_BYTES.get(self.p, 0) - n, r.frozen_bytes())

    def test_a_fold_steps_a_lazy_file_as_it_steps_a_list(self):
        self.write(body(random.Random(3), 200))
        step = lambda s, r: s + [r.get("uuid")]
        got = em.fold_records({}, self.p, list, step)
        self.assertEqual(got, [r.get("uuid") for r in self.plain()[0] if isinstance(r, dict)])


@unittest.skipUnless(NATIVE, "the Rust library is not built (scripts/build-rust-ext.sh)")
class NativeReads(LazyReads):
    MODE = "lazy"

    def test_both_scanners_answer_alike(self):
        rng = random.Random(11)
        for case in range(200):
            self.write(b"".join(rng.choice(ODD) if rng.random() < .7 else b'{"k":%d}\n' % case for _ in range(rng.randrange(1, 40)))
                       + rng.choice([b"", b'{"torn"', b"\r"]))
            size = os.path.getsize(self.p)
            for limit in (size, rng.randrange(size + 1)):
                with open(self.p, "rb") as fh:
                    n = rs.native_index(fh.fileno(), 0, limit)
                    self.assertEqual(fh.tell(), 0, "the caller's file position is its own")
                    p = rs.python_index(fh, 0, limit)
                self.assertEqual(n, p, "case %d limit %d" % (case, limit))

    def test_it_was_the_native_scanner_that_ran(self):
        n = rs.counters()["nativeScans"]
        self.write(b'{"a":1}\n' * 1000)
        em._read_jsonl_entry(self.p)
        self.assertEqual(rs.counters()["nativeScans"], n + 1)


class Switch(Base):
    def test_off_by_default_and_by_any_other_word(self):
        td = tempfile.mkdtemp()
        os.environ.pop("ROMP_RECORD_STORE")
        self.assertEqual(rs.mode(td), "")
        for text, want in (("lazy\n", "lazy"), ("lazy-python", "lazy-python"), ("on", ""), ("", ""), ("LAZY", "")):
            Path(td, rs.SETTING).write_text(text)
            self.assertEqual(rs.mode(td), want, repr(text))

    def test_off_the_reader_holds_a_list(self):
        os.environ["ROMP_RECORD_STORE"] = ""
        self.write(b'{"a":1}\n' * 1000)
        self.assertIs(type(em._read_jsonl_entry(self.p)[4]), list)
        self.write(b'{"a":1}\n' * 1000, "ab")
        self.assertIs(type(em._read_jsonl_entry(self.p)[4]), list)

    def test_romps_own_logs_stay_lists_and_codex_transcripts_do_not(self):
        root = os.path.join(os.path.dirname(self.p), "state")
        with mock.patch.object(em, "STATE", Path(root)):
            for rel, want in (("captions/s.jsonl", list), ("timeline/messages.jsonl", list),
                              ("codex/projects/x/s.jsonl", rs.Records)):
                p = os.path.join(root, rel)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                Path(p).write_bytes(b'{"a":1}\n' * 1000)
                self.assertIs(type(em._read_jsonl_entry(p)[4]), want, rel)
                with open(p, "ab") as f:
                    f.write(b'{"a":2}\n' * 1000)
                self.assertIs(type(em._read_jsonl_entry(p)[4]), want, rel)

    def test_a_missing_or_foreign_library_falls_back_to_python_and_says_so_once(self):
        os.environ["ROMP_RECORD_STORE"] = "lazy"
        self.write(b'{"a":1}\n' * 1000)
        junk = self.p + ".dylib"
        Path(junk).write_bytes(b"not a library")
        for lib in (self.p + ".absent", junk):
            em._JSONL_CACHE.clear()
            with mock.patch.dict(os.environ, {"ROMP_EXT_LIB": lib}), mock.patch.object(rs, "_LIB", [None, None]), \
                    mock.patch.object(sys, "stderr") as err:
                self.assertIsInstance(em._read_jsonl_entry(self.p)[4], rs.Records)
                self.assertIsNone(rs.library())
            said = "".join(c.args[0] for c in err.write.call_args_list)
            self.assertEqual(said.count("record-store: no native scanner"), 1)
            self.check(em._read_jsonl_entry(self.p))

    def test_perf_counts_only_what_memory_holds(self):
        self.write(b'{"pad":"zzzzzzzzzzzzzzzzzzzzzzzzzzzzzz"}\n' * 1000)
        ent = em._read_jsonl_entry(self.p)
        got = em.record_cache_resident()
        self.assertEqual(got["lazy"]["entries"], 1)
        self.assertEqual(got["lazy"]["frozenRecords"] + got["lazy"]["tailRecords"], 1000)
        self.assertLess(got["fileBytes"], 0.05 * os.path.getsize(self.p), "the records on file weigh nothing")
        self.assertEqual(em._entry_weight(ent) + rs.frozen_bytes(ent), os.path.getsize(self.p))
        self.assertIn("pythonScans", em.record_cache_stats()["lazy"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

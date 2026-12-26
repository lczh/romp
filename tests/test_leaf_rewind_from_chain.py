#!/usr/bin/env python3
"""The rewind check's walk of a session's current transcript, answered from the chain verdicts it has just computed
(2026-12-25, judge _leaf_from_chain). reconcile_rewound_goals took the chain's verdicts and then walked the same file again
for the leaf's own; when the leaf is the session's only candidate and no resume is on record the two are the same walk.

A wrong answer keeps goals that are gone (it can miss a rewind, never invent one), so what is pinned here is, first, that the two answers are
equal over many made-up transcripts as they grow, are rewound, cleared, compacted, damaged, cut back and replaced, with the
process starting over in between (the old walk, em.file_rewound, is the reference); then who may take the shortcut at all;
then the check it makes on itself: a session's first use and every sixteenth walk too, a difference is said once with counts alone,
the walk's answer is used, and the shortcut is off until the process ends.

Synthetic transcripts only, from the generators of test_tail_first_equivalence (conversations) and tools/rust-spike/dump_graph
(record graphs, damaged ones among them)."""
import collections
import contextlib
import io
import json
import os
import random
import shutil
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from romp_load import load_source
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before any load: the judge resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
from test_tail_first_equivalence import NOW, T0, A, Script, U, em, jd   # noqa: E402  the generator and its kernel's own judge
graphs = load_source("romp_dump_graph_leaf_rewind", os.path.join(os.path.dirname(HERE), "tools", "rust-spike", "dump_graph.py"))

SID = "7a391000-2222-4333-8444-0000000009a1"
SID2 = "7a391000-2222-4333-8444-0000000009a2"
FORK = "7a391000-2222-4333-8444-0000000009a3"


def _lines(recs):
    return [json.dumps(r) + "\n" for r in recs]


def _conversation(tag="x"):
    """Three settled turns, a rewind onto the first reply, and three more: u2 to a3 are on the abandoned branch, in the part
    of the file an assembly document takes in."""
    n = lambda k: k + tag   # noqa: E731
    return [U(T0, "tighten the tag filter", n("u1"), None), A(T0 + 10, n("a1"), n("u1"), text="Tightened."),
            U(T0 + 20, "now the export job", n("u2"), n("a1")), A(T0 + 30, n("a2"), n("u2"), text="Exported."),
            U(T0 + 40, "and the digest", n("u3"), n("a2")), A(T0 + 50, n("a3"), n("u3"), text="Digested."),
            U(T0 + 60, "no, the retry cap instead", n("u4"), n("a1")), A(T0 + 70, n("a4"), n("u4"), text="Capped."),
            U(T0 + 80, "write its test", n("u5"), n("a4")), A(T0 + 85, n("a5"), n("u5"), text="Written."),
            U(T0 + 90, "and its note", n("u6"), n("a5")), A(T0 + 95, n("a6"), n("u6"), text="Noted.")]


class World(unittest.TestCase):
    def setUp(self):
        self.td = Path(tempfile.mkdtemp()).resolve()
        self.addCleanup(shutil.rmtree, self.td, True)
        saved = jd.STATE, em._CKPT_DIR_FN, em._ASM_FIRST_DOC_MIN, jd._SDK_OWNER_FN
        jd._SDK_OWNER_FN = None
        em._ASM_FIRST_DOC_MIN = 0                      # a small file gets an assembly document too, as a long one does

        def restore():
            self.new_process()
            jd._rebind_state(saved[0])
            em._CKPT_DIR_FN, em._ASM_FIRST_DOC_MIN, jd._SDK_OWNER_FN = saved[1:]
        self.addCleanup(restore)
        self.root("w")

    def root(self, name):
        """A world of its own under `name`: a state root, a documents directory and a projects directory."""
        self.dir = self.td / name
        (self.dir / "state").mkdir(parents=True)
        jd._rebind_state(self.dir / "state")
        em.set_checkpoint_dir(lambda d=self.dir / "documents": d)
        self.new_process()

    def new_process(self):
        """What a restart forgets: the readers' records, the assembly entries and documents, the parses and the chain memo."""
        em._JSONL_CACHE.clear(); em._ASM_CACHE.clear(); em._TRAILING_CACHE.clear(); em._HYDRATED.clear(); em._LAZY_FILES.clear()
        em._ASM_DOC_MEMO.clear(); em._ASM_DOC_MEMO_BYTES[0] = 0
        em._REWOUND_CACHE.clear()
        jd._PARSE_CACHE.clear(); jd._CHAIN_MEMO.clear(); jd._RECON_MEMO.clear()

    def documented(self, recs, sid=SID, name=None):
        """`recs` as session `sid`'s transcript, parsed, its assembly document written: the leaf road's premise."""
        leaf = self.dir / ((name or sid) + ".jsonl")
        leaf.write_text("".join(_lines(recs)))
        tree = jd.parsed_session(sid, [str(leaf)], NOW)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertTrue(em.asm_checkpoint_write(str(leaf), sid, False, tree=tree))
        self.assertTrue(em.asm_document_seeds(leaf))
        return leaf

    def grow(self, leaf, k=[0]):
        """One more settled turn on the end of `leaf`."""
        k[0] += 1
        last = json.loads(leaf.read_text().splitlines()[-1])["uuid"]
        with leaf.open("a") as f:
            f.write("".join(_lines([U(T0 + 100 + 20 * k[0], "step %d" % k[0], "ug%d" % k[0], last),
                                    A(T0 + 110 + 20 * k[0], "ag%d" % k[0], "ug%d" % k[0], text="done")])))

    @staticmethod
    def scan(sid, leaf, chain=True):
        """The per-file scan as the reconcile runs it, with the chain's verdicts in hand, or as it ran before 2026-12-25."""
        files = jd._judge_candidates(sid, [str(leaf)])
        if not chain:
            return jd._per_file_rewound(sid, files)
        key0 = jd._file_key(files[0])
        return jd._per_file_rewound(sid, files, chain=(key0, jd._chain_membership(sid, str(leaf), "")))

    @contextlib.contextmanager
    def walks(self, answer=None):
        """The leaf's own walks while inside, by session; `answer(path, the real walk's set)` stands in for their result."""
        seen, real = [], em.file_rewound

        def spy(path, rompuuid=None, **kw):
            seen.append(rompuuid)
            out = real(path, rompuuid=rompuuid, **kw)
            return out if answer is None else answer(Path(path), out)
        with patch.object(em, "file_rewound", spy):
            yield seen

    def rows(self):
        return [json.loads(l) for l in jd.ERRORS.read_text().splitlines()] if jd.ERRORS.exists() else []


class TheVerdictsAreTheWalks(World):
    """The chain's verdicts against em.file_rewound at every state of many transcripts."""

    def _drive(self, name, recs, rng, n):
        """Write `recs` piece by piece as the CLI does, with cut-backs and replacements, parses, documents and restarts in
        between, and compare the two answers wherever the leaf road would be taken."""
        self.root(name)
        lines, leaf = _lines(recs), self.dir / (SID + ".jsonl")
        at, tree = rng.randrange(len(lines) // 2 + 1), None
        leaf.write_text("".join(lines[:at]))
        while True:
            act = rng.random()
            with contextlib.redirect_stderr(io.StringIO()):
                try:
                    if act < .6:
                        tree = jd.parsed_session(SID, [str(leaf)], NOW)
                    if act < .35 and tree is not None:
                        em.asm_checkpoint_write(str(leaf), SID, False, tree=tree)
                except (TypeError, AttributeError):    # a damaged record the parse itself refuses: the scan's own business below
                    pass
                if act > .8:
                    self.new_process()
                self._compare(leaf, n, (name, at))
            if at >= len(lines):
                return
            how = rng.random()
            if how < .05:
                at = rng.randrange(at + 1); n["cut back"] += 1
                leaf.write_text("".join(lines[:at]))
            elif how < .1:
                n["replaced"] += 1
                tmp = self.dir / "copy"; tmp.write_text("".join(lines[:at])); os.replace(tmp, leaf)
            else:
                k = rng.choice([1, 1, 2, 3, 8])
                with leaf.open("a") as f:
                    f.write("".join(lines[at:at + k]))
                at += k

    def _compare(self, leaf, n, where):
        if not em.asm_document_seeds(leaf):
            n["no document"] += 1
            return
        try:
            mem = jd._chain_membership(SID, str(leaf), "")
        except (TypeError, AttributeError):
            n["the graph refuses the file"] += 1        # the reconcile raises here, before the scan, as it did
            return
        held = jd._leaf_from_chain(SID, [str(leaf)], (jd._file_key(str(leaf)), mem))
        try:
            walk = em.file_rewound(leaf, rompuuid=SID, sdk_human=jd._sdk_owned(SID))
        except OSError:
            self.assertIsNone(held, "a file the walk cannot read is never answered from the verdicts: %r" % (where,))
            n["the walk raises"] += 1
            return
        if held is None:
            self.assertFalse(any(mem.values()), where)
            n["left to the walk"] += 1
            return
        self.assertEqual(set(held), walk, where)
        n["compared"] += 1; n["with a rewind"] += bool(walk)

    def test_conversations_that_grow_are_rewound_cleared_compacted_and_cut_back(self):
        n = collections.Counter()
        for seed in range(24):
            self._drive("s%d" % seed, Script(seed).recs, random.Random(seed), n)
        self.assertGreater(n["compared"], 700, n)
        self.assertGreater(n["with a rewind"], 150, n)
        self.assertGreater(min(n["cut back"], n["replaced"]), 30, n)

    def test_record_graphs_with_batches_storms_and_damage(self):
        n = collections.Counter()
        for seed in range(120):
            rng = random.Random(seed)
            w = graphs.World(rng)
            for _ in range(rng.choice([5, 12, 30, 60])):
                w.step()
            if not w.recs:
                w.prompt()
            if seed % 2:
                w.damage()
            self._drive("g%d" % seed, w.recs, rng, n)
        self.assertGreater(n["compared"], 1200, n)
        self.assertGreater(n["with a rewind"], 700, n)


class WhoMayTakeIt(World):
    """The shortcut is for a leaf that is the session's only candidate with no resume on record; the scan's answer is the
    same with it and without it in every shape."""

    def _both(self, sid, leaf):
        with self.walks():
            was = self.scan(sid, leaf, chain=False)
        s0 = jd.leaf_rewind_stats()
        jd._LEAF_USES[sid] = 1                         # past the first use, whose walk is made anyway: the shortcut alone answers
        with self.walks() as seen:
            now = self.scan(sid, leaf)
        self.assertEqual(now, was)
        self.assertEqual(now[1], 0)
        s1 = jd.leaf_rewind_stats()
        return now[0], s1["used"] - s0["used"], seen

    def test_a_sole_leaf_takes_it_and_the_walk_is_not_made(self):
        leaf = self.documented(_conversation())
        out, used, seen = self._both(SID, leaf)
        self.assertEqual((out, used, seen), ({"u2x", "a2x", "u3x", "a3x"}, 1, []))

    def test_a_clears_leaf_takes_it_and_the_pre_clear_file_keeps_its_own_walk(self):
        (self.dir / (SID + ".jsonl")).write_text("".join(_lines(_conversation("old"))))      # the session's first file, rewound once
        leaf = self.documented(_conversation("new"), name=FORK)
        self.assertEqual(jd._judge_candidates(SID, [str(leaf)]), [str(leaf)], "premise: the first file is no candidate")
        out, used, seen = self._both(SID, leaf)
        self.assertEqual((used, seen), (1, []))
        self.assertLessEqual({"u2new", "u2old"}, out, "both files' rewinds, the first file's by its own walk")

    def test_two_candidates_walk(self):
        first = self.dir / (SID + ".jsonl")
        first.write_text("".join(_lines(_conversation("old"))))
        recs = _conversation("new")
        recs[0]["parentUuid"] = "a4old"                 # the leaf's head links back into the first file
        leaf = self.dir / (FORK + ".jsonl")
        leaf.write_text("".join(_lines(recs)))
        self.assertEqual(len(jd._judge_candidates(SID, [str(leaf)])), 2, "premise")
        out, used, _seen = self._both(SID, leaf)
        self.assertEqual(used, 0)
        self.assertIn("u2old", out)
        key0 = jd._file_key(str(leaf))
        mem = jd._chain_membership(SID, str(leaf), "")
        self.assertIsNone(jd._leaf_from_chain(SID, [str(leaf)], (key0, mem)),
                          "a list taken before the first file could be reached is asked again")

    def test_a_resume_on_record_walks_and_so_does_a_log_that_cannot_be_read(self):
        leaf = self.documented(_conversation())
        self.assertEqual(self._both(SID, leaf)[1:], (1, []), "premise: it would take the shortcut")
        jd.STATESDIR.mkdir(parents=True, exist_ok=True)
        log = jd.STATESDIR / (SID + ".jsonl")
        log.write_text(json.dumps({"t": T0, "state": "idle"}) + "\n")
        self.assertEqual(self._both(SID, leaf)[1:], (1, []), "a log without a resume changes nothing")
        chain = (jd._file_key(str(leaf)), jd._chain_membership(SID, str(leaf), ""))
        self.assertIsNotNone(jd._leaf_from_chain(SID, [str(leaf)], chain))
        with patch.object(jd, "_resume_links", lambda sid: None):
            self.assertEqual(self._both(SID, leaf)[1:], (0, [SID]), "unknown is not 'none'")
        with log.open("a") as f:
            f.write(json.dumps({"t": T0 + 1, "resumeFork": {"from": FORK, "to": SID}}) + "\n")
        self.assertIsNone(jd._leaf_from_chain(SID, [str(leaf)], chain), "a resume recorded since the verdicts were taken")
        self.assertEqual(self._both(SID, leaf)[1], 0)

    def test_no_verdict_at_all_leaves_the_leaf_to_the_walk_which_counts_a_failed_read(self):
        leaf = self.documented(_conversation())
        empty = {k: frozenset() for k in ("kept", "rewind", "clear", "broken", "eclipsed")}

        def fails(path, **kw):
            raise OSError("transcript read yielded no records")
        jd._LEAF_USES[SID] = 1                         # not the first use, whose walk is made anyway
        with patch.object(em, "file_rewound", fails):
            out, bad = jd._per_file_rewound(SID, [str(leaf)], chain=(jd._file_key(str(leaf)), empty))
        self.assertEqual((out, bad), (set(), 1), "a read that failed is counted, never taken for a file with no rewind")
        self.assertEqual([r["err"] for r in self.rows()], ["rewound-reconcile-file"])

    def test_a_leaf_with_no_document_keeps_the_memo_road(self):
        leaf = self.dir / (SID + ".jsonl")
        leaf.write_text("".join(_lines(_conversation())))
        self.assertFalse(em.asm_document_seeds(leaf))
        out, used, seen = self._both(SID, leaf)
        self.assertEqual((used, seen), (0, []))
        self.assertEqual(out, {"u2x", "a2x", "u3x", "a3x"})

    def test_the_reconcile_archives_the_same_goals_with_no_second_walk(self):
        def goals(sid):
            nodes = {"%s:g%d" % (sid, k): {"id": "%s:g%d" % (sid, k), "text": "ask %d" % k, "parentId": None, "nodeComplete": False,
                                          "blocked": False, "cleared": False, "trail": [], "t": T0, "mt": T0, "log": [], "promptUuid": "u%dx" % k}
                     for k in (1, 2, 3, 4)}
            jd.save_goals(sid, {"rompUuid": sid, "seq": 4, "placementsV": jd.PLACEMENTS_V, "nodes": nodes, "placements": {}, "status": {}})
        kept = []
        for name, uses in (("walked", 0), ("from the verdicts", 1)):       # the first use walks as well, the second does not
            self.root(name.replace(" ", "-"))
            leaf = self.documented(_conversation())
            goals(SID)
            jd._LEAF_USES[SID] = uses
            with self.walks() as seen:
                self.assertEqual(jd.reconcile_rewound_goals(SID, str(leaf), NOW), 2)
            self.assertEqual(seen, [SID] if not uses else [])
            kept.append(sorted(jd.load_goals(SID)["nodes"]))
        self.assertEqual(kept, [[SID + ":g1", SID + ":g4"]] * 2)


class ItChecksItself(World):
    def _uses(self, leaf, sid, times):
        for _ in range(times):
            self.grow(leaf)
            self.scan(sid, leaf)

    def test_the_first_use_and_every_sixteenth_after_it_walk_too_session_by_session(self):
        a, b = self.documented(_conversation("a"), sid=SID), self.documented(_conversation("b"), sid=SID2)
        with self.walks() as seen:
            for _ in range(33):                         # the two move in the same order every time
                self._uses(a, SID, 1); self._uses(b, SID2, 1)
        self.assertEqual(seen, [SID, SID2] * 3, "uses 1, 17 and 33 of each")
        self.assertEqual(jd.leaf_rewind_stats(), {"used": 60, "checked": 6, "differed": 0, "moved": 0, "off": 0})
        self.assertEqual(self.rows(), [])

    def test_a_difference_is_said_once_the_walk_is_used_and_the_shortcut_is_off_for_every_session(self):
        a, b = self.documented(_conversation("a"), sid=SID), self.documented(_conversation("b"), sid=SID2)
        self._uses(b, SID2, 2)
        jd._RECON_MEMO["another"] = ("a baseline that may rest on such an answer",)
        with self.walks(lambda path, out: out - {"u2a"} | {"a4a"} if path == a else out) as seen:
            self.grow(a)
            out, fails = self.scan(SID, a)
            self.assertEqual((out, fails), ({"a2a", "u3a", "a3a", "a4a"}, 0), "the walk's answer")
            self.assertEqual(jd._RECON_MEMO, {}, "every session is judged again from its own walk")
            self._uses(b, SID2, 3); self._uses(a, SID, 20)
        self.assertEqual(seen, [SID] + [SID2] * 3 + [SID] * 20, "every leaf walked from here on")
        self.assertEqual(jd.leaf_rewind_stats(), {"used": 1, "checked": 2, "differed": 1, "moved": 0, "off": 1})
        rows = self.rows()
        self.assertEqual([(r["err"], r["fsid"]) for r in rows], [("leaf-rewind-differs", SID)])
        self.assertIn("found 4 rewound records and the chain verdicts 4 (1 in the walk alone, 1 in the verdicts alone)", rows[0]["note"])
        for word in ("u2a", "a4a", "tag filter", str(a)):
            self.assertNotIn(word, json.dumps(rows), "counts only")

    def test_a_leaf_that_moved_between_the_two_reads_proves_nothing(self):
        leaf = self.documented(_conversation())

        def rewound_meanwhile(path, out):
            self.grow(path)
            return out | {"a4x"}
        with self.walks(rewound_meanwhile):
            out, fails = self.scan(SID, leaf)
        self.assertIn("a4x", out, "the newer read is used")
        self.assertEqual(jd.leaf_rewind_stats(), {"used": 0, "checked": 1, "differed": 0, "moved": 1, "off": 0})
        self.assertEqual(self.rows(), [])
        self._uses(leaf, SID, 1)
        self.assertEqual(jd.leaf_rewind_stats()["used"], 1, "still on")

    def test_a_real_rewind_landing_between_the_two_reads_turns_nothing_off(self):
        # the same race with nothing stood in: the chain is read, the person rewinds, the walk is made
        leaf = self.documented(_conversation())
        files, key0 = [str(leaf)], jd._file_key(str(leaf))
        mem = jd._chain_membership(SID, str(leaf), "")
        with leaf.open("a") as f:
            f.write("".join(_lines([U(T0 + 100, "no, a longer note", "u7x", "a5x"), A(T0 + 110, "a7x", "u7x", text="Longer.")])))
        out, fails = jd._per_file_rewound(SID, files, chain=(key0, mem))
        self.assertEqual(out, {"u2x", "a2x", "u3x", "a3x", "u6x", "a6x"})
        self.assertEqual((jd.leaf_rewind_stats()["moved"], jd.leaf_rewind_stats()["off"]), (1, 0))

    def test_a_new_state_root_starts_over(self):
        jd._LEAF_REWIND.update(used=3, off=1); jd._LEAF_USES[SID] = 9
        jd._rebind_state(self.dir / "state")
        self.assertEqual((set(jd.leaf_rewind_stats().values()), jd._LEAF_USES), ({0}, {}))
        got = jd.leaf_rewind_stats(); got["off"] = 1
        self.assertEqual(jd.leaf_rewind_stats()["off"], 0, "a copy")

    def test_uses_on_many_threads_are_all_counted_and_one_difference_is_said_once(self):
        due = []
        threads = [threading.Thread(target=lambda: due.extend(jd._leaf_check_due(SID) for _ in range(160))) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        self.assertEqual((len(due), sum(due)), (640, 40))
        self.assertEqual((jd.leaf_rewind_stats()["used"], jd.leaf_rewind_stats()["checked"]), (600, 40))
        leaf = self.documented(_conversation())
        key0, gate = jd._file_key(str(leaf)), threading.Barrier(4)

        def differ():
            gate.wait(20)
            jd._leaf_check(SID, leaf, key0, frozenset(), {"u"})
        threads = [threading.Thread(target=differ) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        self.assertEqual((jd.leaf_rewind_stats()["differed"], jd.leaf_rewind_stats()["off"], len(self.rows())), (4, 1, 1))


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""Optimistic concurrency on the goal store (the user 2026-07-22).

Writers are concurrent and uncoordinated: every judge pass holds its store across a minutes-long model
call, while the kernel's nudge tick stamps blocks on its own thread. save_goals used to rename blindly, so
last-writer-wins silently ERASED the other's events — a card the nudge had just blocked flashed back to
'working' for one push before the next load healed it from the override journal.

save_goals now compares the revision it loaded at against the one on disk and REBASES (union of verdict
logs) instead of clobbering. The store is an append-only event log, so two writers appending different
events never really conflicted: the right answer is both sets. All fixtures SYNTHETIC.
"""
import contextlib
import copy
import errno
import json
import os
import pickle
import random
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from romp_load import load_source
from pathlib import Path

BIN = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "bin")
# Hermetic state BEFORE the loads — they resolve their state root at import time, and only
# pytest runs conftest's floor (a bare unittest or script run otherwise writes REAL state).
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()
os.environ.pop("ROMP_STATE_DIR", None)  # a live kernel's export outranks the XDG floor
jd = load_source("romp_judge", os.path.join(BIN, "romp-judge"))

SID = "11111111-2222-3333-4444-555555555555"
NOW = 1781100000
T0 = NOW - 3600


class StoreCas(unittest.TestCase):
    def setUp(self):
        self._saved = jd.STATE
        self.td = tempfile.TemporaryDirectory()
        jd._rebind_state(Path(self.td.name))

    def tearDown(self):
        jd._rebind_state(self._saved)
        self.td.cleanup()

    def _nid(self, n):
        return "%s:g%d" % (SID, n)

    @staticmethod
    def _ident(path):
        st = os.stat(path)
        return (st.st_ino, st.st_mtime_ns, st.st_size)

    @staticmethod
    def _rewrite_in_place_keeping_identity(path, nid, key, value):
        """Another writer's move that leaves the file's IDENTITY (inode, size, mtime) as it was: the value replaces one of the same length, the
        revision bumps within its digit count, the bytes go in place and the mtime is put back. The store's memo then refills with these bytes
        under the holder's identity on its next read (a compare miss), so only the holder's own reference still holds the bytes it read."""
        st = os.stat(path); d = json.loads(path.read_text())
        old = d["nodes"][nid].get(key); assert isinstance(old, str) and len(old) == len(value), "premise: an equal-length replacement"
        d["nodes"][nid][key] = value; d["rev"] = d["rev"] + 1; assert len(str(d["rev"])) == len(str(d["rev"] - 1)), "premise: the revision keeps its digits"
        text = json.dumps(d); assert len(text.encode()) == st.st_size, "premise: the same byte count"
        with open(path, "r+b") as f: f.seek(0); f.write(text.encode()); f.truncate()
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
        st2 = os.stat(path); assert (st2.st_ino, st2.st_mtime_ns, st2.st_size) == (st.st_ino, st.st_mtime_ns, st.st_size), "premise: the identity stands"

    def _seed(self):
        """One working top goal, published."""
        s = {"rompUuid": SID, "seq": 0, "placementsV": jd.PLACEMENTS_V, "nodes": {},
             "placements": {}, "status": {}}
        jd.apply_plan(s, "s1", T0, [{"do": "mint", "why": "x", "text": "A goal"}], [])
        jd.rollup_status(s, session_closed=False)
        jd.save_goals(SID, s)

    def test_rev_advances_on_every_publish(self):
        self._seed()
        r1 = jd._disk_rev(SID)
        self.assertGreater(r1, 0, "a published store carries a revision")
        s = jd.load_goals(SID)
        # A REAL change: since 2026-07-22 a save whose content matches disk is not a publish at all and
        # leaves `rev` where it is (see tests/test_judge_store_noop_publish.py). `rev` counts publications.
        jd.record_verdict(s, s["nodes"][self._nid(1)], "romp", "block", T0 + 30, why="needs a decision")
        jd.rollup_status(s, session_closed=False)
        jd.save_goals(SID, s)
        self.assertGreater(jd._disk_rev(SID), r1, "each publish advances the revision")

    def test_load_stamps_a_base_rev_that_is_never_serialized(self):
        self._seed()
        s = jd.load_goals(SID)
        self.assertIn("_baseRev", s, "the loaded revision is remembered for the CAS")
        jd.save_goals(SID, s)
        self.assertNotIn("_baseRev", json.loads((jd.GOALDIR / (SID + ".json")).read_text()),
                         "the transient base revision is never written to disk")

    @staticmethod
    @contextlib.contextmanager
    def _reads_raise(target):
        """Inside the block, every Path.read_text of `target` raises OSError (the EMFILE/EIO shape a
        busy kernel meets); other paths read normally."""
        real = Path.read_text
        def boom(p, *a, **k):
            if p == target:
                raise OSError(errno.EMFILE, "synthetic: too many open files")
            return real(p, *a, **k)
        Path.read_text = boom
        try:
            yield
        finally:
            Path.read_text = real

    def test_a_store_loaded_without_its_unreadable_journal_is_marked_and_the_mark_is_never_serialized(self):
        # A store FILE that exists and cannot be read raises (ReadFaultCas), and an unparseable one is
        # quarantined aside and legitimately fresh, so the one load that answers with less than the files
        # hold is a parsed store whose override JOURNAL exists and could not be read: _replay_overrides
        # returns it without the user's rows. A reader that caches "what the files hold" by their identity
        # (the kernel's awaiting-lift gate) must tell that answer from a complete one, so it carries a
        # transient `_unread` mark beside `_baseRev`: popped before a publish and outside the content hash.
        self.assertNotIn("_unread", jd.load_goals(SID), "no file: an empty store IS the truth")
        self._seed()
        self.assertNotIn("_unread", jd.load_goals(SID), "a parsed store with no journal is what the files say")
        jd.append_override(SID, self._nid(1), "resolve", T0 + 60)
        with self._reads_raise(jd._overrides_dir() / (SID + ".jsonl")):
            s = jd.load_goals(SID)
        self.assertIn(self._nid(1), s["nodes"], "the store itself was read")
        self.assertEqual(s.get("_unread"), "journal", "...but the journal was not: the user's gestures are missing")
        self.assertFalse(s["nodes"][self._nid(1)].get("nodeComplete"), "the journaled resolve is not in this view")
        self.assertEqual(s["_baseRev"], jd._disk_rev(SID), "the CAS base is the parsed store's, as before")
        self.assertNotIn("_unread", json.loads(jd._store_content(s)), "not store content")
        s["nodes"][self._nid(1)]["text"] = "A goal, retitled"
        jd.save_goals(SID, s)
        gp = jd.GOALDIR / (SID + ".json")
        self.assertNotIn("_unread", json.loads(gp.read_text()), "the mark is never written to disk")
        final = jd.load_goals(SID)
        self.assertNotIn("_unread", final, "a journal that exists and reads leaves no mark")
        nd = final["nodes"][self._nid(1)]
        self.assertEqual(nd["text"], "A goal, retitled")
        self.assertTrue(nd.get("nodeComplete"), "the journal replays on the next load: the publish lost nothing durable")

    def test_a_stale_pass_no_longer_erases_a_concurrent_block(self):
        # THE BUG: pass A loads, goes off to its model call; the nudge tick blocks the card and publishes;
        # pass A then saves its pre-block snapshot and wipes the block -> the card flashes back to working.
        self._seed()
        gid = self._nid(1)
        a = jd.load_goals(SID)                       # pass A's snapshot (pre-block)
        nudge = jd.load_goals(SID)                   # the nudge tick, on its own thread
        jd.record_verdict(nudge, nudge["nodes"][gid], "nudge", "block", T0 + 100, why="owed")
        jd.rollup_status(nudge, session_closed=False)
        jd.save_goals(SID, nudge)                    # the block is published
        self.assertEqual(jd.load_goals(SID)["status"][gid], "blocked", "premise: the block landed")
        jd.save_goals(SID, a)                        # pass A publishes its STALE snapshot
        healed = jd.load_goals(SID)
        self.assertTrue(any(e.get("kind") == "block" for e in healed["nodes"][gid].get("log") or []),
                        "the concurrent block survives the stale pass's save")
        self.assertEqual(healed["status"][gid], "blocked",
                         "and the rolled-up status still reads blocked - no working flicker")

    def test_both_writers_events_survive_a_rebase(self):
        # two passes append DIFFERENT events; the store is an event log, so the answer is BOTH
        self._seed()
        gid = self._nid(1)
        a, b = jd.load_goals(SID), jd.load_goals(SID)
        jd.record_verdict(a, a["nodes"][gid], "planner", "block", T0 + 50, why="a's block")
        jd.record_verdict(b, b["nodes"][gid], "closer", "done", T0 + 60, why="b's done")
        jd.save_goals(SID, a)
        jd.save_goals(SID, b)                        # b rebases onto a instead of clobbering
        log = jd.load_goals(SID)["nodes"][gid].get("log") or []
        kinds = {(e.get("src"), e.get("kind")) for e in log}
        self.assertIn(("planner", "block"), kinds, "the first writer's event survives")
        self.assertIn(("closer", "done"), kinds, "the second writer's event is there too")

    def test_a_stale_pass_no_longer_erases_a_fresh_takeaway(self):
        # "Stuck on Distilling" (the user 2026-08-23): distill-family fields are STATE, not log rows,
        # so the event fold never carried them — a pass holding a pre-distill snapshot across its model
        # call erased the freshly-published summary on save, the card flipped back to "Distilling…",
        # and the distiller re-ran, oscillating for as long as writers overlapped.
        self._seed()
        gid = self._nid(1)
        a = jd.load_goals(SID)                       # pass A's snapshot (pre-distill)
        d = jd.load_goals(SID)                       # the distiller
        d["nodes"][gid]["summary"] = "Shipped the exporter end to end."
        d["nodes"][gid]["distilledMt"] = T0 + 500
        d["nodes"][gid]["blockSummary"] = "Decide: keep or drop the legacy path."
        d["nodes"][gid]["briefedMt"] = T0 + 500
        jd.save_goals(SID, d)
        jd.record_verdict(a, a["nodes"][gid], "planner", "unblock", T0 + 600, why="a's own event")
        jd.save_goals(SID, a)                        # the stale pass publishes; must rebase, not clobber
        nd = jd.load_goals(SID)["nodes"][gid]
        self.assertEqual(nd.get("summary"), "Shipped the exporter end to end.",
                         "the takeaway survives a stale writer's save")
        self.assertEqual(nd.get("distilledMt"), T0 + 500)
        self.assertEqual(nd.get("blockSummary"), "Decide: keep or drop the legacy path.")

    def test_the_newer_distill_episode_wins_and_a_deliberate_reopen_is_kept(self):
        self._seed()
        gid = self._nid(1)
        # disk holds an OLD episode; our snapshot re-distilled a NEWER one → ours stands
        d0 = jd.load_goals(SID)
        d0["nodes"][gid]["summary"] = "old episode"
        d0["nodes"][gid]["distilledMt"] = T0 + 100
        jd.save_goals(SID, d0)
        mine = jd.load_goals(SID)
        stale = jd.load_goals(SID)
        mine["nodes"][gid]["summary"] = "new episode"
        mine["nodes"][gid]["distilledMt"] = T0 + 200
        jd.save_goals(SID, stale)                    # move the rev so mine must rebase
        jd.save_goals(SID, mine)
        self.assertEqual(jd.load_goals(SID)["nodes"][gid].get("summary"), "new episode")
        # the blocked path's deliberate ""→None re-open keeps its OLD briefedMt on purpose: an equal
        # disk stamp must not resurrect the "" it nulled
        b0 = jd.load_goals(SID)
        b0["nodes"][gid]["blockSummary"] = ""
        b0["nodes"][gid]["briefedMt"] = T0 + 300
        jd.save_goals(SID, b0)
        reopener = jd.load_goals(SID)
        mover = jd.load_goals(SID)
        reopener["nodes"][gid]["blockSummary"] = None
        jd.save_goals(SID, mover)                    # rev moves; the re-opener must rebase
        jd.save_goals(SID, reopener)
        self.assertIsNone(jd.load_goals(SID)["nodes"][gid].get("blockSummary"),
                          "an equal disk stamp keeps the re-opener's pending state")

    def test_a_node_minted_by_the_other_writer_is_adopted(self):
        self._seed()
        a = jd.load_goals(SID)                       # snapshot before the other writer mints
        b = jd.load_goals(SID)
        jd.apply_plan(b, "s2", T0 + 20, [{"do": "mint", "why": "x", "text": "Their new goal"}],
                      jd.open_menu(b))
        jd.save_goals(SID, b)
        jd.save_goals(SID, a)                        # a must not delete a goal it never saw
        nodes = jd.load_goals(SID)["nodes"]
        self.assertIn(self._nid(2), nodes, "the other writer's minted node survives the stale save")
        self.assertIn(self._nid(1), nodes)

    def test_an_in_place_rewrite_that_leaves_rev_alone_is_a_publication_the_holders_save_rebases_onto(self):
        """The CI red of 2026-09-23 on the box lab: its driver edits the store IN PLACE (a node added, `seq` bumped, `rev` untouched, the
        shape of a hand edit too), and a judge pass whose store predates the edit saved after it. The CAS compared revisions alone, saw the
        file's revision where it loaded it, and published the pass's store over the edit: the new node gone, the driver's seq reverted, the
        card never built. The CAS now compares the identity of the file the base was read from as well, so the rewrite reads as a
        publication and the save rebases onto it: the minted node survives, the holder's own event lands beside it."""
        self._seed()
        holder = jd.load_goals(SID)                  # the pass's private copy, loaded before the edit
        path = jd.GOALDIR / (SID + ".json")
        st = json.loads(path.read_text())           # the editor: read, mutate, seq bumped, rev untouched, written in place
        g9 = self._nid(9)
        st["nodes"][g9] = {"id": g9, "text": "Their in-place goal", "parentId": None, "nodeComplete": False, "blocked": True, "blockWhy": "q",
                           "cleared": False, "trail": [], "t": T0 + 30, "log": [{"ev_t": T0 + 30, "src": "planner", "kind": "block", "why": "asked: q", "at": T0 + 30}]}
        st["status"][g9] = "blocked"; st["seq"] = (st.get("seq") or 0) + 1
        path.write_text(json.dumps(st))
        jd.record_verdict(holder, holder["nodes"][self._nid(1)], "unblocker", "note", T0 + 40, why="the pass ends with a save")
        jd.save_goals(SID, holder)
        after = json.loads(path.read_text())
        self.assertIn(g9, after["nodes"], "the in-place edit's node survives the holder's save (before: published over, the revision unmoved)")
        self.assertEqual(after["nodes"][g9].get("blockSummary"), None); self.assertEqual(after["status"].get(g9), "blocked")
        self.assertTrue(any(e.get("why") == "the pass ends with a save" for e in after["nodes"][self._nid(1)]["log"]), "and the holder's own event landed beside it")
        self.assertNotIn("_baseIdent", after, "the identity base is transient, never serialized")
        self.assertNotIn("_baseIdent", json.loads(path.read_text()).keys())
        # the holder's next save is uncontended: the identity re-stamped after the publish is the file's, so no second rebase
        jd.record_verdict(holder, holder["nodes"][self._nid(1)], "unblocker", "note", T0 + 50, why="a second event")
        with mock.patch.object(jd, "_rebase_onto_disk", side_effect=AssertionError("no rebase owed")) as rb:
            jd.save_goals(SID, holder)
        self.assertEqual(rb.call_count, 0, "an uncontended second save rebases nothing (the identity written is the identity read back)")

    def test_a_store_whose_identity_base_came_through_a_json_round_trip_saves_without_a_rebase(self):
        """The round-one lane red of PR 2064: the identity base is a tuple, and a store that went through json.loads(json.dumps(...)) holds it
        as a list; a list never equals a tuple, so compared as loaded every save from such a store would rebase forever. The compare is in
        tuples on both sides."""
        self._seed()
        s = jd.load_goals(SID)
        s2 = json.loads(json.dumps(s))               # the round trip: _baseRev stays an int, _baseIdent becomes a list
        self.assertIsInstance(s2["_baseIdent"], list, "premise: the round trip turned the tuple into a list")
        jd.record_verdict(s2, s2["nodes"][self._nid(1)], "unblocker", "note", T0 + 40, why="an event to publish")
        with mock.patch.object(jd, "_rebase_onto_disk", side_effect=AssertionError("no rebase owed")) as rb:
            jd.save_goals(SID, s2)
        self.assertEqual(rb.call_count, 0, "an uncontended save from the round-tripped store rebases nothing (before: the list never equalled the tuple)")
        self.assertTrue(any(e.get("why") == "an event to publish" for e in json.loads((jd.GOALDIR / (SID + ".json")).read_text())["nodes"][self._nid(1)]["log"]), "and it published")

    def test_the_shared_view_carries_the_identity_base_the_writer_loader_carries(self):
        """The round-one lane red of PR 2064: load_goals carried _baseIdent and load_goals_shared did not, so the two views disagreed. The
        shared view stamps the identity of the bytes it read, so the views agree by construction, and a fresh store names its absent file."""
        self._seed()
        shared, writer = jd.load_goals_shared(SID), jd.load_goals(SID)
        self.assertEqual(shared["_baseIdent"], writer["_baseIdent"], "one identity for one file: %r %r" % (shared["_baseIdent"], writer["_baseIdent"]))
        self.assertIsNotNone(writer["_baseIdent"]); self.assertEqual(len(writer["_baseIdent"]), 3, "inode, mtime_ns, size")
        fresh = jd.load_goals("99999999-8888-7777-6666-555555555555")
        self.assertIn("_baseIdent", fresh); self.assertIsNone(fresh["_baseIdent"], "no file at the load: None, set explicitly")

    def test_an_uncontended_first_save_after_a_load_rebases_zero_times(self):
        """The round-one verifier of PR 2064: nothing held the load's recorded identity to the file's. A load whose identity base were None
        (or the wrong file's, as the quarantine-decline retry's was) would rebase on every first save, correctly but for nothing, and every
        CAS test stayed green. The identity the load records IS the file's: an uncontended first save compares equal and rebases zero times."""
        self._seed()
        s = jd.load_goals(SID)
        self.assertIsNotNone(s["_baseIdent"], "premise: a file was read")
        jd.record_verdict(s, s["nodes"][self._nid(1)], "unblocker", "note", T0 + 40, why="the first event after the load")
        real = jd._rebase_onto_disk
        calls = []

        def counting(fsid, store):
            calls.append(fsid); return real(fsid, store)
        with mock.patch.object(jd, "_rebase_onto_disk", counting):
            jd.save_goals(SID, s)
        self.assertEqual(calls, [], "the identity recorded at the load is the file's own: no rebase on an uncontended first save (a None or a stale identity would rebase here)")
        after = json.loads((jd.GOALDIR / (SID + ".json")).read_text())
        self.assertTrue(any(e.get("why") == "the first event after the load" for e in after["nodes"][self._nid(1)]["log"]), "and it published")

    def test_the_identity_recorded_after_a_quarantine_decline_is_the_file_that_was_read(self):
        """The round-one verifier of PR 2064: the reader's quarantine-decline retry recursed without the identity list, so the outer list kept
        the unparseable file's identity and the load stamped it as the base while the bytes came from the new file; the next save rebased
        spuriously. The retry hands the list on, and the base is the identity of the file whose bytes the load returned."""
        self._seed()
        path = jd.GOALDIR / (SID + ".json")
        good = path.read_bytes()
        path.write_bytes(b"{ torn")                  # unparseable bytes at the load's first read
        real_q = jd._quarantine_store

        def declining(p, reason, st):                # the quarantine declines: the file changed under the reader (a peer published)
            path.write_bytes(good)
            return None
        with mock.patch.object(jd, "_quarantine_store", declining):
            s = jd.load_goals(SID)
        st = path.stat()
        self.assertEqual(tuple(s["_baseIdent"]), (st.st_ino, st.st_mtime_ns, st.st_size), "the base is the good file's identity, not the torn file's (before: the torn file's, a size of 6)")
        # and the holder's reference to the base's bytes came through the retry too (the contributor's review of PR 2115: the retry handing
        # on the identity list but not the blob list left an identity with no reference, and a save after six of another writer's cycles
        # published over that writer's field)
        self.assertIsInstance(s.get("_baseSrc"), getattr(jd, "_BaseRef", ()), "the retry hands the reference on as it hands the identity on")
        self.assertEqual(pickle.loads(s["_baseSrc"].payload)["nodes"][self._nid(1)]["text"], json.loads(good)["nodes"][self._nid(1)]["text"], "and its bytes are the good file's")
        jd.record_verdict(s, s["nodes"][self._nid(1)], "unblocker", "note", T0 + 40, why="after the decline")
        with mock.patch.object(jd, "_rebase_onto_disk", side_effect=AssertionError("no rebase owed")) as rb:
            jd.save_goals(SID, s)
        self.assertEqual(rb.call_count, 0, "and the save after it rebases nothing")

    def test_a_holder_loaded_through_a_quarantine_decline_keeps_its_base_through_six_cycles(self):
        """The six-cycle form of the pin above (the contributor's review of PR 2115): a holder whose load came through the quarantine's
        decline retry carries the other writer's field after six of its load-then-publish cycles, past every cache depth, so the reference
        the retry hands on is the one that carries (with the hand-on dropped: no reference, nothing carried, the field lost)."""
        self._seed()
        g1 = self._nid(1)
        path = jd.GOALDIR / (SID + ".json")
        good = path.read_bytes(); path.write_bytes(b"{ torn")

        def declining(p, reason, st):
            path.write_bytes(good)
            return None
        with mock.patch.object(jd, "_quarantine_store", declining):
            holder = jd.load_goals(SID)
        for i in range(6):                           # loop-ok: six cycles, past every cache depth
            w = jd.load_goals(SID); w["nodes"][g1]["parentId"] = "V%d" % (i + 1); jd.save_goals(SID, w)
        before = dict(jd._GOAL_IO)
        jd.record_verdict(holder, holder["nodes"][g1], "unblocker", "note", T0 + 40, why="ours"); jd.save_goals(SID, holder)
        after = json.loads(path.read_text())["nodes"][g1]
        self.assertEqual((after.get("parentId"), jd._GOAL_IO["carryBase"] - before["carryBase"]), ("V6", 1), "the field carried from the reference the retry handed on (before: none, the field lost)")

    def test_a_file_created_after_a_fresh_load_is_a_publication_too(self):
        """No file at the load (a fresh store, base 0, no identity); an editor creates one without a revision before the first save. On the
        revision alone (0 against 0) the save published the fresh store over it; the file's presence is the moved identity."""
        holder = jd.load_goals(SID)                  # absent: the fresh store
        path = jd.GOALDIR / (SID + ".json"); path.parent.mkdir(parents=True, exist_ok=True)
        g7 = self._nid(7)                            # an id the pass's mint (g1) cannot collide with
        path.write_text(json.dumps({"rompUuid": SID, "seq": 1, "nodes": {g7: {"id": g7, "text": "Created outside", "parentId": None, "nodeComplete": False,
                                                                                 "blocked": False, "cleared": False, "trail": [], "t": T0, "log": []}},
                                    "placements": {}, "status": {g7: "working"}}))
        jd.apply_plan(holder, "s1", T0 + 10, [{"do": "mint", "why": "x", "text": "The pass's goal"}], [])
        jd.save_goals(SID, holder)
        after = json.loads(path.read_text())
        self.assertIn(g7, after["nodes"], "the node the editor created survives the fresh store's first save (before: 0 against 0 passed the CAS)")
        self.assertEqual(sorted(after["nodes"]), sorted([self._nid(1), g7]), "both writers' nodes: %r" % sorted(after["nodes"]))

    def test_a_field_the_other_writer_changed_is_carried_onto_a_stale_save(self):
        """The manager's ruling of 2026-09-23 on the box lab's long-brief miss: two writers hold one node; the second changes a plain field
        (a brief edited without its family's stamp) and publishes; the first, holding the older base, adds a node and saves. The rebase
        adopted the new node but kept the first writer's copy of the field, so the second's edit was published over (live: a brief edited
        in place lost to a judge pass's save). The load records a digest per field as the file held it, and the rebase carries every field
        the other writer moved where this writer did not."""
        self._seed()
        g1 = self._nid(1)
        a = jd.load_goals(SID)                       # the pass's copy, loaded before the edit
        b = jd.load_goals(SID)                       # the editor: a field changed, no family stamp
        b["nodes"][g1]["parentId"] = "the parent the editor set"   # a plain field (a brief is a FAMILY field: its own pin below)
        jd.save_goals(SID, b)
        jd.apply_plan(a, "s2", T0 + 20, [{"do": "mint", "why": "x", "text": "The pass's new goal"}], jd.open_menu(a))
        jd.save_goals(SID, a)                        # a's base is behind: the rebase folds b's publish in
        after = jd.load_goals(SID)
        self.assertEqual(after["nodes"][g1].get("parentId"), "the parent the editor set", "the field the other writer changed rides the stale save (before: the holder's copy won and the edit was lost)")
        self.assertIn(self._nid(2), after["nodes"], "and the new node is there, as before")

    def test_where_both_writers_changed_one_field_the_incoming_writers_change_wins(self):
        """The per-field rule's tie: both moved the same field since the base; the writer publishing now keeps its own change (said in the
        design line), and the fields only the other moved still carry."""
        self._seed()
        g1 = self._nid(1)
        a = jd.load_goals(SID); b = jd.load_goals(SID)
        b["nodes"][g1]["text"] = "theirs"; b["nodes"][g1]["parentId"] = "their parent"
        jd.save_goals(SID, b)
        a["nodes"][g1]["text"] = "ours"
        jd.record_verdict(a, a["nodes"][g1], "unblocker", "note", T0 + 40, why="an event of ours")
        jd.save_goals(SID, a)
        after = jd.load_goals(SID)["nodes"][g1]
        self.assertEqual(after.get("text"), "ours", "both moved text: the incoming writer's change wins")
        self.assertEqual(after.get("parentId"), "their parent", "the field only they moved is carried beside it")

    def test_a_field_the_other_writer_removed_goes_on_a_stale_save(self):
        self._seed()
        g1 = self._nid(1)
        a = jd.load_goals(SID); b = jd.load_goals(SID)
        b["nodes"][g1]["label"] = "a label to remove later"; jd.save_goals(SID, b)
        a2 = jd.load_goals(SID)                      # a fresh holder at the revision with the label
        b2 = jd.load_goals(SID); b2["nodes"][g1].pop("label", None); jd.save_goals(SID, b2)   # the other writer removes it
        jd.record_verdict(a2, a2["nodes"][g1], "unblocker", "note", T0 + 50, why="ours"); jd.save_goals(SID, a2)
        self.assertNotIn("label", jd.load_goals(SID)["nodes"][g1], "the removal the other writer made rides the stale save")

    def test_the_field_base_is_the_bytes_the_load_read_found_by_identity_and_moves_with_each_publish(self):
        """No digest, no copy at a load or a save: the base is the bytes the load read, found by the identity the load stamped in the
        raw-parse memo's history of the last few versions, only when a rebase runs. After a publish the holder stands on what it wrote,
        so a later move by the other writer is carried on the next save."""
        self._seed()
        g1 = self._nid(1)
        a = jd.load_goals(SID)
        self.assertNotIn("_baseFields", a, "no field digests on the loaded store (the round-one verifier: 121 ms a load against 15, 6 MB more retained)")
        self.assertIsNotNone(a["_baseIdent"])
        jd.record_verdict(a, a["nodes"][g1], "unblocker", "note", T0 + 40, why="one"); jd.save_goals(SID, a)
        raw = json.loads((jd.GOALDIR / (SID + ".json")).read_text())
        self.assertNotIn("_baseIdent", raw, "transient, never serialized"); self.assertIn("_baseIdent", a, "re-stamped on the holder after the publish")
        b = jd.load_goals(SID); b["nodes"][g1]["parentId"] = "later parent"; jd.save_goals(SID, b)   # the other writer moves a plain field after our publish
        jd.record_verdict(a, a["nodes"][g1], "unblocker", "note", T0 + 60, why="two"); jd.save_goals(SID, a)
        self.assertEqual(jd.load_goals(SID)["nodes"][g1].get("parentId"), "later parent", "the re-stamped base sees the move after our publish and carries it")
        shared, writer = jd.load_goals_shared(SID), jd.load_goals(SID)
        plain = lambda st: json.dumps({k: v for k, v in st.items() if k not in jd._NONCONTENT_KEYS})   # the writer alone carries its base reference (transient)
        self.assertEqual(plain(shared), plain(writer), "the shared view and the writer loader still agree key for key on the content")

    def test_a_second_rebase_iteration_stands_on_the_first_iterations_disk(self):
        """The round-one verifier: the field base was the load's for every iteration of the CAS loop, so when a third writer published
        between the first rebase's re-check and the retry, the second iteration read the values the first had carried as this holder's
        own moves and published them over the newer ones. The identity the rebase reads moves to the version it rebased onto, and the
        next iteration compares against that."""
        self._seed()
        g1 = self._nid(1)
        a = jd.load_goals(SID)
        b = jd.load_goals(SID); b["nodes"][g1]["parentId"] = "V1"; jd.save_goals(SID, b)   # the first other writer
        real = jd._rebase_onto_disk
        calls = []

        def rebase_then_third(fsid, store):
            real(fsid, store)
            calls.append(1)
            if len(calls) == 1:                      # between the first rebase and the loop's re-check: a third writer publishes V2
                c = jd.load_goals(SID); c["nodes"][g1]["parentId"] = "V2"; jd.save_goals(SID, c)
        jd.record_verdict(a, a["nodes"][g1], "unblocker", "note", T0 + 40, why="ours")
        with mock.patch.object(jd, "_rebase_onto_disk", rebase_then_third):
            jd.save_goals(SID, a)
        self.assertEqual(len(calls), 2, "premise: two rebase iterations")
        self.assertEqual(jd.load_goals(SID)["nodes"][g1].get("parentId"), "V2", "the second iteration carries the third writer's V2 (before: V1, carried in the first, was published over V2)")

    def test_a_family_field_is_left_to_the_family_merge_and_an_in_place_edit_stamps_its_family(self):
        """The round-one verifier: the carry copied a family's stamp and fields one by one, so the family merge never fired and a holder who
        edited one family field published one episode's line with another's parts. Every family-managed key is excluded from the carry
        and the family merge adopts a family as a unit by its stamp: an in-place brief edit without the stamp is not carried; with its
        family stamped newer it is adopted, parts and all."""
        self._seed()
        g1 = self._nid(1)
        a = jd.load_goals(SID); a["nodes"][g1]["briefedMt"] = 1000; a["nodes"][g1]["blockSummary"] = "the pass's brief"; a["nodes"][g1]["briefParts"] = ["p1"]; jd.save_goals(SID, a)
        holder = jd.load_goals(SID)                  # stands on the stamped brief
        path = jd.GOALDIR / (SID + ".json")
        st = json.loads(path.read_text()); st["nodes"][g1]["blockSummary"] = "edited without a stamp"; st["rev"] += 1; path.write_text(json.dumps(st))
        jd.record_verdict(holder, holder["nodes"][g1], "unblocker", "note", T0 + 40, why="ours"); jd.save_goals(SID, holder)
        self.assertEqual(json.loads(path.read_text())["nodes"][g1].get("blockSummary"), "the pass's brief", "a family field edited without its stamp is the family merge's call: equal stamps keep the holder's")
        holder2 = jd.load_goals(SID)
        st = json.loads(path.read_text()); st["nodes"][g1]["blockSummary"] = "edited and stamped"; st["nodes"][g1]["briefParts"] = ["e1", "e2"]; st["nodes"][g1]["briefedMt"] = 2000; st["rev"] += 1; path.write_text(json.dumps(st))
        jd.record_verdict(holder2, holder2["nodes"][g1], "unblocker", "note", T0 + 50, why="ours again"); jd.save_goals(SID, holder2)
        after = json.loads(path.read_text())["nodes"][g1]
        self.assertEqual((after.get("blockSummary"), after.get("briefParts"), after.get("briefedMt")), ("edited and stamped", ["e1", "e2"], 2000), "the stamped family is adopted as a unit")

    def test_a_diary_owned_key_the_other_writer_wrote_is_not_carried(self):
        """The rollup re-derives the protected keys after the rebase, which hid this: with the rollup held still, a diary-owned key the other
        writer wrote directly (a why without its landing event) is not the carry's to copy."""
        self._seed()
        g1 = self._nid(1)
        holder = jd.load_goals(SID)
        path = jd.GOALDIR / (SID + ".json")
        st = json.loads(path.read_text()); st["nodes"][g1]["blockWhy"] = "a why written by hand"; st["rev"] += 1; path.write_text(json.dumps(st))
        jd.record_verdict(holder, holder["nodes"][g1], "unblocker", "note", T0 + 40, why="ours")
        with mock.patch.object(jd, "rollup_status", lambda store, session_closed=False, **kw: None):
            jd.save_goals(SID, holder)
        self.assertNotEqual(json.loads(path.read_text())["nodes"][g1].get("blockWhy"), "a why written by hand", "a diary-owned key is not carried (the log is its source)")

    def test_a_holder_without_its_reference_whose_base_rolled_out_of_the_caches_carries_nothing_and_says_so(self):
        """The memo and its histories are a cache of the last few versions per path; a holder WITHOUT its own reference to its base's bytes
        (a store rebuilt from JSON carries none: the reference serializes as an empty object) that outlived them rebases as before the rule,
        carrying no plain field, and the goals counters count the miss. A holder with its reference never gets here (the pin below)."""
        self._seed()
        g1 = self._nid(1)
        holder = json.loads(json.dumps(jd.load_goals(SID)))   # rebuilt from JSON: the identity stays (as a list), the reference is gone
        self.assertNotIsInstance(holder.get("_baseSrc"), getattr(jd, "_BaseRef", ()), "premise: no reference on a store rebuilt from JSON")
        for i in range(jd._RAW_HISTORY_KEEP + 2):    # loop-ok: bounded by the history's depth
            w = jd.load_goals(SID); w["nodes"][g1]["parentId"] = "V%d" % i; jd.save_goals(SID, w)
        before = dict(jd._GOAL_IO) if hasattr(jd, "_GOAL_IO") else None
        jd.record_verdict(holder, holder["nodes"][g1], "unblocker", "note", T0 + 40, why="ours"); jd.save_goals(SID, holder)
        after = json.loads((jd.GOALDIR / (SID + ".json")).read_text())["nodes"][g1]
        self.assertIsNone(after.get("parentId"), "the base rolled out: nothing carried, the holder's field stands (as before the rule)")
        if before is not None:
            self.assertEqual(jd._GOAL_IO.get("carryNoBase", 0) - before.get("carryNoBase", 0), 1, "and the counter says the base was gone")

    def test_a_store_rebuilt_from_json_saving_within_the_caches_depth_carries_from_them(self):
        """A holder without its reference (rebuilt from JSON: the reference serializes as an empty object) is served from the shared caches
        by identity within their depth: two of another writer's load-then-publish cycles, and its save carries the second move (the roll-out
        pin covers the depth exceeded)."""
        self._seed()
        g1 = self._nid(1)
        holder = json.loads(json.dumps(jd.load_goals(SID)))
        for i in range(2):                           # loop-ok: within the readers' history's depth
            w = jd.load_goals(SID); w["nodes"][g1]["parentId"] = "V%d" % (i + 1); jd.save_goals(SID, w)
        before = dict(jd._GOAL_IO)
        jd.record_verdict(holder, holder["nodes"][g1], "unblocker", "note", T0 + 40, why="ours"); jd.save_goals(SID, holder)
        after = json.loads((jd.GOALDIR / (SID + ".json")).read_text())["nodes"][g1]
        self.assertEqual((after.get("parentId"), jd._GOAL_IO["carryBase"] - before["carryBase"]), ("V2", 1), "carried from the readers' history")

    def test_the_holders_reference_is_read_before_the_caches_so_an_identity_keeping_rewrite_cannot_pose_as_its_base(self):
        """The contributor's review of PR 2115: the caches were read before the holder's reference, and an in-place rewrite of the same length
        that keeps the file's inode, size and mtime refills the memo with the other writer's bytes under the holder's identity on the holder's
        own rebase read, so the caches handed those back as the base: nothing carried, the holder's stale field published over the other's, the
        counter up. The reference is read first: the other writer's field is carried and the holder's own edit stands, with and without another
        writer's load of the rewritten version in between, and on a text reference's second save."""
        self._seed()
        g1 = self._nid(1)
        path = jd.GOALDIR / (SID + ".json")
        for with_load in (False, True):
            with self.subTest(with_load=with_load):   # each leg its own verdict: at the base every leg reds, not the first alone (the round-one verifier of PR 2119)
                w0 = jd.load_goals(SID); w0["nodes"][g1]["label"] = "label-0000"; w0["nodes"][g1]["text"] = "the goal as first written"; jd.save_goals(SID, w0)   # an equal-length field to move, a plain field for the holder
                holder = jd.load_goals(SID)          # stands on this version's bytes
                self._rewrite_in_place_keeping_identity(path, g1, "label", "label-%04d" % (1 if not with_load else 2))
                if with_load:
                    jd.load_goals(SID)               # another writer's read of the rewritten version: the memo refills under the same identity
                holder["nodes"][g1]["text"] = "the holder's own edit %d" % with_load   # the holder's own edit, a PLAIN field the carry reads (a family key would pass whatever the base is)
                before = dict(jd._GOAL_IO)
                jd.record_verdict(holder, holder["nodes"][g1], "unblocker", "note", T0 + 40 + int(with_load), why="ours %d" % with_load); jd.save_goals(SID, holder)
                after = json.loads(path.read_text())["nodes"][g1]
                self.assertEqual((after.get("label"), after.get("text"), jd._GOAL_IO["carryBase"] - before["carryBase"]), ("label-%04d" % (1 if not with_load else 2), "the holder's own edit %d" % with_load, 1),
                                 "with_load=%r: the other writer's in-place move is carried and the holder's own edit stands (before: the rewritten bytes posed as the base, nothing carried, the holder's stale label published over the other's)" % with_load)

    def test_a_text_references_second_save_is_not_posed_by_an_identity_keeping_rewrite(self):
        """The text-reference leg of the pin above, its own method (the round-one verifier of PR 2119): the holder's own publish is its base, a
        text reference under the written identity; an equal-length rewrite that keeps that identity must not pose as those bytes on the holder's
        second save."""
        self._seed()
        g1 = self._nid(1)
        path = jd.GOALDIR / (SID + ".json")
        w0 = jd.load_goals(SID); w0["nodes"][g1]["label"] = "label-0000"; jd.save_goals(SID, w0)
        holder = jd.load_goals(SID)
        holder["nodes"][g1]["label"] = "label-7777"; jd.save_goals(SID, holder)   # the publish: a text reference under the written identity
        self._rewrite_in_place_keeping_identity(path, g1, "label", "label-8888")
        holder["nodes"][g1]["text"] = "the holder's edit after its publish"   # a plain field again
        before = dict(jd._GOAL_IO)
        jd.record_verdict(holder, holder["nodes"][g1], "unblocker", "note", T0 + 50, why="ours again"); jd.save_goals(SID, holder)
        after = json.loads(path.read_text())["nodes"][g1]
        self.assertEqual((after.get("label"), after.get("text"), jd._GOAL_IO["carryBase"] - before["carryBase"]), ("label-8888", "the holder's edit after its publish", 1), "on the second save the text reference is the base, not the rewritten bytes under its identity")

    def test_a_holders_own_reference_keeps_its_base_however_many_versions_others_publish(self):
        """The post-merge review of PR 2108: four read versions in the shared history are a typical count, not a bound; a holder that saved
        after five or six of another writer's load-then-publish cycles found no base and published over the other's field (five resolves in
        one pass suffice). The load stamps the holder's store with its own reference to the memo's pickle for the version it read, moved by
        every rebase and publish, so the base is the holder's however far the caches move on: six cycles, and the field is carried."""
        self._seed()
        g1 = self._nid(1)
        holder = jd.load_goals(SID)
        for i in range(6):                           # loop-ok: the six cycles the review executed, past the shared history's depth
            w = jd.load_goals(SID); w["nodes"][g1]["parentId"] = "V%d" % (i + 1); jd.save_goals(SID, w)
        self.assertGreater(6, jd._RAW_HISTORY_KEEP, "premise: more cycles than the shared history keeps")
        before = dict(jd._GOAL_IO)
        jd.record_verdict(holder, holder["nodes"][g1], "unblocker", "note", T0 + 40, why="ours"); jd.save_goals(SID, holder)
        after = json.loads((jd.GOALDIR / (SID + ".json")).read_text())["nodes"][g1]
        self.assertEqual(after.get("parentId"), "V6", "the other writer's last move is carried after six cycles (before: the base rolled out of the history, nothing carried, the holder's copy published over it)")
        self.assertEqual((jd._GOAL_IO["carryBase"] - before["carryBase"], jd._GOAL_IO["carryNoBase"] - before["carryNoBase"]), (1, 0), "the base was the holder's own")
        # the mechanism, after the behaviour: the load stamps the reference (a pickle), a publish moves it to the text written, never serialized
        self.assertIsInstance(holder.get("_baseSrc"), jd._BaseRef, "the holder carries its reference"); self.assertEqual(holder["_baseSrc"].kind, "text", "after its publish the holder's reference is the text it wrote")
        self.assertEqual(jd.load_goals(SID)["_baseSrc"].kind, "pickle", "a fresh load's reference is the memo's pickle")
        self.assertNotIn("_baseSrc", json.loads((jd.GOALDIR / (SID + ".json")).read_text()), "transient, never serialized")

    def test_a_copy_of_the_shared_view_carries_no_reference_and_past_the_caches_carries_nothing(self):
        """The round-one verifier of PR 2115: the shared view's reference to its node table ALIASED a deep copy's own nodes (copy.deepcopy's
        memo maps a node shared by the table and the store to one copied object), so the base equalled the holder for every field and the
        carry overwrote the copy's own edits with the disk's. The view is read-only by contract and save_goals refuses a frozen store, so a
        saved deep copy is not a product road: the view carries no reference, a copy saved anyway falls to the caches, and past them carries
        nothing with the counter saying so (the disclosed fallback). Another process writes the versions, so no in-process read fills the
        memo, and the copy's own plain-field edit and removal stand (before this round: overwritten by the disk's, undone)."""
        self._seed()
        g1 = self._nid(1)
        path = jd.GOALDIR / (SID + ".json")

        def edit_from_another_process(key, value):
            subprocess.run([sys.executable, "-c",
                            "import json, sys\np = sys.argv[1]; d = json.loads(open(p).read())\n"
                            "d['nodes'][sys.argv[2]][sys.argv[3]] = sys.argv[4]; d['rev'] += 1\nopen(p, 'w').write(json.dumps(d))",
                            str(path), g1, key, value], check=True, timeout=60)
        edit_from_another_process("label", "V1 written by another process")
        edit_from_another_process("summaryQuote", "a value the copy will remove")
        view = jd.load_goals_shared(SID)
        c = copy.deepcopy(view)
        self.assertIsNot(c["nodes"][g1], view["nodes"][g1], "premise: a real copy of the node")
        c["nodes"][g1]["label"] = "the copy's own edit"; c["nodes"][g1].pop("summaryQuote", None)   # the copy's own move and removal
        edit_from_another_process("parentId", "theirs")   # the other writer's move after the copy was taken
        before = dict(jd._GOAL_IO)
        jd.record_verdict(c, c["nodes"][g1], "unblocker", "note", T0 + 40, why="ours"); jd.save_goals(SID, c)
        after = json.loads(path.read_text())["nodes"][g1]
        self.assertEqual((jd._GOAL_IO["carryNoBase"] - before["carryNoBase"], after.get("parentId")), (1, None), "no base: nothing carried, the counter says so (the disclosed fallback)")
        self.assertEqual(after.get("label"), "the copy's own edit", "the copy's own edit stands (the aliased base published the disk's over it)")
        self.assertNotIn("summaryQuote", after, "and its removal stands (the aliased base undid it)")
        self.assertIsNone(view.get("_baseSrc"), "the mechanism: the view carries no base reference (the one it carried aliased the copy's nodes)")

    def test_the_rebase_moves_the_holders_reference_to_the_bytes_of_the_version_it_rebased_onto(self):
        """The round-one verifier of PR 2115: with the rebase's move of the reference deleted every CAS pin stayed green, while past the
        caches a stale reference is a WRONG base (the load's bytes while the identity names the rebased version, counted as a success). The
        reference's payload after a rebase is the memo's pickle of the version rebased onto, and a second iteration with every cache wiped
        still carries a third writer's newer value from it."""
        self._seed()
        g1 = self._nid(1)
        b = jd.load_goals(SID); b["nodes"][g1]["parentId"] = "V1"; jd.save_goals(SID, b)
        # the behaviour past the caches: a third writer between the first rebase and the re-check, the caches wiped, the second iteration's
        # base must be V1 (the reference), never the load's V0
        c0 = jd.load_goals(SID)
        real = jd._rebase_onto_disk
        calls = []

        def rebase_then_third(fsid, store):
            real(fsid, store)
            calls.append(1)
            if len(calls) == 1:
                c = jd.load_goals(SID); c["nodes"][g1]["parentId"] = "V2"; jd.save_goals(SID, c)
                with jd._RAW_STORE_LOCK:
                    jd._RAW_STORE.clear(); jd._RAW_HISTORY.clear(); jd._RAW_PUBLISHED.clear()   # every shared cache gone: the reference is all the holder has
        jd.record_verdict(c0, c0["nodes"][g1], "unblocker", "note", T0 + 40, why="ours")
        b2 = jd.load_goals(SID); b2["nodes"][g1]["parentId"] = "V1b"; jd.save_goals(SID, b2)   # the SAME field moves again before the holder's save: the first
        #                                                                                       iteration carries V1b, and only a moved reference knows V1b is not the holder's own move
        with mock.patch.object(jd, "_rebase_onto_disk", rebase_then_third):
            jd.save_goals(SID, c0)
        self.assertEqual(len(calls), 2, "premise: two rebase iterations")
        self.assertEqual(jd.load_goals(SID)["nodes"][g1].get("parentId"), "V2", "the second iteration carries the third writer's V2 from the moved reference (a stale reference, the load's V1 bytes: V1b reads as the holder's own move, 'both moved', V1b published over V2)")
        # the mechanism: after one rebase the reference's bytes are the version rebased onto's, under its identity
        a = jd.load_goals(SID)
        d = jd.load_goals(SID); d["nodes"][g1]["parentId"] = "V3"; jd.save_goals(SID, d)
        v3 = self._ident(jd.GOALDIR / (SID + ".json"))
        jd._rebase_onto_disk(SID, a)
        self.assertEqual(a["_baseIdent"], v3, "the identity moved to the version rebased onto")
        self.assertEqual(pickle.loads(a["_baseSrc"].payload)["nodes"][g1].get("parentId"), "V3", "and the reference's bytes are that version's (with the move deleted: the load's bytes under the new identity)")

    def test_an_in_place_editor_that_changes_a_field_is_carried_too(self):
        """The box lab's own shape: the file rewritten in place with rev and seq bumped, a brief changed WITH its family stamped (briefedMt, as
        the lab's driver and every kernel writer of a brief do) and a plain field changed, while a holder's base predates it."""
        self._seed()
        g1 = self._nid(1)
        holder = jd.load_goals(SID)
        path = jd.GOALDIR / (SID + ".json"); st = json.loads(path.read_text())
        st["nodes"][g1]["blockSummary"] = "the editor's long brief"; st["nodes"][g1]["briefedMt"] = 5000; st["nodes"][g1]["parentId"] = "the editor's parent"
        st["seq"] = (st.get("seq") or 0) + 1; st["rev"] = (st.get("rev") or 0) + 1
        path.write_text(json.dumps(st))
        jd.record_verdict(holder, holder["nodes"][g1], "unblocker", "note", T0 + 40, why="the pass ends with a save"); jd.save_goals(SID, holder)
        after = json.loads(path.read_text())["nodes"][g1]
        self.assertEqual((after.get("blockSummary"), after.get("parentId")), ("the editor's long brief", "the editor's parent"), "the in-place edit survives the holder's save: the stamped family through the family merge, the plain field through the carry (before: the holder's copy won on both)")

    def test_a_writers_own_publish_is_its_next_base_with_no_read_in_this_process(self):
        """The second contributor's pre-merge review of PR 2101: a publish stamped its identity as the holder's next base and seeded only the
        disk-content memo, while only a read fills the raw-parse memo, so unless some load in this process parsed the published version
        first the next save found no base (carryNoBase) and an editor's move after the publish was published over, as at main. The
        publish keeps the text it wrote in the history under the written identity; the editor here is ANOTHER process writing the file
        in place, so nothing in this process reads the version between the publish and the save. The holder's own reference is POPPED after
        the publish (the contributor's review of PR 2115: with it the pin passed whatever the caches held), so this pin tests the published
        texts: a holder without its reference, a store rebuilt from JSON, is served from them."""
        self._seed()
        g1 = self._nid(1)
        a = jd.load_goals(SID)
        jd.record_verdict(a, a["nodes"][g1], "unblocker", "note", T0 + 40, why="our first move"); jd.save_goals(SID, a)   # our own publish
        a.pop("_baseSrc", None)                      # the caches alone from here (the publish re-stamped a text reference)
        path = jd.GOALDIR / (SID + ".json")
        subprocess.run([sys.executable, "-c",
                        "import json, sys\np = sys.argv[1]; d = json.loads(open(p).read())\n"
                        "d['nodes'][sys.argv[2]]['text'] = 'edited by another process'; d['rev'] += 1\nopen(p, 'w').write(json.dumps(d))",
                        str(path), g1], check=True, timeout=60)
        before = dict(jd._GOAL_IO)
        jd.record_verdict(a, a["nodes"][g1], "unblocker", "note", T0 + 60, why="our second move"); jd.save_goals(SID, a)
        after = json.loads(path.read_text())["nodes"][g1]
        self.assertEqual(after.get("text"), "edited by another process", "the other process's edit rides our save: our own published version is the base (before: no base, the edit lost as at main)")
        self.assertEqual((jd._GOAL_IO["carryBase"] - before["carryBase"], jd._GOAL_IO["carryNoBase"] - before["carryNoBase"]), (1, 0), "and the counters say the base was found")
        self.assertEqual(len([e for e in after.get("log") or [] if e.get("why") in ("our first move", "our second move")]), 2, "both of our events stand")

    def test_a_publish_never_evicts_a_concurrent_holders_read_base(self):
        """The round-three verifier of PR 2101: the publish's text entries took the readers' history slots, so a concurrent in-process holder
        whose base was version V lost V's entry a cycle sooner than before the texts were kept (a judge pass runs about four publish-then-load
        cycles), found no base at its save, carried nothing and published its copy over the other writer's edit, the loss this rule exists to
        prevent, in a narrower window. The published texts live in a deque of their own: one holder, a pass's worth of publish-then-load cycles
        (four) by another writer in the same process, and the holder's save still finds its base and carries the other writer's field. The
        holder's own reference is POPPED after the load (the contributor's review of PR 2115: with it the pin passed whatever the caches held),
        so this pin tests the readers' history: a holder without its reference is served from it within its depth."""
        self._seed()
        g1 = self._nid(1)
        holder = jd.load_goals(SID)                  # stands on V0
        holder.pop("_baseSrc", None)                 # the caches alone from here
        n = 4                                        # a judge pass's cycles (the round-four verifier: three kept versions lost the base on the fourth)
        for i in range(n):                           # loop-ok: a pass's worth of cycles
            w = jd.load_goals(SID); w["nodes"][g1]["parentId"] = "V%d" % (i + 1); jd.save_goals(SID, w)   # a load (the memo rolls), then a publish (a text kept)
        before = dict(jd._GOAL_IO)
        jd.record_verdict(holder, holder["nodes"][g1], "unblocker", "note", T0 + 40, why="ours"); jd.save_goals(SID, holder)
        after = json.loads((jd.GOALDIR / (SID + ".json")).read_text())["nodes"][g1]
        self.assertEqual(after.get("parentId"), "V%d" % n, "the other writer's last move is carried: the holder's base survived a pass's worth of the other's cycles (before: evicted, nothing carried, the holder's copy published over it)")
        self.assertEqual((jd._GOAL_IO["carryBase"] - before["carryBase"], jd._GOAL_IO["carryNoBase"] - before["carryNoBase"]), (1, 0), "and the counters say the base was found")
        self.assertTrue(any(e.get("why") == "ours" for e in after.get("log") or []), "with the holder's own event")
        self.assertGreaterEqual(jd._RAW_HISTORY_KEEP, n, "the readers' history keeps a pass's worth of versions (the design line beside the constant says why)")

    def test_the_retry_after_a_raised_write_stands_on_the_version_it_rebased_onto(self):
        """The second contributor's pre-merge review of PR 2101: after a raised write the finally hands the holder the identity the loop last
        rebased onto, never the load's. With the load's, the retry's carry would compare a third writer's newer value against the load's
        base, read the value the first rebase carried as this holder's own move, and publish the earlier writer's value over the newer."""
        self._seed()
        g1 = self._nid(1)
        a = jd.load_goals(SID)
        b = jd.load_goals(SID); b["nodes"][g1]["parentId"] = "V1"; jd.save_goals(SID, b)   # the first other writer
        jd.record_verdict(a, a["nodes"][g1], "unblocker", "note", T0 + 40, why="ours")

        def raising_write(*args, **kw):
            raise OSError(errno.EIO, "one raised write")
        with mock.patch.object(jd, "_publish_tmp", raising_write):
            with self.assertRaises(OSError):
                jd.save_goals(SID, a)                # the rebase folded V1 in; the write raised
        self.assertEqual(a.get("_baseIdent"), self._ident(jd.GOALDIR / (SID + ".json")), "premise: the holder stands on the version it rebased onto")
        c = jd.load_goals(SID); c["nodes"][g1]["parentId"] = "V2"; jd.save_goals(SID, c)   # a third writer, before the retry
        jd.save_goals(SID, a)                        # the retry
        after = jd.load_goals(SID)["nodes"][g1]
        self.assertEqual(after.get("parentId"), "V2", "the retry carries the third writer's V2 (handing back the load's identity: V1 published over V2)")
        self.assertTrue(any(e.get("why") == "ours" for e in after.get("log") or []), "and our event is there")

    def test_rebase_folds_a_duplicate_verdict_instead_of_doubling_it(self):
        # verdict identity is (ev_t, src, kind) - the same triple _replay_overrides dedups on
        self._seed()
        gid = self._nid(1)
        a, b = jd.load_goals(SID), jd.load_goals(SID)
        jd.record_verdict(a, a["nodes"][gid], "nudge", "block", T0 + 100, why="owed")
        jd.record_verdict(b, b["nodes"][gid], "nudge", "block", T0 + 100, why="owed")
        jd.save_goals(SID, a)
        jd.save_goals(SID, b)
        log = jd.load_goals(SID)["nodes"][gid].get("log") or []
        blocks = [e for e in log if e.get("kind") == "block" and int(e.get("ev_t") or 0) == T0 + 100]
        self.assertEqual(len(blocks), 1, "the same verdict from both writers folds to one entry")

    def test_a_second_save_of_the_same_store_still_rebases(self):
        # One holder saving the SAME store twice (the planner saves its store several times per pass;
        # the distiller saves after titling and again after distilling): the first publish popped the
        # base and nothing restored it, so every later save of the object took the unconditional branch
        # and wrote over whatever a concurrent writer published in between (review 2026-09-06).
        self._seed()
        gid = self._nid(1)
        s = jd.load_goals(SID)
        jd.record_verdict(s, s["nodes"][gid], "planner", "done", T0 + 30, why="shipped")
        jd.save_goals(SID, s)                        # our first publish
        other = jd.load_goals(SID)                   # a kernel-side writer, between our two saves
        jd.apply_plan(other, "s2", T0 + 40, [{"do": "mint", "why": "x", "text": "Their new goal"}],
                      jd.open_menu(other))
        jd.save_goals(SID, other)
        s["nodes"][gid]["summary"] = "Shipped the exporter end to end."   # our second change, SAME object
        s["nodes"][gid]["distilledMt"] = T0 + 500
        jd.save_goals(SID, s)                        # must rebase onto their publish, not clobber it
        after = jd.load_goals(SID)
        self.assertIn(self._nid(2), after["nodes"], "the other writer's node survives our second save")
        self.assertEqual(after["nodes"][gid].get("summary"), "Shipped the exporter end to end.",
                         "and our second change landed too")
        self.assertNotIn("_baseRev", json.loads((jd.GOALDIR / (SID + ".json")).read_text()),
                         "the re-stamped base is still never written to disk")

    def test_a_second_uncontended_save_of_the_same_object_does_not_rebase(self):
        # the re-stamp is exact: the base after a publish is the revision that publish wrote, so a second
        # save with nobody else publishing in between finds disk == base and never rebases (a stale
        # re-stamp would rebase every second save; no re-stamp would leave the object base-less)
        self._seed()
        gid = self._nid(1)
        s = jd.load_goals(SID)
        jd.record_verdict(s, s["nodes"][gid], "planner", "done", T0 + 30, why="shipped")
        jd.save_goals(SID, s)                        # our first publish
        r1 = jd._disk_rev(SID)
        s["nodes"][gid]["summary"] = "Shipped the exporter end to end."   # our second change, SAME object
        calls, real = [], jd._rebase_onto_disk

        def spy(fsid, store):
            calls.append(fsid)
            return real(fsid, store)
        jd._rebase_onto_disk = spy
        try:
            jd.save_goals(SID, s)
        finally:
            jd._rebase_onto_disk = real
        self.assertEqual(calls, [], "nobody else published: the base is the revision the first save wrote")
        self.assertEqual(jd._disk_rev(SID), r1 + 1)
        self.assertEqual(s.get("_baseRev"), r1 + 1, "and the object now carries that revision as its base")

    def test_an_uncontended_save_does_not_rebase(self):
        self._seed()
        gid = self._nid(1)
        s = jd.load_goals(SID)
        jd.record_verdict(s, s["nodes"][gid], "planner", "done", T0 + 30, why="shipped")
        jd.save_goals(SID, s)                        # nobody else wrote → straight publish
        self.assertTrue(jd.load_goals(SID)["nodes"][gid].get("nodeComplete"))


class ReadFaultCas(unittest.TestCase):
    """The CAS can never publish over a file it could not READ.

    Before this, every reader in the save path answered a read failure with the ABSENT-file value:
    load_goals returned a fresh store at base 0, _disk_rev read 0, _matches_disk read "no match" and
    _rebase_onto_disk had "nothing to rebase onto". So on an EIO, an EACCES or a corrupt file, save_goals
    found base 0 == disk 0 and published the empty store over the user's goals. Now a read fault raises
    from every one of those readers and the file on disk is left byte for byte as it was.

    Mints goals, so it uses a PRIVATE synthetic sid (CLAUDE.md, 2026-08-24) and cleans that sid's override
    journal in tearDown."""
    FSID = "7b2c3d4e-5f60-4182-93a4-b5c6d7e8f901"

    def setUp(self):
        self._saved = jd.STATE
        self.td = tempfile.TemporaryDirectory()
        jd._rebind_state(Path(self.td.name))

    def tearDown(self):
        (jd._overrides_dir() / (self.FSID + ".jsonl")).unlink(missing_ok=True)
        jd._rebind_state(self._saved)
        (jd._overrides_dir() / (self.FSID + ".jsonl")).unlink(missing_ok=True)
        self.td.cleanup()

    def _file(self):
        return jd.GOALDIR / (self.FSID + ".json")

    def _gid(self):
        return "%s:g1" % self.FSID

    def _seed(self):
        s = {"rompUuid": self.FSID, "seq": 0, "placementsV": jd.PLACEMENTS_V, "nodes": {},
             "placements": {}, "status": {}}
        jd.apply_plan(s, "s1", T0, [{"do": "mint", "why": "x", "text": "A goal"}], [])
        jd.rollup_status(s, session_closed=False)
        jd.save_goals(self.FSID, s)

    @contextlib.contextmanager
    def _eio_on_the_store(self):
        """Every reader of THIS store's path raises EIO; every other read is untouched. Path.read_text is the
        load path's reader; the save path's memoized readers (_disk_entry, _disk_rev) open a descriptor of
        their own and read from it (_disk_read), so os.open faults for the path as well."""
        target, orig_read_text, orig_open = self._file(), Path.read_text, os.open

        def faulting(path, *a, **kw):
            if path == target:
                raise OSError(errno.EIO, "Input/output error", str(path))
            return orig_read_text(path, *a, **kw)

        def faulting_open(path, *a, **kw):
            if os.fspath(path) == str(target):
                raise OSError(errno.EIO, "Input/output error", str(target))
            return orig_open(path, *a, **kw)
        with mock.patch.object(Path, "read_text", faulting), mock.patch.object(os, "open", faulting_open):
            yield

    def test_a_read_fault_raises_from_load_instead_of_reading_as_an_empty_store(self):
        self._seed()
        with self._eio_on_the_store():
            with self.assertRaises(OSError) as cm:
                jd.load_goals(self.FSID)
        self.assertEqual(cm.exception.errno, errno.EIO, "the fault itself, not a fresh store")
        self.assertEqual(len(self._sidecars()), 0, "a FAULT is not corruption: nothing is moved aside")

    def test_a_read_fault_at_save_publishes_nothing_and_the_file_is_untouched(self):
        self._seed()
        before = self._file().read_bytes()
        s = jd.load_goals(self.FSID)                 # a snapshot taken while the disk was healthy...
        jd.record_verdict(s, s["nodes"][self._gid()], "planner", "done", T0 + 30, why="shipped")
        with self._eio_on_the_store():               # ...then the store becomes unreadable
            with self.assertRaises(OSError):
                jd.save_goals(self.FSID, s)
        self.assertEqual(self._file().read_bytes(), before,
                         "the publish did not go ahead over bytes it failed to compare against")

    def test_a_raise_inside_the_cas_loop_keeps_the_object_cas_protected(self):
        # the window save_goals' docstring left documented on 2026-09-06 (the base popped before the CAS loop,
        # re-stamped only after the rename, so a raise between the two left the object base-less and its next
        # save unconditional) is closed (review find, 2026-09-08): when the publish did not happen the object
        # keeps the base it was loaded at, so the holder's retry is CAS-protected too. The read-fault cases
        # above raise inside _matches_disk, BEFORE the pop; here the revision read inside the loop fails, then
        # the rename itself, and then a retry meets a concurrent publish
        self._seed()
        before = self._file().read_bytes()
        s = jd.load_goals(self.FSID)
        base = s["_baseRev"]
        jd.record_verdict(s, s["nodes"][self._gid()], "planner", "done", T0 + 30, why="shipped")
        real = jd._disk_rev_ident                    # the loop's revision read (the revision and the file's identity since 2026-09-23)

        def faulting(fsid):
            raise OSError(errno.EIO, "Input/output error", fsid)
        jd._disk_rev_ident = faulting
        try:
            with self.assertRaises(OSError):
                jd.save_goals(self.FSID, s)
        finally:
            jd._disk_rev_ident = real
        self.assertEqual(s.get("_baseRev"), base, "a raise inside the loop: the object keeps the base it was loaded at")
        self.assertEqual(self._file().read_bytes(), before, "nothing was published")

        def no_rename(path, target):
            raise OSError(errno.EIO, "Input/output error", str(target))
        with mock.patch.object(Path, "rename", no_rename):
            with self.assertRaises(OSError):
                jd.save_goals(self.FSID, s)
        self.assertEqual(s.get("_baseRev"), base, "a raise at the rename: the base is restored too")
        self.assertEqual(self._file().read_bytes(), before, "nothing was published")
        other = jd.load_goals(self.FSID)             # a concurrent writer publishes between the failure and the retry
        jd.apply_plan(other, "s2", T0 + 40, [{"do": "mint", "why": "x", "text": "Their new goal"}],
                      jd.open_menu(other))
        jd.save_goals(self.FSID, other)
        jd.save_goals(self.FSID, s)                  # the retry: CAS-protected, so it rebases instead of stomping
        after = jd.load_goals(self.FSID)
        self.assertIn("%s:g2" % self.FSID, after["nodes"], "the other writer's node survives the retried save")
        kinds = {(e.get("src"), e.get("kind")) for e in after["nodes"][self._gid()].get("log") or []}
        self.assertIn(("planner", "done"), kinds, "and our verdict landed")
        self.assertEqual(s.get("_baseRev"), after["rev"], "the retry re-stamped the written revision as the base")

    def test_a_file_corrupted_after_load_is_not_overwritten_by_the_save(self):
        """The save path never quarantines (that is load's job, after the evidence is preserved): a store
        that turned unparseable underneath a held snapshot makes the save raise, and the bytes stay put for
        the next load to move aside."""
        self._seed()
        s = jd.load_goals(self.FSID)
        jd.record_verdict(s, s["nodes"][self._gid()], "planner", "done", T0 + 30, why="shipped")
        self._file().write_text("{not json")
        with self.assertRaises(ValueError):
            jd.save_goals(self.FSID, s)
        self.assertEqual(self._file().read_text(), "{not json", "the save wrote nothing")
        self.assertEqual(len(self._sidecars()), 0, "and moved nothing: the save path only reads")
        fresh = jd.load_goals(self.FSID)             # the next load is the one that quarantines
        self.assertEqual(len(self._sidecars()), 1)
        jd.save_goals(self.FSID, fresh)
        self.assertEqual(json.loads(self._file().read_text())["rompUuid"], self.FSID)

    def test_disk_rev_reads_zero_only_for_an_absent_file(self):
        self.assertEqual(jd._disk_rev(self.FSID), 0, "absent → 0, a create")
        self._seed()
        self.assertGreater(jd._disk_rev(self.FSID), 0)
        with self._eio_on_the_store():
            with self.assertRaises(OSError):
                jd._disk_rev(self.FSID)
        self._file().write_text("{not json")
        with self.assertRaises(ValueError):
            jd._disk_rev(self.FSID)

    def test_a_fresh_store_is_not_published_over_a_non_object_file(self):
        """A top-level JSON value that is not an object is neither a store nor an absent file: a fresh store
        (base 0, minted while the path was empty) is not published over it, and a gesture's boundary answers
        the fault instead of None."""
        s = jd.load_goals(self.FSID)                 # absent: a fresh store at base 0
        jd.apply_plan(s, "s1", T0, [{"do": "mint", "why": "x", "text": "A goal"}], [])
        jd.GOALDIR.mkdir(parents=True, exist_ok=True)
        self._file().write_bytes(b"[]")              # meanwhile the path holds a JSON array
        with self.assertRaises(ValueError):
            jd.save_goals(self.FSID, s)
        self.assertEqual(self._file().read_bytes(), b"[]", "nothing was published over bytes that are not a store")
        self.assertIsInstance(jd.save_goals_or_fault(self.FSID, s), ValueError,
                              "the gesture boundary answers the fault, not None")
        self.assertEqual(self._file().read_bytes(), b"[]")

    def test_matches_disk_and_rebase_raise_on_a_fault_or_a_corrupt_file(self):
        """Each reader in the save path on its own: a version of either that swallowed the read and answered
        'no match' / 'nothing to rebase onto' would let save_goals go ahead and passed every other test."""
        self._seed()
        s = jd.load_goals(self.FSID)
        self.assertTrue(jd._matches_disk(self.FSID, s), "premise: a healthy read matches")
        with self._eio_on_the_store():
            self.assertRaises(OSError, jd._matches_disk, self.FSID, s)
            self.assertRaises(OSError, jd._rebase_onto_disk, self.FSID, s)
        self._file().write_text("{not json")
        self.assertRaises(ValueError, jd._matches_disk, self.FSID, s)
        self.assertRaises(ValueError, jd._rebase_onto_disk, self.FSID, s)
        self.assertEqual(self._file().read_text(), "{not json", "neither reader touched the file")

    def _sidecars(self):
        return sorted(jd.GOALDIR.glob(self.FSID + ".json.corrupt-*"))


class CloserRecordsCas(unittest.TestCase):
    """The closer's per-turn records (closedTurns, closedSig, closedContent) through a save that rebases.

    The planner reopens a closed turn when a done lands after the closer ruled (_invalidate_closure), and
    the closer closes turns with the size it judged them at. closedTurns used to union on a rebase while
    both maps kept the holder's copy: a reopen came back as a closed turn with no size, and a turn the
    closer closed after a holder's load landed with no size. The closer reads a closed turn with no size
    as a legacy turn and skips it at every size, so neither a reopen nor later growth was ever judged.
    The record now merges per turn against the holder's base (_merge_closer_turns).

    Mints goals, so it uses a PRIVATE synthetic sid (CLAUDE.md, 2026-08-24) and cleans that sid's override
    journal in tearDown."""
    FSID = "5b0e7c3a-91d4-4a6f-b2e8-3c7d0f1a9e42"

    def setUp(self):
        self._saved = jd.STATE
        self.td = tempfile.TemporaryDirectory()
        jd._rebind_state(Path(self.td.name))
        self.t1 = "%s:100:aaaaaaaa" % self.FSID
        self.t2 = "%s:300:bbbbbbbb" % self.FSID

    def tearDown(self):
        (jd._overrides_dir() / (self.FSID + ".jsonl")).unlink(missing_ok=True)
        jd._rebind_state(self._saved)
        (jd._overrides_dir() / (self.FSID + ".jsonl")).unlink(missing_ok=True)
        self.td.cleanup()

    def _seed(self, closed, sig, content):
        s = {"rompUuid": self.FSID, "seq": 0, "placementsV": jd.PLACEMENTS_V, "nodes": {}, "placements": {}, "status": {}}
        jd.apply_plan(s, "s1", T0, [{"do": "mint", "why": "x", "text": "Ship the notes-api search"}], [])
        s["closedTurns"], s["closedSig"], s["closedContent"] = list(closed), dict(sig), dict(content)
        jd.rollup_status(s, session_closed=False)
        jd.save_goals(self.FSID, s)

    def _publish_a_block(self, at):
        """Another writer (the kernel's tick, a reply) loads, records one event and publishes."""
        b = jd.load_goals(self.FSID)
        jd.record_verdict(b, next(iter(b["nodes"].values())), "romp", "block", at, why="needs a decision")
        jd.rollup_status(b, session_closed=False)
        jd.save_goals(self.FSID, b)

    def _close(self, store, tid, n):
        """What _close_session records for a turn it judged at `n` atoms."""
        store["closedTurns"] = sorted(set(store.get("closedTurns") or []) | {tid})
        store.setdefault("closedSig", {})[tid] = n
        store.setdefault("closedContent", {})[tid] = n

    def _reopen(self, store, tid):
        """The planner's reopen: a done for a segment inside the turn, filed after the closer ruled on it."""
        t = int(tid.split(":")[1])
        jd._invalidate_closure(store, {"turns": [{"t": t, "end": t + 100, "id": tid, "atoms": [], "ended": True}]}, t + 50)

    def _disk(self):
        return json.loads((jd.GOALDIR / (self.FSID + ".json")).read_text())

    def _closer_judges(self, tid, n):
        """The turn ids the real _close_session sends to the model for one ended turn of `n` atoms."""
        called, t = [], int(tid.split(":")[1])
        turn = {"t": t, "end": t + 50, "id": tid, "ended": True, "atoms": [{"type": "assistant", "t": t + i} for i in range(n)]}
        with mock.patch.object(jd, "parsed_session", return_value={"turns": [turn]}), \
                mock.patch.object(jd, "_close_turn", side_effect=lambda store, turn, seg_by_id=None: called.append(turn["id"]) or []), \
                mock.patch.object(jd, "_segs", return_value=[]), \
                mock.patch.object(jd, "_session_settled", return_value=False), \
                mock.patch.object(jd, "_death_finalize", return_value=None):
            jd._close_session(self.FSID, "/nonexistent/transcript.jsonl", NOW, cap=None)
        return called

    def test_a_reopen_survives_another_writers_publish(self):
        self._seed([self.t1], {self.t1: 5}, {self.t1: 5})
        a = jd.load_goals(self.FSID)                 # the planner holds the store across its model call
        self._publish_a_block(T0 + 30)               # another writer publishes meanwhile
        self._reopen(a, self.t1)
        self.assertNotIn(self.t1, a["closedTurns"], "premise: the reopen happened in memory")
        jd.save_goals(self.FSID, a)                  # this save rebases
        d = self._disk()
        self.assertEqual((d["closedTurns"], d.get("closedSig"), d.get("closedContent")), ([], {}, {}), "the reopen reached the disk")
        self.assertEqual(sum(1 for e in next(iter(d["nodes"].values()))["log"] if e["kind"] == "block"), 1, "and the other writer's event too")
        self.assertEqual(self._closer_judges(self.t1, 5), [self.t1], "the closer looks at the reopened turn again")

    def test_a_reopen_published_while_the_closer_holds_the_store_wins(self):
        self._seed([self.t1], {self.t1: 5}, {self.t1: 5})
        a = jd.load_goals(self.FSID)                 # the closer, judging another turn
        b = jd.load_goals(self.FSID)                 # the planner reopens t1 and publishes first
        self._reopen(b, self.t1)
        jd.save_goals(self.FSID, b)
        self._close(a, self.t2, 3)
        jd.save_goals(self.FSID, a)
        d = self._disk()
        self.assertEqual((d["closedTurns"], d.get("closedSig")), ([self.t2], {self.t2: 3}), "t1 stays reopened, t2 is closed with its size")
        self.assertEqual(self._closer_judges(self.t1, 5), [self.t1], "the closer looks at t1 again")

    def test_a_turn_the_closer_closed_keeps_its_size_under_a_stale_holder(self):
        self._seed([], {}, {})
        a = jd.load_goals(self.FSID)                 # any holder that loaded before the closer's publish
        b = jd.load_goals(self.FSID)
        self._close(b, self.t2, 3)
        jd.save_goals(self.FSID, b)
        jd.record_verdict(a, next(iter(a["nodes"].values())), "romp", "block", T0 + 40, why="another ask")
        jd.save_goals(self.FSID, a)
        d = self._disk()
        self.assertEqual((d["closedTurns"], d.get("closedSig"), d.get("closedContent")), ([self.t2], {self.t2: 3}, {self.t2: 3}))
        self.assertEqual(self._closer_judges(self.t2, 3), [], "judged at this size: skipped")
        self.assertEqual(self._closer_judges(self.t2, 7), [self.t2], "the turn grew: judged again")

    def test_when_both_moved_a_turn_the_reopen_wins(self):
        self._seed([self.t1], {self.t1: 5}, {self.t1: 5})
        a = jd.load_goals(self.FSID)                 # the planner
        b = jd.load_goals(self.FSID)                 # the closer judges t1 again at a grown size, before the planner's done
        self._close(b, self.t1, 9)
        jd.save_goals(self.FSID, b)
        self._reopen(a, self.t1)
        jd.save_goals(self.FSID, a)
        d = self._disk()
        self.assertEqual((d["closedTurns"], d.get("closedSig")), ([], {}), "the closer's ruling predates the done: the turn is looked at again")
        c = jd.load_goals(self.FSID)                 # the other way round: t1 closed at 9 again, then the closer holds the
        self._close(c, self.t1, 9)                   #  store while the planner's reopen publishes, and the closer's own
        jd.save_goals(self.FSID, c)                  #  save carries a new ruling on t1
        a, b = jd.load_goals(self.FSID), jd.load_goals(self.FSID)
        self._reopen(b, self.t1)
        jd.save_goals(self.FSID, b)
        self._close(a, self.t1, 11)
        jd.save_goals(self.FSID, a)
        d = self._disk()
        self.assertEqual((d["closedTurns"], d.get("closedSig")), ([], {}), "the reopen on the disk wins over the holder's new ruling")

    def test_the_closers_ruling_on_a_reopened_turn_stands_over_another_publish(self):
        """The rule that keeps a reopen from repeating: the closer loaded the reopened turn, judged it, and its
        save rebases over an unrelated publish. A merge where a reopen on either side always wins would put
        the reopen back here, and the closer would judge the turn again on every pass that overlaps a publish."""
        self._seed([], {}, {})
        a = jd.load_goals(self.FSID)
        self._publish_a_block(T0 + 30)
        self._close(a, self.t1, 5)
        jd.save_goals(self.FSID, a)
        d = self._disk()
        self.assertEqual((d["closedTurns"], d.get("closedSig")), ([self.t1], {self.t1: 5}))
        self.assertEqual(self._closer_judges(self.t1, 5), [], "settled: no second look")

    def test_a_fresh_holder_without_a_base_adopts_the_disks_size(self):
        a = jd.load_goals(self.FSID)                 # no file yet: a fresh store, so the rebase has no base
        self.assertIsNone(a.get("_baseIdent"), "premise: no base")
        self._seed([], {}, {})
        b = jd.load_goals(self.FSID)
        self._close(b, self.t2, 3)
        jd.save_goals(self.FSID, b)
        jd.save_goals(self.FSID, a)
        d = self._disk()
        self.assertEqual((d["closedTurns"], d.get("closedSig"), d.get("closedContent")), ([self.t2], {self.t2: 3}, {self.t2: 3}))
        self.assertEqual(self._closer_judges(self.t2, 7), [self.t2], "the turn grew: judged again")


class TwinMintCas(unittest.TestCase):
    """Two writers that mint from one store version take the same next id, and the rebase must keep both cards.

    A judge pass holds its store across a model call while the kernel's backend hook mints a model-swap card on a
    fresh load; both took seq+1. The save's rebase read the one id as one node: the user's fresh ask came out
    Completed with the swap card's done reason, and the swap card was gone. The rebase now gives the holder's twin a
    fresh id (_rekey_twin_mints) and adopts the published card as it stands.

    Mints goals, so it uses a PRIVATE synthetic sid (CLAUDE.md, 2026-08-24) and cleans that sid's override journal in
    tearDown."""
    FSID = "3e9a7c51-0d2b-4f86-a1c4-7b5e2d90f613"
    ASK = "Add a dark mode toggle"
    SUB = "Wire the toggle to the theme store"
    MINT = {"do": "mint", "why": "the user asked for it", "text": ASK}

    def setUp(self):
        self._saved = jd.STATE
        self.td = tempfile.TemporaryDirectory()
        jd._rebind_state(Path(self.td.name))

    def tearDown(self):
        (jd._overrides_dir() / (self.FSID + ".jsonl")).unlink(missing_ok=True)
        jd._rebind_state(self._saved)
        (jd._overrides_dir() / (self.FSID + ".jsonl")).unlink(missing_ok=True)
        self.td.cleanup()

    def _nid(self, n):
        return "%s:g%d" % (self.FSID, n)

    def _seed(self):
        """One earlier card, published: the store stands at seq 1."""
        s = jd.load_goals(self.FSID)
        jd.apply_plan(s, "seg0", T0, [{"do": "mint", "why": "earlier", "text": "Fix the login bug"}], [])
        jd.rollup_status(s, session_closed=False)
        jd.save_goals(self.FSID, s)

    def _plan(self, holder, ops):
        """The opener's reply applied to the held store, as _plan_session does after its model call."""
        jd.apply_plan(holder, "seg1", T0 + 101, ops, [])
        jd.rollup_status(holder, session_closed=False)

    def _both_cards(self):
        """The published store, its ask card and its swap card, after asserting the two are separate and intact."""
        final = jd.load_goals(self.FSID)
        asks = [nd for nd in final["nodes"].values() if nd.get("text") == self.ASK]
        swaps = [nd for nd in final["nodes"].values() if nd.get("why") == jd.CAPACITY_FALLBACK_WHY]
        self.assertEqual((len(asks), len(swaps)), (1, 1), "the ask and the swap card, each once: %r" % sorted(final["nodes"]))
        ask, swap = asks[0], swaps[0]
        self.assertNotEqual(ask["id"], swap["id"])
        self.assertEqual(ask.get("why"), "the user asked for it")
        self.assertFalse(ask.get("nodeComplete"), "the fresh ask is not finished before any work")
        self.assertFalse(ask.get("doneWhy"), "and carries no other card's done reason")
        self.assertNotEqual(final["status"][ask["id"]], "completed")
        self.assertTrue(swap.get("nodeComplete"))
        self.assertEqual(final["status"][swap["id"]], "completed")
        self.assertEqual(swap.get("swap"), {"from": "opus", "to": "sonnet"})
        self.assertTrue(swap["text"].startswith("Model changed automatically"))
        return final, ask, swap

    def test_a_swap_card_minted_during_the_hold_keeps_its_id_and_the_holders_ask_takes_the_next(self):
        self._seed()
        holder = jd.load_goals(self.FSID)            # the planner pass's load, before its model call
        gid = jd.mint_fallback_card(self.FSID, "opus", "sonnet", ev_t=T0 + 100)   # the backend hook, mid-call
        self.assertEqual(gid, self._nid(2), "premise: the kernel took seq+1")
        self._plan(holder, [dict(self.MINT)])
        self.assertIn(self._nid(2), holder["nodes"], "premise: the holder took the same id")
        holder.setdefault("seams", []).append({"t": T0 + 102, "top": self._nid(2), "text": self.ASK, "segs": ["seg1"]})
        jd.save_goals(self.FSID, holder)
        final, ask, swap = self._both_cards()
        self.assertEqual(sorted(final["nodes"]), [self._nid(1), self._nid(2), self._nid(3)])
        self.assertEqual(swap["id"], self._nid(2), "the published card keeps the id the backend holds for it")
        self.assertEqual(ask["id"], self._nid(3), "the holder's twin takes the next id above both writers")
        self.assertEqual(final["seq"], 3)
        self.assertEqual(final["placements"]["seg1"], self._nid(3), "the segment's placement follows its card")
        self.assertEqual(final["lastNode"], self._nid(3), "and so does the focus")
        self.assertEqual([s["top"] for s in final.get("seams") or []], [self._nid(3), self._nid(2)],
                         "and the holder's seam, beside the one the swap card's own settle published (2026-12-25: the save dropped it)")
        self.assertEqual(holder["nodes"][self._nid(3)]["id"], self._nid(3), "the holder's own object reads its new id")

    def test_a_swap_card_minted_on_a_load_older_than_the_planners_publish_is_renamed_and_its_new_id_returned(self):
        self._seed()
        early = jd.load_goals(self.FSID)             # the backend hook's load, before the planner publishes
        holder = jd.load_goals(self.FSID)
        self._plan(holder, [dict(self.MINT)])
        jd.save_goals(self.FSID, holder)             # the planner publishes its ask as g2 first
        with mock.patch.object(jd, "load_goals", side_effect=[early]):
            gid = jd.mint_fallback_card(self.FSID, "opus", "sonnet", ev_t=T0 + 100)
        final, ask, swap = self._both_cards()
        self.assertEqual(ask["id"], self._nid(2), "the published ask keeps its id")
        self.assertEqual(swap["id"], self._nid(3))
        self.assertEqual(gid, self._nid(3), "the mint returns the id its save published: the backend's refusal fold keys on it")

    def test_a_sub_minted_under_the_twin_stays_under_it(self):
        self._seed()
        holder = jd.load_goals(self.FSID)
        jd.mint_fallback_card(self.FSID, "opus", "sonnet", ev_t=T0 + 100)
        self._plan(holder, [dict(self.MINT), {"do": "sub", "why": "a step of it", "ref": 1, "text": self.SUB}])
        jd.save_goals(self.FSID, holder)             # the holder holds g2 (the ask) and g3 under it; the disk holds g2 (the swap)
        final, ask, swap = self._both_cards()
        sub = next(nd for nd in final["nodes"].values() if nd.get("text") == self.SUB)
        self.assertEqual(sub["id"], self._nid(3), "an id the disk never minted stands")
        self.assertEqual(ask["id"], self._nid(4))
        self.assertEqual(sub["parentId"], ask["id"], "the sub stays under the ask, never under the swap card")

    def test_a_fresh_holder_renames_its_twin_of_the_card_that_created_the_file(self):
        holder = jd.load_goals(self.FSID)            # no file yet: a fresh store, whose version held no ids
        self.assertIsNone(holder.get("_baseIdent"), "premise: a fresh store")
        self.assertEqual(jd.mint_fallback_card(self.FSID, "opus", "sonnet", ev_t=T0 + 100), self._nid(1))
        self._plan(holder, [dict(self.MINT)])
        jd.save_goals(self.FSID, holder)
        final, ask, swap = self._both_cards()
        self.assertEqual((swap["id"], ask["id"]), (self._nid(1), self._nid(2)))

    def test_one_card_two_holders_minted_from_the_same_reply_stays_one_card(self):
        """The same birth (t, why and title) on both sides is one card published twice, not two writers' twins."""
        self._seed()
        a, b = jd.load_goals(self.FSID), jd.load_goals(self.FSID)
        self._plan(a, [dict(self.MINT)])
        self._plan(b, [dict(self.MINT)])
        jd.record_verdict(b, b["nodes"][self._nid(1)], "nudge", "block", T0 + 102, why="owed")
        jd.rollup_status(b, session_closed=False)    # b differs from a's publish, so its save rebases rather than skipping
        jd.save_goals(self.FSID, a)
        jd.save_goals(self.FSID, b)
        final = jd.load_goals(self.FSID)
        self.assertEqual(sorted(final["nodes"]), [self._nid(1), self._nid(2)], "one ask card, not two")
        self.assertEqual(final["seq"], 2)
        self.assertEqual(final["status"][self._nid(1)], "blocked", "premise: b's save rebased onto a's publish")


class TopKeysCas(unittest.TestCase):
    """The store's top-level keys through a save that rebases (2026-12-25).

    The rebase merged the nodes and a few keys with rules of their own; every other top-level key was the holder's copy, so
    what another writer had published in the meantime was gone: a seam (the point where a segment is split because its goal
    settled; the settle fires once, so nothing stamps it again), the closer's strikes, the focus a newer placement moved, a key
    this code does not know. _merge_top_keys unites the seams and gives the rest the field carry's rule against the holder's base.

    Mints goals, so it uses a PRIVATE synthetic sid (CLAUDE.md, 2026-08-24) and cleans that sid's override journal in tearDown."""
    FSID = "9d4f2b7e-63a8-4c15-8e0d-a5b17c3f6e28"
    RECORDS = ("closeFails", "courierDeferred", "courierFails", "parseFails")   # maps of one record per turn or segment

    def setUp(self):
        self._saved = jd.STATE
        self.td = tempfile.TemporaryDirectory()
        jd._rebind_state(Path(self.td.name))

    def tearDown(self):
        (jd._overrides_dir() / (self.FSID + ".jsonl")).unlink(missing_ok=True)
        jd._rebind_state(self._saved)
        (jd._overrides_dir() / (self.FSID + ".jsonl")).unlink(missing_ok=True)
        self.td.cleanup()

    def _nid(self, n):
        return "%s:g%d" % (self.FSID, n)

    def _seed(self, cards=2, **top):
        """`cards` working cards, the last one the focus, and the top-level keys in `top`, published."""
        s = jd.load_goals(self.FSID)
        for i in range(cards):                       # loop-ok: the caller's two or three cards
            jd.apply_plan(s, "%s:%d:seg%05d" % (self.FSID, T0 + i, i), T0 + i, [{"do": "mint", "why": "x", "text": "Ask number %d" % (i + 1)}], [])
        jd.rollup_status(s, session_closed=False)
        s.update(copy.deepcopy(top))
        jd.save_goals(self.FSID, s)

    def _disk(self):
        return json.loads((jd.GOALDIR / (self.FSID + ".json")).read_text())

    def _touch(self, store, n=1, at=T0 + 40):
        """A change that has nothing to do with the keys under test, so the holder's save publishes."""
        jd.record_verdict(store, store["nodes"][self._nid(n)], "unblocker", "note", at, why="ours")

    def _settle(self, store, n, now):
        """Card `n` done and settled: rollup_status files the settle and stamps the seam at `now`."""
        jd.record_verdict(store, store["nodes"][self._nid(n)], "closer", "done", T0 + 50, why="shipped")
        jd.rollup_status(store, session_closed=True, now=now)

    def _both(self, theirs, ours):
        """Two writers from one version: `theirs` publishes, then `ours` saves its older copy. The file afterwards."""
        a, b = jd.load_goals(self.FSID), jd.load_goals(self.FSID)
        theirs(b)
        jd.save_goals(self.FSID, b)
        ours(a)
        n0 = jd._GOAL_IO["carryBase"]
        jd.save_goals(self.FSID, a)
        self.assertEqual(jd._GOAL_IO["carryBase"], n0 + 1, "premise: the second save rebased, with its base")
        return self._disk()

    # ── seams ──
    def test_a_seam_published_by_the_settling_writer_survives_an_older_holders_save_and_still_splits(self):
        def rec(kind, t, uuid, parent, content, **kw):
            return {"type": kind, "uuid": uuid, "parentUuid": parent, "promptSource": "typed",
                    "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(t)),
                    "message": dict({"role": kind, "content": content}, **kw)}

        def tool(i):
            return [{"type": "tool_use", "id": "tu%d" % i, "name": "Bash", "input": {"command": "true"}}]
        path = Path(self.td.name) / (self.FSID + ".jsonl")
        path.write_text("".join(json.dumps(r) + "\n" for r in (
            rec("user", T0, "u1", None, "fix the login bug"), rec("assistant", T0 + 20, "a1", "u1", tool(1), stop_reason="tool_use"),
            rec("assistant", T0 + 200, "a2", "a1", tool(2), stop_reason="tool_use"))))   # work after the settle, in the same segment
        turn = jd.parsed_session(self.FSID, [str(path)], T0 + 300)["turns"][0]
        whole = jd.em.segments(turn)
        self.assertEqual(len(whole), 1, "premise: one segment without a seam")
        s = jd.load_goals(self.FSID)
        jd.apply_plan(s, whole[0]["id"], T0, [{"do": "mint", "why": "x", "text": "Fix the login bug"}], [])
        jd.rollup_status(s, session_closed=False)
        jd.save_goals(self.FSID, s)
        old = jd.load_goals(self.FSID)               # a judge pass, holding its copy across a model call
        w = jd.load_goals(self.FSID)
        self._settle(w, 1, T0 + 100)
        jd.save_goals(self.FSID, w)
        tail = jd._segs(turn, w)[1]["id"]            # the work after the settle is a segment of its own, and the planner files it
        w = jd.load_goals(self.FSID)
        jd.apply_plan(w, tail, T0 + 200, [{"do": "mint", "why": "x", "text": "The auth flake"}], [])
        jd.save_goals(self.FSID, w)
        self._touch(old)
        jd.save_goals(self.FSID, old)
        d = jd.load_goals(self.FSID)
        self.assertEqual([(x["t"], x["top"]) for x in d.get("seams") or []], [(T0 + 100, self._nid(1))])
        self.assertEqual([x["id"] for x in jd._segs(turn, d)], [whole[0]["id"], tail], "the segment is still split at the settle")
        self.assertEqual(d["placements"][tail], self._nid(2), "and the tail's placement still names a segment that exists")
        d.pop("seams")
        jd.rollup_status(d, session_closed=True)
        self.assertNotIn("seams", d, "premise: a settle fires once, so a seam that is lost is never stamped again")

    def test_the_holders_own_seam_survives_over_a_newer_file(self):
        self._seed()
        d = self._both(lambda b: self._touch(b, 2), lambda a: self._settle(a, 1, T0 + 100))
        self.assertEqual([(x["t"], x["top"]) for x in d["seams"]], [(T0 + 100, self._nid(1))])
        self.assertTrue(any(e["kind"] == "note" for e in d["nodes"][self._nid(2)]["log"]), "and the other writer's event")

    def test_two_writers_each_with_a_seam_keep_both_in_stamp_order(self):
        self._seed(seams=[{"t": T0 + 5, "top": self._nid(9), "text": "an older card", "segs": [self.FSID + ":old"]}])
        d = self._both(lambda b: self._settle(b, 1, T0 + 120), lambda a: self._settle(a, 2, T0 + 100))
        self.assertEqual([(x["t"], x["top"]) for x in d["seams"]],
                         [(T0 + 5, self._nid(9)), (T0 + 100, self._nid(2)), (T0 + 120, self._nid(1))], "each once, the shared one too")

    def test_seams_of_another_shape_refuse_no_save(self):
        """A file edited by hand: a raise in the merge would refuse every save that rebases until the file is repaired."""
        good = {"top": self._nid(1), "t": T0 + 9, "segs": ["a"]}
        for theirs, ours, want in ((7, [good], [good]), ({"x": 1}, [good], [good]), ([good, "x", {"t": "abc"}], [], ["x", {"t": "abc"}, good]),
                                   ([good], 7, [good]), ("text", None, None)):
            with self.subTest(theirs=theirs, ours=ours):
                jd._rebind_state(Path(tempfile.mkdtemp(dir=self.td.name)))
                self._seed()

                def put(v):
                    return lambda st: (st.pop("seams", None) if v is None else st.__setitem__("seams", v), self._touch(st, at=T0 + 60 + (v is ours)))
                self.assertEqual(self._both(put(theirs), put(ours)).get("seams"), want)

    def test_a_seam_the_cap_dropped_does_not_come_back(self):
        cap = jd.SEAM_CAP
        self._seed(seams=[{"t": T0 + i, "top": "old%d" % i, "text": "", "segs": ["s%d" % i]} for i in range(cap)])
        d = self._both(lambda b: self._settle(b, 1, T0 + 500), lambda a: self._settle(a, 2, T0 + 501))
        self.assertEqual([x["t"] for x in d["seams"]], [T0 + i for i in range(2, cap)] + [T0 + 500, T0 + 501], "the newest %d" % cap)

    # ── keys only one side knows ──
    def test_a_key_only_one_side_knows_is_kept_in_both_directions(self):
        self._seed()
        d = self._both(lambda b: b.update(theirKey={"a": [1, 2]}) or self._touch(b, 2), lambda a: a.update(ourKey="x"))
        self.assertEqual((d.get("theirKey"), d.get("ourKey")), ({"a": [1, 2]}, "x"))
        d = self._both(lambda b: b.update(theirKey={"a": [3]}), self._touch)
        self.assertEqual(d["theirKey"], {"a": [3]}, "a key both hold: the writer that moved it wins over the one that did not")
        d = self._both(lambda b: b.update(theirKey="theirs"), lambda a: a.update(theirKey="ours"))
        self.assertEqual(d["theirKey"], "ours", "both moved it: the incoming writer's, as for a node's field")

    def test_a_key_the_holder_deleted_on_purpose_stays_deleted(self):
        self._seed(aKey=1, groupFails=2, groupFailSig=["g1"])
        d = self._both(self._touch, lambda a: (a.pop("aKey"), jd._sig_fail_clear(a, "group"), self._touch(a, 2)))
        self.assertEqual({"aKey", "groupFails", "groupFailSig"} & set(d), set(), "the base had them and the holder does not: a deletion")

    def test_a_fresh_holder_and_one_without_its_base_take_the_keys_they_never_saw(self):
        fresh = jd.load_goals(self.FSID)             # no file yet
        self._seed(aKey=1, closeFails={"t1": 1})
        fresh["closeFails"] = {"t9": 1}
        jd.save_goals(self.FSID, fresh)
        self.assertEqual((self._disk().get("aKey"), self._disk().get("closeFails")), (1, {"t9": 1, "t1": 1}), "the fresh store never saw them")
        holder = json.loads(json.dumps(jd.load_goals(self.FSID)))   # rebuilt from JSON: no reference to its base
        for i in range(jd._RAW_HISTORY_KEEP + 2):    # loop-ok: bounded by the history's depth
            w = jd.load_goals(self.FSID)
            w["aKey"], w["newKey"], w["closeFails"] = 10 + i, i, {"t1": 1, "t2": 1}
            jd.save_goals(self.FSID, w)
        self._touch(holder)
        n0 = jd._GOAL_IO["carryNoBase"]
        jd.save_goals(self.FSID, holder)
        self.assertEqual(jd._GOAL_IO["carryNoBase"], n0 + 1, "premise: the base is gone")
        d = self._disk()
        self.assertEqual((d["aKey"], d["newKey"], d["closeFails"]), (1, i, {"t9": 1, "t1": 1}), "the key it never had is taken; where it holds one, its own stands")

    # ── the judges' own keys ──
    def test_strikes_merge_per_record_and_a_retired_strike_stays_retired(self):
        for key in self.RECORDS:                     # loop-ok: the four maps
            with self.subTest(key):
                self._seed(**{key: {"t1": 1, "t2": 1, "t3": 1}})
                d = self._both(lambda b: (b[key].update(t2=2, t4=1), b[key].pop("t3")),   # they strike two and retire one
                               lambda a: (a[key].pop("t1"), a[key].update(t5=1)))          # we retire one and strike one
                self.assertEqual(d[key], {"t2": 2, "t4": 1, "t5": 1})
                d = self._both(lambda b: b[key].update(t2=3), lambda a: a[key].pop("t2"))
                self.assertNotIn("t2", d[key], "retired by the holder while the other writer struck it again: the holder's word")

    def test_a_grouper_strike_count_stays_with_the_set_it_counts(self):
        self._seed(groupFails=1, groupFailSig=["g1"])
        d = self._both(lambda b: jd._sig_fail(b, "group", ["g1", "g2"], "grouper", self.FSID, ""),   # one strike on another set
                       lambda a: jd._sig_fail(a, "group", ["g1"], "grouper", self.FSID, ""))         # a second one on the first
        self.assertEqual((d["groupFails"], d["groupFailSig"]), (2, ["g1"]), "never two strikes against a set struck once")
        d = self._both(lambda b: jd._sig_fail_clear(b, "group"), self._touch)
        self.assertNotIn("groupFails", d, "a count the grouper retired does not come back with a stale copy")

    def test_the_focus_the_signatures_and_the_identity_version_the_other_writer_moved_are_carried(self):
        self._seed(cards=3, groupedSig=["a"], placementsV=jd.PLACEMENTS_V - 1)
        def plan(b):                                 # the planner files the next segment under card 1 and seals the store at the current version
            b["lastNode"], b["groupedSig"], b["placementsV"] = self._nid(1), ["b"], jd.PLACEMENTS_V
            jd.record_verdict(b, b["nodes"][self._nid(1)], "closer", "done", T0 + 60, why="done, not settled: still the focus")
            jd.rollup_status(b, session_closed=False)
        d = self._both(plan, lambda a: self._touch(a, 2))
        self.assertEqual((d["lastNode"], d["groupedSig"], d["placementsV"]), (self._nid(1), ["b"], jd.PLACEMENTS_V))
        self.assertEqual((d["status"][self._nid(1)], d["confirming"]), ("working", [self._nid(1)]),
                         "the card in focus keeps its settle gate (the stale focus completed it at once)")
        d = self._both(lambda b: b.update(lastNode=self._nid(2)), lambda a: a.update(lastNode=self._nid(3)))
        self.assertEqual(d["lastNode"], self._nid(3), "both placed: the incoming writer's, as before")

    def test_a_rewind_sweep_between_the_load_and_the_save(self):
        self._seed(cards=3)
        s = jd.load_goals(self.FSID)
        self._settle(s, 3, T0 + 90)
        s["aKey"], s["lastNode"] = 1, self._nid(3)
        jd.save_goals(self.FSID, s)
        old = jd.load_goals(self.FSID)               # holds card 3
        self.assertEqual(jd.drop_goals_after(self.FSID, T0 + 2), 1, "premise: the rewind takes card 3")
        w = jd.load_goals(self.FSID)
        w["aKey"] = 2
        self._settle(w, 1, T0 + 95)
        jd.save_goals(self.FSID, w)
        self._touch(old, 2)
        jd.save_goals(self.FSID, old)
        d = self._disk()
        self.assertEqual(sorted(d["nodes"]), [self._nid(1), self._nid(2)], "the swept card stays in the archive")
        self.assertEqual((sorted(d["rewindSwept"]), d["lastNode"], d["aKey"]), ([self._nid(3)], self._nid(2), 2))
        self.assertEqual([(x["t"], x["top"]) for x in d["seams"]], [(T0 + 90, self._nid(3)), (T0 + 95, self._nid(1))],
                         "both seams stand, the swept card's too: an undo brings the card back, and its split with it")

    def test_a_second_rebase_iteration_keeps_both_other_writers_keys(self):
        self._seed(closeFails={"t1": 1})
        a = jd.load_goals(self.FSID)
        b = jd.load_goals(self.FSID)
        self._settle(b, 1, T0 + 100); b["aKey"] = 1; b["closeFails"]["t1"] = 2
        jd.save_goals(self.FSID, b)
        real, calls = jd._rebase_onto_disk, []

        def rebase_then_third(fsid, store):
            real(fsid, store)
            calls.append(1)
            if len(calls) == 1:                      # a third writer publishes between the first rebase and the loop's re-check
                c = jd.load_goals(self.FSID)
                self._settle(c, 2, T0 + 110); c["aKey"] = 2; c["closeFails"].pop("t1")
                jd.save_goals(self.FSID, c)
        self._touch(a)
        with mock.patch.object(jd, "_rebase_onto_disk", rebase_then_third):
            jd.save_goals(self.FSID, a)
        d = self._disk()
        self.assertEqual(len(calls), 2, "premise: two rebase iterations")
        self.assertEqual(([x["t"] for x in d["seams"]], d["aKey"], d["closeFails"]), ([T0 + 100, T0 + 110], 2, {}))

    # ── two writers at random ──
    def test_two_writers_interleaving_at_random_lose_nothing_published(self):
        """Every key and record has ONE owner here, so what the file must hold is known without restating the merge: the owner's
        last published word, whatever the other writer's copy said. Diary rows and cards are never lost, a card the rewind took
        never comes back, and the seams are the newest SEAM_CAP of all that were published. (A whole unknown key the OTHER
        writer deleted is outside this: the rebase keeps the holder's copy, _merge_top_keys says why.)"""
        saves = rebases = 0
        for seed in range(40):                       # loop-ok: made-up stores of a few cards
            rnd = random.Random(seed)
            if (jd.GOALDIR / (self.FSID + ".json")).exists():
                (jd.GOALDIR / (self.FSID + ".json")).unlink()
                jd.save_goal_archive(self.FSID, {"rompUuid": self.FSID, "nodes": {}, "status": {}})
            self._seed(cards=3)
            owner = {k: rnd.randrange(2) for k in ("lastNode", "groupedSig", "consolidatedSig", "unblockFails", "strange", "groupPair")}
            held, words, want = [None, None], [{}, {}], {}   # words: what each writer said and has not published; want: the file's due
            seams, pend, rows, swept, clock = [], [[], []], [], set(), T0 + 100
            for step in range(30):                   # loop-ok
                w, clock = rnd.randrange(2), clock + 1
                if held[w] is None or rnd.random() < .15:
                    held[w], words[w], pend[w] = jd.load_goals(self.FSID), {}, []
                s, say = held[w], words[w]
                for op in rnd.sample(("key", "record", "pair", "seam", "row", "mint"), rnd.randint(1, 3)):   # loop-ok
                    live = [n for n in s["nodes"] if n not in swept]
                    if op == "key":
                        k = rnd.choice([k for k in owner if k != "groupPair"])
                        if owner[k] == w and live:
                            v = rnd.choice(live) if k == "lastNode" else clock if k == "unblockFails" else [clock]
                            s[k] = v; say[(k,)] = v
                    elif op == "record":
                        k, r = rnd.choice(self.RECORDS), "w%d-%d" % (w, rnd.randrange(3))
                        m = s.setdefault(k, {})
                        if r in m and rnd.random() < .5:
                            m.pop(r); say[(k, r)] = None
                        else:
                            m[r] = clock; say[(k, r)] = clock
                    elif op == "pair" and owner["groupPair"] == w:
                        if rnd.random() < .7:
                            jd._sig_fail(s, "group", [str(rnd.randrange(3))], "grouper", self.FSID, "")
                        else:
                            jd._sig_fail_clear(s, "group")
                        say[("groupFails",)], say[("groupFailSig",)] = s.get("groupFails"), s.get("groupFailSig")
                    elif op == "seam" and live:
                        jd._stamp_seam(s, rnd.choice(live), clock); pend[w].append(clock)
                    elif op == "row" and live:
                        n = rnd.choice(live)
                        jd.record_verdict(s, s["nodes"][n], "unblocker", "note", clock, why="row %d" % clock); pend[w].append((n, clock))
                    elif op == "mint":
                        jd.apply_plan(s, "%s:%d:m%07d" % (self.FSID, clock, clock), clock, [{"do": "mint", "why": "x", "text": "Card %d" % clock}], [])
                        if owner["lastNode"] == w:
                            say[("lastNode",)] = s["lastNode"]
                        else:                        # not this writer's to move: back to what its copy had
                            s["lastNode"] = jd._base_store("", None, s["_baseSrc"]).get("lastNode")
                if rnd.random() < .6:
                    n0 = jd._GOAL_IO["carryBase"]
                    jd.save_goals(self.FSID, s)
                    saves += 1
                    rebases += jd._GOAL_IO["carryBase"] - n0
                    if ("lastNode",) in words[w]:    # the card's id as published: a twin mint renames the holder's
                        words[w][("lastNode",)] = s["lastNode"]
                    want.update(words[w])
                    seams += [x for x in pend[w] if isinstance(x, int)]
                    rows += [x for x in pend[w] if not isinstance(x, int)]
                    words[w], pend[w] = {}, []
                    self._check(seed, step, want, seams, rows, swept)
                if rnd.random() < .05:               # a rewind takes the newest card, straight on the file
                    d = self._disk()
                    top = max(d["nodes"], key=lambda n: d["nodes"][n]["t"])
                    if len(d["nodes"]) > 2 and d["lastNode"] != top:
                        jd.drop_goals_after(self.FSID, d["nodes"][top]["t"])
                        swept |= set(d["nodes"]) - set(self._disk()["nodes"])
                        self._check(seed, step, want, seams, rows, swept)
        self.assertGreater(rebases, saves // 3, "premise: the writers did collide (%d of %d saves)" % (rebases, saves))

    def _check(self, seed, step, want, seams, rows, swept):
        d, at = self._disk(), "seed %d step %d: " % (seed, step)
        for path, v in want.items():
            got = d.get(path[0]) if len(path) == 1 else (d.get(path[0]) or {}).get(path[1])
            if path == ("lastNode",) and v in swept:
                continue                             # the sweep moved the focus off a card it took
            self.assertEqual(got, v, at + "%s is its owner's last published word" % (path,))
        self.assertEqual([x["t"] for x in d.get("seams") or []], sorted(seams)[-jd.SEAM_CAP:], at + "every published seam, up to the cap")
        self.assertFalse(swept & set(d["nodes"]), at + "a swept card came back")
        have = {e["ev_t"] for nd in d["nodes"].values() for e in nd["log"] if e["kind"] == "note"}
        self.assertEqual({t for n, t in rows if n not in swept} - have, set(), at + "a published diary row is gone")

    def test_the_key_order_after_a_rebase_is_the_same_in_every_process(self):
        """The carried node fields used to be appended in the hash order of a set of strings, another order in every process."""
        prog = """if True:
            import json, os, sys, tempfile
            from pathlib import Path
            os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp(); os.environ.pop("ROMP_STATE_DIR", None)
            sys.path.insert(0, %r)
            from romp_load import load_source
            jd = load_source("romp_judge", %r)
            sid = %r
            s = jd.load_goals(sid)
            jd.apply_plan(s, "s1", %d, [{"do": "mint", "why": "x", "text": "A goal"}], [])
            jd.rollup_status(s, session_closed=False); jd.save_goals(sid, s)
            a, b = jd.load_goals(sid), jd.load_goals(sid)
            for k in ("zeta", "alpha", "mid", "beta", "omega", "nu"):
                b[k] = 1; next(iter(b["nodes"].values()))[k] = 1; b.setdefault("closeFails", {})[k] = 1
            a["ours"] = 1
            jd.save_goals(sid, b); jd.save_goals(sid, a)
            d = json.loads((jd.GOALDIR / (sid + ".json")).read_text())
            print(json.dumps([list(d), list(next(iter(d["nodes"].values()))), list(d["closeFails"])]))
            """ % (os.path.dirname(os.path.realpath(__file__)), os.path.join(BIN, "romp-judge"), self.FSID, T0)
        got = [json.loads(subprocess.run([sys.executable, "-c", prog], env=dict(os.environ, PYTHONHASHSEED=str(i)), check=True,
                                         capture_output=True, text=True, timeout=60).stdout) for i in (1, 2)]
        self.assertEqual(got[0], got[1])
        order = ["zeta", "alpha", "mid", "beta", "omega", "nu"]
        for keys in got[0]:                          # loop-ok: three lists
            self.assertEqual([k for k in keys if k in order], order, "the order the other writer published them in")


class OneSessionsTrouble(unittest.TestCase):
    """The index pass reads each session's store for its caption tasks. A journal row of a shape no reader takes raised there, and no
    session was captioned while it stood (2026-12-25)."""

    def test_the_other_sessions_are_captioned_and_it_is_said_once(self):
        asked, rows, bad = [], [], [True]

        def tasks(fsid, leaf, files, now, done=None):
            asked.append(fsid)
            if fsid == "a" and bad[0]:
                raise AttributeError("'list' object has no attribute 'get'")
            return []
        with mock.patch.multiple(jd, discover=lambda now: [("a", "/a", None, "a"), ("b", "/b", None, "b")], by_recency=list, tasks_for=tasks,
                                 captioned_ids=lambda f: set(), _live_natoms=lambda f: {}, session_turn_captions=lambda f: [], _INDEX_CRASHED={},
                                 _log_judge_error=lambda *a, **k: rows.append((a, k))):
            for _ in range(3):
                self.assertEqual(jd._run_index(now=T0), {"captions": 0, "archives": 0})
            self.assertEqual((asked, [r[0] for r in rows]), (["a", "b"] * 3, [("captioner", "a", "pass-crash")]))
            bad[0] = False; jd._run_index(now=T0)
            bad[0] = True; jd._run_index(now=T0)
        self.assertEqual(len(rows), 2, "mended and broken again, it is said again")


class SaveLock(unittest.TestCase):
    """Overlapping saves from threads of one process (2026-12-25).

    save_goals looks at the file's revision, serializes and renames, and nothing held another thread off in between: a publish
    that landed there was overwritten, with no merge and no trace. The gap is held open here on purpose, at _publish_tmp, the
    step between the check and the rename.

    Mints goals, so it uses PRIVATE synthetic sids (CLAUDE.md, 2026-08-24) and cleans their override journals in tearDown."""
    A = "c1e83f5a-2b96-4d07-b5a8-60f4d9e7a312"
    B = "f7a20d64-918e-4b3c-9c51-2e6b80d5f4a9"

    def setUp(self):
        self._saved = jd.STATE
        self.td = tempfile.TemporaryDirectory()
        jd._rebind_state(Path(self.td.name))
        for sid in (self.A, self.B):                 # loop-ok: the two sessions, three cards each
            s = jd.load_goals(sid)
            for i in range(3):                       # loop-ok
                jd.apply_plan(s, "%s:%d:seg%05d" % (sid, T0 + i, i), T0 + i, [{"do": "mint", "why": "x", "text": "Ask number %d" % (i + 1)}], [])
            jd.rollup_status(s, session_closed=False)
            jd.save_goals(sid, s)

    def tearDown(self):
        jd._rebind_state(self._saved)
        for sid in (self.A, self.B):                 # loop-ok: nothing here writes a journal; the live root must hold none in any case
            (jd._overrides_dir() / (sid + ".jsonl")).unlink(missing_ok=True)
        self.td.cleanup()

    def _disk(self, sid):
        return json.loads((jd.GOALDIR / (sid + ".json")).read_text())

    def _noted(self, sid, n, at):
        """A holder of `sid`'s store with a note of its own on card `n`, not yet saved."""
        s = jd.load_goals(sid)
        jd.record_verdict(s, s["nodes"]["%s:g%d" % (sid, n)], "unblocker", "note", at, why="note %d" % at)
        return s

    def _notes(self, sid):
        return sorted(e["ev_t"] for nd in self._disk(sid)["nodes"].values() for e in nd["log"] if e["kind"] == "note")

    def _overlap(self, first, second, wait):
        """Run `first` on a thread and hold it between its check and its rename while `second` runs on another, until that one is
        done or `wait` seconds have passed. True when the second save finished inside the first one's gap."""
        real, in_gap, done, inside, errs = jd._publish_tmp, threading.Event(), threading.Event(), [], []

        def held(dirpath, fsid):
            if dirpath == jd.GOALDIR and threading.current_thread() is t1 and not in_gap.is_set():
                in_gap.set()
                inside.append(done.wait(wait))
            return real(dirpath, fsid)

        def run(fn, then):
            try:
                fn()
            except Exception as e:                   # a thread's raise would pass unseen
                errs.append(e)
            finally:
                then.set()
        t1 = threading.Thread(target=run, args=(first, in_gap))
        t2 = threading.Thread(target=run, args=(second, done))
        with mock.patch.object(jd, "_publish_tmp", held):
            t1.start()
            self.assertTrue(in_gap.wait(20))
            t2.start()
            t1.join(20)
            t2.join(20)
        self.assertEqual((errs, t1.is_alive(), t2.is_alive()), ([], False, False))
        self.assertEqual(len(inside), 1, "premise: the first save was held in its gap")
        return inside[0]

    def test_a_save_that_lands_in_anothers_gap_waits_and_both_changes_are_there(self):
        a, b = self._noted(self.A, 1, T0 + 40), self._noted(self.A, 2, T0 + 41)
        self.assertFalse(self._overlap(lambda: jd.save_goals(self.A, a), lambda: jd.save_goals(self.A, b), .3), "the second save waited")
        self.assertEqual(self._notes(self.A), [T0 + 40, T0 + 41])
        self.assertEqual(self._disk(self.A)["rev"], b["rev"], "the later writer merged onto the earlier one's publish")
        self.assertEqual(b["rev"], a["rev"] + 1, "and no revision was used twice")

    def test_the_saves_of_two_sessions_do_not_wait_for_each_other(self):
        a, b = self._noted(self.A, 1, T0 + 40), self._noted(self.B, 1, T0 + 41)
        self.assertTrue(self._overlap(lambda: jd.save_goals(self.A, a), lambda: jd.save_goals(self.B, b), 10),
                        "the other session's save finished while this one stood in its gap")
        self.assertEqual((self._notes(self.A), self._notes(self.B)), ([T0 + 40], [T0 + 41]))

    def test_an_archiving_sweep_and_a_save_that_overlap_keep_both(self):
        """The sweep holds the archive's lock and takes the store's inside it; the save takes the store's alone."""
        for sweep_first in (True, False):            # loop-ok: both orders
            with self.subTest(sweep_first=sweep_first):
                sid, t = (self.A, T0 + 40) if sweep_first else (self.B, T0 + 41)
                b = self._noted(sid, 1, t)
                two = [lambda: jd.drop_goals_after(sid, T0 + 2), lambda: jd.save_goals(sid, b)]
                self.assertFalse(self._overlap(*(two if sweep_first else two[::-1]), .3))
                self.assertEqual((sorted(self._disk(sid)["nodes"]), self._notes(sid)), (["%s:g1" % sid, "%s:g2" % sid], [t]))
                self.assertEqual(list(jd.load_goal_archive(sid)["nodes"]), ["%s:g3" % sid], "the swept card is in the archive, once")

    def test_many_threads_saving_one_store_lose_nothing(self):
        errs, was = [], sys.getswitchinterval()

        def work(w):
            try:
                for i in range(6):                   # loop-ok
                    jd.save_goals(self.A, self._noted(self.A, 1 + w % 3, T0 + 100 + 10 * w + i))
            except Exception as e:
                errs.append(e)
        ts = [threading.Thread(target=work, args=(w,)) for w in range(6)]
        rev0 = self._disk(self.A)["rev"]
        sys.setswitchinterval(1e-5)                  # threads change over inside every save
        try:
            for t in ts:                             # loop-ok
                t.start()
            for t in ts:                             # loop-ok
                t.join(60)
        finally:
            sys.setswitchinterval(was)
        self.assertEqual(errs, [])
        self.assertEqual(self._notes(self.A), [T0 + 100 + 10 * w + i for w in range(6) for i in range(6)])
        self.assertEqual(self._disk(self.A)["rev"], rev0 + 36, "36 publishes, 36 revisions")


if __name__ == "__main__":
    unittest.main()

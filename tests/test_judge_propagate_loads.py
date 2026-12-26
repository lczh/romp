#!/usr/bin/env python3
"""run_propagate and _drain_undiscovered read each goal store at most once per pass, and the two
absent-store predicates are memoized across passes on file identity (2026-09-06). Before: every pass
loaded each recipient, loaded the sender again per ref BEFORE checking whether its tracker was already
done (it was, for every live ref), loaded every sender a third time in the sender loop, and both triage
sweeps parsed every ABSENT store to evaluate one predicate each — about 168 of 455 loads per pass on the
kernel where this was measured. Pinned here:

- one read per distinct sid per pass across the recipient scan, the per-ref done check, _ref_goal and
  the sender loop, and that read is the shared read-only view (2026-12-25): a private load_goals is
  taken only for a store a verdict lands on, whose decision is made again on that private store, and
  every later read of the pass gets it (SharedReadPrivateWrite holds the pass against the one before);
- one publish per dirty sender (rev advances by exactly one for two refs) carrying the rollup over
  every verdict it holds, the CAS discipline intact under a kernel-side write between two refs, a
  failed publish leaving the file untouched for the retry, and an absent sender's publish settled (or
  not) by _presumed_closed;
- the absent-store memo: an unchanged store is evaluated once across both sweeps and across passes; a
  changed goals file, a changed override journal and a changed archive each re-evaluate; the identity
  is taken before the read, in the sweep's own read and in run_propagate's; the key is the full path;
  entries for vanished stores are evicted; a store read that RAISES is answered None and never
  memoized, a store loaded without its unreadable override journal (`_unread`) is answered but never
  memoized, a store whose files moved under the read (a publish, or load_goals' quarantine of an
  unparseable file) is answered but never memoized under the stale identity; the one documented
  exception (same-size in-place rewrite with the mtime put back) is pinned as such.

SYNTHETIC fixtures only. Private synthetic sids: load_goals replays the per-sid override journal, and
node ids collide across test modules under the shared placeholder (CLAUDE.md, goal-store fixtures);
every test runs under its own _rebind_state root, so its journal and memo entries die with it. The
memo keeps no counters of its own: the hit, miss and write counts the tests read come from spies
World.setUp installs around _absent_store_flags, its first predicate and save_goals' temp-file write."""
import contextlib
import errno
import io
import json
import os
import random
import shutil
import tempfile
import unittest
from collections import Counter
from romp_load import load_source
from pathlib import Path
from unittest.mock import patch

HERE = os.path.dirname(os.path.realpath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin")

# Hermetic state BEFORE the loads — they resolve their state root at import time, and only
# pytest runs conftest's floor (a bare unittest or script run otherwise writes REAL state).
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()
os.environ.pop("ROMP_STATE_DIR", None)  # a live kernel's export outranks the XDG floor
load_source("romp_event_model", os.path.join(BIN, "romp-event-model"))
jd = load_source("romp_judge", os.path.join(BIN, "romp-judge"))

SENDER = "a4a4a4a4-0001-4000-8000-000000000001"   # discovered, name "web"
RECIP = "a4a4a4a4-0002-4000-8000-000000000002"    # discovered, name "api"
SENDER2 = "a4a4a4a4-0006-4000-8000-000000000006"  # a second sender, discovered on demand (name "tests")
DEAD = "a4a4a4a4-0003-4000-8000-000000000003"     # absent: no discover entry
DEAD2 = "a4a4a4a4-0004-4000-8000-000000000004"
DEAD3 = "a4a4a4a4-0005-4000-8000-000000000005"
MID = "msg-propagate-0001"
MID2 = "msg-propagate-0002"
T = 1_787_600_000


def _node(nid, text, parent=None, t=T, **kw):
    base = {"id": nid, "text": text, "parentId": parent, "nodeComplete": False,
            "blocked": False, "cleared": False, "trail": [], "t": t, "mt": t, "log": []}
    base.update(kw)
    return jd.GuardedNode(base)


def _store(sid, nodes):
    return {"rompUuid": sid, "seq": 0, "placementsV": jd.PLACEMENTS_V, "nodes": dict(nodes),
            "placements": {}, "status": {}}


def _tracker(sid, k, peer, mid, quiet=False, done=False):
    h = {"peer": peer, "msgId": mid}
    if quiet:
        h["quiet"] = True
    nd = _node("%s:t%d" % (sid, k), "delegated to a peer: step %d" % k, handoff=h)
    if done:
        jd.record_verdict({"nodes": {nd["id"]: nd}}, nd, "courier", "done", T + 1, why="done earlier")
    return nd


def _complete(sid, k, **ref):
    """A COMPLETE recipient goal carrying an origin (or links) ref back to a sender's tracker."""
    nd = _node("%s:g%d" % (sid, k), "the delegated work, step %d" % k, **ref)
    jd.record_verdict({"nodes": {nd["id"]: nd}}, nd, "closer", "done", T + 100, why="shipped step %d" % k)
    return nd


def _rev(sid):
    return int(json.loads((jd.GOALDIR / (sid + ".json")).read_text()).get("rev") or 0)


class World(unittest.TestCase):
    def setUp(self):
        self._state = jd.STATE
        self.td = tempfile.TemporaryDirectory()
        jd._rebind_state(Path(self.td.name))          # private root: journal, archive and memo all scoped
        self._disc = jd.discover
        self.sessions = [(SENDER, "/dev/null", None, "web"), (RECIP, "/dev/null", None, "api")]
        jd.discover = lambda now, window=None, forks=True: list(self.sessions)
        jd.MESSAGES.parent.mkdir(parents=True, exist_ok=True)
        jd.MESSAGES.write_text("")
        self._spy_memo()

    def tearDown(self):
        jd.discover = self._disc
        jd._rebind_state(self._state)
        self.td.cleanup()

    def _spy_memo(self):
        """The counters _io reads, from outside the memo. Seen from a wrapper around _absent_store_flags,
        a call that ran the predicates is a MISS (no entry matched the store's current identity, so the
        store was read — or taken from run_propagate's per-pass dict — and evaluated), a call that
        returned None is a miss whose load raised, and every other call was a HIT answered from the
        memo. _open_handoff_flag is the first predicate a miss evaluates and has no other caller inside
        the memo; the direct calls a few tests make land outside the wrapper's frame and are not counted.
        A WRITE is save_goals' real publish, the temp file it renames over the store (a no-op save
        returns before it). Module attributes, looked up at call time by every caller."""
        self.io = {"hits": 0, "misses": 0, "writes": 0}
        orig_flags, orig_open, orig_tmp = jd._absent_store_flags, jd._open_handoff_flag, jd._publish_tmp
        frame = {"inside": False, "evaluated": False}

        def flags(fsid, loaded=None, idents=None):
            frame["inside"], frame["evaluated"] = True, False
            try:
                out = orig_flags(fsid, loaded, idents)
            finally:
                frame["inside"] = False
            self.io["misses" if out is None or frame["evaluated"] else "hits"] += 1
            return out

        def open_flag(store):
            if frame["inside"]:
                frame["evaluated"] = True
            return orig_open(store)

        def publish_tmp(dirpath, fsid):
            if dirpath == jd.GOALDIR:
                self.io["writes"] += 1
            return orig_tmp(dirpath, fsid)
        jd._absent_store_flags, jd._open_handoff_flag, jd._publish_tmp = flags, open_flag, publish_tmp
        self.addCleanup(setattr, jd, "_absent_store_flags", orig_flags)
        self.addCleanup(setattr, jd, "_open_handoff_flag", orig_open)
        self.addCleanup(setattr, jd, "_publish_tmp", orig_tmp)

    # ── fixtures ──
    def _publish(self, sid, nodes):
        st = _store(sid, nodes)
        jd.rollup_status(st, False)
        jd.save_goals(sid, st)

    def _reply(self, frm, to, at, mid="r1"):
        with jd.MESSAGES.open("a") as f:
            f.write(json.dumps({"t": at, "ev": "sent", "id": mid, "from_id": frm, "to_id": to,
                                "kind": "coordinate", "body": "done; nothing else owed"}) + "\n")

    def _counting(self, fn):
        """Run fn with every store read counted per sid, a shared view (load_goals_shared) or a private store
        (load_goals); `self.private` counts the private ones alone and the returned map keeps those objects. The
        load_goals a shared read makes for an absent file is part of that read. Restore after."""
        counts, objs, orig, orig_shared, inside = Counter(), {}, jd.load_goals, jd.load_goals_shared, []
        self.private = Counter()

        def spy(fsid):
            st = orig(fsid)
            if not inside:
                counts[fsid] += 1
                self.private[fsid] += 1
                objs.setdefault(fsid, []).append(st)
            return st

        def spy_shared(fsid):
            counts[fsid] += 1
            inside.append(fsid)
            try:
                return orig_shared(fsid)
            finally:
                inside.pop()
        jd.load_goals, jd.load_goals_shared = spy, spy_shared
        try:
            out = fn()
        finally:
            jd.load_goals, jd.load_goals_shared = orig, orig_shared
        return out, counts, objs

    def _io(self):
        """(absent-memo hits, misses, store writes) so far in this test, from _spy_memo's spies."""
        return self.io["hits"], self.io["misses"], self.io["writes"]

    def _sids(self, *extra):
        return {f for f, _p, _a, _n in self.sessions} | set(extra)


class LoadOncePerPass(World):
    """The per-pass dict: one load per distinct sid across every site of run_propagate."""

    def test_a_done_ref_costs_the_sender_no_second_load(self):
        # THE COMMON LIVE SHAPE: every ref already done. The done check reads the shared object, so
        # the sender is loaded once whichever order discover lists them in — even when the ref check
        # runs BEFORE the sender's own recipient turn (discover order recipient-first).
        self._publish(SENDER, {t["id"]: t for t in [_tracker(SENDER, 1, RECIP, MID, done=True)]})
        g5 = _complete(RECIP, 5, origin={"peer": SENDER, "goalId": SENDER + ":t1", "msgId": MID})
        self._publish(RECIP, {g5["id"]: g5})
        for order in ((RECIP, SENDER), (SENDER, RECIP)):
            self.sessions = [(s, "/dev/null", None, n) for s, n in zip(order, ("api", "web"))]
            n, counts, _o = self._counting(lambda: jd.run_propagate(now=T + 900))
            self.assertEqual(n, 0, "already done: idempotent")
            self.assertEqual(dict(counts), {SENDER: 1, RECIP: 1},
                             "one read per sid, discover order %r: the per-ref check took no read" % (order,))
            self.assertEqual(dict(self.private), {}, "nothing to write: no private store loaded")

    def test_one_view_serves_the_recipient_scan_and_the_sender_loop_and_one_private_store_the_write(self):
        # SENDER is scanned as a recipient (it is discovered) and then walked as a sender whose quiet
        # tracker has a reply: one private load, and the object the sender loop mutates is that one.
        self._publish(SENDER, {t["id"]: t for t in [_tracker(SENDER, 1, RECIP, MID, quiet=True)]})
        self._publish(RECIP, {})
        self._reply(RECIP, SENDER, T + 500)
        rolled, orig_roll = [], jd.rollup_status

        def spy_roll(store, closed, now=None):
            rolled.append(store)
            return orig_roll(store, closed, now=now)
        jd.rollup_status = spy_roll
        try:
            n, counts, objs = self._counting(lambda: jd.run_propagate(now=T + 900))
        finally:
            jd.rollup_status = orig_roll
        self.assertEqual(n, 1)
        self.assertEqual((counts[SENDER], self.private[SENDER]), (2, 1),
                         "one view for the scan and the sender loop's look, one private store for its write")
        self.assertEqual(len(rolled), 1)
        self.assertIs(rolled[0], objs[SENDER][0], "the sender loop rolled up the private store")
        self.assertTrue(jd.load_goals(SENDER)["nodes"][SENDER + ":t1"]["nodeComplete"])

    def test_two_dirty_refs_to_one_sender_publish_once(self):
        self._publish(SENDER, {t["id"]: t for t in (_tracker(SENDER, 1, RECIP, MID),
                                                    _tracker(SENDER, 2, RECIP, MID2))})
        g5 = _complete(RECIP, 5, origin={"peer": SENDER, "goalId": SENDER + ":t1", "msgId": MID})
        g6 = _complete(RECIP, 6, links=[{"peer": SENDER, "goalId": SENDER + ":t2", "msgId": MID2}])
        self._publish(RECIP, {g5["id"]: g5, g6["id"]: g6})
        r0, (_h, _m, w0) = _rev(SENDER), self._io()
        n, counts, _o = self._counting(lambda: jd.run_propagate(now=T + 900))
        self.assertEqual(n, 2)
        # one read per FILE VERSION and use: the scan's view, the private store both verdicts land on, and
        # after its publish the sender loop's view of the new version — a saved object is never kept.
        # Only a pass that completed something pays this; an idle pass reads each sid once.
        self.assertEqual((counts[SENDER], self.private[SENDER]), (3, 1))
        self.assertEqual(_rev(SENDER), r0 + 1, "two verdicts, one publish")
        self.assertEqual(self._io()[2], w0 + 1, "exactly one write")
        got = jd.load_goals(SENDER)
        snd = got["nodes"]
        self.assertTrue(snd[SENDER + ":t1"]["nodeComplete"] and snd[SENDER + ":t2"]["nodeComplete"])
        # the one publish carried the rollup over BOTH verdicts: the saved status is exactly what a
        # fresh rollup of the saved store derives (a rollup run only after the first ref would have
        # published t2 still working)
        saved = dict(got["status"])
        self.assertEqual(saved, {SENDER + ":t1": "completed", SENDER + ":t2": "completed"})
        jd.rollup_status(got, False)
        self.assertEqual(got["status"], saved)

    def test_two_refs_to_one_tracker_record_one_done_event(self):
        # The second ref reads the flag record_verdict materialized on the shared object: no
        # duplicate diary row, no second publish.
        self._publish(SENDER, {t["id"]: t for t in [_tracker(SENDER, 1, RECIP, MID)]})
        g5 = _complete(RECIP, 5, origin={"peer": SENDER, "goalId": SENDER + ":t1", "msgId": MID})
        g6 = _complete(RECIP, 6, links=[{"peer": SENDER, "goalId": SENDER + ":t1", "msgId": MID}])
        self._publish(RECIP, {g5["id"]: g5, g6["id"]: g6})
        r0 = _rev(SENDER)
        self.assertEqual(jd.run_propagate(now=T + 900), 1)
        self.assertEqual(_rev(SENDER), r0 + 1)
        log = jd.load_goals(SENDER)["nodes"][SENDER + ":t1"]["log"]
        self.assertEqual([e["kind"] for e in log if e.get("src") == "courier"], ["done"])

    def _two_senders_one_recipient(self):
        """SENDER and SENDER2 each delegated one step to RECIP, which completed both; RECIP's g5 (SENDER's ref)
        is reached before g6 (SENDER2's) in the recipient loop. Returns the two senders' revisions."""
        self.sessions.append((SENDER2, "/dev/null", None, "tests"))
        self._publish(SENDER, {t["id"]: t for t in [_tracker(SENDER, 1, RECIP, MID)]})
        self._publish(SENDER2, {t["id"]: t for t in [_tracker(SENDER2, 1, RECIP, MID2)]})
        g5 = _complete(RECIP, 5, origin={"peer": SENDER, "goalId": SENDER + ":t1", "msgId": MID})
        g6 = _complete(RECIP, 6, origin={"peer": SENDER2, "goalId": SENDER2 + ":t1", "msgId": MID2})
        self._publish(RECIP, {g5["id"]: g5, g6["id"]: g6})
        return _rev(SENDER), _rev(SENDER2)

    def test_a_raise_mid_loop_publishes_the_verdicts_already_reached_and_re_raises(self):
        # The deferred single publish must not turn one ref's trip into the loss of every verdict the pass
        # recorded before it (review find, 2026-09-08; the per-ref save it replaced had persisted each as it
        # was reached): the senders reached before the raise are published, the error is re-raised, and the
        # sender whose ref raised (its object half-applied) is left for the next pass to re-derive.
        r1, r2 = self._two_senders_one_recipient()
        orig = jd._presumed_closed

        def tripping(sid, now):
            if sid == SENDER2:
                raise RuntimeError("synthetic: the second sender's rollup input trips")
            return orig(sid, now)
        jd._presumed_closed = tripping
        try:
            with self.assertRaises(RuntimeError):
                jd.run_propagate(now=T + 900)
        finally:
            jd._presumed_closed = orig
        self.assertEqual(_rev(SENDER), r1 + 1, "the verdict reached before the raise is on disk")
        self.assertTrue(jd.load_goals(SENDER)["nodes"][SENDER + ":t1"]["nodeComplete"])
        self.assertEqual(_rev(SENDER2), r2, "the sender whose ref raised is not published: half-applied is no verdict")
        self.assertFalse(jd.load_goals(SENDER2)["nodes"][SENDER2 + ":t1"]["nodeComplete"])
        self.assertEqual(jd.run_propagate(now=T + 901), 1, "the next pass re-derives the one left, and only it")
        self.assertEqual((_rev(SENDER), _rev(SENDER2)), (r1 + 1, r2 + 1))

    def test_one_senders_failed_publish_does_not_stop_the_other_senders(self):
        # Every dirty sender is published whatever happened to the one before it; the first failed publish is
        # the pass's error, raised once the rest are out (review find, 2026-09-08).
        r1, r2 = self._two_senders_one_recipient()
        orig_save = jd.save_goals

        def failing(fsid, store):
            if fsid == SENDER:
                raise RuntimeError("disk full")
            return orig_save(fsid, store)
        jd.save_goals = failing
        try:
            with self.assertRaises(RuntimeError):
                jd.run_propagate(now=T + 900)
        finally:
            jd.save_goals = orig_save
        self.assertEqual(_rev(SENDER), r1, "the failed publish left its file untouched")
        self.assertEqual(_rev(SENDER2), r2 + 1, "the other sender's publish still landed")
        self.assertTrue(jd.load_goals(SENDER2)["nodes"][SENDER2 + ":t1"]["nodeComplete"])

    def test_a_kernel_side_write_between_two_refs_survives_the_single_publish(self):
        # The CAS discipline under the deferred publish: the nudge tick blocks a third node and
        # publishes between the two refs' verdicts; the pass's one save rebases (union of logs),
        # the two publishes carry distinct revisions, and the saved object carried a fresh base.
        self._publish(SENDER, {t["id"]: t for t in (_tracker(SENDER, 1, RECIP, MID),
                                                    _tracker(SENDER, 2, RECIP, MID2),
                                                    _node(SENDER + ":g3", "an unrelated open ask"))})
        g5 = _complete(RECIP, 5, origin={"peer": SENDER, "goalId": SENDER + ":t1", "msgId": MID})
        g6 = _complete(RECIP, 6, links=[{"peer": SENDER, "goalId": SENDER + ":t2", "msgId": MID2}])
        self._publish(RECIP, {g5["id"]: g5, g6["id"]: g6})
        saves, orig_save, orig_mark, fired = [], jd.save_goals, jd._mark_node_done, []

        def spy_save(fsid, store):
            had_base = "_baseRev" in store
            orig_save(fsid, store)
            saves.append((fsid, had_base, _rev(fsid)))

        def kernel_write_then_mark(store, nid, why, t, src="planner"):
            if not fired:                                # between the first and the second ref
                fired.append(1)
                k = jd.load_goals(SENDER)
                jd.append_block(SENDER, SENDER + ":g3", "nudge", "owed a decision", T + 600)
                jd.record_verdict(k, k["nodes"][SENDER + ":g3"], "nudge", "block", T + 600, why="owed a decision")
                jd.rollup_status(k, False)
                jd.save_goals(SENDER, k)
            return orig_mark(store, nid, why, t, src=src)
        jd.save_goals, jd._mark_node_done = spy_save, kernel_write_then_mark
        try:
            n = jd.run_propagate(now=T + 900)
        finally:
            jd.save_goals, jd._mark_node_done = orig_save, orig_mark
        self.assertEqual(n, 2)
        self.assertEqual([s[0] for s in saves], [SENDER, SENDER], "the kernel's publish, then the pass's one")
        self.assertTrue(all(s[1] for s in saves), "both saved objects carried a CAS base")
        self.assertEqual(saves[1][2], saves[0][2] + 1, "no two publishes share a revision")
        nodes = jd.load_goals(SENDER)["nodes"]
        self.assertTrue(nodes[SENDER + ":t1"]["nodeComplete"] and nodes[SENDER + ":t2"]["nodeComplete"])
        self.assertTrue(nodes[SENDER + ":g3"]["blocked"], "the kernel-side block survived the pass's publish")

    def test_a_failed_publish_drops_the_object_and_the_next_pass_retries_from_a_fresh_load(self):
        # An ABSENT sender with a quiet tracker whose reply has arrived: the sweep memoizes the
        # store's flags from the unmutated read, the sender loop marks the tracker done, and the
        # publish raises. Pinned: the memo describes the FILE, not the failed object (still "open
        # tracker", and a hit, since the file never changed), and the retry publishes once. That a
        # saved object leaves `loaded` is pinned by test_two_dirty_refs_to_one_sender_publish_once
        # (the sender loop's fresh load after the recipient loop's publish); a new pass starts with
        # an empty dict either way, so the failed publish's pop is not observable from here.
        self._publish(DEAD, {t["id"]: t for t in [_tracker(DEAD, 1, RECIP, MID, quiet=True)]})
        self._reply(RECIP, DEAD, T + 500)
        r0, orig_save = _rev(DEAD), jd.save_goals

        def failing(fsid, store):
            if fsid == DEAD:
                raise RuntimeError("disk full")
            return orig_save(fsid, store)
        jd.save_goals = failing
        try:
            with self.assertRaises(RuntimeError):
                jd.run_propagate(now=T + 900)
        finally:
            jd.save_goals = orig_save
        self.assertEqual(_rev(DEAD), r0, "nothing published")
        self.assertFalse(jd.load_goals(DEAD)["nodes"][DEAD + ":t1"]["nodeComplete"])
        h0, m0, _w = self._io()
        self.assertEqual(jd._absent_store_flags(DEAD), (True, False), "the memo describes the FILE, not the failed object")
        self.assertEqual(self._io()[:2], (h0 + 1, m0), "and it is a hit: the file never changed")
        n, counts, objs = self._counting(lambda: jd.run_propagate(now=T + 900))
        self.assertEqual(n, 1)
        self.assertEqual((counts[DEAD], self.private[DEAD]), (2, 1),
                         "the sender loop's look and its private store; the sweep answered from the memo")
        self.assertEqual(_rev(DEAD), r0 + 1)
        self.assertTrue(jd.load_goals(DEAD)["nodes"][DEAD + ":t1"]["nodeComplete"])
        n, counts, _o = self._counting(lambda: jd.run_propagate(now=T + 901))
        self.assertEqual((n, counts[DEAD]), (0, 1), "identity moved: one miss, and no sender-loop load")

    def test_an_absent_senders_single_publish_carries_the_settled_rollup(self):
        # The deferred publish carries the rollup the sender loop ran with _presumed_closed. With the
        # tracker as the store's focus (lastNode), only a closed session settles it. Nothing knows the
        # sid and no remote-sids mirror exists: closedness cannot be determined, so the saved status
        # stays working (done, confirming). Once the bus has spoken (an empty mirror: no live session
        # anywhere answers to the sid), the same shape saves completed.
        def _focused_tracker(sid, mid):
            t1 = _tracker(sid, 1, RECIP, mid, quiet=True)
            st = _store(sid, {t1["id"]: t1})
            st["lastNode"] = t1["id"]
            jd.rollup_status(st, False)
            jd.save_goals(sid, st)
            self._reply(RECIP, sid, T + 500, mid="reply-" + mid)
        _focused_tracker(DEAD2, MID2)
        self.assertEqual(jd.run_propagate(now=T + 900), 1)
        got = jd.load_goals(DEAD2)
        self.assertTrue(got["nodes"][DEAD2 + ":t1"]["nodeComplete"])
        self.assertEqual(got["status"][DEAD2 + ":t1"], "working", "no mirror: not determinable, not settled")
        self.assertIn(DEAD2 + ":t1", got.get("confirming") or [])
        _focused_tracker(DEAD, MID)
        (jd.STATE / "remote-sids").write_text("")
        self.assertEqual(jd.run_propagate(now=T + 901), 1)
        got = jd.load_goals(DEAD)
        self.assertTrue(got["nodes"][DEAD + ":t1"]["nodeComplete"])
        self.assertEqual(got["status"][DEAD + ":t1"], "completed", "the bus knows no such live session: settled")
        self.assertNotIn(DEAD + ":t1", got.get("confirming") or [])


    def test_a_dismissed_recipients_lookup_reuses_the_passes_store_and_archive_reads(self):
        # The sender loop's dismissed-recipient lookup (_ref_goal) reads the recipient's store and archive
        # through the pass's own dicts: the recipient scan already read both, so the lookup costs no load.
        self._publish(SENDER, {t["id"]: t for t in [_tracker(SENDER, 1, RECIP, MID)]})   # linked, not quiet
        rn = {"id": RECIP + ":g5", "text": "Verify the staged refs", "parentId": None, "nodeComplete": False,
              "blocked": False, "cleared": True, "trail": [], "t": T, "mt": T, "log": [],
              "origin": {"peer": SENDER, "goalId": SENDER + ":t1", "msgId": MID}}
        jd.save_goals(RECIP, _store(RECIP, {rn["id"]: rn}))     # the dismissed shape: cleared, not complete; a
        #                                                          plain dict (GuardedNode refuses `cleared`), no rollup
        self._reply(RECIP, SENDER, T + 500)
        arch, orig_arch = Counter(), jd.load_goal_archive

        def arch_spy(fsid):
            arch[fsid] += 1
            return orig_arch(fsid)
        jd.load_goal_archive = arch_spy
        try:
            n, counts, _o = self._counting(lambda: jd.run_propagate(now=T + 900))
        finally:
            jd.load_goal_archive = orig_arch
        self.assertEqual(n, 1)
        self.assertTrue(jd.load_goals(SENDER)["nodes"][SENDER + ":t1"]["nodeComplete"],
                        "the dismissed recipient's reply ended the tracker")
        self.assertEqual(dict(counts), {SENDER: 2, RECIP: 1}, "the lookup reused the recipient scan's store read")
        self.assertEqual(dict(self.private), {SENDER: 1}, "the one private store is the tracker's")
        self.assertEqual(dict(arch), {SENDER: 1, RECIP: 1}, "...and its archive read")

    def test_a_recipient_node_the_sender_loop_completes_still_reads_as_dismissed_to_a_later_sender(self):
        # _ref_goal's map is a SNAPSHOT (shallow copies of the recipient's nodes at first use), not a live
        # view of the shared object the sender loop mutates. A synthetic shape isolates it: api's node g1 is
        # both a dismissed recipient goal for tests' tracker AND a quiet tracker of its own onto a third
        # peer. web's sender turn builds the map (g1 dismissed), api's turn completes g1 on the shared
        # object, tests' turn must still read the dismissal, or its tracker never ends.
        self.sessions = [(SENDER, "/dev/null", None, "web"), (RECIP, "/dev/null", None, "api"),
                         (DEAD2, "/dev/null", None, "tests")]
        self._publish(SENDER, {t["id"]: t for t in [_tracker(SENDER, 1, RECIP, MID)]})
        g1 = {"id": RECIP + ":g1", "text": "the delegated work", "parentId": None, "nodeComplete": False,
              "blocked": False, "cleared": True, "trail": [], "t": T, "mt": T, "log": [],
              "origin": {"peer": DEAD2, "goalId": DEAD2 + ":t1", "msgId": MID2},
              "handoff": {"peer": DEAD3, "msgId": "msg-propagate-0003", "quiet": True}}
        jd.save_goals(RECIP, _store(RECIP, {g1["id"]: g1}))
        self._publish(DEAD2, {t["id"]: t for t in [_tracker(DEAD2, 1, RECIP, MID2)]})
        self._reply(DEAD3, RECIP, T + 500, mid="r-onward")
        self._reply(RECIP, DEAD2, T + 500, mid="r-back")
        n = jd.run_propagate(now=T + 900)
        self.assertTrue(jd.load_goals(RECIP)["nodes"][RECIP + ":g1"]["nodeComplete"], "api's onward handoff ended")
        t1 = jd.load_goals(DEAD2)["nodes"][DEAD2 + ":t1"]
        self.assertTrue(t1["nodeComplete"], "tests' tracker ended on the reply: the map still said dismissed")
        self.assertIn("dismissed", t1.get("doneWhy") or "")
        self.assertEqual(n, 2)
        self.assertFalse(jd.load_goals(SENDER)["nodes"][SENDER + ":t1"]["nodeComplete"],
                         "web's live linked recipient (no node joins MID) still defers to the back-link")

    def test_a_back_link_completion_on_an_absent_sender_is_settled_when_the_bus_knows_no_such_session(self):
        # The recipient loop's per-ref rollup runs with _presumed_closed (once per sender per pass): a dead
        # sender's back-link completion is SETTLED once the bus knows no live session by that sid, and left
        # confirming while closedness cannot be determined. The tracker is the store's focus (lastNode), so
        # only a closed session settles it.
        def _focused(sid, k, mid):
            t = _tracker(sid, k, RECIP, mid)
            st = jd.load_goals(sid) if (jd.GOALDIR / (sid + ".json")).exists() else _store(sid, {})
            st["nodes"][t["id"]] = t
            st["lastNode"] = t["id"]
            jd.rollup_status(st, False)
            jd.save_goals(sid, st)
        _focused(DEAD, 1, MID)
        _focused(DEAD2, 1, MID2)
        g5 = _complete(RECIP, 5, origin={"peer": DEAD, "goalId": DEAD + ":t1", "msgId": MID})
        g6 = _complete(RECIP, 6, origin={"peer": DEAD2, "goalId": DEAD2 + ":t1", "msgId": MID2})
        self._publish(RECIP, {g5["id"]: g5, g6["id"]: g6})
        self.assertEqual(jd.run_propagate(now=T + 900), 2)
        for sid in (DEAD, DEAD2):
            got = jd.load_goals(sid)
            self.assertTrue(got["nodes"][sid + ":t1"]["nodeComplete"])
            self.assertEqual(got["status"][sid + ":t1"], "working", "no mirror: not determinable, not settled")
            self.assertIn(sid + ":t1", got.get("confirming") or [])
        (jd.STATE / "remote-sids").write_text("")          # the bus has spoken: no live session anywhere by the sid
        mid7 = "msg-propagate-0007"
        _focused(DEAD, 2, mid7)
        g7 = _complete(RECIP, 7, origin={"peer": DEAD, "goalId": DEAD + ":t2", "msgId": mid7})
        st = jd.load_goals(RECIP)
        st["nodes"][g7["id"]] = g7
        jd.rollup_status(st, False)
        jd.save_goals(RECIP, st)
        self.assertEqual(jd.run_propagate(now=T + 901), 1)
        got = jd.load_goals(DEAD)
        self.assertTrue(got["nodes"][DEAD + ":t2"]["nodeComplete"])
        self.assertEqual(got["status"][DEAD + ":t2"], "completed", "rolled up with the settled closedness")
        self.assertNotIn(DEAD + ":t2", got.get("confirming") or [])


class AbsentStoreMemo(World):
    """_absent_store_flags: exact per file version, shared by both sweeps, evicted with the store."""

    def setUp(self):
        super().setUp()
        self._distill = jd._distill_session
        self.visits = []
        jd._distill_session = lambda sid, path, now: (self.visits.append(sid), 0)[1]   # owed stays owed

    def tearDown(self):
        jd._distill_session = self._distill
        super().tearDown()

    def _plain(self, sid):
        self._publish(sid, {sid + ":g1": _node(sid + ":g1", "ordinary open work")})

    def _owed(self, sid):
        g = _node(sid + ":g1", "an old finished ask")
        jd.record_verdict({"nodes": {g["id"]: g}}, g, "closer", "done", T + 100, why="finished long ago")
        self._publish(sid, {g["id"]: g})              # completed top, summary None → owes a distill

    def _pass(self, now):
        return self._counting(lambda: (jd.run_propagate(now=now),
                                       jd._drain_undiscovered(now, self._sids())))

    def test_an_unchanged_store_is_evaluated_once_across_both_sweeps_and_passes(self):
        self._plain(DEAD)
        self._publish(DEAD2, {t["id"]: t for t in [_tracker(DEAD2, 1, RECIP, MID, quiet=True)]})
        self._owed(DEAD3)
        h0, m0, _w = self._io()
        _r, counts, _o = self._pass(T + 900)
        self.assertEqual({s: counts[s] for s in (DEAD, DEAD2, DEAD3)}, {DEAD: 1, DEAD2: 1, DEAD3: 1},
                         "each absent store parsed once: the sweep's read serves the sender loop and the drain")
        self.assertEqual(self._io()[:2], (h0 + 3, m0 + 3), "three misses (propagate), three hits (the drain)")
        self.assertEqual(self.visits, [DEAD3])
        _r, counts, _o = self._pass(T + 901)
        self.assertEqual({s: counts[s] for s in (DEAD, DEAD2, DEAD3)}, {DEAD: 0, DEAD2: 1, DEAD3: 0},
                         "unchanged: no read but the open tracker's sender-loop look")
        self.assertEqual(dict(self.private), {}, "...and that one is the shared view")
        self.assertEqual(self._io()[:2], (h0 + 9, m0 + 3), "six hits, no miss")
        self.assertEqual(self.visits, [DEAD3, DEAD3], "the drain still finds the owed store, from the memo")

    def test_a_changed_goals_file_journal_or_archive_each_re_evaluate(self):
        self._publish(DEAD2, {t["id"]: t for t in [_tracker(DEAD2, 1, RECIP, MID, quiet=True)]})
        k0 = jd._store_identity(DEAD2)
        self.assertEqual(jd._absent_store_flags(DEAD2), (True, False))
        h, m, _w = self._io()
        self.assertEqual(jd._absent_store_flags(DEAD2), (True, False))
        self.assertEqual(self._io()[:2], (h + 1, m), "unchanged triple: a hit")
        # (1) the JOURNAL alone: a user resolve journaled with no store save — load_goals replays it,
        # so the tracker is complete on the next load and the memo must say so
        jd.append_override(DEAD2, DEAD2 + ":t1", "resolve", T + 200)
        k1 = jd._store_identity(DEAD2)
        self.assertNotEqual(k1, k0)
        self.assertEqual(k1[1], k0[1], "the goals file itself did not move")
        self.assertEqual(jd._absent_store_flags(DEAD2), (False, True),
                         "the journaled resolve closed the tracker; a completed top with no summary owes a distill")
        self.assertEqual(self._io()[:2], (h + 1, m + 1))
        # (2) the GOALS FILE: a publish that opens a second tracker
        st = jd.load_goals(DEAD2)
        st["nodes"][DEAD2 + ":t2"] = _tracker(DEAD2, 2, RECIP, MID2, quiet=True)
        jd.rollup_status(st, False)
        jd.save_goals(DEAD2, st)
        k2 = jd._store_identity(DEAD2)
        self.assertNotEqual(k2[1], k1[1])
        self.assertEqual(jd._absent_store_flags(DEAD2), (True, True))
        self.assertEqual(self._io()[:2], (h + 1, m + 2))
        # (3) the ARCHIVE: a cleared subtree parked beside the store
        jd.save_goal_archive(DEAD2, {"rompUuid": DEAD2, "nodes": {}, "status": {}})
        k3 = jd._store_identity(DEAD2)
        self.assertIsNone(k2[3])
        self.assertIsNotNone(k3[3])
        self.assertEqual(jd._absent_store_flags(DEAD2), (True, True))
        self.assertEqual(self._io()[:2], (h + 1, m + 3), "a new archive file is a miss")
        self.assertEqual(jd._absent_store_flags(DEAD2), (True, True))
        self.assertEqual(self._io()[:2], (h + 2, m + 3), "and the unchanged triple hits again")

    def test_the_identity_is_taken_before_the_read(self):
        # A publish landing between the identity stat and the load would pair the OLD identity with the
        # NEW content; the identity is re-taken after the read, so nothing is memoized under the stale
        # key and the next call reads again: one extra miss, never a stale hit.
        self._plain(DEAD2)
        orig = jd.load_goals
        fired = []

        def publish_then_load(fsid):
            if fsid == DEAD2 and not fired:
                fired.append(1)
                st = orig(DEAD2)
                st["nodes"][DEAD2 + ":t1"] = _tracker(DEAD2, 1, RECIP, MID, quiet=True)
                jd.rollup_status(st, False)
                jd.save_goals(DEAD2, st)
            return orig(fsid)
        jd.load_goals = publish_then_load
        try:
            self.assertEqual(jd._absent_store_flags(DEAD2), (True, False), "the read saw the new content")
        finally:
            jd.load_goals = orig
        self.assertNotIn(str(jd.GOALDIR / (DEAD2 + ".json")), jd._ABSENT_FLAGS,
                         "the identity moved under the read: nothing memoized under the stale key")
        h, m, _w = self._io()
        self.assertEqual(jd._absent_store_flags(DEAD2), (True, False))
        self.assertEqual(self._io()[:2], (h, m + 1), "read again under the new identity, and memoized")
        self.assertEqual(jd._absent_store_flags(DEAD2), (True, False))
        self.assertEqual(self._io()[:2], (h + 1, m + 1))

    def test_run_propagates_own_read_takes_the_identity_before_the_read_too(self):
        # The recipient loop's _get reads an absent sender (a complete recipient goal refs a tracker
        # of its that is already done) and leaves the object for the sweep, which memoizes it under
        # the identity _get took, after checking the identity still stands. A publish landing between
        # _get's stat and its read is caught by that check: nothing memoized, one extra miss next pass;
        # a stat taken only AFTER the read would memoize the post-publish identity against pre-publish
        # flags and serve it as a hit.
        self._publish(DEAD, {t["id"]: t for t in [_tracker(DEAD, 1, RECIP, MID, done=True)]})
        g5 = _complete(RECIP, 5, origin={"peer": DEAD, "goalId": DEAD + ":t1", "msgId": MID})
        self._publish(RECIP, {g5["id"]: g5})
        p, k0 = str(jd.GOALDIR / (DEAD + ".json")), jd._store_identity(DEAD)
        orig, fired = jd.load_goals_shared, []

        def publish_under_the_read(fsid):
            st = orig(fsid)                             # the pre-publish content
            if fsid == DEAD and not fired:
                fired.append(1)
                new = jd.load_goals(DEAD)
                new["nodes"][DEAD + ":t2"] = _tracker(DEAD, 2, RECIP, MID2, quiet=True)
                jd.rollup_status(new, False)
                jd.save_goals(DEAD, new)                # the identity moves while the read is in flight
            return st
        jd.load_goals_shared = publish_under_the_read
        try:
            self.assertEqual(jd.run_propagate(now=T + 900), 0, "the ref's tracker was already done")
        finally:
            jd.load_goals_shared = orig
        self.assertEqual(fired, [1], "_get, not the sweep, performed the read")
        k1 = jd._store_identity(DEAD)
        self.assertNotEqual(k1, k0)
        self.assertNotIn(p, jd._ABSENT_FLAGS,
                         "the identity taken BEFORE the read no longer stands after it: nothing memoized")
        h, m, _w = self._io()
        n, counts, _o = self._counting(lambda: jd.run_propagate(now=T + 901))
        self.assertEqual((n, counts[DEAD]), (0, 1))
        self.assertEqual(self._io()[:2], (h, m + 1), "read again under the new identity; never a stale hit")
        self.assertEqual(jd._ABSENT_FLAGS[p], (k1, (True, True)), "re-evaluated on the published content")

    def test_a_dead_sender_that_gains_a_tracker_is_swept_the_next_pass(self):
        self._plain(DEAD)
        jd.run_propagate(now=T + 900)
        self.assertEqual(jd._absent_store_flags(DEAD), (False, False))
        # the courier's ext: planting shape: a write to the dead store opens a tracker (identity moves)
        st = jd.load_goals(DEAD)
        st["nodes"][DEAD + ":t1"] = _tracker(DEAD, 1, RECIP, MID, quiet=True)
        jd.rollup_status(st, False)
        jd.save_goals(DEAD, st)
        self._reply(RECIP, DEAD, T + 500)
        h, m, _w = self._io()
        n, counts, _o = self._counting(lambda: jd.run_propagate(now=T + 901))
        self.assertEqual(n, 1, "swept and completed the next pass")
        self.assertEqual(counts[DEAD], 1, "the miss's read served the sender loop")
        self.assertEqual(self._io()[:2], (h, m + 1))
        self.assertTrue(jd.load_goals(DEAD)["nodes"][DEAD + ":t1"]["nodeComplete"])
        n, counts, _o = self._counting(lambda: jd.run_propagate(now=T + 902))
        self.assertEqual((n, counts[DEAD]), (0, 1), "the publish moved the identity: one re-evaluation")
        self.assertEqual(jd._absent_store_flags(DEAD), (False, True),
                         "no open tracker; the completed top now owes the drain a distill")

    def test_the_drain_re_evaluates_only_changed_absent_stores(self):
        for sid in (DEAD, DEAD2, DEAD3):
            self._plain(sid)
        jd._drain_undiscovered(T + 900, self._sids())
        st = jd.load_goals(DEAD2)
        st["nodes"][DEAD2 + ":g2"] = _node(DEAD2 + ":g2", "more open work")
        jd.rollup_status(st, False)
        jd.save_goals(DEAD2, st)
        h, m, _w = self._io()
        _r, counts, _o = self._counting(lambda: jd._drain_undiscovered(T + 901, self._sids()))
        self.assertEqual({s: counts[s] for s in (DEAD, DEAD2, DEAD3)}, {DEAD: 0, DEAD2: 1, DEAD3: 0})
        self.assertEqual(self._io()[:2], (h + 2, m + 1))
        self.assertEqual(self.visits, [])

    def test_the_drain_distills_a_stuck_store_found_by_the_shared_sweep(self):
        jd._distill_session = self._distill                  # the real distiller: transcript-less settle
        self._owed(DEAD3)
        self.sessions = []
        h, m, _w = self._io()
        _n, counts, _o = self._counting(lambda: (jd.run_propagate(now=T + 900), jd.run_distill(now=T + 900)))
        self.assertEqual(self._io()[:2], (h + 1, m + 1), "propagate's miss, the drain's hit")
        nd = jd.load_goals(DEAD3)["nodes"][DEAD3 + ":g1"]
        self.assertEqual(nd.get("summary"), "", "no transcript anywhere: the sentinel ends the spinner")
        _n, counts, _o = self._counting(lambda: jd.run_distill(now=T + 901))
        self.assertEqual(counts[DEAD3], 1, "the settle moved the identity: one re-evaluation")
        self.assertEqual(jd._absent_store_flags(DEAD3), (False, False), "self-retired")

    def test_a_vanished_store_is_evicted_and_the_key_is_the_full_path(self):
        self._plain(DEAD)
        self._plain(DEAD2)
        jd._drain_undiscovered(T + 900, self._sids())
        p_dead = str(jd.GOALDIR / (DEAD + ".json"))
        self.assertIn(p_dead, jd._ABSENT_FLAGS)
        (jd.GOALDIR / (DEAD + ".json")).unlink()
        jd._drain_undiscovered(T + 901, self._sids())
        self.assertNotIn(p_dead, jd._ABSENT_FLAGS, "gone from the glob: evicted at the next sweep")
        self.assertIn(str(jd.GOALDIR / (DEAD2 + ".json")), jd._ABSENT_FLAGS)
        # a bare GOALDIR reassignment (no _rebind_state): the same file bytes under another root,
        # mtime preserved, never hit the old root's entry, and the old entry is evicted by the sweep
        other = Path(self.td.name) / "other"
        (other / "goals").mkdir(parents=True)
        shutil.copy2(jd.GOALDIR / (DEAD2 + ".json"), other / "goals" / (DEAD2 + ".json"))
        saved = jd.GOALDIR, jd.GOALARCHDIR
        jd.GOALDIR, jd.GOALARCHDIR = other / "goals", other / "goals-archive"
        try:
            h, m, _w = self._io()
            self.assertEqual(jd._absent_store_flags(DEAD2), (False, False))
            self.assertEqual(self._io()[:2], (h, m + 1), "a different path is a different key")
            self.assertEqual(jd._store_identity(DEAD2)[0], str(other / "goals" / (DEAD2 + ".json")))
            jd._drain_undiscovered(T + 902, self._sids())
            self.assertEqual(set(jd._ABSENT_FLAGS), {str(other / "goals" / (DEAD2 + ".json"))},
                             "the old root's entries are gone from the new root's glob")
        finally:
            jd.GOALDIR, jd.GOALARCHDIR = saved

    # Each component of the identity is load-bearing on its own: the tests above change two at once
    # (a publish is a new inode AND a new mtime, usually a new size), so a key missing one component
    # still passes them. One test per component, isolating it with an in-place rewrite or os.utime,
    # which no romp writer does.
    def test_a_size_only_change_is_a_miss(self):
        self._plain(DEAD2)
        self.assertEqual(jd._absent_store_flags(DEAD2), (False, False))
        p = jd.GOALDIR / (DEAD2 + ".json")
        k0, st0 = jd._store_identity(DEAD2), os.stat(p)
        t1 = _tracker(DEAD2, 1, RECIP, MID, quiet=True)
        with open(p, "r+b") as f:                        # in place: the same inode
            f.truncate()
            f.write(json.dumps(_store(DEAD2, {t1["id"]: t1})).encode())
        os.utime(p, ns=(st0.st_atime_ns, st0.st_mtime_ns))
        st1 = os.stat(p)
        self.assertEqual((st1.st_ino, st1.st_mtime_ns), (st0.st_ino, st0.st_mtime_ns), "same inode, same mtime_ns")
        self.assertNotEqual(st1.st_size, st0.st_size, "only the size moved")
        self.assertNotEqual(jd._store_identity(DEAD2), k0, "the key moved with it")
        h, m, _w = self._io()
        self.assertEqual(jd._absent_store_flags(DEAD2), (True, False), "a miss: the new bytes' open tracker")
        self.assertEqual(self._io()[:2], (h, m + 1))

    def test_an_mtime_only_change_is_a_miss(self):
        self._publish(DEAD2, {t["id"]: t for t in [_tracker(DEAD2, 1, RECIP, MID, quiet=True)]})
        self.assertEqual(jd._absent_store_flags(DEAD2), (True, False))
        p = jd.GOALDIR / (DEAD2 + ".json")
        k0, st0 = jd._store_identity(DEAD2), os.stat(p)
        raw = p.read_bytes()
        self.assertEqual(raw.count(b'"nodeComplete": false'), 1)
        with open(p, "r+b") as f:
            f.write(raw.replace(b'"nodeComplete": false', b'"nodeComplete": true '))   # the same byte length
        os.utime(p, ns=(st0.st_atime_ns, st0.st_mtime_ns + 1_000_000_000))
        st1 = os.stat(p)
        self.assertEqual((st1.st_ino, st1.st_size), (st0.st_ino, st0.st_size), "same inode, same size")
        self.assertNotEqual(st1.st_mtime_ns, st0.st_mtime_ns, "only the mtime moved")
        self.assertNotEqual(jd._store_identity(DEAD2), k0, "the key moved with it")
        h, m, _w = self._io()
        self.assertFalse(jd._absent_store_flags(DEAD2)[0], "a miss: the tracker now reads complete")
        self.assertEqual(self._io()[:2], (h, m + 1))

    def test_an_inode_only_change_is_a_miss(self):
        self._publish(DEAD2, {t["id"]: t for t in [_tracker(DEAD2, 1, RECIP, MID, quiet=True)]})
        self.assertEqual(jd._absent_store_flags(DEAD2), (True, False))
        p = jd.GOALDIR / (DEAD2 + ".json")
        k0, st0 = jd._store_identity(DEAD2), os.stat(p)
        raw = p.read_bytes()
        tmp = jd.GOALDIR / (DEAD2 + ".json.tmp")
        tmp.write_bytes(raw.replace(b'"nodeComplete": false', b'"nodeComplete": true '))   # the same byte length
        os.utime(tmp, ns=(st0.st_atime_ns, st0.st_mtime_ns))
        os.rename(tmp, p)                                # a publish whose clock did not move
        st1 = os.stat(p)
        self.assertEqual((st1.st_mtime_ns, st1.st_size), (st0.st_mtime_ns, st0.st_size), "same mtime_ns, same size")
        self.assertNotEqual(st1.st_ino, st0.st_ino, "only the inode moved")
        self.assertNotEqual(jd._store_identity(DEAD2), k0, "the key moved with it")
        h, m, _w = self._io()
        self.assertFalse(jd._absent_store_flags(DEAD2)[0], "a miss: the tracker now reads complete")
        self.assertEqual(self._io()[:2], (h, m + 1))

    def test_run_propagates_sweep_evicts_a_vanished_store(self):
        # run_propagate's own sweep evicts too, not only _drain_undiscovered's
        self._plain(DEAD)
        self._plain(DEAD2)
        jd.run_propagate(now=T + 900)
        p_dead = str(jd.GOALDIR / (DEAD + ".json"))
        self.assertIn(p_dead, jd._ABSENT_FLAGS)
        (jd.GOALDIR / (DEAD + ".json")).unlink()
        jd.run_propagate(now=T + 901)
        self.assertNotIn(p_dead, jd._ABSENT_FLAGS, "gone from run_propagate's glob: evicted by its sweep")
        self.assertIn(str(jd.GOALDIR / (DEAD2 + ".json")), jd._ABSENT_FLAGS)

    def test_a_same_size_in_place_rewrite_with_the_mtime_put_back_is_the_documented_exception(self):
        # No romp writer does this: every publish is a tmp+rename (new inode, new mtime) and the
        # journal only grows. The identity key cannot see it, so the memo serves the previous answer;
        # pinned so the blind spot is a known, named exception rather than a surprise. A publish of
        # different size is seen.
        self._publish(DEAD2, {t["id"]: t for t in [_tracker(DEAD2, 1, RECIP, MID, quiet=True)]})
        self.assertEqual(jd._absent_store_flags(DEAD2), (True, False))
        p = jd.GOALDIR / (DEAD2 + ".json")
        k0, st0 = jd._store_identity(DEAD2), os.stat(p)
        raw = p.read_bytes()
        self.assertEqual(raw.count(b'"nodeComplete": false'), 1)
        edited = raw.replace(b'"nodeComplete": false', b'"nodeComplete": true ')   # same byte length
        self.assertEqual(len(edited), len(raw))
        with open(p, "r+b") as f:
            f.write(edited)
        os.utime(p, ns=(st0.st_atime_ns, st0.st_mtime_ns))
        self.assertEqual(jd._store_identity(DEAD2), k0, "same inode, mtime and size: the key cannot tell")
        self.assertFalse(jd._open_handoff_flag(jd.load_goals(DEAD2)), "a fresh evaluation would say closed")
        h, m, _w = self._io()
        self.assertEqual(jd._absent_store_flags(DEAD2), (True, False), "the memo serves the previous answer (the known exception)")
        self.assertEqual(self._io()[:2], (h + 1, m))
        st = jd.load_goals(DEAD2)
        st["nodes"][DEAD2 + ":g9"] = _node(DEAD2 + ":g9", "a publish of another size")
        jd.save_goals(DEAD2, st)
        self.assertNotEqual(jd._store_identity(DEAD2), k0)
        self.assertEqual(jd._absent_store_flags(DEAD2), (False, False))
        self.assertEqual(self._io()[:2], (h + 1, m + 1))

    def test_a_load_failure_is_not_memoized(self):
        self._plain(DEAD)
        orig = jd.load_goals
        jd.load_goals = lambda fsid: (_ for _ in ()).throw(OSError("unreadable")) if fsid == DEAD else orig(fsid)
        try:
            self.assertIsNone(jd._absent_store_flags(DEAD), "the caller skips the store this pass")
        finally:
            jd.load_goals = orig
        self.assertNotIn(str(jd.GOALDIR / (DEAD + ".json")), jd._ABSENT_FLAGS)
        self.assertEqual(jd._absent_store_flags(DEAD), (False, False), "retried on the next call")

    # ---- a load that answered less than the files hold is no better than one that raised ----
    def _read_fails_once(self, target):
        """Patch Path.read_text so the first read of `target` raises OSError and every later read is
        real: the store or journal exists and could not be read. load_goals RAISES a store-file
        failure; _replay_overrides logs and skips the journal and marks the object `_unread`. Returns
        the counter of raised reads."""
        real = Path.read_text
        state = {"fired": 0}

        def flaky(p, *a, **k):
            if p == target and not state["fired"]:
                state["fired"] += 1
                raise OSError(errno.EMFILE, "synthetic: too many open files")
            return real(p, *a, **k)
        Path.read_text = flaky
        self.addCleanup(setattr, Path, "read_text", real)
        return state

    def test_a_store_read_fault_raises_out_of_the_load_and_is_not_memoized(self):
        # load_goals raises on a store file it cannot read (there is no fallback store to answer from),
        # so the caller skips the store this pass (None), as the sweeps always did, and no entry is
        # written: nothing on disk changes before the next read succeeds, so an entry would be a hit
        # saying "nothing open" for a store holding an open tracker, until its next write.
        self._publish(DEAD, {t["id"]: t for t in [_tracker(DEAD, 1, RECIP, MID, quiet=True)]})
        p, k0 = str(jd.GOALDIR / (DEAD + ".json")), jd._store_identity(DEAD)
        state = self._read_fails_once(jd.GOALDIR / (DEAD + ".json"))
        h, m, _w = self._io()
        self.assertIsNone(jd._absent_store_flags(DEAD), "the raise: skipped this pass")
        self.assertEqual(state["fired"], 1)
        self.assertNotIn(p, jd._ABSENT_FLAGS, "a store that did not read is never memoized")
        self.assertEqual(jd._store_identity(DEAD), k0, "nothing on disk moved: the key alone could not tell")
        self.assertEqual(jd._absent_store_flags(DEAD), (True, False), "the next call re-reads the file")
        self.assertEqual(self._io()[:2], (h, m + 2), "two misses, no stale hit")
        self.assertEqual(jd._ABSENT_FLAGS[p], (k0, (True, False)))

    def test_a_quarantined_store_is_not_memoized_under_the_corrupt_files_identity(self):
        # load_goals moves an unparseable store aside and answers the legitimate fresh store. The key was
        # taken before the read and names the corrupt file, which is gone by the time the answer is in
        # hand; the identity re-taken after the read differs, so nothing is memoized under it. The next
        # call takes the absent identity and memoizes the fresh store's answer there.
        self._publish(DEAD, {t["id"]: t for t in [_tracker(DEAD, 1, RECIP, MID, quiet=True)]})
        p = jd.GOALDIR / (DEAD + ".json")
        p.write_text("{not json")
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(jd._absent_store_flags(DEAD), (False, False), "the fresh store's answer, this pass")
        self.assertFalse(p.exists(), "the corrupt file was moved aside")
        self.assertEqual(len(list(jd.GOALDIR.glob(DEAD + ".json.corrupt-*"))), 1)
        self.assertNotIn(str(p), jd._ABSENT_FLAGS, "never memoized under the identity of a file that is gone")
        self.assertEqual(jd._absent_store_flags(DEAD), (False, False))
        self.assertIsNone(jd._ABSENT_FLAGS[str(p)][0][1], "memoized under the absent identity")

    def test_a_skipped_journal_replay_is_answered_but_not_memoized(self):
        # The store file reads; the override journal does not. _replay_overrides logs, skips it and
        # marks the object `_unread`, so the un-replayed store still shows a tracker the user
        # resolved. That answer serves this pass only; the next call replays and re-evaluates. An
        # entry would have pinned the un-resolved tracker: the journal's identity does not move when
        # it becomes readable again.
        self._publish(DEAD2, {t["id"]: t for t in [_tracker(DEAD2, 1, RECIP, MID, quiet=True)]})
        jd.append_override(DEAD2, DEAD2 + ":t1", "resolve", T + 200)
        self.assertEqual(jd._owed_distill_flag(jd.load_goals(DEAD2)), True, "replayed: the resolve closed the tracker")
        p, k0 = str(jd.GOALDIR / (DEAD2 + ".json")), jd._store_identity(DEAD2)
        state = self._read_fails_once(jd._overrides_dir() / (DEAD2 + ".jsonl"))
        h, m, _w = self._io()
        self.assertEqual(jd._absent_store_flags(DEAD2), (True, False), "un-replayed: this pass only")
        self.assertEqual(state["fired"], 1)
        self.assertNotIn(p, jd._ABSENT_FLAGS, "a store whose journal was skipped is never memoized")
        self.assertEqual(jd._store_identity(DEAD2), k0)
        self.assertEqual(jd._absent_store_flags(DEAD2), (False, True), "the next call replays the journal")
        self.assertEqual(self._io()[:2], (h, m + 2), "two misses, no stale hit")
        self.assertEqual(jd._ABSENT_FLAGS[p], (k0, (False, True)))

    def test_run_propagate_files_a_row_for_a_sender_whose_read_raises_and_completes_it_the_next_pass(self):
        # The raise through run_propagate's own read: a complete recipient goal refs an absent sender's
        # open tracker; _get's read of the sender raises (the store file fails once), the recipient's
        # pass-crash row names the sender, the ref waits, and nothing is kept for the sweep, which reads
        # the file itself (the read succeeds now) and memoizes what it says. The next pass reads the file
        # at the ref and completes the tracker.
        self._publish(DEAD, {t["id"]: t for t in [_tracker(DEAD, 1, RECIP, MID)]})
        g5 = _complete(RECIP, 5, origin={"peer": DEAD, "goalId": DEAD + ":t1", "msgId": MID})
        self._publish(RECIP, {g5["id"]: g5})
        p = str(jd.GOALDIR / (DEAD + ".json"))
        state = self._read_fails_once(jd.GOALDIR / (DEAD + ".json"))
        self.assertEqual(jd.run_propagate(now=T + 900), 0, "the sender's read raised: nothing to complete this pass")
        self.assertEqual(state["fired"], 1)
        rows = [json.loads(l) for l in jd.ERRORS.read_text().splitlines()] if jd.ERRORS.exists() else []
        crash = [r for r in rows if r["err"] == "pass-crash"]
        self.assertEqual([(r["judge"], r["fsid"]) for r in crash], [("propagate", RECIP)], "the recipient's row, once")
        self.assertIn(DEAD[:8], crash[0]["note"], "...naming the sender whose store raised")
        self.assertFalse(jd.load_goals(DEAD)["nodes"][DEAD + ":t1"]["nodeComplete"])
        self.assertEqual(jd._ABSENT_FLAGS[p][1], (True, False), "the sweep's own read succeeded: the file's truth, memoized")
        self.assertEqual(jd.run_propagate(now=T + 901), 1, "the next pass reads the file at the ref and completes it")
        self.assertTrue(jd.load_goals(DEAD)["nodes"][DEAD + ":t1"]["nodeComplete"])

    def test_rebind_clears_the_memo(self):
        self._plain(DEAD)
        jd._absent_store_flags(DEAD)
        self.assertTrue(jd._ABSENT_FLAGS)
        jd._rebind_state(Path(self.td.name))
        self.assertEqual(jd._ABSENT_FLAGS, {})


class SharedReadPrivateWrite(World):
    """The pass reads through the shared read-only view and loads a private store only to write one (2026-12-25).
    The pass before it is the same function with every read private, one object per store for the whole pass
    (_as_before); every world here must end in the same stores, byte for byte, with the shared cache still on: a
    write to the frozen view would raise and switch it off for the process."""
    REMOTE = "TESTHOST:api"

    @contextlib.contextmanager
    def _as_before(self):
        with patch.object(jd, "load_goals_shared", jd.load_goals):
            yield

    def _stores(self):
        return {p.name: p.read_text() for p in sorted(jd.GOALDIR.glob("*.json"))}

    def _run(self, build, before, passes=3):
        """`passes` passes over the world `build` makes in a root of its own: what each linked back, the stores after
        each, the absent-store memo's flags, and the shared cache's off switch and poison count."""
        root = tempfile.mkdtemp(dir=self.td.name)
        jd._rebind_state(Path(root))
        jd.MESSAGES.parent.mkdir(parents=True, exist_ok=True)
        jd.MESSAGES.write_text("")
        poisoned = jd.shared_store_stats()["poisoned"]
        with patch.object(jd.time, "time", return_value=float(T + 900)):       # the arrival stamps, equal in both runs
            build()
            linked, after = [], []
            with self._as_before() if before else contextlib.nullcontext():
                for i in range(passes):
                    linked.append(jd.run_propagate(now=T + 900 + i))
                    after.append(self._stores())
                    for path_s, (ident, flags) in list(jd._ABSENT_FLAGS.items()):      # the memo says what its files say
                        sid = os.path.basename(path_s)[:-5]
                        if jd._store_identity(sid) == ident:
                            st = jd.load_goals(sid)
                            self.assertEqual(flags, (jd._open_handoff_flag(st), jd._owed_distill_flag(st)))
        st = jd.shared_store_stats()
        self.assertEqual((st["off"], st["poisoned"] - poisoned), (0, 0), "nothing wrote to a shared view")
        return linked, after

    def _same(self, build, expect=None):
        was, now = self._run(build, True), self._run(build, False)
        self.assertEqual(now[0], was[0], "the same completions linked, pass by pass")
        self.assertEqual(now[1], was[1], "the same stores after every pass")
        if expect is not None:
            self.assertEqual(now[0], expect)
        return now[1][-1]

    def _done(self, stores, sid, nid):
        return bool(json.loads(stores[sid + ".json"])["nodes"][nid]["nodeComplete"])

    # ── the shapes, one at a time ──
    def test_a_finished_delegation(self):
        def build():
            self._publish(SENDER, {t["id"]: t for t in (_tracker(SENDER, 1, RECIP, MID), _node(SENDER + ":g9", "open work"))})
            g5 = _complete(RECIP, 5, origin={"peer": SENDER, "goalId": SENDER + ":t1", "msgId": MID})
            self._publish(RECIP, {g5["id"]: g5})
        out = self._same(build, [1, 0, 0])
        self.assertTrue(self._done(out, SENDER, SENDER + ":t1"))
        self.assertFalse(self._done(out, SENDER, SENDER + ":g9"))

    def test_a_reply_from_another_host(self):
        def build():
            self._publish(SENDER, {t["id"]: t for t in [_tracker(SENDER, 1, self.REMOTE, MID)]})
            self._publish(RECIP, {})
            self._reply("peer:" + self.REMOTE, SENDER, T + 500)
        self.assertTrue(self._done(self._same(build, [1, 0, 0]), SENDER, SENDER + ":t1"))

    def test_an_absent_sender_by_either_road(self):
        def linked():
            self._publish(DEAD, {t["id"]: t for t in [_tracker(DEAD, 1, RECIP, MID)]})
            g5 = _complete(RECIP, 5, origin={"peer": DEAD, "goalId": DEAD + ":t1", "msgId": MID})
            self._publish(RECIP, {g5["id"]: g5})
        self.assertTrue(self._done(self._same(linked, [1, 0, 0]), DEAD, DEAD + ":t1"))

        def replied():
            self._publish(DEAD, {t["id"]: t for t in [_tracker(DEAD, 1, RECIP, MID, quiet=True)]})
            self._reply(RECIP, DEAD, T + 500)
        self.assertTrue(self._done(self._same(replied, [1, 0, 0]), DEAD, DEAD + ":t1"))

    def test_two_trackers_of_one_store_in_one_pass(self):
        def build():                                   # t1 and t2 through the back-link, t3 and t4 through replies
            self._publish(SENDER, {t["id"]: t for t in (
                _tracker(SENDER, 1, RECIP, MID), _tracker(SENDER, 2, RECIP, MID2),
                _tracker(SENDER, 3, RECIP, "msg-propagate-0003", quiet=True),
                _tracker(SENDER, 4, self.REMOTE, "msg-propagate-0004"))})
            g5 = _complete(RECIP, 5, origin={"peer": SENDER, "goalId": SENDER + ":t1", "msgId": MID})
            g6 = _complete(RECIP, 6, links=[{"peer": SENDER, "goalId": SENDER + ":t2", "msgId": MID2}])
            self._publish(RECIP, {g5["id"]: g5, g6["id"]: g6})
            self._reply(RECIP, SENDER, T + 500)
            self._reply("peer:" + self.REMOTE, SENDER, T + 501, mid="r2")
        out = self._same(build, [4, 0, 0])
        self.assertTrue(all(self._done(out, SENDER, SENDER + ":t%d" % k) for k in (1, 2, 3, 4)))
        self.assertEqual(json.loads(out[SENDER + ".json"])["rev"], 3, "one publish for the two back-links, one for the two replies")

    def test_a_pass_where_nothing_is_linked_loads_no_private_store_and_writes_none(self):
        def build():
            self._publish(SENDER, {t["id"]: t for t in (_tracker(SENDER, 1, RECIP, MID), _tracker(SENDER, 2, RECIP, MID2, done=True))})
            self._publish(DEAD, {t["id"]: t for t in [_tracker(DEAD, 1, self.REMOTE, MID, quiet=True)]})
            g5 = _complete(RECIP, 5, origin={"peer": SENDER, "goalId": SENDER + ":t2", "msgId": MID2})
            self._publish(RECIP, {g5["id"]: g5, RECIP + ":g6": _node(RECIP + ":g6", "still at it", origin={
                "peer": SENDER, "goalId": SENDER + ":t1", "msgId": MID})})
        self._same(build, [0, 0, 0])
        before = self._stores()
        n, counts, _o = self._counting(lambda: jd.run_propagate(now=T + 950))
        self.assertEqual((n, self._stores()), (0, before))
        self.assertEqual(dict(self.private), {}, "every store read through the shared view alone")
        self.assertEqual(dict(counts), {SENDER: 1, RECIP: 1, DEAD: 1})

    def test_a_later_read_of_the_pass_sees_the_private_store(self):
        # tests' step is done, so api's tracker t1 closes; t1 is itself the goal web handed to api, so web's tracker closes
        # when the same pass reaches api. And api handed a step to itself: t2, closed by its own g3 on the way, is the
        # goal behind web's t2.
        def build():
            self.sessions = [(SENDER2, "/dev/null", None, "tests"), (RECIP, "/dev/null", None, "api"), (SENDER, "/dev/null", None, "web")]
            g = _complete(SENDER2, 1, origin={"peer": RECIP, "goalId": RECIP + ":t1", "msgId": MID})
            self._publish(SENDER2, {g["id"]: g})
            t1, t2 = _tracker(RECIP, 1, SENDER2, MID), _tracker(RECIP, 2, RECIP, MID2)
            t1["origin"] = {"peer": SENDER, "goalId": SENDER + ":t1", "msgId": "msg-propagate-0003"}
            t2["origin"] = {"peer": SENDER, "goalId": SENDER + ":t2", "msgId": "msg-propagate-0004"}
            g3 = _complete(RECIP, 3, origin={"peer": RECIP, "goalId": RECIP + ":t2", "msgId": MID2})
            self._publish(RECIP, {x["id"]: x for x in (t1, g3, t2)})
            self._publish(SENDER, {t["id"]: t for t in (_tracker(SENDER, 1, RECIP, "msg-propagate-0003"),
                                                        _tracker(SENDER, 2, RECIP, "msg-propagate-0004"))})
        self._same(build, [4, 0, 0])

    # ── many made-up worlds ──
    def _random_world(self, rng):
        sids = [SENDER, RECIP, SENDER2, DEAD, DEAD2]
        listed = [(SENDER, "web"), (RECIP, "api"), (SENDER2, "tests")]
        rng.shuffle(listed)
        self.sessions = [(s, "/dev/null", None, n) for s, n in listed]
        mids = ["msg-propagate-%04d" % i for i in range(9)]
        for sid in sids:
            if rng.random() < 0.1:
                continue                                # no store at all
            nodes = {}
            for k in range(1, rng.randint(1, 4) + 1):
                kw = {}
                if rng.random() < 0.6:
                    kw["handoff"] = {"peer": rng.choice(sids + [self.REMOTE]), "msgId": rng.choice(mids),
                                     **({"quiet": True} if rng.random() < 0.5 else {}), **({"tracked": True} if rng.random() < 0.5 else {})}
                if rng.random() < 0.6:
                    ref = {"peer": rng.choice(sids), "msgId": rng.choice(mids)}
                    ref["goalId"] = "%s:t%d" % (ref["peer"], rng.randint(1, 4))
                    kw.update(rng.choice(({"origin": ref}, {"links": [ref]})))
                nid = "%s:t%d" % (sid, k)
                nodes[nid] = _node(nid, "step %d" % k, parent=rng.choice([None, None] + list(nodes)), t=T + rng.randint(0, 400), **kw)
            store = _store(sid, nodes)
            for nid, nd in nodes.items():
                for _ in range(rng.choice((0, 0, 1, 1, 2, 3))):
                    src, kind = rng.choice((("closer", "done"), ("closer", "done"), ("closer", "block"), ("user", "reopen"), ("user", "clear"), ("courier", "done")))
                    jd.record_verdict(store, nd, src, kind, T + rng.randint(0, 800), why="made up")
            jd.rollup_status(store, False)
            jd.save_goals(sid, store)
            if rng.random() < 0.3:                      # a gesture whose save was lost: every load replays it
                jd.append_override(sid, rng.choice(list(nodes)), rng.choice(("resolve", "followup")), T + rng.randint(0, 800))
        for i in range(rng.randint(0, 6)):
            frm = rng.choice(sids + ["peer:" + self.REMOTE])
            self._reply(frm, rng.choice([s for s in sids if s != frm]), T + rng.randint(0, 800), mid="r%d" % i)

    def test_made_up_worlds_end_in_the_same_stores(self):
        linked = idle = 0
        for seed in range(80):
            with self.subTest(seed=seed):
                build = lambda: self._random_world(random.Random(seed))
                was, now = self._run(build, True), self._run(build, False)
                self.assertEqual(now, was)
                linked += now[0][0]
                idle += not any(now[0])
        self.assertGreater(linked, 40, "the worlds had work to link back")
        self.assertGreater(idle, 5, "...and some had none")

    # ── a gesture between the view and the private store ──
    def _gesture(self, sid, act):
        """Run one pass with `act` landing after the pass decided on the shared view and before its private load of `sid`."""
        orig, orig_shared, order = jd.load_goals, jd.load_goals_shared, []

        def look(fsid):
            if fsid == sid:
                order.append("view")
            return orig_shared(fsid)

        def between(fsid):
            if fsid == sid and "private" not in order:
                order.append("private")
                act(orig)
            return orig(fsid)
        with patch.object(jd, "load_goals", between), patch.object(jd, "load_goals_shared", look):
            n = jd.run_propagate(now=T + 900)
        self.assertEqual(order[:2], ["view", "private"], "the pass had decided to write, on the view")
        self.assertEqual(jd.shared_store_stats()["off"], 0)
        return n

    def _both_roads(self):
        """(name, sid): web's tracker about to close by the back-link, then an absent sender's by a reply."""
        self._publish(SENDER, {t["id"]: t for t in [_tracker(SENDER, 1, RECIP, MID)]})
        g5 = _complete(RECIP, 5, origin={"peer": SENDER, "goalId": SENDER + ":t1", "msgId": MID})
        self._publish(RECIP, {g5["id"]: g5})
        yield "back-link", SENDER
        jd.save_goals(RECIP, _store(RECIP, {}))
        self._publish(DEAD, {t["id"]: t for t in [_tracker(DEAD, 1, RECIP, MID, quiet=True)]})
        self._reply(RECIP, DEAD, T + 100)
        self.assertEqual(jd._absent_store_flags(DEAD), (True, False))      # the sweep answers from its memo, so the pass's first
        yield "reply", DEAD                                                #  private load of the store is the one before the write

    def test_a_ruling_that_lands_in_between_stands_and_nothing_is_written(self):
        acts = {"crossed off": lambda sid: jd.append_clear(sid, sid + ":t1", "user", "crossed off", T + 700),
                "a newer block": lambda sid: jd.append_block(sid, sid + ":t1", "nudge", "owed a decision", T + 700),
                "completed by hand": lambda sid: jd.append_override(sid, sid + ":t1", "resolve", T + 700)}
        for act_name, act in acts.items():
            jd._rebind_state(Path(tempfile.mkdtemp(dir=self.td.name)))
            jd.MESSAGES.parent.mkdir(parents=True, exist_ok=True); jd.MESSAGES.write_text("")
            for road, sid in self._both_roads():
                with self.subTest(act=act_name, road=road):
                    r0 = _rev(sid)
                    self.assertEqual(self._gesture(sid, lambda load: act(sid)), 0, "decided again on what was loaded")
                    self.assertEqual(_rev(sid), r0, "nothing published")
                    log = jd.load_goals(sid)["nodes"][sid + ":t1"]["log"]
                    self.assertEqual([e for e in log if e.get("src") == "courier"], [])
                    ent = jd._ABSENT_FLAGS.get(str(jd.GOALDIR / (sid + ".json")))
                    if ent is not None and ent[0] == jd._store_identity(sid):
                        self.assertEqual(ent[1][0], jd._open_handoff_flag(jd.load_goals(sid)), "the memo describes the files as they are")

    def test_another_writers_publish_in_between_is_kept_and_the_tracker_still_closes(self):
        for road, sid in self._both_roads():
            with self.subTest(road=road):
                def act(load):
                    st = load(sid)
                    st["nodes"][sid + ":g7"] = _node(sid + ":g7", "asked for meanwhile")
                    jd.rollup_status(st, False)
                    jd.save_goals(sid, st)
                r0 = _rev(sid)
                self.assertEqual(self._gesture(sid, act), 1)
                nodes = jd.load_goals(sid)["nodes"]
                self.assertTrue(nodes[sid + ":t1"]["nodeComplete"])
                self.assertIn(sid + ":g7", nodes)
                self.assertEqual(_rev(sid), r0 + 2, "their publish and ours")

    def test_a_private_load_that_fails_after_a_publish_leaves_the_absent_memo_true(self):
        # The view of an absent sender says its tracker is open. Before the private load the user completes it, and that
        # load then fails once. The sweep must not evaluate the old view under the new file's identity: the tracker would
        # read as open until the store's next write.
        self._publish(DEAD, {t["id"]: t for t in [_tracker(DEAD, 1, RECIP, MID)]})
        g5 = _complete(RECIP, 5, origin={"peer": DEAD, "goalId": DEAD + ":t1", "msgId": MID})
        self._publish(RECIP, {g5["id"]: g5})
        orig, fired = jd.load_goals, []

        def fails_once(fsid):
            if fsid == DEAD and not fired:
                fired.append(1)
                st = orig(DEAD)
                jd.record_verdict(st, st["nodes"][DEAD + ":t1"], "user", "done", T + 700, why="done by hand")
                jd.rollup_status(st, False)
                jd.save_goals(DEAD, st)
                raise OSError(errno.EIO, "synthetic")
            return orig(fsid)
        with patch.object(jd, "load_goals", fails_once):
            self.assertEqual(jd.run_propagate(now=T + 900), 0)
        self.assertEqual(jd._ABSENT_FLAGS[str(jd.GOALDIR / (DEAD + ".json"))], (jd._store_identity(DEAD), (False, True)))
        rows = [json.loads(l) for l in jd.ERRORS.read_text().splitlines()]
        self.assertEqual([(r["err"], r["fsid"]) for r in rows], [("pass-crash", RECIP)])

    def test_a_shared_read_that_fails_files_the_same_row_and_is_not_kept(self):
        self._publish(SENDER, {t["id"]: t for t in [_tracker(SENDER, 1, RECIP, MID)]})
        g5 = _complete(RECIP, 5, origin={"peer": SENDER, "goalId": SENDER + ":t1", "msgId": MID})
        self._publish(RECIP, {g5["id"]: g5})
        self.sessions = [(RECIP, "/dev/null", None, "api"), (SENDER, "/dev/null", None, "web")]
        orig, fired = jd.load_goals_shared, []

        def fails_once(fsid):
            if fsid == SENDER and not fired:
                fired.append(1)
                raise OSError(errno.EIO, "synthetic")
            return orig(fsid)
        with patch.object(jd, "load_goals_shared", fails_once):
            self.assertEqual(jd.run_propagate(now=T + 900), 0, "the sender's read failed at the ref")
        rows = [json.loads(l) for l in jd.ERRORS.read_text().splitlines()]
        self.assertEqual([(r["judge"], r["err"], r["fsid"]) for r in rows], [("propagate", "pass-crash", RECIP)])
        self.assertIn(SENDER[:8], rows[0]["note"])
        self.assertEqual(jd.run_propagate(now=T + 901), 1, "the next pass reads it and closes the tracker")


if __name__ == "__main__":
    unittest.main()

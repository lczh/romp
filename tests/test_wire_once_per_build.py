#!/usr/bin/env python3
"""One encode per payload per build on the pusher thread.

Each rebuild used to serialize the feed and the bars THREE times on the pusher thread: the whole frame
(json.dumps in _push), the dedup signature (_dedup_sig: a sort_keys re-dump of the payload minus its clock,
which both frames carry) and the per-entry pass the view-delta path needs (_delta_parts, on the first delta
client's send). Now the per-entry pass is the only encode: the signature is a tuple of its strings
(_parts_sig), and the whole frame is a _LazyWire cell made on the first send that actually needs one — a
client without deltas, a fresh socket, a re-base, a delta past the size guard — and kept in the wire tuple
(_feed_wire, _bars_wire) for the next. The split is handed down to _send_slot, so a connect push on another
thread evicting _delta_parts_cache's single slot between the fill and the send costs no re-split.

Synthetic only: placeholder ids, the notes-api demo world, TESTHOST.
"""
import collections
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from romp_load import load_source
from unittest import mock

HERE = os.path.dirname(os.path.realpath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin")
os.environ["ROMP_KERNEL_NO_OPEN"] = "1"
# Hermetic state BEFORE the loads — they resolve their state root at import time, and only
# pytest runs conftest's floor (a bare unittest or script run otherwise writes REAL state).
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()
os.environ.pop("ROMP_STATE_DIR", None)  # a live kernel's export outranks the XDG floor
km = load_source("romp_kernel_wireonce", os.path.join(BIN, "romp-kernel"))

SID = "11111111-2222-3333-4444-555555555555"
NOW = 1781100000


def _card(i, text=None):
    t = NOW - i * 60
    return {"itemId": "%s:g%d" % (SID, i), "sid": SID, "name": "web", "color": None,
            "text": text or "Synthetic goal %d on the notes-api board" % i, "t": t, "live": True,
            "trgb": [10, 20, 30], "column": "working", "summary": "s" * 200,
            "tree": [{"id": "%s:g%d.%d" % (SID, i, j), "text": "step %d" % j, "status": "done", "t": t, "last": t,
                      "trgb": [10, 20, 30], "children": []} for j in range(4)]}


def _feed(n=5, build_id=1, now=NOW, asks=None):
    return {"type": "feed", "asks": asks if asks is not None else [_card(i) for i in range(n)], "now": now,
            "buildId": build_id, "order": [SID], "working": ["web"], "awaiting": [],
            "sessions": [{"sid": SID, "name": "web", "color": None}], "userTodos": {}, "views": {},
            "clearNotices": [], "syncNotices": [], "sdkNotices": [], "selfHost": "TESTHOST"}


def _timeline(nbars=2, now=1, unkeyable=False):
    turns = {SID: [{"id": "b%d" % i, "t": i, "end": i + 1, "open": False} for i in range(nbars)]}
    return {"type": "timeline", "sessions": [{"id": SID, "name": "web"}],
            "turns": None if unkeyable else turns,        # None where a dict belongs: _delta_parts cannot key it
            "judging": {}, "messages": [], "now": now}


def _bars_of(tl, warming=False):
    return {"type": "bars", "turns": tl["turns"], "judging": tl["judging"], "messages": tl["messages"],
            "now": tl["now"], "warming": warming}


def _client(app, delta=True):
    """A ws client as _push sees it, its frames captured; `delta` is the ?delta=1 announcement every browser
    pane makes (the feed panes with led=1) — False is a pipe or a relay that takes whole frames."""
    c = {"app": app, "alive": True, "wid": "w-" + app, "qbytes": 0, "sent": {}, "delta": delta, "ledgers": delta, "frames": []}
    c["send"] = lambda s: c["frames"].append(json.loads(s))
    return c


class _RaisingLock:
    """A client slot lock whose acquire raises, so a send fails inside _send_slot's `with _client_lock(c)` and the
    test asserts on THIS message. A bare object() in the slot raises there too, but as AttributeError before 3.11
    and TypeError from 3.11, so the interpreter's wording is not a stable marker across the CI matrix."""

    def __enter__(self):
        raise RuntimeError("synthetic send failure")

    def __exit__(self, *exc):
        return False


def _delta(after, before):
    return {k: after[k] - before[k] for k in after if after[k] != before[k]}


def _wire_lines(err):
    """_wire_default's stderr lines only: a process's first _push also writes the backends' start-up notices."""
    return [l for l in err.getvalue().splitlines() if l.startswith("wire: ")]


class _World:
    """Stub the builders so _push serves synthetic feed and timeline builds — the recipe
    tests/test_kernel_timeline_split.py uses, plus _cached_feed — with every wire cache emptied first and
    restored after. `feed`/`timeline` are what the next push builds; reassign them for a rebuild."""

    NAMES = ("_cached_feed", "_cached_timeline", "build_timeline", "_live_map", "_fleet_view_sig", "_DELTA_MAX_FRACTION")

    def __init__(self, test, feed=None, timeline=None):
        self.feed, self.timeline = feed, timeline
        saved = {n: getattr(km, n) for n in self.NAMES}
        saved_wire = (km._feed_wire, km._bars_wire, km._skel_wire, dict(km._delta_parts_cache), dict(km._delta_split_memo))
        saved_built = (list(km._built_feed), list(km._built_timeline))
        km._cached_feed = lambda now, live_map, sig, connect=False: self.feed
        km._cached_timeline = lambda now, live_map, sig, connect=False: self.timeline
        km.build_timeline = lambda now, live_map, with_bars=True, live_only=False: self.timeline
        km._live_map = lambda: {}
        km._fleet_view_sig = lambda now, live_map: ("sig",)
        km._DELTA_MAX_FRACTION = 10.0        # synthetic payloads are tiny: the size guard would send wholes
        km._feed_wire = km._bars_wire = km._skel_wire = None
        km._delta_parts_cache.clear(); km._delta_split_memo.clear()
        km._built_timeline[:] = [None, timeline, time.time(), time.time()]   # warmed: a connect push serves the cache

        def restore():
            for n, v in saved.items():
                setattr(km, n, v)
            km._feed_wire, km._bars_wire, km._skel_wire = saved_wire[:3]
            km._delta_parts_cache.clear(); km._delta_parts_cache.update(saved_wire[3])
            km._delta_split_memo.clear(); km._delta_split_memo.update(saved_wire[4])
            km._built_feed[:] = saved_built[0]; km._built_timeline[:] = saved_built[1]
        test.addCleanup(restore)


class OneEncodePerBuild(unittest.TestCase):

    def test_a_rebuild_encodes_each_payload_once_and_whole_frames_only_where_one_goes(self):
        w = _World(self, feed=_feed(), timeline=_timeline())
        dfeed = _client("feed")                                   # the feed pane: slot deltas
        legacy = _client("feed", delta=False)                     # a pipe, a relay: whole frames
        tl = _client("timeline")                                  # every timeline pane: slot deltas
        splits = collections.Counter()
        real_split = km._delta_split
        with mock.patch.object(km, "_delta_split", side_effect=lambda kind, v, **kw: splits.update([kind]) or real_split(kind, v, **kw)):
            s0 = dict(km._wire_stats)
            km._push([dfeed, legacy, tl])
            self.assertEqual(sum(splits.values()), 4, "one per-entry pass per payload: the feed's one collection, the bars' three")
            self.assertEqual([f["type"] for f in dfeed["frames"]], ["feed"]); self.assertNotIn("_keys", dfeed["frames"][0], "no full carries a key list (T278c)")
            self.assertEqual([f["type"] for f in legacy["frames"]], ["feed"]); self.assertNotIn("_keys", legacy["frames"][0])
            self.assertEqual([f["type"] for f in tl["frames"]], ["data", "bars"]); self.assertNotIn("_keys", tl["frames"][1], "no full carries a key list (T278c)")
            self.assertEqual(_delta(km._wire_stats, s0), {"feed_body": 1, "bars_body": 1, "split_miss": 4},
                             "one whole frame each, shared by the keyed full and the legacy client; four collections split")
            self.assertEqual(km._feed_wire[4], km._parts_sig(km._feed_wire[5]), "the feed's signature is the split's tuple")
            self.assertEqual(km._bars_wire[4], km._parts_sig(km._bars_wire[5]), "so is the bars'")
            self.assertEqual(legacy["sent"][("feed",)][0], km._feed_wire[4])
            self.assertEqual(dfeed["sent"][("feed",)][0], km._feed_wire[4])
            # a second cycle over the same builds: nothing encoded, nothing made, nothing sent
            splits.clear(); s0 = dict(km._wire_stats); n = [len(c["frames"]) for c in (dfeed, legacy, tl)]
            km._push([dfeed, legacy, tl])
            self.assertEqual(dict(splits), {})
            self.assertEqual(_delta(km._wire_stats, s0), {})
            self.assertEqual([len(c["frames"]) for c in (dfeed, legacy, tl)], n)
            # a rebuild seen only by delta clients: the per-entry pass runs, no whole frame is ever made
            w.feed = _feed(build_id=2, asks=[_card(i, text="changed" if i == 2 else None) for i in range(5)])
            w.timeline = _timeline(nbars=3, now=2)
            splits.clear(); s0 = dict(km._wire_stats)
            km._push([dfeed, tl])
            self.assertEqual(sum(splits.values()), 4)
            self.assertEqual(_delta(km._wire_stats, s0), {"split_miss": 4}, "new collection objects: every split ran")
            self.assertEqual(dfeed["frames"][-1]["type"], "delta")
            self.assertEqual(list(dfeed["frames"][-1]["coll"]["asks"]["set"]), ["%s:g2" % SID])
            self.assertEqual(tl["frames"][-1]["type"], "delta")
            self.assertFalse(km._feed_wire[3].materialized(), "no client took a whole feed frame")
            self.assertFalse(km._bars_wire[3].materialized(), "…or a whole bars frame")
            # the legacy client joins the next cycle: this build's whole frame is made now, once
            splits.clear(); s0 = dict(km._wire_stats)
            km._push([dfeed, legacy, tl])
            self.assertEqual(dict(splits), {})
            self.assertEqual(_delta(km._wire_stats, s0), {"feed_body": 1})
            self.assertEqual(legacy["frames"][-1]["buildId"], 2)
            self.assertTrue(km._feed_wire[3].materialized())
            self.assertEqual(km._feed_wire[3].size(), len(json.dumps(w.feed)), "size() is exact once made")

    def test_the_split_made_at_the_fill_is_the_one_the_delta_path_records(self):
        _World(self, feed=_feed(), timeline=_timeline())
        dfeed, tl = _client("feed"), _client("timeline")
        km._push([dfeed, tl])
        fparts, bparts = km._feed_wire[5], km._bars_wire[5]
        self.assertIsNotNone(fparts); self.assertIsNotNone(bparts)
        self.assertIs(dfeed["dstate"]["feed"]["parts"], fparts, "handed down, not re-split")
        self.assertIs(tl["dstate"]["bars"]["parts"], bparts,
                      "handed down, not re-split (single-threaded here; the hand-down is what makes it hold under a "
                      "concurrent connect push, which can evict _delta_parts_cache's single slot)")
        self.assertEqual(km._feed_wire[4], km._parts_sig(fparts)); self.assertEqual(km._bars_wire[4], km._parts_sig(bparts))
        km._delta_parts_cache.clear()                 # a connect push on another thread evicted the slot
        with mock.patch.object(km, "_delta_parts", side_effect=AssertionError("re-split")):
            km._push([dfeed, tl])                     # the wire hit hands the split down: no re-split, nothing sent
        self.assertEqual([f["type"] for f in dfeed["frames"]], ["feed"])
        self.assertEqual([f["type"] for f in tl["frames"]], ["data", "bars"])

    def test_an_unkeyable_bars_build_takes_whole_frames_and_the_string_signature(self):
        w = _World(self, timeline=_timeline(unkeyable=True))   # turns None where a dict belongs: _delta_parts gives None
        tl = _client("timeline")
        km._delta_unkeyable_said.clear()
        s0 = dict(km._wire_stats); err = io.StringIO()
        with redirect_stderr(err):
            km._push([tl]); km._push([tl])
        self.assertEqual([f["type"] for f in tl["frames"]], ["data", "bars"], "the whole frame went once; the repeat deduped")
        self.assertNotIn("_keys", tl["frames"][1])
        self.assertIsNone(tl["frames"][1]["turns"])
        self.assertIsInstance(km._bars_wire[4], str, "the sort_keys fallback signature, as before")
        self.assertIsNone(km._bars_wire[5])
        self.assertTrue(km._bars_wire[3].materialized(), "the whole dump the signature needed pre-fills the cell")
        self.assertEqual(_delta(km._wire_stats, s0), {"bars_sig_fallback": 1, "split_miss": 1},
                         "the turns split ran and raised; the collections after it were never reached")
        self.assertEqual(err.getvalue().count("cannot be keyed"), 1, "said once, as before")
        w.timeline = _timeline(unkeyable=True, now=2)            # a rebuild: the whole frame goes again
        w.timeline["judging"] = km._compact_judging([{"sid": SID, "judge": "closer", "t": 1, "t1": 2}])   # per lane, compact (T278c)
        with redirect_stderr(err):
            km._push([tl])
        self.assertEqual([f["type"] for f in tl["frames"]], ["data", "bars", "bars"],
                         "a rebuild with unchanged lanes: no lanes frame, and the whole bars frame again")


class ALedgersOnlyRefillEncodesNoCard(unittest.TestCase):
    """_push copies the cached feed build (feed = dict(feed_src)) and attaches the cycle's ledgers to the copy, so a
    cycle whose ledgers moved but whose build did not misses the wire tuple and splits the payload again: a new dict
    around the SAME asks list. _delta_parts memoizes each collection's split on the collection object's identity
    (_delta_split_memo), so that refill re-encodes the remainder and no card."""

    def test_a_refill_with_the_same_asks_object_and_a_changed_remainder_makes_no_split(self):
        _World(self)                                              # empties the parts cache and the split memo; restores after
        src = _feed(n=6)
        first = dict(src, ledgers=[{"sid": SID, "name": "web", "status": "idle"}])
        refill = dict(src, ledgers=[{"sid": SID, "name": "web", "status": "working"}])   # the same asks list, another remainder
        splits = collections.Counter(); real_split = km._delta_split
        with mock.patch.object(km, "_delta_split", side_effect=lambda kind, v, **kw: splits.update([kind]) or real_split(kind, v, **kw)):
            s0 = dict(km._wire_stats)
            p1 = km._delta_parts("feed", first)
            self.assertEqual(dict(splits), {"byid:itemId": 1, "byid:sid": 1}); self.assertEqual(_delta(km._wire_stats, s0), {"split_miss": 2})
            splits.clear(); s0 = dict(km._wire_stats)
            p2 = km._delta_parts("feed", refill)
            self.assertEqual(dict(splits), {"byid:sid": 1}, "the asks list is the same object: no card encoded, the ledgers alone")
            self.assertEqual(_delta(km._wire_stats, s0), {"split_hit": 1, "split_miss": 1})
            self.assertIs(p2[0]["asks"], p1[0]["asks"], "the split is shared, not copied")
            self.assertEqual([e[0] for e in p2[0]["ledgers"][0].values()], refill["ledgers"])
            self.assertEqual(p2[2], p1[2], "the ledgers are no part of the remainder (_DELTA_LED)"); self.assertNotIn("ledgers", p2[1])
            self.assertNotEqual(km._parts_sig(p1), km._parts_sig(p2), "and the signature moves with it")
            # a new asks object (a rebuild, or any copy) splits again, and the memo follows it
            rebuilt = dict(refill, asks=list(src["asks"]))
            splits.clear(); s0 = dict(km._wire_stats)
            p3 = km._delta_parts("feed", rebuilt)
            self.assertEqual(dict(splits), {"byid:itemId": 1}); self.assertEqual(_delta(km._wire_stats, s0), {"split_hit": 1, "split_miss": 1})
            self.assertEqual(km._parts_sig(p3), km._parts_sig(p2), "equal cards in a new list: an equal signature")
            self.assertIs(km._delta_split_memo[("feed", "asks")][0], rebuilt["asks"])
            splits.clear(); s0 = dict(km._wire_stats)
            km._delta_parts("feed", dict(rebuilt, now=NOW + 5))
            self.assertEqual(dict(splits), {}); self.assertEqual(_delta(km._wire_stats, s0), {"split_hit": 2})
            self.assertEqual(len(km._delta_split_memo), 2, "one entry per (frame type, collection): replaced, never grown")

    def test_through_push_a_refill_that_misses_the_wire_tuple_on_its_ledgers_re_encodes_no_card(self):
        w = _World(self, feed=_feed())
        board, dfeed = _client("fleet"), _client("feed")
        splits = collections.Counter(); real_split = km._delta_split
        with mock.patch.object(km, "_delta_split", side_effect=lambda kind, v, **kw: splits.update([kind]) or real_split(kind, v, **kw)):
            s0 = dict(km._wire_stats)
            km._push([board])                                     # an app="fleet" client: the cycle attaches ledgers to the copy
            self.assertEqual(dict(splits), {"byid:itemId": 1, "byid:sid": 1}); self.assertEqual(km._feed_wire[1], [])
            self.assertEqual(_delta(km._wire_stats, s0), {"feed_body": 1, "split_miss": 2})
            splits.clear(); s0 = dict(km._wire_stats)
            km._push([dfeed])                                     # the same build without the attach: the wire tuple misses on its ledgers
            self.assertEqual(dict(splits), {}, "the refill served the cards from the memo")
            self.assertEqual(_delta(km._wire_stats, s0), {"feed_body": 1, "split_hit": 1})
            self.assertIsNone(km._feed_wire[1]); self.assertIs(km._feed_wire[0], w.feed)
            self.assertEqual([f["type"] for f in dfeed["frames"]], ["feed"]); self.assertNotIn("ledgers", dfeed["frames"][0])
            self.assertEqual([f["type"] for f in board["frames"]], ["feed"]); self.assertEqual(board["frames"][0]["ledgers"], [])
            w.feed = _feed(build_id=2)                            # a rebuild: a new asks list, split again
            splits.clear(); s0 = dict(km._wire_stats)
            km._push([dfeed])
            self.assertEqual(dict(splits), {"byid:itemId": 1}); self.assertEqual(_delta(km._wire_stats, s0), {"split_miss": 1})

    def test_a_bars_payload_around_unchanged_collections_splits_no_bar(self):
        # the same path for the bars: a new bars dict around the SAME turns/judging/messages objects (a warming flip, or
        # any other remainder) is a memo hit for all three collections; a rebuild's new lanes object splits alone
        _World(self)
        tl = _timeline(nbars=3)
        splits = collections.Counter(); real_split = km._delta_split
        with mock.patch.object(km, "_delta_split", side_effect=lambda kind, v, **kw: splits.update([kind]) or real_split(kind, v, **kw)):
            s0 = dict(km._wire_stats)
            p1 = km._delta_parts("bars", _bars_of(tl, warming=True))
            self.assertEqual(sum(splits.values()), 3); self.assertEqual(_delta(km._wire_stats, s0), {"split_miss": 3})
            splits.clear(); s0 = dict(km._wire_stats)
            p2 = km._delta_parts("bars", _bars_of(tl, warming=False))
            self.assertEqual(dict(splits), {}, "the same collection objects: no bar encoded")
            self.assertEqual(_delta(km._wire_stats, s0), {"split_hit": 3})
            for name in ("turns", "judging", "messages"):
                self.assertIs(p2[0][name], p1[0][name], name + ": the split is shared")
            self.assertIs(p2[1]["warming"], False); self.assertNotEqual(km._parts_sig(p1), km._parts_sig(p2), "the remainder moved the signature")
            nxt = dict(tl, turns={SID: [dict(b) for b in tl["turns"][SID]]}, now=2)   # a rebuild's lanes: split again; the rest hit
            splits.clear(); s0 = dict(km._wire_stats)
            km._delta_parts("bars", _bars_of(nxt))
            self.assertEqual(dict(splits), {"dictlist:id": 1}); self.assertEqual(_delta(km._wire_stats, s0), {"split_hit": 2, "split_miss": 1})
            self.assertEqual(len(km._delta_split_memo), 3, "one entry per (frame type, collection)")

    def test_split_hit_and_miss_are_exact_under_a_forced_interleaving(self):
        # the memo's counters go through _wire_bump like the rest: the pusher and a handler-thread connect push both
        # fill, so a bare `+= 1` would lose increments. A dict whose reads yield the thread forces the interleaving the
        # lock is for (under the GIL alone the race is rare enough to stay green without it).
        _World(self)
        src = _feed(n=3)

        class _Yielding(dict):
            def get(self, k, d=None):
                v = dict.get(self, k, d); time.sleep(0); return v

            def __getitem__(self, k):
                v = dict.__getitem__(self, k); time.sleep(0); return v
        saved = km._wire_stats
        km._wire_stats = _Yielding(saved)
        try:
            s0 = km._wire_stats["split_hit"] + km._wire_stats["split_miss"]

            def run():
                for i in range(300):
                    km._delta_parts("feed", dict(src, now=NOW + i))   # a new payload each: the asks list hits after the first miss
            ts = [threading.Thread(target=run, daemon=True) for _ in range(8)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(60)
            self.assertFalse(any(t.is_alive() for t in ts))
            self.assertEqual(km._wire_stats["split_hit"] + km._wire_stats["split_miss"] - s0, 8 * 300, "every fill bumped exactly one of the two")
        finally:
            km._wire_stats = saved


class LazyWireCell(unittest.TestCase):

    def test_text_once_size_estimate_then_exact_and_the_counter(self):
        calls = []
        cell = km._LazyWire(lambda: (calls.append(1), "x" * 100)[1], 90, "feed_body")
        s0 = dict(km._wire_stats)
        self.assertFalse(cell.materialized()); self.assertEqual(cell.size(), 90)
        self.assertEqual(cell.text(), "x" * 100); self.assertEqual(cell.text(), "x" * 100)
        self.assertEqual(calls, [1], "made once")
        self.assertEqual(cell.size(), 100); self.assertTrue(cell.materialized())
        self.assertEqual(_delta(km._wire_stats, s0), {"feed_body": 1})
        pre = km._LazyWire(None, 5, text="abc")
        self.assertTrue(pre.materialized()); self.assertEqual(pre.size(), 3); self.assertEqual(pre.text(), "abc")
        self.assertEqual(km._wire_text("s"), "s"); self.assertEqual(km._wire_len("abcd"), 4)
        self.assertEqual(km._wire_text(pre), "abc"); self.assertEqual(km._wire_len(cell), 100)

    def test_the_estimates_sit_under_the_whole_frame_but_within_ten_percent(self):
        f = _feed(n=40); fp = km._delta_parts("feed", f); whole = json.dumps(f)
        self.assertLess(km._parts_est(fp), len(whole))
        self.assertGreater(km._parts_est(fp), 0.9 * len(whole))
        bars = _bars_of(_timeline(nbars=60)); bp = km._delta_parts("bars", bars); whole = json.dumps(bars)
        self.assertLess(km._parts_est(bp), len(whole))
        self.assertGreater(km._parts_est(bp), 0.9 * len(whole))

    def test_wire_stats_count_exactly(self):
        # A cell is made by the pusher and materialized by whichever sender thread first needs the whole frame, so
        # its counter is bumped from many threads at once; a bare `+= 1` is a read-modify-write that drifts low
        # without the GIL, which is why the counters go through _wire_bump under a lock.
        s0 = km._wire_stats["feed_body"]
        errs = []

        def run():
            try:
                for _ in range(2000):
                    km._LazyWire(lambda: "{}", 2, "feed_body").text()
            except Exception as e:                     # noqa: BLE001 — surfaced below
                errs.append(e)
        ts = [threading.Thread(target=run, daemon=True) for _ in range(8)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(60)
        self.assertEqual(errs, [])
        self.assertFalse(any(t.is_alive() for t in ts))
        self.assertEqual(km._wire_stats["feed_body"] - s0, 8 * 2000)

    def test_wire_bump_is_exact_under_a_forced_interleaving(self):
        # the test above stays green without the lock: under the GIL a `+= 1` rarely loses its switch inside the
        # read-modify-write. A dict whose reads yield the thread forces that switch, so only the lock keeps the count.
        class _Yielding(dict):
            def get(self, k, d=None):
                v = dict.get(self, k, d); time.sleep(0); return v

            def __getitem__(self, k):
                v = dict.__getitem__(self, k); time.sleep(0); return v
        saved = km._wire_stats
        km._wire_stats = _Yielding(saved)
        try:
            s0 = km._wire_stats["feed_body"]

            def run():
                for _ in range(300):
                    km._wire_bump("feed_body")
            ts = [threading.Thread(target=run, daemon=True) for _ in range(8)]
            for t in ts:
                t.start()
            for t in ts:
                t.join(60)
            self.assertFalse(any(t.is_alive() for t in ts))
            self.assertEqual(km._wire_stats["feed_body"] - s0, 8 * 300)
        finally:
            km._wire_stats = saved


class ANonJsonValueOnTheWireIsCountedAndSaidOnce(unittest.TestCase):
    """The delta paths' encoders carried a bare `default=str`, which turned a value json cannot encode into a
    silent str() on the wire, and the whole-frame dumps had no `default` at all and raised. _wire_default keeps
    the delta paths' bytes and adds the evidence: _wire_stats["default_str"] counts each value per encode, and
    stderr names the type once. Every encoder on the path is driven through the REAL _push here — the per-entry
    pass, the whole frame, the delta frame."""

    def setUp(self):
        saved = set(km._wire_default_said)
        km._wire_default_said.clear()
        self.addCleanup(lambda: (km._wire_default_said.clear(), km._wire_default_said.update(saved)))

    def test_wire_default_returns_str_counts_each_call_and_says_each_type_once(self):
        s0 = dict(km._wire_stats); err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(json.dumps({"a": {1, 2}, "b": {3}}, default=km._wire_default_in("synthetic")),
                             '{"a": "{1, 2}", "b": "{3}"}', "the bytes default=str produced")
            self.assertEqual(km._wire_default(frozenset(), "synthetic"), "frozenset()")
        self.assertEqual(_delta(km._wire_stats, s0), {"default_str": 3}, "one per value encoded")
        self.assertEqual(err.getvalue(), "wire: set serialized via str() in synthetic\n"
                                         "wire: frozenset serialized via str() in synthetic\n",
                         "one line per type, naming the encoder")

    def test_the_first_sighting_of_a_type_files_one_refused_bell_row(self):
        # A counter and a stderr line reach nobody at the dashboard: the repo's convention for a fault the
        # user should see is one bell row of kind "refused" per distinct fault (#1020, the state readers).
        # The type name is the fault's identity, so the row files once per type, beside the stderr line
        # (review find, 2026-09-08).
        notices = []
        with mock.patch.object(km, "_sync_notice", lambda text, ok=True, kind="sync": notices.append((text, ok, kind))), \
                redirect_stderr(io.StringIO()):
            km._wire_default({1}, "synthetic"); km._wire_default({2}, "synthetic")
            km._wire_default(frozenset(), "bars.body")
        self.assertEqual([(ok, k) for _t, ok, k in notices], [(False, "refused"), (False, "refused")],
                         "one row per distinct type, none for a repeat")
        self.assertIn("set", notices[0][0]); self.assertIn("synthetic", notices[0][0])
        self.assertIn("frozenset", notices[1][0]); self.assertIn("bars.body", notices[1][0])

    def test_a_bars_payload_carrying_a_set_ships_the_string_to_a_legacy_timeline_client(self):
        tl_build = _timeline(); tl_build["turns"][SID][0]["tags"] = {"a"}
        _World(self, timeline=tl_build)
        legacy = _client("timeline", delta=False)
        s0 = dict(km._wire_stats); err = io.StringIO()
        with redirect_stderr(err):
            km._push([legacy])
        self.assertEqual([f["type"] for f in legacy["frames"]], ["data", "bars"])
        self.assertEqual(legacy["frames"][1]["turns"][SID][0]["tags"], "{'a'}", "shipped as str(), as the delta path did")
        self.assertNotIn("_keys", legacy["frames"][1])
        self.assertEqual(_delta(km._wire_stats, s0), {"bars_body": 1, "default_str": 2, "split_miss": 3},
                         "one per encode of the value: the per-entry pass (_delta_split) and the whole frame (_push)")
        self.assertEqual(_wire_lines(err), ["wire: set serialized via str() in _delta_split"],
                         "said once, naming the encoder that met it first; the whole frame's encode adds no line")
        s0 = dict(km._wire_stats)
        with redirect_stderr(err):
            km._push([legacy])                                   # an unchanged cycle: nothing encoded, nothing said
        self.assertEqual(_delta(km._wire_stats, s0), {})
        self.assertEqual(len(_wire_lines(err)), 1)

    def test_a_feed_card_carrying_a_set_ships_the_string_to_a_legacy_feed_client(self):
        # the whole-frame dump had no `default`: this raised inside _push, on the pusher thread
        odd = _feed(n=2); odd["asks"][0]["when"] = {1, 2}
        _World(self, feed=odd)
        legacy = _client("feed", delta=False)
        s0 = dict(km._wire_stats); err = io.StringIO()
        with redirect_stderr(err):
            km._push([legacy])
        self.assertEqual([f["type"] for f in legacy["frames"]], ["feed"])
        self.assertEqual(legacy["frames"][0]["asks"][0]["when"], "{1, 2}", "shipped as str(), as the delta path did")
        self.assertIn('"when": "{1, 2}"', km._feed_wire[5][0]["asks"][0]["%s:g0" % SID][1],
                      "the per-card string carries the same bytes")
        self.assertEqual(_delta(km._wire_stats, s0), {"feed_body": 1, "default_str": 2, "split_miss": 1},
                         "one per encode of the value: the per-entry pass and the whole frame")
        self.assertEqual(_wire_lines(err), ["wire: set serialized via str() in _delta_split"])

    def test_a_delta_frame_re_encodes_the_changed_entry_and_counts_it(self):
        tl_build = _timeline(); tl_build["turns"][SID][0]["tags"] = {"a"}
        w = _World(self, timeline=tl_build)
        tl = _client("timeline")                                 # a delta client: keyed full first, then deltas
        s0 = dict(km._wire_stats); err = io.StringIO()
        with redirect_stderr(err):
            km._push([tl])
        self.assertNotIn("_keys", tl["frames"][1], "no full carries a key list (T278c)")
        self.assertEqual(tl["frames"][1]["turns"][SID][0]["tags"], "{'a'}")
        self.assertEqual(_delta(km._wire_stats, s0), {"bars_body": 1, "default_str": 2, "split_miss": 3}, "the split and the keyed full")
        nxt = _timeline(nbars=3, now=2); nxt["turns"][SID][0]["tags"] = {"a"}; nxt["turns"][SID][1]["tags"] = {"b"}
        w.timeline = nxt
        s0 = dict(km._wire_stats)
        with redirect_stderr(err):
            km._push([tl])
        self.assertEqual(tl["frames"][-1]["type"], "delta")
        sent = tl["frames"][-1]["coll"]["turns"]["set"]
        self.assertEqual(sorted(sent), ["%s%sb1" % (SID, km._DELTA_SEP), "%s%sb2" % (SID, km._DELTA_SEP)],
                         "the unchanged bar (same entry string) does not ride")
        self.assertEqual(sent["%s%sb1" % (SID, km._DELTA_SEP)]["tags"], "{'b'}", "the delta frame ships the same str()")
        self.assertEqual(_delta(km._wire_stats, s0), {"default_str": 3, "split_miss": 3},
                         "two sets in the per-entry pass, and the changed entry's set again in the delta frame; no whole frame")
        self.assertEqual(_wire_lines(err), ["wire: set serialized via str() in _delta_split"], "still said once")

    def test_a_set_in_the_remainder_is_counted_by_the_parts_encoder_and_named(self):
        # the remainder's dump (rest_sig) is a wire encoder too: a value outside every collection meets _wire_default
        # there, counted once and named for that encoder
        _World(self)
        p = _bars_of(_timeline()); p["extra"] = {"x"}
        s0 = dict(km._wire_stats); err = io.StringIO()
        with redirect_stderr(err):
            parts = km._delta_parts("bars", p)
        self.assertIsNotNone(parts, "the payload keys: the set is in the remainder, not a collection")
        self.assertEqual(_delta(km._wire_stats, s0)["default_str"], 1)
        self.assertEqual(_wire_lines(err), ["wire: set serialized via str() in _delta_parts"])
        self.assertIn('"extra": "{\'x\'}"', parts[2], "the remainder's signature carries the str() bytes")


class ARaisingSerializerLeavesThePusherAlive(unittest.TestCase):
    """The bars' half of _push's wire section runs after its build try, and _push_all, _pusher_cycle_jobs, _pusher_cycle
    and _pusher have no except around it: a raise there used to end the pusher thread for the life of the process,
    every dashboard frozen until a restart. A fill that raises now stands its slot down for the cycle (one
    traceback; the slot's other clients skipped without another), a send that raises skips that client, and the
    next cycle retries; _pusher_cycle_jobs catches whatever escapes _push_all. The feed's half runs in
    _send_feed_frames (2026-10-03), at the end of the build's feed section and so inside the build try: a raise there is
    caught first by the helper's per-pane belt, the same as the bars', and one that escaped it by the try's except,
    which ends the push before the timeline section (no lanes, no bars, no warm). So the feed tests here with a Sessions
    pane among the targets also assert that it still gets its lanes and bars. Every raise here is synthetic and
    asserted on its own marker text, never the interpreter's."""

    TICK_JOBS = ("_apply_pending_ops", "_turn_notify_tick", "_lift_spent_awaiting", "_death_sweep_tick",
                 "_end_on_idle_sweep", "_deferral_sweep_tick", "_auto_nudge_tick", "_interrupt_block_tick",
                 "_auto_pause_on_limit", "_usage_poll_tick", "_auto_pause_on_spend_limit", "_auto_resume_retry",
                 "_auto_resume_session_retry", "_auto_retry_tick", "_idle_queue_drive_tick",
                 "_clear_done_working_notes")

    @staticmethod
    def _split_raising_for(ftype):
        real = km._delta_parts

        def split(kind, payload):
            if kind == ftype:
                raise KeyError("synthetic fill failure")
            return real(kind, payload)
        return split

    def test_a_fill_that_raises_stands_its_slot_down_for_the_cycle_and_the_other_slot_is_served(self):
        w = _World(self, feed=_feed(), timeline=_timeline())
        dfeed, dfeed2, tl = _client("feed"), _client("feed"), _client("timeline")
        err = io.StringIO()
        with mock.patch.object(km, "_delta_parts", side_effect=self._split_raising_for("feed")), redirect_stderr(err):
            km._push([dfeed, tl, dfeed2])                        # returns: nothing escapes
        self.assertEqual(err.getvalue().count("push send feed (feed)"), 1,
                         "one traceback for the fill; the slot's other client is skipped without another")
        self.assertIn("synthetic fill failure", err.getvalue())
        self.assertEqual(dfeed["frames"], []); self.assertEqual(dfeed2["frames"], [])
        self.assertEqual([f["type"] for f in tl["frames"]], ["data", "bars"], "the bars slot is unaffected")
        self.assertIsNone(km._feed_wire, "a fill that raised cached nothing")
        w.feed = _feed(build_id=2)                               # the next build is sound: served
        with redirect_stderr(err):
            km._push([dfeed, tl, dfeed2])
        self.assertEqual([f["type"] for f in dfeed["frames"]], ["feed"]); self.assertEqual([f["type"] for f in dfeed2["frames"]], ["feed"])
        self.assertEqual(err.getvalue().count("push send"), 1, "the sound build logged nothing")

    def test_a_bars_fill_that_raises_stands_the_bars_slot_down_and_the_feed_is_served(self):
        w = _World(self, feed=_feed(), timeline=_timeline())
        tl, dfeed, tl2 = _client("timeline"), _client("feed"), _client("timeline")
        err = io.StringIO()
        with mock.patch.object(km, "_delta_parts", side_effect=self._split_raising_for("bars")), redirect_stderr(err):
            km._push([tl, dfeed, tl2])
        self.assertEqual(err.getvalue().count("push send bars (timeline)"), 1)
        self.assertIn("synthetic fill failure", err.getvalue())
        self.assertEqual([f["type"] for f in tl["frames"]], ["data"], "the lanes frame went from the build section; no bars")
        self.assertEqual([f["type"] for f in tl2["frames"]], ["data"])
        self.assertEqual([f["type"] for f in dfeed["frames"]], ["feed"], "the feed slot is unaffected")
        self.assertIsNone(km._bars_wire)
        w.timeline = _timeline(now=2)
        with redirect_stderr(err):
            km._push([tl, dfeed, tl2])
        self.assertEqual([f["type"] for f in tl["frames"]], ["data", "bars"]); self.assertEqual([f["type"] for f in tl2["frames"]], ["data", "bars"])

    def test_a_board_clients_failed_fill_stands_the_feed_slot_down_not_the_bars(self):
        # the sessions board (app "fleet", the pane's existing name) rides the feed payload: its fill's raise is the
        # FEED slot's, logged once as such, and stands that slot down for the cycle (the second board client skipped
        # without another traceback) while the bars slot is served
        w = _World(self, feed=_feed(), timeline=_timeline())
        board, tl, board2 = _client("fleet"), _client("timeline"), _client("fleet")
        err = io.StringIO()
        with mock.patch.object(km, "_delta_parts", side_effect=self._split_raising_for("feed")), redirect_stderr(err):
            km._push([board, tl, board2])
        self.assertEqual(err.getvalue().count("push send feed (fleet)"), 1, "logged as the feed slot, once")
        self.assertEqual(err.getvalue().count("push send"), 1)
        self.assertIn("synthetic fill failure", err.getvalue())
        self.assertEqual(board["frames"], []); self.assertEqual(board2["frames"], [])
        self.assertEqual([f["type"] for f in tl["frames"]], ["data", "bars"], "the bars slot is served")
        self.assertIsNone(km._feed_wire); self.assertIsNotNone(km._bars_wire)
        w.feed = _feed(build_id=2)
        with redirect_stderr(err):
            km._push([board, tl, board2])
        self.assertEqual([f["type"] for f in board["frames"]], ["feed"]); self.assertEqual([f["type"] for f in board2["frames"]], ["feed"])
        self.assertEqual(err.getvalue().count("push send"), 1, "the sound build logged nothing")

    def test_a_send_that_raises_skips_that_client_and_the_next_is_served(self):
        _World(self, feed=_feed())
        c1, c2 = _client("feed"), _client("feed")
        c1["dlock"] = _RaisingLock()                             # a synthetic raise inside this client's send path
        err = io.StringIO()
        with redirect_stderr(err):
            km._push([c1, c2])
        self.assertIn("push send feed (feed)", err.getvalue()); self.assertIn("synthetic send failure", err.getvalue())
        self.assertEqual(c1["frames"], [])
        self.assertEqual([f["type"] for f in c2["frames"]], ["feed"], "the next client is served")
        self.assertIsNotNone(km._feed_wire, "the fill stood: only the send failed")

    def test_a_whole_frame_whose_encode_raises_leaves_the_slot_for_a_retry(self):
        _World(self, feed=_feed())
        legacy, dfeed = _client("feed", delta=False), _client("feed")   # both take a whole frame on their first send

        def encode_raises(cell):
            raise ValueError("synthetic encode failure")
        err = io.StringIO()
        with mock.patch.object(km._LazyWire, "text", new=encode_raises), redirect_stderr(err):
            km._push([legacy, dfeed])
        self.assertEqual(err.getvalue().count("push send feed (feed)"), 2, "each whole-frame client's send raised, was logged, skipped")
        self.assertIn("synthetic encode failure", err.getvalue())
        self.assertEqual(err.getvalue().count("view-delta feed:"), 1,
                         "the delta client's own fallback (a whole frame) met the same raise; the belt caught it")
        self.assertEqual(legacy["frames"], []); self.assertEqual(dfeed["frames"], [])
        self.assertNotIn(("feed",), legacy["sent"], "the dedup slot was not written: the next cycle retries")
        self.assertNotIn(("feed",), dfeed["sent"]); self.assertNotIn("feed", dfeed.get("dstate", {}))
        self.assertIsNotNone(km._feed_wire, "the fill stood"); self.assertFalse(km._feed_wire[3].materialized())
        km._push([legacy, dfeed])                                # the encode works again: the same build's frame goes
        self.assertEqual([f["type"] for f in legacy["frames"]], ["feed"]); self.assertEqual([f["type"] for f in dfeed["frames"]], ["feed"])
        self.assertNotIn("_keys", dfeed["frames"][0], "no full carries a key list (T278c)")
        self.assertTrue(km._feed_wire[3].materialized())

    def test_the_cycle_loop_survives_a_push_all_that_raises(self):
        err = io.StringIO()
        with mock.patch.multiple(km, **{nm: lambda *a, **k: None for nm in self.TICK_JOBS}), \
                mock.patch.object(km, "_push_all", side_effect=RuntimeError("synthetic push failure")), redirect_stderr(err):
            km._pusher_cycle_jobs(NOW, {}, True)                 # returns: the belt logged it
        self.assertIn("push: ", err.getvalue()); self.assertIn("synthetic push failure", err.getvalue())

    def test_the_wire_section_and_the_belt_are_in_the_source(self):
        src = open(os.path.join(BIN, "romp-kernel"), encoding="utf-8").read()
        push = src[src.index("def _push(targets"):]; push = push[:push.index("\ndef ")]
        i = push.index("for c in targets:")
        self.assertIn('        try:\n            if c["app"] == "timeline" and timeline is not None:', push[i:],
                      "the send stage's belt, around the bars alone since the feed's send moved (2026-10-03)")
        self.assertIn('sys.stderr.write("push send bars (%s): %s\\n"', push[i:])
        self.assertLess(push.index("_send_feed_frames(targets, feed_src, feed)"), push.index("        timeline = None\n"),
                        "the feed's send, called before the timeline section")
        feed = src[src.index("def _send_feed_frames("):]; feed = feed[:feed.index("\ndef ")]
        j = feed.index("for c in targets:")
        self.assertIn('        if c["app"] in ("feed", "fleet"):', feed[j:], "the feed's routing line, moved whole from the send stage")
        self.assertIn("            try:\n                if feed_ms is None:", feed[j:], "the feed's belt, per pane, as the send stage's was")
        self.assertIn('sys.stderr.write("push send feed (%s): %s\\n"', feed[j:])
        jobs = src[src.index("def _pusher_cycle_jobs("):]; jobs = jobs[:jobs.index("\ndef ")]
        i = jobs.index("_push_all(live_map=live_map)")
        self.assertLess(i, jobs.index("except Exception:", i)); self.assertLess(jobs.index("except Exception:", i), jobs.index("finally:", i))


class TheFeedLeavesBeforeTheTimelineBuild(unittest.TestCase):
    """The Feed and Outline panes (apps "feed" and "fleet", both on the feed payload) get the push's feed frame at the end
    of its feed section, before the timeline section builds (2026-10-03). Sent from the send stage after that section, the
    board's frame waited out the Sessions pane's timeline section in every cycle: a rebuild whenever the cached build was
    stale, the whole cold build after a restart. The timeline build here blocks until the test releases it, so the frame
    is seen to leave while the build runs, on a warm kernel and on a cold one, where the Outline pane's first frame carries
    the session rows the Feed pane's early frame lacks. The send stage sends no feed of its own (one feed send per pane per
    push), the other panes' frames are the ones a push without the feed panes sends, and the feed's send time and the
    bars' both count under push.send."""

    def _world(self):
        w = _World(self, feed=_feed(), timeline=_timeline())
        km._built_feed[:] = [("sig",), w.feed, time.time(), time.time()]   # a feed built since the boot: no cards-first pass
        return w

    @staticmethod
    def _named(**clients):
        for name, c in clients.items():
            c["wid"] = "w-" + name
        return clients

    def test_the_feed_panes_get_their_frame_while_the_timeline_build_runs(self):
        w = self._world()
        cs = self._named(tl=_client("timeline"), feed=_client("feed"), outline=_client("fleet"))
        started, release, seen = threading.Event(), threading.Event(), {}

        def timeline_build(now, live_map, sig, connect=False):
            seen.update({n: [f["type"] for f in c["frames"]] for n, c in cs.items()})   # what each pane held as the build began
            started.set()
            release.wait(30)                             # released by the test; the bound only ends a broken run
            return w.timeline
        km._cached_timeline = timeline_build             # _World restores it
        th = threading.Thread(target=km._push, args=([cs["tl"], cs["feed"], cs["outline"]],), daemon=True)   # the Sessions pane first
        th.start()
        try:
            self.assertTrue(started.wait(10), "the push reached its timeline build")
            self.assertEqual(seen, {"tl": [], "feed": ["feed"], "outline": ["feed"]},
                             "the Feed and Outline panes had their frame before the timeline build began; the Sessions pane waits for it")
            self.assertTrue(th.is_alive(), "and the build is still running")
        finally:
            release.set()
            th.join(30)
        self.assertFalse(th.is_alive(), "the push finished once released")
        self.assertEqual([f["type"] for f in cs["tl"]["frames"]], ["data", "bars"], "the lanes, then the bars, after the build")
        self.assertEqual(cs["tl"]["frames"][1], _bars_of(w.timeline), "the bars frame the build makes")
        whole = dict(w.feed, ledgers=[])                 # the push's copy: the build with its ledgers attach (an Outline pane is a target)
        self.assertEqual(cs["feed"]["frames"], [whole], "one feed frame, whole (the first frame to a pane), as the send stage sent it")
        self.assertEqual(cs["outline"]["frames"], [whole], "the same frame to the Outline pane")

    def _one_session_tab(self):
        """One synthetic chat tab, the notes-api world's `web`, so the push's session build runs and the feed section
        attaches its row to the ledgers (the Outline pane's rows): the builder recipe of tests/test_feed_first_cold_push.py,
        every stub and the chat caches restored after."""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, SID + ".jsonl")
        with open(path, "w") as f:
            f.write("x" * 10)
        (Path(tmp) / "names").mkdir(); (Path(tmp) / "state").mkdir()
        session = {"type": "session", "id": SID, "name": "web", "events": [{"kind": "assistant", "uuid": "u0", "md": "m0"}],
                   "status": {"state": "idle", "sinceEpoch": None}, "ledger": None}

        def forget():
            with km._chat_baseline_lock:
                for memo in (km._built_chat, km._prev_chat_events, km._prev_chat_ledger, km._chat_baseline_raced):
                    memo.pop(SID, None)
        self.addCleanup(forget)
        for target, name, value in (
                (km, "_chat_tab_sessions", lambda now, live_map: [{"sid": SID, "name": "web", "path": path, "anchor": SID}]),
                (km, "build_session", lambda sid, now, live_map=None, **kw: json.loads(json.dumps(session))),
                (km, "_comments_frame", lambda sid, live_map: None),
                (km, "_push_subagents", lambda clients, now, live_map: None),
                (km, "NAMES", Path(tmp) / "names"),
                (km.jd, "STATE", Path(tmp) / "state")):
            patch = mock.patch.object(target, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def test_after_a_restart_the_outline_pane_gets_the_session_rows_before_the_timeline_build(self):
        # the class's first test on a cold kernel: no feed built since the boot, the kernel serving, so _feed_first sends the Feed
        # pane its early frame, built before any session build ran and so without the session rows. The regular frame still
        # leaves at the end of the feed section, before the timeline build: the Outline pane's first frame, whole and with
        # the rows, and the Feed pane's delta that adds them. Its wire tuple is filled anew, since the early one has no rows;
        # a helper that reused the early tuple would send the Outline pane, after a restart, a frame without them
        w = self._world()
        km._built_feed[:] = [None, None, 0.0, 0.0]       # no feed built since the boot (_World restores the slot)
        marks = dict(km._BOOT_MARKS)
        km._BOOT_MARKS["firstServe"] = 1.0               # a kernel that is serving
        self.addCleanup(lambda: (km._BOOT_MARKS.clear(), km._BOOT_MARKS.update(marks)))
        self._one_session_tab()
        cs = self._named(tl=_client("timeline"), feed=_client("feed"), outline=_client("fleet"))
        started, release, seen = threading.Event(), threading.Event(), {}

        def timeline_build(now, live_map, sig, connect=False):
            seen.update({n: [dict(f) for f in c["frames"]] for n, c in cs.items()})   # what each pane held as the build began
            started.set()
            release.wait(30)                             # released by the test; the bound only ends a broken run
            return w.timeline
        km._cached_timeline = timeline_build             # _World restores it
        early0 = km._wire_stats.get("feed_first", 0)
        by_wid = {c["wid"]: n for n, c in cs.items()}
        calls, real = [], km._send_slot

        def send_slot(c, ftype, *a, **kw):              # the sends, not the frames: a second send of a build dedups on the wire
            calls.append((by_wid.get(c.get("wid")), ftype, started.is_set()))
            return real(c, ftype, *a, **kw)
        th = threading.Thread(target=km._push, args=([cs["tl"], cs["feed"], cs["outline"]],), daemon=True)
        with mock.patch.object(km, "_send_slot", side_effect=send_slot):
            th.start()
            try:
                self.assertTrue(started.wait(10), "the push reached its timeline build")
                self.assertTrue(th.is_alive(), "and the build is still running")
            finally:
                release.set()
                th.join(30)
        self.assertFalse(th.is_alive(), "the push finished once released")
        self.assertEqual(km._wire_stats.get("feed_first", 0) - early0, 1, "the cold kernel's early pass ran")
        self.assertEqual({n: [f["type"] for f in frames] for n, frames in seen.items()},
                         {"tl": [], "feed": ["feed", "delta"], "outline": ["feed"]},
                         "as the timeline build began: the Feed pane held its early frame and the delta, the Outline pane its first frame")
        early, delta = seen["feed"]
        outline = seen["outline"][0]
        self.assertNotIn("ledgers", early, "the early frame was built before any session build ran")
        self.assertEqual(early, w.feed, "and is otherwise the build, whole")
        rows = outline.get("ledgers") or []
        self.assertEqual([(r["sid"], r["name"]) for r in rows], [(SID, "web")], "the Outline pane's frame carries the session's row")
        self.assertEqual({k: v for k, v in outline.items() if k != "ledgers"}, w.feed, "and is otherwise the whole build")
        self.assertEqual(list(delta["coll"]["ledgers"]["set"].values()), rows, "the delta adds the same rows to the Feed pane")
        self.assertEqual([f["type"] for f in cs["tl"]["frames"]], ["data", "bars"], "the Sessions pane's lanes and bars, after the build")
        self.assertEqual((len(cs["feed"]["frames"]), len(cs["outline"]["frames"])), (2, 1), "and no further feed frame after it")
        self.assertEqual([(n, t) for n, t, after in calls if after and t == "feed"], [],
                         "and no feed send once the timeline build began (the sends, which a frame count cannot see): %r" % calls)

    def test_each_feed_pane_is_sent_once_per_push_and_the_bars_once_per_timeline_pane(self):
        # the send stage must not send the feed a second time: a second send of the same build dedups on the wire, so the
        # frames alone cannot tell; the sends to _send_slot can, across a first build, an unchanged push and a rebuild
        w = self._world()
        cs = self._named(feed=_client("feed"), tl=_client("timeline"), legacy=_client("feed", delta=False), outline=_client("fleet"))
        by_wid = {c["wid"]: n for n, c in cs.items()}
        calls, real = [], km._send_slot

        def send_slot(c, ftype, *a, **kw):
            calls.append((by_wid[c["wid"]], ftype))
            return real(c, ftype, *a, **kw)
        with mock.patch.object(km, "_send_slot", side_effect=send_slot):
            for step in ("first build", "unchanged", "rebuild"):
                if step == "rebuild":
                    w.feed = _feed(build_id=2, asks=[_card(i, text="changed" if i == 1 else None) for i in range(5)])
                    w.timeline = _timeline(nbars=3, now=2)
                n0 = {n: len(c["frames"]) for n, c in cs.items()}
                del calls[:]
                km._push([cs["feed"], cs["tl"], cs["legacy"], cs["outline"]])
                self.assertEqual(sorted(calls), [("feed", "feed"), ("legacy", "feed"), ("outline", "feed"), ("tl", "bars")],
                                 "%s: one slot send per pane, the feed's from the feed section alone" % step)
                went = {n: len(c["frames"]) - n0[n] for n, c in cs.items()}
                self.assertEqual(went, {n: 0 if step == "unchanged" else (2 if n == "tl" and step == "first build" else 1) for n in cs},
                                 "%s: the frames that went" % step)
        self.assertEqual(cs["feed"]["frames"][-1]["type"], "delta", "the rebuild reached the delta pane as a delta")
        self.assertEqual(cs["legacy"]["frames"][-1]["buildId"], 2, "and the whole-frame pane as the whole build")

    def test_a_timeline_build_that_raises_no_longer_holds_the_feed_panes_frame(self):
        # the build section's catch ends the push (one traceback, the send stage skipped): the feed panes were served before it
        self._world()
        cs = self._named(tl=_client("timeline"), feed=_client("feed"), outline=_client("fleet"))

        def timeline_build(now, live_map, sig, connect=False):
            raise RuntimeError("synthetic timeline failure")
        km._cached_timeline = timeline_build
        err = io.StringIO()
        with redirect_stderr(err):
            km._push([cs["tl"], cs["feed"], cs["outline"]])
        self.assertEqual(err.getvalue().count("push build:"), 1); self.assertIn("synthetic timeline failure", err.getvalue())
        self.assertEqual([f["type"] for f in cs["feed"]["frames"]], ["feed"], "the Feed pane was served")
        self.assertEqual([f["type"] for f in cs["outline"]["frames"]], ["feed"], "and the Outline pane")
        self.assertEqual(cs["tl"]["frames"], [], "the Sessions pane, whose build raised, got nothing this push")

    def test_the_other_panes_frames_are_the_ones_a_push_without_feed_panes_sends(self):
        def frames(with_feed_panes):
            self._world()
            cs = self._named(chat=_client("chat"), tl=_client("timeline"))
            extra = [_client("feed"), _client("fleet")] if with_feed_panes else []
            err = io.StringIO()
            with mock.patch.object(km, "_chat_tab_sessions", lambda now, live_map: []), redirect_stderr(err):
                km._push([cs["chat"], cs["tl"]] + extra)
            self.assertNotIn("push build:", err.getvalue(), "the push ran to its end")
            self.assertIn("working", [f["type"] for f in cs["chat"]["frames"]], "the chat pane's dots: the feed section ran")
            self.assertEqual([f["type"] for f in cs["tl"]["frames"]], ["data", "bars"])
            return cs["chat"]["frames"], cs["tl"]["frames"]
        alone, beside = frames(False), frames(True)
        self.assertEqual(beside[0], alone[0], "the chat pane's frames, in order, as without the feed panes")
        self.assertEqual(beside[1], alone[1], "the Sessions pane's frames, in order, as without the feed panes")

    def test_the_feed_send_and_the_bars_send_are_both_booked_under_push_send(self):
        # the feed's send time still counts under push.send, as it did from the send stage, and so does the bars': each send
        # is slowed by one delay, and push.send holds both, while push.feed (the build and the ledgers attach) and
        # push.timeline each stay under one. The stage closes twice in a push, for the feed and then for the bars, and the
        # two closes add into the split's one push.send row. Both sends are slowed and the bound is both delays, so neither
        # close can go missing unseen: with the feed's send alone slowed, the stage read one delay without the bars' close
        slow_s = 0.1
        self._world()
        ps = km._PerfStats()                             # a private stats object: the module's own is left as it was
        real = km._send_slot

        def slow(c, ftype, *a, **kw):
            if ftype in ("feed", "bars"):
                time.sleep(slow_s)
            return real(c, ftype, *a, **kw)
        with mock.patch.object(km, "_PERF_STATS", ps), mock.patch.object(km, "_send_slot", side_effect=slow):
            ps.cycle_begin("pusher")                     # this thread's push is the pusher cycle's, so the split records it
            km._push([_client("feed"), _client("timeline")])
            ps.cycle(0.1)
        split = ps.stage_ring[-1]["stages"]
        self.assertGreaterEqual(split["push.send"]["ms"], 2 * slow_s * 1000,
                                "both sends are booked under push.send, the feed's before the timeline and the bars' after it")
        self.assertLess(split["push.feed"]["ms"], slow_s * 1000, "not under push.feed")
        self.assertLess(split["push.timeline"]["ms"], slow_s * 1000, "nor under push.timeline")


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""build_feed's per-session card memo (T368): a rebuild re-derives only the sessions whose inputs moved.

The pusher keeps the whole feed payload while nothing on the board changes, but any change anywhere rebuilt it
whole, and the rebuild walked every living session's goal tree and per-session derivations (the loop body of
build_feed, now _feed_session_entry) whether or not that session had moved: a cost that scaled with sessions
times goals, not with what changed. The memo (_feed_memo) holds each session's derived entry under a key of every
input the derivation reads (_feed_session_key), invalidated by those inputs alone and never by the clock.

This module drives the REAL build_feed over a hermetic three-session board (the notes-api demo world: web, api
and tests, each with a transcript, a names entry, a live row and a goal store holding one top-level goal) and
pins, per build, how many sessions were derived (/perf builds.feed.memo `derived`) and which component the miss
was attributed to, beside the card the moved input changes:
  * cold: three derivations; unchanged: none; a memoized build equals a from-scratch build byte for byte;
  * one input at a time, each re-deriving ITS session only: a judge verdict (the store file), a user gesture
    (the override journal), a clear (the session's slice of cleared.jsonl), a live-row change, a transcript
    append, a states append, a names rewrite, the hideFromFeed flag;
  * a peer's verdict re-derives the session whose card reads that peer's store (the peers dependency);
  * a peer named by several sessions has its store read once per build for their keys, not once per session that
    names it, and the feed and keys built that way equal the ones built with a take per session;
  * nudge facts re-derive only cards that read the changed node, including foreign node ids; unrelated
    bookkeeping and undisplayed history do not invalidate, and concurrent writes wait for the next snapshot;
  * a deferral record (the ledger's `deferred` map: the Stalled section, the Blocked filing) minted or retired
    for a node re-derives the card that read that exact node id, a foreign-owned id included, and no other;
  * a judge pass beginning or ending: nothing derives while the stores' versions stand; a mid-pass publish and a
    mid-pass journal row re-derive their session at the next build and once more at the pass end; a pass
    beginning between the key's stat and the body's read keys the entry as what it rendered; a rewrite the
    stat does not show reaches the card at the next pass; a journal whose rows the store already holds moves no
    key at a boundary, one whose replay writes (or a live read that cannot say) does;
  * the clock: two builds ten minutes apart derive nothing and differ in `now`, `buildId` and the cards' age
    tint alone (the fold stamps trgb per build; the memo holds nothing clock-derived);
  * the byte bound (FEED_MEMO_BYTES): entries leave oldest first, counted, and the payload stays complete;
  * a departed session's entry leaves with it; GET /perf reports the memo's counters;
  * one session's card build raising is CONTAINED (2026-09-17), the decode of its memoized entry and its key included:
    the other sessions' cards ship, the failure is counted (`failed`, cumulative; `failing`, the sessions whose build is
    failing now) and said once per (session, cause) episode on stderr and as a bell row, the session's previous cards
    are served when the memo holds a decodable entry (never memoized; an entry that no longer decodes is dropped), and
    a build that serves or derives the session ends the episode, so a later fault is said anew.

Harness: tests/test_payload_dedup_invariant.py's world (a hermetic state root the kernel's judge is rebound to,
names/ entries and projects/<launch dir>/<sid>.jsonl transcripts discover finds, a fixed live map, a warm first
build so the session-order adoption sits behind the compared builds), extended to three sessions with goal
stores minted the way tests/test_kernel_goal_cache_wiring.py mints them (jd.apply_plan, jd.rollup_status,
jd.save_goals). The parses stay cold, as the feed reads them (cache-only), so a card here is the store's card.
Synthetic fixtures only: private synthetic sids (the goal-store fixture rule: load_goals replays the per-sid
override journal, so a shared placeholder sid would be re-flagged by other modules' rows), invented text.
"""
import collections
import contextlib
import io
import json
import os
import random
import re
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock
from romp_load import load_source

HERE = os.path.dirname(os.path.realpath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin")
os.environ["ROMP_KERNEL_NO_OPEN"] = "1"
os.environ.setdefault("ROMP_SERVE_TOKEN", "test-token-DO-NOT-USE")
# Hermetic state BEFORE the load: the kernel resolves its state root at import time, and only pytest runs
# conftest's floor (a bare unittest or script run otherwise writes REAL state).
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()
os.environ.pop("ROMP_STATE_DIR", None)  # a live kernel's export outranks the XDG floor
km = load_source("romp_kernel_feed_session_memo", os.path.join(BIN, "romp-kernel"))
jd = km.jd                              # the kernel's judge: the one object build_feed reads stores through

# This module's PRIVATE synthetic sids (never the shared 11111111-2222-... placeholder: see the docstring).
# (a tuple, unpacked below: a session named after the demo's api service assigned a high-entropy string on its
# own line reads as a credential to the secret scanner the pre-push hook runs)
SIDS = ("5f3e2d1c-0b9a-4876-9543-210fedcba001", "5f3e2d1c-0b9a-4876-9543-210fedcba002",
        "5f3e2d1c-0b9a-4876-9543-210fedcba003")
WEB, API, TESTS = SIDS
DOCS = SIDS[0][:-3] + "004"             # a fourth synthetic sid for the transcript-less row case alone: no names entry, no transcript
NAME_OF = {WEB: "web", API: "api", TESTS: "tests"}
COLOR_OF = {WEB: "#1EA1EB", API: "#E67E22", TESTS: "#2ECC71"}
GOAL_OF = {WEB: "wire the notes-api web client", API: "add the notes-api list endpoint",
           TESTS: "cover the notes-api list endpoint"}
NOW = 1781100000
T0 = NOW - 3600                         # the goals' mint time: a one-hour age sits inside the tint's fade window


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")


def uline(t, text, uuid, parent=None):
    return {"type": "user", "timestamp": iso(t), "uuid": uuid, "parentUuid": parent,
            "promptSource": "typed", "message": {"role": "user", "content": text}}


def aline(t, text, uuid, parent=None, stop="end_turn"):
    return {"type": "assistant", "timestamp": iso(t), "uuid": uuid, "parentUuid": parent,
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}],
                        "stop_reason": stop}}


def _dump(feed):
    """The payload's serialization with the declared clock fields stripped: the dedup's comparison."""
    return json.dumps({k: v for k, v in feed.items() if k not in km._DEDUP_VOLATILE}, sort_keys=True, default=str)


def _without_tints(feed):
    """The stripped payload with every card's and tree row's age tint removed, for the clock comparison."""
    f = json.loads(_dump(feed))
    for c in f["asks"]:
        c.pop("trgb", None)
        for r in c.get("tree") or []:
            r.pop("trgb", None)
    return json.dumps(f, sort_keys=True)


def _reset_memo():
    """The memo empty and its counters at zero: every test starts cold. A kernel without the memo (the base commit
    this change's red-first run pins against) has nothing to reset: the walked-sessions pin below then runs red on
    its own assertion rather than erroring here. The card anchor walk's held aggregates (2026-10-06) go too, where the
    kernel has them, so a from-scratch build walks every turn."""
    held = getattr(km, "_FEED_SEG_HELD", None)
    if held is not None:
        with km._FEED_SEG_LOCK:
            held.clear()
            for k in km._FEED_SEG_STATS:
                km._FEED_SEG_STATS[k] = 0
    if not hasattr(km, "_feed_memo"):
        return
    with km._feed_memo_lock:
        km._feed_memo.clear()
        st = km._FEED_MEMO_STATS
        for k in ("hit", "miss", "evict", "derived", "entries", "bytes", "failed", "coldLive", "coldFlip"):
            if k in st:                           # zero what the kernel defines, never plant a key: an unconditional write
                st[k] = 0                         # seeded coldLive/coldFlip into a kernel without them, and the exact
                #                                   key-set pin below then passed on that kernel (review find, 2026-09-18)
        for k in st["miss_by"]:
            st["miss_by"][k] = 0
        for k in st.get("row_by", {}):        # the row miss's per-position attribution (2026-09-18)
            st["row_by"][k] = 0
        getattr(km, "_FEED_DERIVE_FAILED", {}).clear()


def _memo_snapshot():
    """(the entries, the counters) as they stand, so a test can hand the process back what it found; with them the card
    anchor walk's held aggregates and their counters, where the kernel has them (2026-10-06)."""
    if not hasattr(km, "_feed_memo"):
        return None
    with km._feed_memo_lock:
        snap = (dict(km._feed_memo), json.loads(json.dumps(km._FEED_MEMO_STATS)),
                dict(getattr(km, "_FEED_DERIVE_FAILED", {})))
    held = getattr(km, "_FEED_SEG_HELD", None)
    if held is not None:
        with km._FEED_SEG_LOCK:
            snap += (collections.OrderedDict(held), dict(km._FEED_SEG_STATS))
    return snap


def _memo_restore(snap):
    if snap is None:
        return
    entries, stats, failed = snap[:3]
    if len(snap) > 3:
        with km._FEED_SEG_LOCK:
            km._FEED_SEG_HELD.clear()
            km._FEED_SEG_HELD.update(snap[3])
            km._FEED_SEG_STATS.clear()
            km._FEED_SEG_STATS.update(snap[4])
    with km._feed_memo_lock:
        km._feed_memo.clear()
        km._feed_memo.update(entries)
        km._FEED_MEMO_STATS.clear()
        km._FEED_MEMO_STATS.update(stats)
        if hasattr(km, "_FEED_DERIVE_FAILED"):
            km._FEED_DERIVE_FAILED.clear()
            km._FEED_DERIVE_FAILED.update(failed)


class _Board(unittest.TestCase):
    """The three-session world; every test builds the REAL build_feed over it."""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        td = Path(self.td.name)
        proj = td / "projects"
        names = td / "names"
        names.mkdir()
        self.tpath, self.cdir = {}, {}
        for sid in SIDS:
            cdir = td / ("launch-" + NAME_OF[sid])
            cdir.mkdir()
            pdir = proj / re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(str(cdir)))
            pdir.mkdir(parents=True)
            tp = pdir / (sid + ".jsonl")
            tp.write_text(self._transcript_body(sid))
            (names / sid).write_text("%s\t%s\t%s\n" % (NAME_OF[sid], cdir, COLOR_OF[sid]))
            self.tpath[sid], self.cdir[sid] = tp, cdir
        self.saved = (jd.STATE, jd.PROJECTS, km.NAMES, km._GLOBAL_CLAUDE_MD)
        self.saved_memo = _memo_snapshot()        # the memo and its counters, restored in tearDown
        # The kernel's judge is ONE module object for every test module in the process, so its STATE (goals,
        # override journals, cleared.jsonl, session-order.json) is a directory the whole run shares. This board
        # builds over ITS root and nothing else: _rebind_state moves GOALDIR and every derived dir with it.
        jd._rebind_state(td)
        jd.PROJECTS = proj
        km.NAMES = jd.NAMES
        km._GLOBAL_CLAUDE_MD = td / "no-global-claude.md"
        km._live_scope.names = None               # no cycle snapshot: the names registry is read from the files
        km._live_scope.snapshot = None
        for sid in SIDS:
            self._mint(sid, GOAL_OF[sid])
        # Fixed rows, so the stub itself contributes nothing clock-derived (the dedup invariant's idiom).
        self.live = {sid: self._row() for sid in SIDS}
        # A session's FIRST build adopts it into the persisted session order (feed `order` reads that file
        # before _ordered appends the newcomer), so the first sight is a genuine change; warm once so every
        # compared build is post-adoption, then start the memo cold.
        jd._discover_cache.clear()
        km.build_feed(NOW - 1, self.live)
        _reset_memo()

    def tearDown(self):
        _memo_restore(self.saved_memo)
        jd._rebind_state(self.saved[0])
        jd.PROJECTS, km.NAMES, km._GLOBAL_CLAUDE_MD = self.saved[1:]
        km._live_scope.names = None
        km._live_scope.snapshot = None
        jd._discover_cache.clear()
        self.td.cleanup()

    # ── the world's writers ──
    @staticmethod
    def _transcript_body(sid):
        """The fixture's two-exchange transcript: the opening request and the reply that ends the turn."""
        return "\n".join(json.dumps(r) for r in [
            uline(T0, "start on: " + GOAL_OF[sid], "u1"),
            aline(T0 + 40, "On it.", "a1", "u1"),
        ]) + "\n"

    @staticmethod
    def _row():
        return {"state": "idle", "since": NOW - 100, "model": "", "effort": "", "context": None,
                "compactPct": None, "color": None}

    @staticmethod
    def _mint(sid, text):
        """One top-level goal, minted the way the planner mints (apply_plan), rolled up and saved: the store
        the kernel's judge loads (tests/test_kernel_goal_cache_wiring.py's idiom)."""
        s = {"rompUuid": sid, "seq": 0, "placementsV": jd.PLACEMENTS_V, "nodes": {}, "placements": {},
             "status": {}}
        jd.apply_plan(s, "s1", T0, [{"do": "mint", "why": "the request that opened the session", "text": text}], [])
        jd.rollup_status(s, session_closed=False)
        jd.save_goals(sid, s)

    @staticmethod
    def _complete(sid, t=NOW - 30):
        """A JUDGE VERDICT: the closer records the goal done and rolls the store up with the session's turn
        closed, which settles the top (rollup_status records the settle verdict itself) so the card enters
        Completed; the publish moves the store file."""
        s = jd.load_goals(sid)
        nd = s["nodes"][sid + ":g1"]
        assert jd.record_verdict(s, nd, "romp", "done", t, why="Shipped."), "the done verdict passed the gate"
        jd.rollup_status(s, session_closed=True, now=t)
        jd.save_goals(sid, s)

    @staticmethod
    def _publish_raw(sid, text, **node):
        """A store republished whole in the judge's file shape (the fault-boundary tests' fixture), for a node
        shape apply_plan does not mint here (a goal carrying a sender's origin)."""
        gid = sid + ":g1"
        nd = {"id": gid, "parentId": None, "t": T0, "mt": T0, "text": text, "nodeComplete": False,
              "blocked": False, "cleared": False, "trail": ["s1"], "log": []}
        nd.update(node)
        store = {"rompUuid": sid, "seq": 1, "rev": 7, "placementsV": jd.PLACEMENTS_V, "placements": {},
                 "nodes": {gid: nd}, "status": {gid: "working"}, "lastNode": gid}
        p = jd.GOALDIR / (sid + ".json")
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(store))
        os.replace(tmp, p)                    # the atomic publish every store writer uses

    # ── the reads ──
    def _build(self, now=NOW):
        return km.build_feed(now, self.live)

    def _delta(self, fn):
        """(the memo counters' movement over fn(), fn's result): hit / miss / derived / evict and the non-zero
        miss attributions, by key component (miss_by) and, for a row miss, by the row position that moved (row_by,
        2026-09-18)."""
        b = km._feed_memo_report()
        bm, br = b["miss_by"], b.get("row_by", {})
        out = fn()
        a = km._feed_memo_report()
        d = {k: a[k] - b[k] for k in ("hit", "miss", "derived", "evict")}
        d["miss_by"] = {k: v - bm.get(k, 0) for k, v in a["miss_by"].items() if v - bm.get(k, 0)}
        d["row_by"] = {k: v - br.get(k, 0) for k, v in a.get("row_by", {}).items() if v - br.get(k, 0)}
        return d, out

    @staticmethod
    def _cards(feed):
        return {a["itemId"]: a for a in feed["asks"]}


class ColdWarmAndFromScratch(_Board):
    def test_a_cold_build_derives_every_session_and_an_unchanged_rebuild_derives_none(self):
        d, f1 = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"]), (3, 0), d)
        self.assertEqual(d["miss"], d["derived"], "miss and derived count the same event: one per derivation")
        self.assertEqual(d["miss_by"], {"cold": 3}, "a session with no entry misses under `cold`")
        self.assertEqual(sorted(self._cards(f1)), sorted(sid + ":g1" for sid in SIDS), "one card per goal")
        self.assertEqual({a["column"] for a in f1["asks"]}, {"working"})
        d, f2 = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"]), (0, 3), d)
        self.assertEqual(_dump(f1), _dump(f2), "a served build is the derived build, byte for byte")
        rep = km._feed_memo_report()
        self.assertEqual(rep["entries"], 3)
        self.assertEqual(rep["bytes"], sum(e[2] for e in km._feed_memo.values()))
        self.assertGreater(rep["bytes"], 0)

    def test_one_sessions_store_publish_re_derives_that_session_alone_and_equals_a_from_scratch_build(self):
        before = self._cards(self._build())
        self.assertIsNone(before[API + ":g1"]["doneConfirming"])
        self._complete(API)                   # the closer's verdict lands in api's store
        d, memoized = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"]), (1, 2), d)
        self.assertEqual(d["miss_by"], {"store": 1}, "the store file moved and nothing else")
        cards = self._cards(memoized)
        self.assertEqual(cards[API + ":g1"]["column"], "completed", "the verdict reached the card")
        self.assertEqual(cards[API + ":g1"]["distillState"], "completed")
        self.assertEqual(cards[WEB + ":g1"]["column"], "working")
        self.assertEqual(cards[TESTS + ":g1"]["column"], "working")
        _reset_memo()                         # the same clock, nothing memoized: every session derived afresh
        d, scratch = self._delta(self._build)
        self.assertEqual(d["derived"], 3, d)
        self.assertEqual(_dump(memoized), _dump(scratch),
                         "two served entries beside one derivation must equal three derivations, byte for byte")


class HostRegistryProgress(_Board):
    """Host journal bookkeeping and every registry field the feed never reads leave the cards cached; the fields it
    reads still re-derive their session (the `reg` component is _feed_reg_sig's allow-list, 2026-09-18); a
    transcript-less live row's registry-derived path moves its key under `transcript`, not `reg`."""

    @staticmethod
    def _publish_registry(sid, record):
        path = jd.STATE / "sdk" / (sid + ".json")
        path.parent.mkdir(exist_ok=True)
        pending = path.with_suffix(".tmp")
        pending.write_text(json.dumps(record))
        os.replace(pending, path)
        return path

    def test_host_progress_replacements_keep_all_sessions_cached_and_match_a_fresh_build(self):
        record = {"sid": WEB, "name": "web", "spawnedAt": T0}
        self._publish_registry(WEB, record)
        before = self._build()
        for progress in ({"hostAck": {"host": "1:2", "offset": 10}},
                         {"hostAck": {"host": "1:2", "offset": 20}, "hostLogPos": {"pos": 3}},
                         {}):
            with self.subTest(progress=progress):
                self._publish_registry(WEB, dict(record, **progress))
                delta, cached = self._delta(self._build)
                self.assertEqual((delta["derived"], delta["hit"]), (0, 3), delta)
                self.assertEqual(delta["miss_by"], {})
                self.assertEqual(_dump(cached), _dump(before))
                _reset_memo()
                self.assertEqual(_dump(cached), _dump(self._build()),
                                 "skipping host bookkeeping must preserve the real feed payload")

    def test_other_registry_content_invalidates_only_its_session(self):
        """The two registry fields a derivation reads (the allow-list: the launch ledger and the CLI epoch) re-derive
        their session once each and a from-scratch build agrees; a field nobody reads is the next test's case."""
        record = {"sid": API, "name": "api", "spawnedAt": T0}
        self._publish_registry(API, record)
        self._build()
        for fields in ({"spawnedAt": T0 + 10}, {"bgLedger": [{"toolUseId": "toolu_9", "deadlineEpoch": T0 + 99}]}):
            with self.subTest(fields=fields):
                record.update(fields)
                self._publish_registry(API, record)
                delta, cached = self._delta(self._build)
                self.assertEqual((delta["derived"], delta["hit"]), (1, 2), delta)
                self.assertEqual(delta["miss_by"], {"reg": 1})
                _reset_memo()
                self.assertEqual(_dump(cached), _dump(self._build()))

    def test_bookkeeping_the_feed_never_reads_keeps_every_session_cached_and_matches_a_fresh_build(self):
        """The registry fields no feed derivation reads move no key: a result's cost watermark, the Stop hook's
        settle stamp and opener, the echo and queue mirrors, the bgTasks mirror, the cron records, a pending ask, a
        field nobody reads. The `reg` component takes the record's state and its allow-listed fields alone
        (_feed_reg_sig, 2026-09-18); before, it folded every field but the host journal's, and each of these writes
        re-derived the session's cards though no card reads them. The two payload equalities are a regression belt,
        not the proof that the body reads none of these: this board has no SDK backend and no live snapshot, so
        _bg_live_norm answers [] before it reaches the ledger and the parse is cache-only, which makes the
        equalities hold whatever the body reads. The proof is the census in tests/test_feed_memo_inputs.py
        (RegAllowList): every registry field read anywhere in the kernel or the judge is classified, and the fields
        the feed's readers name ARE the allow-list."""
        record = {"sid": WEB, "name": "web", "spawnedAt": T0}
        self._publish_registry(WEB, record)
        before = self._build()
        for fields in ({"costState": {"total": 1.25, "tokens": {"in": 10}, "t": T0 + 5}},
                       {"lastStopAt": T0 + 6, "lastTurnOpener": "human"},
                       {"echoes": [{"text": "hello", "t": T0 + 7}]},
                       {"queue": ["next"], "queueMeta": [{"text": "next"}]},
                       {"bgTasks": [{"toolUseId": "toolu_1", "desc": "a shell", "since": T0 + 8}]},
                       {"sessionCrons": [], "sessionCronsAt": T0 + 9},
                       {"pendingAsk": True},
                       {"futureDisplayField": "changed"}):
            with self.subTest(fields=fields):
                record.update(fields)
                self._publish_registry(WEB, record)
                delta, cached = self._delta(self._build)
                self.assertEqual((delta["derived"], delta["hit"]), (0, 3), delta)
                self.assertEqual(delta["miss_by"], {})
                self.assertEqual(_dump(cached), _dump(before))
                _reset_memo()
                self.assertEqual(_dump(cached), _dump(self._build()),
                                 "skipping bookkeeping the feed never reads must preserve the real payload")

    def test_a_transcript_less_live_rows_registry_path_move_re_derives_it_once_under_transcript(self):
        """A live SDK session discover cannot see yet (no names entry, no transcript on disk) takes its row from the
        registry record through _sdk_sess: cwd and lastSid name its transcript path, name its name. `reg` no longer
        folds those fields (the allow-list), so the path rides the `transcript` component as a string beside the
        file's identity (2026-09-18): a cwd move between two directories with no transcript, the same identity (None)
        at both, re-derives the session once under `transcript` alone, and a from-scratch build agrees. The SDK
        backend singleton is built once per process over the first test's state root and never rebuilt, so its
        `owns` (the record's existence under ITS root) cannot see this board's record; a thin proxy owns the sid and
        hands every other call to the real backend, so the row-building path is the kernel's own."""
        real = km._sdk()

        class _Owner:
            def owns(self, sid):
                return sid == DOCS or bool(real and real.owns(sid))

            def __getattr__(self, name):
                return getattr(real, name)

        dirs = [Path(self.td.name) / ("launch-docs-" + tag) for tag in ("a", "b")]
        for d in dirs:
            d.mkdir()
        record = {"sid": DOCS, "name": "docs", "cwd": str(dirs[0]), "spawnedAt": T0}
        self._publish_registry(DOCS, record)
        self.live[DOCS] = self._row()
        with mock.patch.object(km, "_sdk", lambda: _Owner()):
            rows = {s["sid"]: s for s in km._alive_sessions(NOW, self.live)}
            self.assertEqual(rows[DOCS]["path"], str(jd._proj_dir(str(dirs[0])) / (DOCS + ".jsonl")),
                             "the row's path is the record's cwd resolved the way discover resolves a launch dir")
            self.assertFalse(os.path.exists(rows[DOCS]["path"]), "no transcript at the first path")
            self._build()                                     # the newcomer's first sight: adopted and derived cold
            delta, _ = self._delta(self._build)
            self.assertEqual((delta["derived"], delta["hit"]), (0, 4), delta)
            self.assertEqual(delta["miss_by"], {})
            record["cwd"] = str(dirs[1])
            self._publish_registry(DOCS, record)
            delta, cached = self._delta(self._build)
            self.assertEqual((delta["derived"], delta["hit"]), (1, 3), delta)
            self.assertEqual(delta["miss_by"], {"transcript": 1},
                             "the path string moved under transcript; the identity is None at both and reg holds")
            _reset_memo()
            self.assertEqual(_dump(cached), _dump(self._build()))

    def test_missing_empty_object_and_unreadable_registry_remain_distinct(self):
        self._build()
        path = self._publish_registry(WEB, {})
        delta, _ = self._delta(self._build)
        self.assertEqual((delta["derived"], delta["hit"]), (1, 2), delta)
        self.assertEqual(delta["miss_by"], {"reg": 1})
        path.write_text("")
        delta, _ = self._delta(self._build)
        self.assertEqual((delta["derived"], delta["hit"]), (1, 2), delta)
        self.assertEqual(delta["miss_by"], {"reg": 1})
        path.write_text("not json")
        delta, _ = self._delta(self._build)
        self.assertEqual((delta["derived"], delta["hit"]), (0, 3), delta)
        self.assertEqual(delta["miss_by"], {}, "both invalid forms have the same unreadable state")
        path.unlink()
        delta, _ = self._delta(self._build)
        self.assertEqual((delta["derived"], delta["hit"]), (1, 2), delta)
        self.assertEqual(delta["miss_by"], {"reg": 1})


class EveryInputMovesItsSessionOnly(_Board):
    """Each writer below is one of the events the key covers; each re-derives exactly the session it touched,
    under exactly its label, and the card shows the change."""

    def test_a_user_gesture_journaled_as_an_override_row(self):
        self._build()
        # the user resolves web's card: _resolve_node journals the gesture BEFORE its store save (the journal
        # is the durable truth load_goals replays); here the journal row alone, the store file untouched
        jd.append_override(WEB, WEB + ":g1", "resolve", NOW - 20)
        d, f = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"]), (1, 2), d)
        self.assertEqual(d["miss_by"], {"store": 1}, "the override journal is part of the store identity")
        card = self._cards(f)[WEB + ":g1"]
        # the replayed resolve is a done verdict on a top the session still holds as its focus: the settle gate
        # keeps the column Working and the card wears the "done, confirming" cue (rollup's confirming export)
        self.assertTrue(card["doneConfirming"], "the replayed resolve reached the card")
        self.assertEqual(card["column"], "working")
        d, _ = self._delta(self._build)
        self.assertEqual(d["derived"], 0, "the replay is idempotent and the journal stands: a hit")

    def test_a_clear_row_for_one_card(self):
        self._build()
        with (jd.STATE / "cleared.jsonl").open("a") as fh:      # the ledger row the clear handler appends
            fh.write(json.dumps({"id": TESTS + ":g1", "t": NOW - 10, "op": "clear"}) + "\n")
        d, f = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"]), (1, 2), d)
        self.assertEqual(d["miss_by"], {"cleared": 1}, "the ledger is keyed by the session's own slice")
        self.assertNotIn(TESTS + ":g1", self._cards(f), "the cleared card is gone")
        self.assertEqual(sorted(self._cards(f)), sorted([WEB + ":g1", API + ":g1"]))
        self.assertEqual(f["dismissedCount"], 1)

    def test_a_live_row_change(self):
        self._build()
        self.live[API] = dict(self._row(), state="working")     # the row's state: perm_state, the warm gate (a working row
        d, f = self._delta(self._build)                          # with a cold parse asks for the background warm, which the
        self.assertEqual((d["derived"], d["hit"]), (1, 2), d)   # empty client set stands down)
        self.assertEqual(d["miss_by"], {"row": 1})
        self.assertEqual(d["row_by"], {"state": 1}, "a row miss names the row position that moved (2026-09-18)")
        self.assertEqual(len(f["asks"]), 3)

    def test_each_read_row_field_moves_the_row_under_its_own_position(self):
        """The since, the billing and the subagent positions, one at a time (2026-09-18): each a row miss of the one
        session, attributed to its own position and no other. The since case exercises no warm path."""
        self._build()
        self.live[API] = dict(self._row(), since=NOW - 50)      # the state's own start moved
        d, _ = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"], d["miss_by"], d["row_by"]), (1, 2, {"row": 1}, {"since": 1}), d)
        self.live[API] = dict(self.live[API], authLive="login")   # the CLI's init reported which account bills
        d, _ = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"], d["miss_by"], d["row_by"]), (1, 2, {"row": 1}, {"billing": 1}), d)
        self.live[API] = dict(self.live[API], subagents=[{"type": "general-purpose", "since": NOW - 30,
                                                          "agentId": "a1b2c3d4e5f6"}])   # a subagent started
        d, _ = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"], d["miss_by"], d["row_by"]), (1, 2, {"row": 1}, {"agents": 1}), d)
        d, _ = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"], d["row_by"]), (0, 3, {}), "the moved row stands: a hit")

    def test_a_background_agents_tool_call_moves_no_key(self):
        """A background agent's every tool call rewrites its task row's lastTool; no card reads it, so the key holds
        and the session is served (2026-09-18). Under the whole-row fold the field rode the key and the session was
        re-derived in whatever cycle next saw the row."""
        task = {"desc": "index the notes", "type": "local_agent", "since": NOW - 50, "toolUseId": "tu_1",
                "lastTool": "Read", "taskId": "a1b2c3d4e5f6"}
        self.live[API] = dict(self._row(), bgTasks=[task])
        self._build()
        self.live[API] = dict(self._row(), bgTasks=[dict(task, lastTool="Bash")])   # the agent called another tool
        d, f = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"], d["miss_by"]), (0, 3, {}), d)
        self.assertEqual(len(f["asks"]), 3)

    def test_a_context_count_moves_no_key(self):
        """The context refresh after a landed turn (on connect, on a model switch) moves ctxTokens and context on
        the row; no card reads them (2026-09-18)."""
        self.live[API] = dict(self._row(), ctxTokens=120000, context=60)
        self._build()
        self.live[API] = dict(self._row(), ctxTokens=125000, context=62)   # the next context refresh
        d, _ = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"], d["miss_by"]), (0, 3, {}), d)

    def test_an_unread_row_field_moves_no_key(self):
        """The model badge is the chat chip's fact (_chat_build_sig folds it), not a card's (2026-09-18)."""
        self._build()
        self.live[API] = dict(self._row(), model="opus")
        d, _ = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"], d["miss_by"]), (0, 3, {}), d)

    def test_a_row_miss_is_attributed_to_every_position_that_moved_and_a_shape_change_to_presence(self):
        """_feed_memo_miss on synthetic keys (2026-09-18): two rows apart at two positions count under both (row_by's
        sum can exceed miss_by's row); a row on one side only, or of another shape, counts under `presence`, a bucket
        distinct from miss_by's `live` (the live tail's revision)."""
        labels = km._FEED_MEMO_LABELS
        i = labels.index("row")
        base = [None] * len(labels)
        a, b = list(base), list(base)
        a[i] = km._feed_row_key(dict(self._row()))
        b[i] = km._feed_row_key(dict(self._row(), state="working", authLive="login"))
        d, labs = self._delta(lambda: km._feed_memo_miss(tuple(a), tuple(b)))
        self.assertEqual((labs, d["miss_by"], d["row_by"]), (("row",), {"row": 1}, {"state": 1, "billing": 1}))
        d, labs = self._delta(lambda: km._feed_memo_miss(tuple(base), tuple(a)))
        self.assertEqual((labs, d["miss_by"], d["row_by"]), (("row",), {"row": 1}, {"presence": 1}), "the row appeared")
        d, labs = self._delta(lambda: km._feed_memo_miss(tuple(a), tuple(base)))
        self.assertEqual((labs, d["row_by"]), (("row",), {"presence": 1}), "the row left")
        d, labs = self._delta(lambda: km._feed_memo_miss(tuple(a), tuple(a)))
        self.assertEqual((labs, d["row_by"]), ((), {}), "an equal row moves nothing")

    def test_a_transcript_append(self):
        self._build()
        with self.tpath[WEB].open("a") as fh:
            fh.write(json.dumps(uline(NOW - 5, "and the pagination", "u2", "a1")) + "\n")
        d, f = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"]), (1, 2), d)
        self.assertIn("transcript", d["miss_by"])
        self.assertTrue(set(d["miss_by"]) <= {"transcript", "parse"},
                        "an append moves the transcript identity (and the parse bit when a parse was cached): %r"
                        % d["miss_by"])
        self.assertEqual(len(f["asks"]), 3)

    def test_a_states_append(self):
        self._build()
        jd.STATESDIR.mkdir(parents=True, exist_ok=True)
        with (jd.STATESDIR / (API + ".jsonl")).open("a") as fh:   # a producer's state row
            fh.write(json.dumps({"t": NOW - 5, "state": "idle"}) + "\n")
        d, f = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"]), (1, 2), d)
        self.assertEqual(d["miss_by"], {"states": 1})
        self.assertEqual(len(f["asks"]), 3)

    def test_a_names_rewrite(self):
        self._build()
        (jd.NAMES / TESTS).write_text("tests\t%s\t#123456\n" % self.cdir[TESTS])   # the session recolored
        d, f = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"]), (1, 2), d)
        self.assertEqual(d["miss_by"], {"names": 1})
        self.assertEqual(self._cards(f)[TESTS + ":g1"]["color"], {"bg": "#123456", "fg": "#ffffff"})
        self.assertEqual(self._cards(f)[WEB + ":g1"]["color"], {"bg": COLOR_OF[WEB], "fg": "#ffffff"})

    def test_the_hide_from_feed_flag(self):
        self._build()
        flags = jd.STATE / "session-flags.json"
        flags.write_text(json.dumps({API: {"hideFromFeed": True}}))
        d, f = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"]), (1, 2), d)
        self.assertEqual(d["miss_by"], {"hide": 1})
        self.assertNotIn(API, {a["sid"] for a in f["asks"]}, "a muted session's cards vanish")
        self.assertEqual(sorted(self._cards(f)), sorted([WEB + ":g1", TESTS + ":g1"]))
        d, _ = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"]), (0, 3), "the muted session's (empty) entry serves too")
        flags.write_text(json.dumps({}))
        d, f = self._delta(self._build)
        self.assertEqual((d["derived"], d["miss_by"]), (1, {"hide": 1}), d)
        self.assertIn(API + ":g1", self._cards(f), "unmuted: the card is back")

    def test_a_peers_verdict_re_derives_the_card_that_reads_its_store(self):
        """api's goal was delegated from web (its origin names web's goal): the card's origin badge reads WEB's
        store, so a verdict in web's store must re-derive api's card too, or a hit would serve a badge a judge
        has moved. The key's `peers` component re-evaluates the peers the previous derivation recorded."""
        self._build()
        self._publish_raw(API, GOAL_OF[API], origin={"peer": WEB, "goalId": WEB + ":g1"})
        d, f = self._delta(self._build)
        self.assertEqual((d["derived"], d["miss_by"]), (1, {"store": 1}), d)
        card = self._cards(f)[API + ":g1"]
        self.assertTrue(card["origin"]["live"], "web's goal is open: the badge reads live")
        # That derivation read web for the FIRST time, so web's facts were not taken before the read (a publish
        # landing mid-read could pair a new key with old content): the stored key is unsettled, and the next build
        # re-derives api once more with web's facts taken before the read, then hits.
        peers_at = km._FEED_MEMO_LABELS.index("peers")
        self.assertEqual(km._feed_memo_get(API)[0][peers_at], km._FEED_PEERS_UNSETTLED,
                         "a peer first read by this derivation leaves the key unsettled")
        d, _ = self._delta(self._build)
        self.assertEqual((d["derived"], d["miss_by"]), (1, {"peers": 1}), "the settling derivation: %r" % d)
        self.assertEqual(km._feed_memo_get(API)[0][peers_at][0][0], WEB,
                         "api's key names web, with facts taken before the read")
        d, _ = self._delta(self._build)
        self.assertEqual(d["derived"], 0, "the peer's facts stand: a hit")
        self._complete(WEB)                   # the verdict lands in WEB's store, not api's
        d, f = self._delta(self._build)
        self.assertEqual(d["derived"], 2, "web (its store) and api (its peer's store): %r" % d)
        self.assertEqual(d["miss_by"], {"store": 1, "peers": 1})
        self.assertEqual(self._cards(f)[WEB + ":g1"]["column"], "completed")
        self.assertFalse(self._cards(f)[API + ":g1"]["origin"]["live"], "the badge dimmed with the sender's goal")
        self.assertEqual(self._cards(f)[TESTS + ":g1"]["column"], "working")


# Two sender sessions no longer on the board (a goal store each, no names entry, no transcript, no live row), private to
# the class below; derived from the module's own sids, as DOCS is.
PEER = SIDS[0][:-3] + "005"
PEER2 = SIDS[0][:-3] + "006"


class APeerIsReadOncePerBuild(_Board):
    """Every session's key carries the facts of each peer its previous derivation named (the `peers` component), and
    those facts include whether the peer's store READS, taken through load_goals_shared, which reads the whole file and
    compares it with its cached copy even when the cache hits. Each session used to take its own, so a build read a
    peer's store once per session naming it, whether the session's cards were then served or derived. The facts are
    now taken once per peer per build (_feed_peer_facts_once, 2026-10-15) and shared by every key naming the peer.

    The world: web, api and tests each hold a goal delegated from PEER (the origin badge reads PEER's store), and tests
    holds a second goal delegated from PEER2, so one peer is named by three sessions and the other by one. Reads are
    counted at jd._disk_read, the one place a store file's bytes are read, by store path."""

    def setUp(self):
        super().setUp()
        self._mint(PEER, "plan the notes-api release")
        self._mint(PEER2, "review the notes-api schema")
        for sid in (WEB, API):
            self._publish_raw(sid, GOAL_OF[sid], origin={"peer": PEER, "goalId": PEER + ":g1"})
        self._publish_two(TESTS, ((GOAL_OF[TESTS], PEER), ("cover the notes-api schema review", PEER2)))
        self.peer_path = {p: str(jd.GOALDIR / (p + ".json")) for p in (PEER, PEER2)}

    @staticmethod
    def _publish_two(sid, goals):
        """_publish_raw's store shape with one top-level goal per (text, sender) pair, each delegated from its sender's
        g1."""
        nodes, status = {}, {}
        for i, (text, peer) in enumerate(goals, 1):
            gid = "%s:g%d" % (sid, i)
            nodes[gid] = {"id": gid, "parentId": None, "t": T0, "mt": T0, "text": text, "nodeComplete": False,
                          "blocked": False, "cleared": False, "trail": ["s1"], "log": [],
                          "origin": {"peer": peer, "goalId": peer + ":g1"}}
            status[gid] = "working"
        store = {"rompUuid": sid, "seq": 1, "rev": 7, "placementsV": jd.PLACEMENTS_V, "placements": {},
                 "nodes": nodes, "status": status, "lastNode": gid}
        p = jd.GOALDIR / (sid + ".json")
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(store))
        os.replace(tmp, p)

    def _counted_build(self):
        """(the memo counters' movement, the feed, store reads per peer, facts takes per peer) of one build."""
        reads, takes = collections.Counter(), collections.Counter()
        real_read, real_facts = jd._disk_read, km._feed_peer_facts

        def read(fd, path_s):
            reads[path_s] += 1
            return real_read(fd, path_s)

        def facts(p, cleared_by_sid):
            takes[p] += 1
            return real_facts(p, cleared_by_sid)

        # the shared cache's settled hit off (jd._store_stamp_settled): every take of a peer's store then reads it, so a read
        # counts a take, as it did before the settled hit (2026-10-26) answered a take of an unchanged store with no read
        with mock.patch.object(jd, "_disk_read", read), mock.patch.object(km, "_feed_peer_facts", facts), \
                mock.patch.object(jd, "_store_stamp_settled", lambda ctime_ns: False):
            d, feed = self._delta(self._build)
        return (d, feed, {p: reads[self.peer_path[p]] for p in (PEER, PEER2)},
                {p: takes[p] for p in (PEER, PEER2)})

    def _settle(self):
        """Three builds to the memo's steady state, the last returned: the first derives every session cold (each
        derivation names its peers for the first time, so each key is left unsettled), the second derives each once
        more with the peers' facts taken before the read, the third serves all three from the memo."""
        d, _, _, _ = self._counted_build()
        self.assertEqual((d["derived"], d["miss_by"]), (3, {"cold": 3}), d)
        d, _, _, _ = self._counted_build()
        self.assertEqual((d["derived"], d["miss_by"]), (3, {"peers": 3}), "the settling derivations: %r" % d)
        d, feed, reads, takes = self._counted_build()
        self.assertEqual((d["derived"], d["hit"]), (0, 3), "every session served: %r" % d)
        return feed, reads, takes

    def _peer_keys(self):
        at = km._FEED_MEMO_LABELS.index("peers")
        return {sid: km._feed_memo_get(sid)[0][at] for sid in SIDS}

    def test_a_peer_named_by_three_sessions_is_read_once_per_build(self):
        feed, reads, takes = self._settle()
        self.assertEqual(takes, {PEER: 1, PEER2: 1}, "one take of each peer's facts in the build, however many name it")
        self.assertEqual(reads, {PEER: 1, PEER2: 1},
                         "a build that serves every session reads each peer's store once (before: PEER three times, "
                         "once per session naming it)")
        keys = self._peer_keys()
        self.assertEqual({sid: tuple(p for p, _ in keys[sid]) for sid in SIDS},
                         {WEB: (PEER,), API: (PEER,), TESTS: tuple(sorted((PEER, PEER2)))},
                         "each key names the peers its cards read")
        self.assertTrue(keys[WEB][0][1] == keys[API][0][1] == dict(keys[TESTS])[PEER],
                        "the three keys hold the same facts for PEER")
        cards = self._cards(feed)
        self.assertEqual({gid: cards[gid]["origin"]["live"] for gid in (WEB + ":g1", API + ":g1", TESTS + ":g1",
                                                                         TESTS + ":g2")},
                         {WEB + ":g1": True, API + ":g1": True, TESTS + ":g1": True, TESTS + ":g2": True},
                         "every badge reads its sender's open goal")

    def test_the_feed_and_keys_equal_those_built_with_a_take_per_session(self):
        shared_feed, _, _ = self._settle()
        shared_keys = {sid: km._feed_memo_get(sid)[0] for sid in SIDS}
        _reset_memo()
        # the take this change replaced: each naming session's key took the peer's facts itself
        with mock.patch.object(km, "_feed_peer_facts_once",
                               lambda board, p: km._feed_peer_facts(p, board["cleared_by_sid"])):
            own_feed, own_reads, own_takes = self._settle()
            own_keys = {sid: km._feed_memo_get(sid)[0] for sid in SIDS}
        self.assertEqual((own_takes, own_reads), ({PEER: 3, PEER2: 1}, {PEER: 3, PEER2: 1}),
                         "premise: a take per session reads PEER once for each of the three sessions naming it")
        self.assertEqual(_dump(shared_feed), _dump(own_feed), "the same feed, byte for byte")
        self.assertEqual(shared_keys, own_keys, "the same memo key for every session, the peer facts included")
        _reset_memo()
        d, scratch = self._delta(self._build)
        self.assertEqual(d["derived"], 3, d)
        self.assertEqual(_dump(scratch), _dump(shared_feed), "and the feed a from-scratch build derives")

    def test_a_peers_verdict_reaches_every_card_naming_it_at_the_next_build(self):
        """The table lives one build: a verdict in PEER's store moves the facts the next build takes, so every session
        naming PEER re-derives, and the session naming PEER2 as well keeps its PEER2 badge."""
        self._settle()
        self._complete(PEER)                  # the closer's verdict lands in PEER's store
        d, feed, _, takes = self._counted_build()
        self.assertEqual((d["derived"], d["miss_by"]), (3, {"peers": 3}), d)
        self.assertEqual(takes, {PEER: 1, PEER2: 1}, d)
        cards = self._cards(feed)
        for gid in (WEB + ":g1", API + ":g1", TESTS + ":g1"):
            self.assertFalse(cards[gid]["origin"]["live"], "%s: the badge dimmed with the sender's goal" % gid)
        self.assertTrue(cards[TESTS + ":g2"]["origin"]["live"], "PEER2's goal is still open")
        d, _, reads, _ = self._counted_build()
        self.assertEqual((d["derived"], reads), (0, {PEER: 1, PEER2: 1}), "settled again: %r" % d)


class TheClockIsNotAnInput(_Board):
    def test_two_builds_ten_minutes_apart_derive_nothing_and_differ_only_in_the_clock_fields_and_the_tints(self):
        d, a = self._delta(self._build)
        self.assertEqual(d["derived"], 3)
        d, b = self._delta(lambda: self._build(NOW + 600))
        self.assertEqual((d["derived"], d["hit"]), (0, 3), "time passing moves no key component: %r" % d)
        top = sorted(k for k in set(list(a) + list(b))
                     if json.dumps(a.get(k), sort_keys=True, default=str) != json.dumps(b.get(k), sort_keys=True, default=str))
        self.assertEqual(top, ["asks", "now"], "only the clock and the cards (their tints) differ: %r" % top)
        self.assertEqual(_without_tints(a), _without_tints(b), "with the tints removed the two builds are one")
        tints_a = [c["trgb"] for c in a["asks"]]
        tints_b = [c["trgb"] for c in b["asks"]]
        self.assertNotEqual(tints_a, tints_b, "the fold re-stamped the age tint for the later clock")
        self.assertTrue(all(len(t) == 3 for t in tints_a + tints_b))
        for c in a["asks"] + b["asks"]:
            self.assertNotIn("_ageT", c, "the tint's epoch is the entry's; the folded card carries trgb")
            for r in c.get("tree") or []:
                self.assertNotIn("_ageT", r)
        self.assertIn("now", km._DEDUP_VOLATILE, "the one clock field the builder emits is a declared volatile")


class ThePassBoundaryIsNotAnInput(_Board):
    """A judge pass beginning or ending moves no key whose store did not (2026-09-16). The `store` component used to
    carry the pass snapshot's clock stamp (_goals_snap_at[0] while the sid was in the snapshot, None between passes),
    so every pass boundary re-derived every snapshotted session under the label `store` although the store the body
    renders was the same memoized object or the same file version. On a busy board with short passes running back to
    back that was most of the derivations: of the roughly eight misses per build carrying the store label (miss_by
    attributes a miss to every differing label), 5.7 to 7.9 per build carried no other label, against about one
    store publish per build. The component now names the store VERSION the body renders (the snapshot entry's decode
    key mid-pass, the live file's identity between passes, each beside the pass memo's count of byte changes the stat
    did not show for that store) and whether the override journal is replayed onto it (the live loader replays it, the
    raw snapshot does not until a punch), so an unchanged store serves across the boundary and the one real change,
    the version the body renders moving, still re-derives. Both are taken from the read the body renders
    (_feed_goals_keyed reports the snapshot key it served from, inside its own lock hold), so a pass boundary between
    the key's stat and the body's read cannot pair one mode's key with the other mode's rendering.

    The replay bit follows what the replay DID (2026-10-25, kernel _feed_store_replayed), no longer the mode: it read
    False mid-pass and True between passes for every session whose journal FILE exists (journals are never pruned, and
    the replay is a no-op whenever the kernel's own save survived), so such a session derived twice per pass under
    `store` with nothing new to show. Now the live read's shared view says whether its replay wrote
    (jd.shared_replay_wrote): when it wrote nothing the view is the file's content, which is what the raw snapshot
    renders, and the key stands across the boundary; when it wrote (a gesture whose save never landed) the two
    renderings differ and stay two keys; when the read cannot say (the shared cache off) the key keeps the live value.

    The pass here is the real _begin_goals_pass over this board's store directory: the pass memo it swaps in is the
    process's, saved and restored, and the snapshot is always dropped again (a failing assertion would otherwise
    leave one installed for every later module in a serial run)."""

    def setUp(self):
        super().setUp()
        self.saved_pass_memo = km._goals_memo[0]

    def tearDown(self):
        km._end_goals_pass()
        km._goals_memo[0] = self.saved_pass_memo
        super().tearDown()

    def test_a_pass_beginning_and_ending_over_unchanged_stores_derives_nothing(self):
        d, before = self._delta(self._build)
        self.assertEqual(d["derived"], 3)
        km._begin_goals_pass()                # the snapshot: the same file versions, served as the memoized objects
        d, mid = self._delta(self._build)
        self.assertEqual((d["derived"], d["miss_by"]), (0, {}), "a pass beginning moved no store: %r" % d)
        self.assertEqual(_dump(mid), _dump(before), "the snapshot renders the version the live read rendered")
        km._begin_goals_pass()                # back-to-back passes: the flip that costs when passes outnumber builds
        d, _ = self._delta(self._build)
        self.assertEqual((d["derived"], d["miss_by"]), (0, {}), "a second pass over the same versions: %r" % d)
        km._end_goals_pass()
        d, after = self._delta(self._build)
        self.assertEqual((d["derived"], d["miss_by"]), (0, {}), "the pass ending moved no store: %r" % d)
        self.assertEqual(_dump(after), _dump(before))

    def test_a_mid_pass_publish_re_derives_that_session_at_the_next_build_and_once_more_at_the_pass_end(self):
        self._build()
        km._begin_goals_pass()
        self._complete(API)                   # the closer's verdict lands mid-pass: the file moves, the snapshot does not
        d, mid = self._delta(self._build)
        self.assertEqual((d["derived"], d["miss_by"]), (1, {"store": 1}), "api's file moved, and api alone: %r" % d)
        self.assertEqual(self._cards(mid)[API + ":g1"]["column"], "working",
                         "mid-pass the card renders the pre-pass snapshot, never the half-applied store")
        d, _ = self._delta(self._build)
        self.assertEqual(d["derived"], 0, "the snapshot's version stands for the pass: a hit")
        km._end_goals_pass()
        d, memoized = self._delta(self._build)
        self.assertEqual((d["derived"], d["miss_by"]), (1, {"store": 1}),
                         "the pass ending moves api's rendered version to the live file, and api alone: %r" % d)
        self.assertEqual(self._cards(memoized)[API + ":g1"]["column"], "completed")
        _reset_memo()
        d, scratch = self._delta(self._build)
        self.assertEqual(d["derived"], 3)
        self.assertEqual(_dump(memoized), _dump(scratch),
                         "two served entries beside one derivation equal three derivations, byte for byte")

    def test_a_journal_row_appended_mid_pass_reaches_the_card_when_the_pass_ends(self):
        self._build()
        km._begin_goals_pass()
        jd.append_override(WEB, WEB + ":g1", "resolve", NOW - 20)   # the gesture's journal row alone: no mark, no store save
        d, mid = self._delta(self._build)
        self.assertEqual((d["derived"], d["miss_by"]), (1, {"store": 1}), "the journal's identity moved: %r" % d)
        self.assertFalse(self._cards(mid)[WEB + ":g1"]["doneConfirming"],
                         "the raw snapshot does not replay the journal (a punch would, and the punch is keyed on its own)")
        km._end_goals_pass()
        d, f = self._delta(self._build)
        self.assertEqual((d["derived"], d["miss_by"]), (1, {"store": 1}),
                         "the live loader replays the journal: the rendered store changed for web alone: %r" % d)
        self.assertTrue(self._cards(f)[WEB + ":g1"]["doneConfirming"], "the resolve reached the card")
        d, _ = self._delta(self._build)
        self.assertEqual(d["derived"], 0, "and holds: a hit")

    def test_a_journaled_session_re_derived_mid_pass_for_another_input_shows_its_gesture_again_at_the_pass_end(self):
        """The replay bit's own pin (the review, 2026-09-16): keyed on the rendered version alone, a mid-pass derivation
        for any other input (here a transcript append, the commonest miss) would store the raw un-replayed snapshot
        rendering under a key equal to the post-pass live one, and the live build would HIT on it: a user's journaled
        resolve whose store save never landed would vanish from the card with no error until the file or the journal
        moved. The bit makes the un-replayed and the replayed rendering two keys."""
        jd.append_override(WEB, WEB + ":g1", "resolve", NOW - 20)
        d, f = self._delta(self._build)
        self.assertTrue(self._cards(f)[WEB + ":g1"]["doneConfirming"], "the live build replays the journal")
        km._begin_goals_pass()
        with self.tpath[WEB].open("a") as fh:
            fh.write(json.dumps(uline(NOW - 5, "and the pagination", "u2", "a1")) + "\n")
        d, mid = self._delta(self._build)
        self.assertEqual(d["derived"], 1, "web alone: %r" % d)
        self.assertIn("transcript", d["miss_by"])
        self.assertFalse(self._cards(mid)[WEB + ":g1"]["doneConfirming"], "mid-pass: the raw snapshot rendering")
        km._end_goals_pass()
        d, f = self._delta(self._build)
        self.assertEqual((d["derived"], d["miss_by"]), (1, {"store": 1}),
                         "the pass ending flips the replay bit for the journaled session alone: %r" % d)
        self.assertTrue(self._cards(f)[WEB + ":g1"]["doneConfirming"], "the resolve is back on the card")
        d, _ = self._delta(self._build)
        self.assertEqual(d["derived"], 0, "and holds: a hit")

    def test_a_pass_beginning_between_the_keys_stat_and_the_bodys_read_keys_the_entry_as_what_it_rendered(self):
        """The key names the mode the body's read used, not the mode a separate read found earlier (the review,
        2026-09-16). With the mode decided before the body's read, a pass beginning in between stored the raw
        un-replayed snapshot rendering under the LIVE key (replayed), and the first post-pass build hit on it: a
        journaled resolve gone from the card with no error until the file or the journal moved. The pass here begins
        inside the key's rewind-hold read, after web's stat and before its store read."""
        jd.append_override(WEB, WEB + ":g1", "resolve", NOW - 20)
        d, f = self._delta(self._build)
        self.assertTrue(self._cards(f)[WEB + ":g1"]["doneConfirming"])
        with self.tpath[WEB].open("a") as fh:                       # web derives in the racing build
            fh.write(json.dumps(uline(NOW - 5, "and the pagination", "u2", "a1")) + "\n")
        real_hold, fired = km._rewind_hold_get, []

        def begin_then_hold(sid):
            if sid == WEB and not fired:
                fired.append(1)
                km._begin_goals_pass()
            return real_hold(sid)
        with mock.patch.object(km, "_rewind_hold_get", begin_then_hold):
            d, mid = self._delta(self._build)
        self.assertEqual(fired, [1])
        self.assertEqual(d["derived"], 1, "web alone: %r" % d)
        self.assertFalse(self._cards(mid)[WEB + ":g1"]["doneConfirming"], "the racing build rendered the raw snapshot")
        km._end_goals_pass()
        d, f = self._delta(self._build)
        self.assertEqual((d["derived"], d["miss_by"]), (1, {"store": 1}),
                         "keyed as the snapshot rendering it holds, the entry is re-derived when the pass ends: %r" % d)
        self.assertTrue(self._cards(f)[WEB + ":g1"]["doneConfirming"], "the resolve is back on the card")

    def test_a_rewrite_the_stat_does_not_show_reaches_the_card_at_the_next_pass_and_holds(self):
        """The one content change a stat-keyed identity cannot see: an equal-size in-place rewrite with the mtime put
        back (two equal-size publishes of one store onto a recycled inode inside one clock tick on a coarse-timestamp
        kernel, or an mtime-preserving restore). The pass memo's byte compare decodes it and counts it on the entry;
        the feed key carries that count in the version it renders, so the card re-derives once when a pass sees the
        bytes and serves from then on. Before, the old key's boundary flap happened to heal it at the pass end through
        the live loader's byte compare; a key standing across the boundary without the count would have pinned the
        stale card until the store's next publish (the review, 2026-09-16)."""
        self._build()
        km._begin_goals_pass()
        km._end_goals_pass()                                          # the pass memo holds api's bytes
        path = jd.GOALDIR / (API + ".json")
        st, text = path.stat(), path.read_text()
        new_text = text.replace(GOAL_OF[API], GOAL_OF[API].upper())   # the same length, other bytes
        self.assertNotEqual(new_text, text)
        self.assertEqual(len(new_text.encode()), st.st_size, "same length by construction")
        path.write_text(new_text)                                     # in place: same inode, same size
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))          # same mtime_ns
        now = path.stat()
        self.assertEqual((now.st_ino, now.st_mtime_ns, now.st_size), (st.st_ino, st.st_mtime_ns, st.st_size))
        d, _ = self._delta(self._build)
        self.assertEqual(d["derived"], 0, "between passes the stat is all the key sees: served until a pass reads the bytes")
        km._begin_goals_pass()
        d, f = self._delta(self._build)
        self.assertEqual((d["derived"], d["miss_by"]), (1, {"store": 1}), "the pass saw the bytes: api alone re-derives: %r" % d)
        self.assertEqual(self._cards(f)[API + ":g1"]["text"], GOAL_OF[API].upper(), "the new bytes reached the card")
        km._end_goals_pass()
        d, f2 = self._delta(self._build)
        self.assertEqual(d["derived"], 0, "the live loader's byte-compared read agrees with the snapshot's: a hit")
        self.assertEqual(self._cards(f2)[API + ":g1"]["text"], GOAL_OF[API].upper())
        _reset_memo()
        self.assertEqual(_dump(f2), _dump(self._build()), "and equals a from-scratch build")

    @staticmethod
    def _resolve_saved(sid, t=NOW - 20):
        """A user's resolve the way the kernel files one: the journal row first, then the store saved through the
        writer's loader, whose replay records the verdict. The row's effect is then in the file, and every later
        replay of the journal writes nothing (the normal case; journals are never pruned)."""
        jd.append_override(sid, sid + ":g1", "resolve", t)
        jd.save_goals(sid, jd.load_goals(sid))

    def test_a_journal_whose_rows_are_all_in_the_store_moves_no_key_at_a_pass_boundary(self):
        """The class docstring's replay bit (2026-10-25). web's journal holds a resolve its store save carried, so its
        live read's replay writes nothing and its raw snapshot renders the same content: web derives at no boundary.
        api's journal holds a resolve whose save never landed, so its replay writes: api still derives at each
        boundary, its snapshot without the resolve and its live read with it. Served boards equal from-scratch ones in
        both modes."""
        self._resolve_saved(WEB)
        jd.append_override(API, API + ":g1", "resolve", NOW - 20)
        self._build()
        d, before = self._delta(self._build)
        self.assertEqual(d["derived"], 0, "warm: %r" % d)
        self.assertTrue(self._cards(before)[WEB + ":g1"]["doneConfirming"], "web's resolve is in its file")
        self.assertTrue(self._cards(before)[API + ":g1"]["doneConfirming"], "the live read replays api's resolve")
        for _ in range(3):
            km._begin_goals_pass()
            d, mid = self._delta(self._build)
            self.assertEqual((d["derived"], d["miss_by"]), (1, {"store": 1}),
                             "a pass beginning re-derives api alone, whose snapshot lacks the row its live read "
                             "replays: %r" % d)
            self.assertTrue(self._cards(mid)[WEB + ":g1"]["doneConfirming"], "web's snapshot holds the resolve")
            self.assertFalse(self._cards(mid)[API + ":g1"]["doneConfirming"], "api's raw snapshot does not replay")
            d, _ = self._delta(self._build)
            self.assertEqual(d["derived"], 0, "mid-pass the snapshot stands: %r" % d)
            km._end_goals_pass()
            d, after = self._delta(self._build)
            self.assertEqual((d["derived"], d["miss_by"]), (1, {"store": 1}),
                             "the pass ending re-derives api alone: %r" % d)
            self.assertEqual(_dump(after), _dump(before), "back to the live boards")
        km._begin_goals_pass()
        mid = self._build()                   # web served from its entry derived between passes
        _reset_memo()
        self.assertEqual(_dump(mid), _dump(self._build()), "equals every session derived from the snapshot")
        km._end_goals_pass()
        after = self._build()                 # web served from its entry derived mid-pass
        _reset_memo()
        self.assertEqual(_dump(after), _dump(self._build()), "equals every session derived from the live read")

    def test_a_live_read_that_cannot_say_what_its_replay_did_keeps_the_boundary(self):
        """The bit's unknown case: with the shared cache off (switched off for the process after a reader wrote to a
        shared view, every load is load_goals' private store, which carries no replay outcome) the live read cannot say
        whether its replay wrote, so the key keeps the live value and a journaled session derives at each boundary, as
        before. Here that matters: api's resolve never reached its file, so the snapshot and the live read differ, and
        a hit across the boundary would show or drop the resolve on no new information."""
        jd.append_override(API, API + ":g1", "resolve", NOW - 20)
        jd._SHARED_OFF[0] = True
        try:
            self._build()
            km._begin_goals_pass()
            d, mid = self._delta(self._build)
            self.assertEqual((d["derived"], d["miss_by"]), (1, {"store": 1}), "api re-derives from its snapshot: %r" % d)
            self.assertFalse(self._cards(mid)[API + ":g1"]["doneConfirming"], "the raw snapshot does not replay")
            km._end_goals_pass()
            d, after = self._delta(self._build)
            self.assertEqual((d["derived"], d["miss_by"]), (1, {"store": 1}), "and again from the live read: %r" % d)
            self.assertTrue(self._cards(after)[API + ":g1"]["doneConfirming"], "the private load replays the resolve")
            _reset_memo()
            self.assertEqual(_dump(after), _dump(self._build()))
        finally:
            jd._SHARED_OFF[0] = False


class TheBoundAndTheDepartures(_Board):
    def test_the_byte_bound_sheds_the_oldest_entries_and_the_payload_stays_complete(self):
        self._build()
        one = max(e[2] for e in km._feed_memo.values())     # the largest entry: alone at the bound it still serves
        with mock.patch.object(km, "FEED_MEMO_BYTES", one):
            _reset_memo()
            d, f = self._delta(self._build)
            self.assertEqual(d["derived"], 3)
            rep = km._feed_memo_report()
            self.assertEqual(rep["bound"], one)
            self.assertGreaterEqual(rep["evict"], 2, "the second and third puts each shed the oldest: %r" % rep)
            self.assertLessEqual(rep["bytes"], one)
            self.assertEqual(rep["entries"], 1)
            self.assertEqual(rep["bytes"], sum(e[2] for e in km._feed_memo.values()))
            self.assertEqual(sorted(self._cards(f)), sorted(sid + ":g1" for sid in SIDS),
                             "the payload is complete whatever the bound")
            self.assertEqual(km._PERF_STATS.snapshot()["builds"]["feed"]["memo"], rep,
                             "GET /perf reports the memo's counters under builds.feed.memo")

    def test_the_bound_is_a_fraction_of_the_machines_memory_unless_the_environment_names_bytes(self):
        with mock.patch.dict(os.environ, {"ROMP_FEED_MEMO_BYTES": "4096"}):
            self.assertEqual(km._feed_memo_bound(), 4096)
        with mock.patch.dict(os.environ, {"ROMP_FEED_MEMO_BYTES": "lots"}):
            self.assertEqual(km._feed_memo_bound(), km._mem_total_bytes() // 64, "an unparseable value falls to the default")
        with mock.patch.dict(os.environ, {"ROMP_FEED_MEMO_BYTES": "0"}):
            self.assertEqual(km._feed_memo_bound(), km._mem_total_bytes() // 64, "zero is not a bound")
        env = {k: v for k, v in os.environ.items() if k != "ROMP_FEED_MEMO_BYTES"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(km._feed_memo_bound(), km._mem_total_bytes() // 64)
        self.assertGreater(km.FEED_MEMO_BYTES, 0)

    def test_a_departed_sessions_entry_leaves_with_it(self):
        # a subagents root for every session, sampled into the shared walk memo (_SUBAGENT_TREES, 2026-09-16), so the
        # departed session's root has something to leave with its entry. The feed key samples a root only when the
        # session's derivation read it (2026-10-23), which these idle sessions with no agents do not, so the roots are
        # sampled here, as a chat build or the history warm would sample them
        roots = {sid: str(km._subagents_dir(self.tpath[sid])) for sid in SIDS}
        for r in roots.values():
            Path(r).mkdir(parents=True)
            km._subagent_tree(r)
        self._build()
        self.assertEqual(km._feed_memo_report()["entries"], 3)
        self.assertLessEqual(set(roots.values()), set(km._SUBAGENT_TREES), "every alive session's root is memoized")
        self.live.pop(TESTS)                  # the session is gone from the backend's live map ...
        (jd.NAMES / TESTS).unlink()           # ... and from the names registry
        jd._discover_cache.clear()
        d, f = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"]), (0, 2), d)
        self.assertEqual(d["evict"], 1, "the departed entry is counted as an eviction")
        rep = km._feed_memo_report()
        self.assertEqual(rep["entries"], 2)
        self.assertEqual(set(km._feed_memo), {WEB, API})
        self.assertEqual(rep["bytes"], sum(e[2] for e in km._feed_memo.values()))
        self.assertNotIn(TESTS + ":g1", self._cards(f))
        self.assertNotIn(roots[TESTS], km._SUBAGENT_TREES,
                         "the subagents walk memo drops the departed session's root with its entry (round two, low 1; the "
                         "root-keyed memo bounded by the alive set, 2026-09-16)")
        self.assertLessEqual({roots[WEB], roots[API]}, set(km._SUBAGENT_TREES), "...and keeps the alive sessions' roots")

    def test_the_perf_snapshot_carries_the_memo_beside_the_feed_builds_counters(self):
        self._build()
        feed = km._PERF_STATS.snapshot()["builds"]["feed"]
        self.assertEqual(set(feed), {"cached", "built", "ms", "memo"})
        self.assertEqual(feed["memo"], km._feed_memo_report())
        self.assertEqual(set(feed["memo"]), {"hit", "miss", "evict", "entries", "bytes", "bound", "derived", "miss_by",
                                             "failed", "failing",     # the contained derivation faults (2026-09-17)
                                             "row_by",                # the row miss by the row position that moved (2026-09-18)
                                             "coldLive", "coldFlip",  # the cache-only parse misses and the in-place re-reads (2026-09-18)
                                             # the card anchor walk's held aggregates (2026-10-06): its counters and gauges
                                             "segWalks", "segHeld", "segWalkTurns", "segPartial", "segReset", "segRaised",
                                             "segEvict", "segEntries", "segBytes", "segBound",
                                             "segOverBound",   # an aggregate over the bound by itself, never held (the review after the merge)
                                             # the fold's kept cards and the wire's per-entry encodes (2026-10-15,
                                             # tests/test_feed_fold_reuse.py)
                                             "foldKept", "foldStamped", "foldFresh", "foldDecodes",
                                             "wireEncoded", "wireReused"})
        self.assertEqual(feed["memo"]["segBound"], km.FEED_SEG_HELD_BYTES)
        self.assertEqual((feed["memo"]["failed"], feed["memo"]["failing"]), (0, 0))
        self.assertEqual(set(feed["memo"]["miss_by"]), set(km._FEED_MEMO_LABELS) | {"cold"})
        self.assertEqual(set(feed["memo"]["row_by"]), set(km._FEED_ROW_FIELDS) | {"presence"})
        self.assertEqual(feed["memo"]["derived"], 3)
        self.assertEqual(feed["memo"]["bound"], km.FEED_MEMO_BYTES)
        json.dumps(feed)                      # serializes as-is


class TheRebuildWalksOnlyWhatMoved(_Board):
    """The pin this change is filed under (it fails on the kernel before the memo): a rebuild of an unchanged board
    walks NO session's goal tree. _heal_session_tops runs once per session per derivation (the read-side nesting of
    machine-rooted tops over the session's nodes and status), so its call count is the number of sessions whose
    trees the build walked. Before the memo it was three on every rebuild, whatever had changed; with it, three on
    the cold build and none on the unchanged rebuild, then exactly the one session whose store moved."""

    def _walked(self, fn):
        calls = []
        real = km._heal_session_tops
        with mock.patch.object(km, "_heal_session_tops", side_effect=lambda *a, **k: (calls.append(1), real(*a, **k))[1]):
            out = fn()
        return len(calls), out

    def test_an_unchanged_rebuild_walks_no_sessions_tree_and_a_moved_store_walks_that_session_alone(self):
        n_cold, _ = self._walked(self._build)
        self.assertEqual(n_cold, 3, "the cold build derives every session: one walk each")
        n_same, feed = self._walked(self._build)
        self.assertEqual(n_same, 0, "an unchanged board is served from the memo: no session's tree is walked")
        self.assertEqual(len(feed["asks"]), 3, "and the board is whole")
        self._complete(API)
        n_moved, feed = self._walked(self._build)
        self.assertEqual(n_moved, 1, "one store moved: that session's tree alone is walked again")
        self.assertEqual(self._cards(feed)[API + ":g1"]["column"], "completed", "and its card wears the verdict")


class TheClearedIndexMatchesTheFilter(unittest.TestCase):
    """The per-build clear index (_cleared_by_sid) must hand each session exactly what the per-session filter
    `i.startswith(sid + ":")` returned, for every id shape the ledger can hold: a node id <sid>:gN, a composite
    session key with its own colon (host:name:gN, a peer wait key), an id with no colon, and an id of another kind
    (parked:<msgId>). Round two, low 3: an index on the FIRST colon gave a composite session nothing. The sessions
    asked are the shapes a session id takes (a uuid, a host:name key, none, an unknown one); a session id is never
    the bare host half of a composite key, the one prefix the filter would have matched and the index does not."""

    def test_every_shape_indexes_where_the_filter_found_it(self):
        ids = {WEB + ":g1", WEB + ":g2", API + ":g1", "TESTHOST:api:g3", "TESTHOST:api:g1", "parked:m-1789", "bare-id"}
        by = km._cleared_by_sid(ids)
        for sid in (WEB, API, TESTS, "TESTHOST:api", "parked", "bare-id", "", "nobody"):
            want = tuple(sorted(i for i in ids if i.startswith(sid + ":")))
            self.assertEqual(by.get(sid, ()), want, "session %r" % sid)


class TheClockDecidedBooleansAreComponents(_Board):
    """The one read in the derivation's closure that consults its own clock is the billing-switch offer
    (_cap_switch_offer: a login-account usage window at its cap with resets_at still ahead). The reset passing ends the
    offer on the base's next build; a memo hit would keep offering a switch past the reset, so the crossing is the
    `offer` component, a boolean the key computes from usage.json against the build's clock (the verifier's shape,
    T368 review). Red on the memo without the component: the second build serves the offer with derived 0."""

    def _cap_death(self, sid, resets_at):
        """web dead on a plain retryable API error, billing the login, a key on hand, the five-hour window at its cap:
        every leg of the offer."""
        with open(self.tpath[sid], "a") as fh:
            fh.write(json.dumps({"type": "assistant", "timestamp": iso(T0 + 80), "uuid": "a2", "parentUuid": "a1",
                                 "isApiErrorMessage": True, "apiErrorStatus": 529, "error": "overloaded_error",
                                 "message": {"role": "assistant", "stop_reason": "stop_sequence",   # the failed turn ENDS on the record
                                             "content": [{"type": "text", "text": "API Error: 529 overloaded"}]}}) + "\n")
        km._parse(str(self.tpath[sid]), sid, NOW)          # the feed reads the parse cache-only: warm it (the error tail rides the parse)
        self.live[sid] = dict(self._row(), authLive="login")
        (jd.STATE / "usage.json").write_text(json.dumps({"five_hour": {"pct": 100, "resets_at": resets_at}}))

    def test_the_offer_leaves_the_card_when_its_reset_passes_on_a_served_entry(self):
        # The reset sits ahead of BOTH clocks the offer has been read against (the build's, and the wall clock the
        # memo's first head still minted from), so the served-stale case shows on that head as it did on the
        # verifier's kernel: the window passes, the entry hits, the card keeps offering.
        resets_at = max(NOW, int(time.time())) + 600
        self._cap_death(WEB, resets_at)
        with mock.patch.object(km, "_auth_key_present", lambda: True), \
                mock.patch.object(km, "_live_map", lambda: self.live):   # the offer reads the cycle's live snapshot
            d, f = self._delta(self._build)
            self.assertEqual(d["derived"], 3)
            offer = {"resetsAt": resets_at, "window": "five_hour"}
            blocked = self._cards(f)[WEB + ":g1"]["blocked"]     # the api-error block carries the offer
            self.assertEqual(blocked.get("capOffer"), offer,
                             "the offer rides the card while the window is capped with its reset ahead: %r" % blocked)
            d, f = self._delta(self._build)
            self.assertEqual(d["derived"], 0, "nothing moved: a hit, the offer still current")
            self.assertEqual(self._cards(f)[WEB + ":g1"]["blocked"].get("capOffer"), offer)
            d, f = self._delta(lambda: self._build(resets_at + 1))
            self.assertEqual((d["derived"], d["miss_by"]), (1, {"offer": 1}),
                             "the reset passed: the crossing moved web's key and web alone re-derived: %r" % d)
            blocked = self._cards(f)[WEB + ":g1"]["blocked"]
            self.assertEqual(blocked.get("state"), "apiError", "the error block stays: %r" % blocked)
            self.assertNotIn("capOffer", blocked, "a rebuilt card drops the offer; a served one must too")
            d, f = self._delta(lambda: self._build(resets_at + 2))
            self.assertEqual(d["derived"], 0, "closed stays closed: a hit")
            self.assertNotIn("capOffer", self._cards(f)[WEB + ":g1"]["blocked"])

    def test_two_capped_windows_the_earlier_reset_passing_moves_the_offer_to_the_later_window(self):
        """Round two's shape: both windows at their cap, the five-hour one resetting first. The five-hour reset
        passing leaves a login window capped (the seven-day one), so a boolean would stand and a served card would
        keep naming a reset already in the past; the component is the payload the card renders, so the crossing
        moves the key and the rebuilt card names the seven-day window and its reset."""
        base = max(NOW, int(time.time()))
        r5, r7 = base + 600, base + 4000
        self._cap_death(WEB, r5)
        (jd.STATE / "usage.json").write_text(json.dumps({"five_hour": {"pct": 100, "resets_at": r5},
                                                         "seven_day": {"pct": 100, "resets_at": r7}}))
        with mock.patch.object(km, "_auth_key_present", lambda: True), \
                mock.patch.object(km, "_live_map", lambda: self.live):
            d, f = self._delta(self._build)
            self.assertEqual(self._cards(f)[WEB + ":g1"]["blocked"].get("capOffer"), {"resetsAt": r5, "window": "five_hour"})
            d, f = self._delta(lambda: self._build(r5 + 1))
            self.assertEqual((d["derived"], d["miss_by"]), (1, {"offer": 1}),
                             "the five-hour reset passed with the seven-day window still capped: web re-derives: %r" % d)
            self.assertEqual(self._cards(f)[WEB + ":g1"]["blocked"].get("capOffer"), {"resetsAt": r7, "window": "seven_day"},
                             "the rebuilt card names the window still capped and ITS reset, never the passed one")
            d, f = self._delta(lambda: self._build(r5 + 2))
            self.assertEqual(d["derived"], 0, "and holds: a hit")
            d, f = self._delta(lambda: self._build(r7 + 1))
            self.assertEqual((d["derived"], d["miss_by"]), (1, {"offer": 1}), "the seven-day reset passing closes it: %r" % d)
            self.assertNotIn("capOffer", self._cards(f)[WEB + ":g1"]["blocked"])

    def test_the_offer_is_keyed_only_for_the_session_that_read_usage(self):
        # one clock read: the cap and the assertion below must name the same second, and two reads of time.time()
        # straddled a boundary on a CI job (1789348898 in the key against 1789348899 expected)
        reset = max(NOW, int(time.time())) + 600
        self._cap_death(WEB, reset)
        with mock.patch.object(km, "_auth_key_present", lambda: True), \
                mock.patch.object(km, "_live_map", lambda: self.live):
            self._build()
            k_web = km._feed_memo_get(WEB)[0]
            k_api = km._feed_memo_get(API)[0]
            at = km._FEED_MEMO_LABELS.index("offer")
            self.assertEqual(k_web[at], ("five_hour", reset),
                             "web read usage.json: its key carries the open window and its reset")
            self.assertIsNone(k_api[at], "api did not: the crossing is no input of its card")


class ThePostalLogIsKeyedPerSession(_Board):
    """The postal log is one file every session's derivation reads, but a session's cards read only the rows it is
    a party to (its own asks, the replies to them, its peers' names), so the key holds that slice by value, not
    the whole log's identity: a row between two other sessions moves no key of this one (T368 review: the
    whole-log identity re-derived the board on every row)."""

    def _mail(self, frm, to, kind, t, body):
        p = jd.MESSAGES
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "a") as fh:
            fh.write(json.dumps({"id": "m-%d" % t, "from_id": frm, "to_id": to, "from": NAME_OF[frm], "to": NAME_OF[to],
                                 "kind": kind, "t": t, "body": body}) + "\n")

    def test_a_row_between_two_other_sessions_leaves_a_sessions_key_where_it_was(self):
        self._build()
        self._mail(WEB, API, "question", NOW - 50, "Is the list endpoint paginated?")
        d, _ = self._delta(self._build)
        self.assertEqual(d["derived"], 2, "the two parties re-derive, the third does not: %r" % d)
        self.assertEqual(d["miss_by"], {"postal": 2, "wait": 1}, "the question also opens the asker's wait edge")
        self.assertEqual(km._feed_memo_get(TESTS)[0][km._FEED_MEMO_LABELS.index("postal")], ((), ()),
                         "tests is party to no row: its slice is empty and its key stood")
        d, _ = self._delta(self._build)
        self.assertEqual(d["derived"], 0)
        self._mail(API, WEB, "coordinate", NOW - 40, "Yes, by cursor.")
        d, _ = self._delta(self._build)
        self.assertEqual((d["derived"], d["miss_by"]), (2, {"postal": 2, "wait": 1}), "the reply moves the pair's rows and closes the edge: %r" % d)
        self.assertEqual(km._feed_memo_get(TESTS)[0][km._FEED_MEMO_LABELS.index("postal")], ((), ()))
        self._mail(TESTS, WEB, "coordinate", NOW - 30, "Covering the cursor case.")
        d, _ = self._delta(self._build)
        self.assertEqual((d["derived"], d["miss_by"]), (2, {"postal": 2}), "tests and web, never api: %r" % d)
        self.assertEqual(km._feed_memo_get(API)[0][km._FEED_MEMO_LABELS.index("postal")][0][0][0], (WEB, API),
                         "api's slice still holds its own pair alone")


class PerCardNudgeInputs(_Board):
    @staticmethod
    def _nudge_data(nudged, **metadata):
        path = jd.STATE / "auto-nudge.json"
        pending = path.with_suffix(".tmp")
        pending.write_text(json.dumps(dict(enabled=True, nudged=nudged, **metadata)))
        os.replace(pending, path)
        # The ledger reader is covered separately. Force this fixture publish visible even when a
        # filesystem rounds two same-size writes to the same mtime; this test exercises the feed key.
        km._autonudge_cache.pop(str(path), None)

    @staticmethod
    def _nudge_event(gid, stamp):
        with (jd.STATE / "nudge-events.jsonl").open("a") as out:
            out.write(json.dumps({"gid": gid, "t": stamp}) + "\n")

    def test_count_and_history_changes_rebuild_only_the_card_owner(self):
        self._build()
        gid = API + ":g1"
        self._nudge_data({gid: {"count": 1}})
        self._nudge_event(gid, NOW - 30)
        delta, frame = self._delta(self._build)
        self.assertEqual((delta["derived"], delta["hit"]), (1, 2), delta)
        self.assertEqual(delta["miss_by"], {"nudge": 1})
        self.assertEqual(self._cards(frame)[gid]["nudged"], {"count": 1, "times": [NOW - 30]})
        self._nudge_event(gid, NOW - 10)
        delta, frame = self._delta(self._build)
        self.assertEqual((delta["derived"], delta["hit"]), (1, 2), delta)
        self.assertEqual(self._cards(frame)[gid]["nudged"]["times"], [NOW - 30, NOW - 10])
        _reset_memo()
        self.assertEqual(_dump(frame), _dump(self._build()))

    def test_a_nudge_decision_that_sent_nothing_keeps_the_card_cached(self):
        # a skip or a re-arm row is no follow-up: it joins neither the card's history nor its key
        gid = API + ":g1"
        self._nudge_data({gid: {"count": 1}})
        self._nudge_event(gid, NOW - 30)
        self._build()
        with (jd.STATE / "nudge-events.jsonl").open("a") as out:
            for stamp, verdict in ((NOW - 20, "skipped-redundant"), (NOW - 10, "re-armed")):
                out.write(json.dumps({"gid": gid, "t": stamp, "count": 1, "verdict": verdict}) + "\n")
        delta, frame = self._delta(self._build)
        self.assertEqual((delta["derived"], delta["hit"]), (0, 3), delta)
        self.assertEqual(self._cards(frame)[gid]["nudged"], {"count": 1, "times": [NOW - 30]})

    def test_unrelated_ledger_writes_and_unread_history_keep_entries_cached(self):
        self._nudge_data({API + ":g1": {"count": 1, "lastTurnId": "s1"}})
        before = self._build()
        self._nudge_data({API + ":g1": {"count": 1, "lastTurnId": "s2"}}, pollSeq=2)
        self._nudge_event(WEB + ":g1", NOW - 10)  # no count: the card does not read this history
        delta, frame = self._delta(self._build)
        self.assertEqual((delta["derived"], delta["hit"]), (0, 3), delta)
        self.assertEqual(_dump(frame), _dump(before))
        _reset_memo()
        self.assertEqual(_dump(frame), _dump(self._build()))

    def test_failure_state_changes_rebuild_its_card_without_changing_the_count(self):
        gid = WEB + ":g1"
        self._nudge_data({gid: {"count": 1}})
        before = self._build()
        self.assertFalse(self._cards(before)[gid]["nudgeFailed"])
        self._nudge_data({gid: {"count": 1, "failed": True, "failedAt": NOW - 20}})
        delta, frame = self._delta(self._build)
        self.assertEqual((delta["derived"], delta["hit"]), (1, 2), delta)
        self.assertTrue(self._cards(frame)[gid]["nudgeFailed"])
        self._nudge_data({gid: {"count": 1, "failed": True, "failedAt": T0 - 1}})
        delta, _ = self._delta(self._build)
        self.assertEqual((delta["derived"], delta["hit"]), (1, 2), delta)

    def test_history_outside_the_displayed_tail_does_not_invalidate_and_count_removal_does(self):
        gid = API + ":g1"
        self._nudge_data({gid: {"count": 12}})
        stamps = list(range(NOW - 100, NOW - 88))
        for stamp in stamps:
            self._nudge_event(gid, stamp)
        before = self._build()
        self.assertEqual(self._cards(before)[gid]["nudged"]["times"], stamps[-8:])
        path = jd.STATE / "nudge-events.jsonl"
        path.write_text("".join(json.dumps({"gid": gid, "t": stamp}) + "\n"
                                for stamp in [NOW - 300, *stamps[1:]]))
        delta, frame = self._delta(self._build)
        self.assertEqual((delta["derived"], delta["hit"]), (0, 3), delta)
        self.assertEqual(_dump(frame), _dump(before))
        self._nudge_data({})
        delta, frame = self._delta(self._build)
        self.assertEqual((delta["derived"], delta["hit"]), (1, 2), delta)
        self.assertIsNone(self._cards(frame)[gid]["nudged"])

    def test_a_card_with_a_foreign_node_id_tracks_that_exact_id(self):
        old, foreign = WEB + ":g1", API + ":g9"
        store = jd.load_goals(WEB)
        node = store["nodes"].pop(old)
        node["id"] = foreign
        store["nodes"][foreign] = node
        store["status"][foreign] = store["status"].pop(old)
        jd.save_goals(WEB, store)
        frame = self._build()
        self.assertEqual(self._cards(frame)[foreign]["sid"], WEB)
        self._nudge_data({foreign: {"count": 1}})
        delta, frame = self._delta(self._build)
        self.assertEqual((delta["derived"], delta["hit"]), (1, 2), delta)
        self.assertEqual(self._cards(frame)[foreign]["nudged"]["count"], 1)
        _reset_memo()
        self.assertEqual(_dump(frame), _dump(self._build()))

    def test_a_deferral_record_for_a_foreign_node_id_re_derives_the_card_that_read_it(self):
        """The key's `stalls` component follows the exact node ids the entry read, like `nudge`: a deferral
        record (auto-nudge.json's `deferred` map, what _stalled_goals reads) minted or retired for a node whose id
        prefix is another session's re-derives the session holding that card, once; a record for a node no entry
        read re-derives nothing. Red on a session-prefix slice: with the nudge component scoped to its read ids,
        no board-wide identity covered the ledger any more, and the holding session's entry was served with a
        frozen or missing Stalled section."""
        old, foreign = WEB + ":g1", API + ":g9"
        store = jd.load_goals(WEB)
        node = store["nodes"].pop(old)
        node["id"] = foreign
        store["nodes"][foreign] = node
        store["status"][foreign] = store["status"].pop(old)
        jd.save_goals(WEB, store)
        frame = self._build()
        self.assertEqual(self._cards(frame)[foreign]["sid"], WEB)
        self.assertIsNone(self._cards(frame)[foreign]["stalled"])
        hold = {"why": "waiting on the notes-api list endpoint to land", "at": NOW - 60}
        self._nudge_data({}, deferred={foreign: hold})          # minted AFTER the entry was memoized
        delta, frame = self._delta(self._build)
        self.assertEqual((delta["derived"], delta["hit"]), (1, 2), delta)
        self.assertEqual(delta["miss_by"], {"stalls": 1}, delta)
        stalled = self._cards(frame)[foreign]["stalled"]
        self.assertEqual((stalled["why"], stalled["since"]), (hold["why"], hold["at"]))
        delta, _ = self._delta(self._build)
        self.assertEqual((delta["derived"], delta["hit"]), (0, 3), "the record stands: a hit: %r" % delta)
        unread = TESTS + ":g7"                                    # a node id no entry read
        self._nudge_data({}, deferred={foreign: hold, unread: dict(hold, at=NOW - 50)})
        delta, _ = self._delta(self._build)
        self.assertEqual((delta["derived"], delta["hit"]), (0, 3), "an unread node's record moves no key: %r" % delta)
        self._nudge_data({}, deferred={unread: dict(hold, at=NOW - 50)})   # the foreign node's record retired
        delta, frame = self._delta(self._build)
        self.assertEqual((delta["derived"], delta["hit"]), (1, 2), delta)
        self.assertEqual(delta["miss_by"], {"stalls": 1}, delta)
        self.assertIsNone(self._cards(frame)[foreign]["stalled"])
        _reset_memo()
        self.assertEqual(_dump(frame), _dump(self._build()))

    def test_publish_during_derivation_uses_one_snapshot_then_heals_on_next_build(self):
        gid = API + ":g1"
        self._nudge_data({gid: {"count": 1}})
        self._build()
        _reset_memo()
        derive = km._feed_session_entry

        def publish_then_derive(session, ctx):
            if session["sid"] == API:
                self._nudge_data({gid: {"count": 2}})
            return derive(session, ctx)

        with mock.patch.object(km, "_feed_session_entry", side_effect=publish_then_derive):
            frame = self._build()
        self.assertEqual(self._cards(frame)[gid]["nudged"]["count"], 1)
        delta, frame = self._delta(self._build)
        self.assertEqual((delta["derived"], delta["hit"]), (1, 2), delta)
        self.assertEqual(self._cards(frame)[gid]["nudged"]["count"], 2)
        _reset_memo()
        self.assertEqual(_dump(frame), _dump(self._build()))


class OneSessionsFaultIsContained(_Board):
    """One session's card build raising inside build_feed's loop (2026-09-17). Before the guard the exception left
    build_feed, the pusher's catch swallowed it, no counter moved and every client kept the last successful frame:
    the whole board froze behind one session. Now the fault stays that session's: counted, said once per episode on
    stderr and in the dashboard's bell (a row on the ring _sync_notice feeds, stubbed here onto a list), the frame
    ships. One guard spans the session's whole path (the memo decode, the key, the derivation), and the raise is
    synthetic at each of those calls (a RuntimeError or OSError with invented text, a memo entry that is not JSON),
    the live cause being another lane's."""

    BOOM = "synthetic: the api card's derivation blew up"

    def setUp(self):
        super().setUp()
        self.bells = []                            # every bell row the build posts: (text, ok, kind), nothing on the ring

        def ring(text, ok=True, kind="sync"):
            self.bells.append({"text": str(text), "ok": ok, "kind": kind})
        patcher = mock.patch.object(km, "_sync_notice", ring)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _raising_for(self, bad_sid, text=BOOM):
        real = km._feed_session_entry

        def fake(s, ctx):
            if s["sid"] == bad_sid:
                raise RuntimeError(text)
            return real(s, ctx)
        return mock.patch.object(km, "_feed_session_entry", fake)

    def _build_capturing(self, now=NOW):
        """(the frame, what the build wrote to stderr)."""
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            frame = self._build(now)
        return frame, err.getvalue()

    def test_a_raising_session_with_no_previous_entry_is_absent_and_the_other_two_ship_counted_and_said_once(self):
        with self._raising_for(API):
            frame, said = self._build_capturing()
            self.assertEqual(sorted(self._cards(frame)), sorted([WEB + ":g1", TESTS + ":g1"]),
                             "the two healthy sessions' cards ship; the failing session's are absent this build")
            rep = km._feed_memo_report()
            self.assertEqual((rep["failed"], rep["failing"]), (1, 1), rep)
            self.assertEqual(rep["entries"], 2, "the failing session is never memoized")
            self.assertNotIn(API, km._feed_memo)
            lines = [ln for ln in said.splitlines() if ln.startswith("feed: ")]
            self.assertEqual(len(lines), 1, said)
            self.assertIn(API[:8], lines[0]); self.assertIn("(api)", lines[0])
            self.assertIn("its cards are absent", lines[0]); self.assertIn("RuntimeError: " + self.BOOM, lines[0])
            self.assertIn("Traceback (most recent call last)", said, "the traceback rides the first line")
            # the next build: raises again, counted again, NOT said again (one line per session per cause, never per build)
            frame2, said2 = self._build_capturing()
            self.assertEqual(sorted(self._cards(frame2)), sorted([WEB + ":g1", TESTS + ":g1"]))
            rep = km._feed_memo_report()
            self.assertEqual((rep["failed"], rep["failing"]), (2, 1), rep)
            self.assertEqual(said2, "", "the same session failing for the same cause is not re-said")
            # a DIFFERENT cause for the same session is a new line
            with self._raising_for(API, "synthetic: a second, distinct cause"):
                _, said3 = self._build_capturing()
            self.assertEqual(len([ln for ln in said3.splitlines() if ln.startswith("feed: ")]), 1, said3)
            self.assertEqual(km._feed_memo_report()["failed"], 3)

    def test_a_raising_session_with_a_previous_entry_serves_its_stale_card_and_leaves_the_memo_untouched(self):
        before = self._cards(self._build())              # every session memoized under its current inputs
        stored = km._feed_memo[API]
        self._complete(API)                              # api's store moves: its next build MISSES and derives
        with self._raising_for(API):
            d, (frame, said) = self._delta(self._build_capturing)
        self.assertEqual((d["derived"], d["hit"]), (1, 2), d)
        cards = self._cards(frame)
        self.assertEqual(sorted(cards), sorted(sid + ":g1" for sid in SIDS), "all three cards ship")
        self.assertEqual(cards[API + ":g1"], before[API + ":g1"],
                         "the failing session's PREVIOUS card is served as it was: stale (still working, not completed)")
        self.assertEqual(cards[API + ":g1"]["column"], "working")
        rep = km._feed_memo_report()
        self.assertEqual((rep["failed"], rep["failing"]), (1, 1), rep)
        self.assertIs(km._feed_memo[API], stored, "the stored entry is unchanged: a failure never memoizes")
        line = [ln for ln in said.splitlines() if ln.startswith("feed: ")]
        self.assertEqual(len(line), 1, said)
        self.assertIn("serving its previous cards", line[0])

    def test_when_the_derivation_stops_raising_the_next_build_derives_memoizes_and_clears_the_record(self):
        self._build()
        self._complete(API)
        with self._raising_for(API):
            self._build_capturing()
        self.assertEqual(km._feed_memo_report()["failing"], 1)
        stale_key = km._feed_memo[API][0]
        d, (frame, said) = self._delta(self._build_capturing)       # the derivation works again
        self.assertEqual((d["derived"], d["hit"]), (1, 2), d)
        self.assertEqual(said, "")
        self.assertEqual(self._cards(frame)[API + ":g1"]["column"], "completed", "the verdict reaches the card now")
        rep = km._feed_memo_report()
        self.assertEqual(rep["failing"], 0, "the standing count drops with the recovery")
        self.assertEqual(rep["failed"], 1, "the cumulative count is history: it stays")
        self.assertNotEqual(km._feed_memo[API][0], stale_key, "memoized under the fresh key")
        d, f2 = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"]), (0, 3), d)
        self.assertEqual(_dump(frame), _dump(f2))
        # a recovered session failing AGAIN for the same cause is a new incident: said again
        self._complete(WEB)
        with self._raising_for(WEB):
            _, said = self._build_capturing()
        self.assertEqual(len([ln for ln in said.splitlines() if ln.startswith("feed: ")]), 1, said)
        with self._raising_for(WEB):
            _, said = self._build_capturing()
        self.assertEqual(said, "")
        self.assertEqual(km._feed_memo_report()["failing"], 1)
        self._build_capturing()                          # web recovers
        self.assertEqual(km._feed_memo_report()["failing"], 0)

    def test_a_departed_failing_session_leaves_the_standing_count_with_it(self):
        with self._raising_for(API):
            self._build_capturing()
        self.assertEqual(km._feed_memo_report()["failing"], 1)
        live = {sid: self._row() for sid in (WEB, TESTS)}   # api departs
        with contextlib.redirect_stderr(io.StringIO()):
            km.build_feed(NOW, live)
        self.assertEqual(km._feed_memo_report()["failing"], 0, "nothing derives a departed session: it is not failing")

    def test_the_bell_rings_once_per_episode_as_a_refused_row_and_again_after_a_recovery(self):
        """The user sees the fault on the dashboard, not only on stderr and /perf: one bell row per (session, cause)
        episode, worn as the kind a state file that cannot be read wears, naming the session, what the board shows
        for it and the cause without a traceback; the next failing build rings nothing; a recovery ends the episode,
        so a later fault rings again."""
        with self._raising_for(API):
            self._build_capturing()
            self.assertEqual(len(self.bells), 1, self.bells)
            row = self.bells[0]
            self.assertEqual((row["ok"], row["kind"]), (False, "refused"))
            self.assertIn("api", row["text"])
            self.assertIn("absent from the board", row["text"], "no previous cards: the row says the board lacks them")
            self.assertIn("RuntimeError: " + self.BOOM, row["text"])
            self.assertNotIn("Traceback", row["text"], "the traceback goes to stderr, never the bell")
            self._build_capturing()
            self.assertEqual(len(self.bells), 1, "the same session failing for the same cause rings nothing more")
        self._build_capturing()                                  # the derivation works: the episode ends
        self.assertEqual(km._feed_memo_report()["failing"], 0)
        self.assertEqual(len(self.bells), 1, "a recovery rings nothing: the board itself shows it")
        self._complete(API)                                      # api's store moves: the next build derives it again
        with self._raising_for(API):
            self._build_capturing()
        self.assertEqual(len(self.bells), 2, "a new episode after a recovery rings again")
        self.assertIn("shows their last state", self.bells[1]["text"],
                      "previous cards held: the row says the board shows them as they were")

    def test_a_key_that_raises_is_a_failed_build_the_previous_cards_served_and_the_board_ships(self):
        """_feed_session_key stats files and reads stores, so it can raise; a key that raises cannot tell a hit
        from a miss, so it is a failed build like any other: neither counted, the previous cards served, the
        session counted failing, nothing memoized, and a key that works again serves the entry and ends the episode."""
        before = self._cards(self._build())
        stored = km._feed_memo[API]
        real_key = km._feed_session_key

        def bad_key(s, tm, ctx, prev):
            if s["sid"] == API:
                raise OSError("synthetic: a store stat blew up inside the key")
            return real_key(s, tm, ctx, prev)
        with mock.patch.object(km, "_feed_session_key", bad_key):
            d, (frame, said) = self._delta(self._build_capturing)
        self.assertEqual((d["derived"], d["hit"], d["miss"]), (0, 2, 0), d)
        cards = self._cards(frame)
        self.assertEqual(sorted(cards), sorted(sid + ":g1" for sid in SIDS), "all three cards ship")
        self.assertEqual(cards[API + ":g1"], before[API + ":g1"], "the previous card, as it was")
        rep = km._feed_memo_report()
        self.assertEqual((rep["failed"], rep["failing"]), (1, 1), rep)
        self.assertIs(km._feed_memo[API], stored, "nothing memoized")
        self.assertIn("OSError: synthetic: a store stat blew up inside the key", said)
        self.assertEqual(len(self.bells), 1)
        self.assertIn("shows their last state", self.bells[0]["text"])
        d, (frame, said) = self._delta(self._build_capturing)      # the key works again
        self.assertEqual((d["derived"], d["hit"]), (0, 3), d)
        self.assertEqual(km._feed_memo_report()["failing"], 0, "served: the episode ends")
        self.assertEqual(said, "")

    def test_a_memoized_entry_that_no_longer_decodes_is_dropped_the_session_absent_this_build_and_cold_the_next(self):
        """The decode of the previous entry sits under the guard too. An entry that is not JSON serves nobody and
        would fail the same way every build, so it is dropped (entries and bytes fall, an eviction counted), the
        session's cards are absent this build, and the next build starts it cold and memoizes it again."""
        self._build()
        with km._feed_memo_lock:
            key, _js, size = km._feed_memo[API]
            km._feed_memo[API] = (key, "{not json", size)     # the recorded size stands, so the byte count reconciles
        rep0 = km._feed_memo_report()
        d, (frame, said) = self._delta(self._build_capturing)
        self.assertEqual(sorted(self._cards(frame)), sorted([WEB + ":g1", TESTS + ":g1"]), "api's cards are absent")
        self.assertEqual((d["derived"], d["hit"], d["evict"]), (0, 2, 1), d)
        rep = km._feed_memo_report()
        self.assertNotIn(API, km._feed_memo)
        self.assertEqual(rep["entries"], rep0["entries"] - 1)
        self.assertEqual(rep["bytes"], rep0["bytes"] - size)
        self.assertEqual((rep["failed"], rep["failing"]), (1, 1), rep)
        self.assertIn("JSONDecodeError", said)
        self.assertEqual(len(self.bells), 1)
        self.assertIn("absent from the board", self.bells[0]["text"])
        d, (frame, said) = self._delta(self._build_capturing)
        self.assertEqual((d["derived"], d["hit"]), (1, 2), d)
        self.assertEqual(d["miss_by"], {"cold": 1}, "no entry: the next build starts the session cold")
        self.assertEqual(sorted(self._cards(frame)), sorted(sid + ":g1" for sid in SIDS))
        self.assertIn(API, km._feed_memo, "memoized again")
        self.assertEqual(km._feed_memo_report()["failing"], 0, "derived: the episode ends")
        self.assertEqual(said, "")
        self.assertEqual(len(self.bells), 1, "the recovery rings nothing")


class AFailedBuildIsNotARenderToTheBells(_Board):
    """The bells' diff (_feed_notifications) forgets a remembered card when its session rendered a build without it,
    and reads "rendered" off the frame's `sessions` rows. A session whose card build raised with nothing to serve (a
    restart or an eviction emptied its memo entry) stays in those rows with its cards absent, so the diff forgot its
    told cards and deleted the user's mute on one, and the session's next good build announced them again, the muted
    card included. The frame now names such a session in absentSids. Drives the REAL build_feed and hands each frame
    to the REAL diff, as _build_feed_locked does."""

    G = API + ":g1"

    def setUp(self):
        super().setUp()
        self.saved_prev = (km._NOTIFY_PREV[0], km._NOTIFY_PREV_DISK[0], km._NOTIFY_BOARD[0])
        km._notify_cards_cache.clear()
        km._flags_cache.clear()
        km._NOTIFY_PREV[0] = None                     # a fresh kernel life, no snapshot file yet in this board's root
        km._set_notify_all(True)                      # the master bell on: every card notifies unless muted
        patcher = mock.patch.object(km, "_sync_notice", lambda *a, **k: None)   # the fault's bell row: not this test's
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        km._NOTIFY_PREV[0], km._NOTIFY_PREV_DISK[0], km._NOTIFY_BOARD[0] = self.saved_prev
        km._notify_cards_cache.clear()
        km._flags_cache.clear()
        super().tearDown()

    def _raising_for(self, bad_sid):
        real = km._feed_session_entry

        def fake(s, ctx):
            if s["sid"] == bad_sid:
                raise RuntimeError("synthetic: the api card's derivation blew up")
            return real(s, ctx)
        return mock.patch.object(km, "_feed_session_entry", fake)

    @staticmethod
    def _quiet(fn, *a):
        with contextlib.redirect_stderr(io.StringIO()):
            return fn(*a)

    def _diff(self, frame):
        return [o[3] for o in self._quiet(km._feed_notifications, frame)]

    def _restart(self):
        """A new kernel life: the per-session memo starts empty, the snapshot is read back from disk."""
        km._NOTIFY_PREV[0] = None
        _reset_memo()

    def _failing_build(self):
        with self._raising_for(API):
            return self._quiet(self._build)

    def _told(self):
        return json.loads((jd.STATE / "notify-prev.json").read_text())

    def _bells(self):
        km._notify_cards_cache.clear()
        return km._notify_cards()

    def test_the_frame_names_a_session_absent_only_while_its_failed_build_has_nothing_to_serve(self):
        self.assertNotIn("absentSids", self._build(), "a healthy board ships the frame it always did")
        self._complete(API)                               # api's store moves: its next build derives, and raises
        served = self._failing_build()
        self.assertIn(self.G, self._cards(served), "the memo held api's entry: its previous card is served")
        self.assertNotIn("absentSids", served, "served cards are a render")
        self._restart()
        absent = self._failing_build()
        self.assertNotIn(self.G, self._cards(absent))
        self.assertIn(API, [s["sid"] for s in absent["sessions"]], "still listed: the tab strip shows it")
        self.assertEqual(absent["absentSids"], [API])
        self.assertNotIn("absentSids", self._build(), "api derives again: nothing absent")

    def test_an_announced_card_is_not_announced_again_after_its_session_fails_one_build(self):
        self._complete(API)                               # api's card sits in Completed
        f1 = self._build()
        self.assertEqual(self._cards(f1)[self.G]["column"], "completed")
        self.assertEqual(self._diff(f1), [], "first boot: the board is seeded silently, the card counts as told")
        self.assertIn(self.G, self._told())
        self._restart()
        facts = {"fired on the failing build": self._diff(self._failing_build()),
                 "api card still remembered on disk": self.G in self._told()}
        facts["fired when api recovers"] = self._diff(self._build())   # nothing about api's card moved
        self.assertEqual(facts, {"fired on the failing build": [], "api card still remembered on disk": True,
                                 "fired when api recovers": []})

    def test_a_machine_without_the_sdk_stops_no_session_that_never_tried(self):
        # the backend says it of every session at once, with no stamp: each tab turned red, and each would have rung
        missing = {"text": "the SDK is not installed: run romp-sdk-setup", "at": 0, "limit": False, "dep": True}
        self.assertIsNone(km._launch_stop(missing))
        self.assertEqual(km._launch_stop(dict(missing, at=NOW - 5))["at"], NOW - 5, "one that tried, and could not")

    def test_a_session_that_could_not_start_is_on_the_board_and_rings_once(self):
        # it read Ready and had no card while its login had expired (2026-12-24)
        words, ghost = "This session's claude process could not start — Not logged in", "blocked:" + API
        self._diff(self._build())                         # first boot: the board is seeded silently

        def fails(at):
            self.live[API] = dict(self._row(), launchStop={"text": words, "at": at})
        fails(NOW - 50)
        d, f = self._delta(self._build)
        self.assertEqual((d["derived"], d["row_by"]), (1, {"stop": 1}), "the reason is in its session's key, and no other's")
        card = self._cards(f)[self.G]
        self.assertEqual((card["column"], card["blocked"]["launch"], card["blocked"]["what"]), ("needs_input", True, words))
        self.assertNotIn(ghost, self._cards(f), "its open goal carries it")
        self.assertEqual(len(self._diff(f)), 1, "it enters Needs you")
        fails(NOW - 20)                                   # tried again, and failed again
        self.assertEqual(self._diff(self._build()), [], "told once")
        self.live[API] = self._row()
        f = self._build()
        self.assertEqual((self._cards(f)[self.G]["column"], self._cards(f)[self.G]["blocked"]), ("working", None), "it started")
        self._complete(API)
        self._diff(self._build())
        fails(NOW - 10)                                   # with no open goal: a card of its own
        f = self._build()
        card = self._cards(f)[ghost]
        self.assertEqual((card["column"], card["text"], card["t"], card["blocked"]["launch"]), ("needs_input", words, NOW - 10, True))
        self.assertEqual(self._cards(f)[self.G]["column"], "completed")
        self.assertTrue(card["provisional"], "a click opens the session, and there is nothing to clear or answer")
        self.assertEqual(km._needs_you_count(f), 1, "but it counts")
        with mock.patch.object(km, "_live_map", return_value=self.live):
            self.assertEqual(km._notify_prompt(card), NOW - 10, "one stop is one sound, whichever card it holds (_card_buzz_claim)")
        self.assertEqual(len(self._diff(f)), 1)
        self.assertEqual(self._diff(self._build(NOW + 5)), [])
        self.live[API] = self._row()
        self.assertNotIn(ghost, self._cards(self._build()))

    def test_a_card_mute_survives_its_sessions_failed_build(self):
        self.assertEqual(self._diff(self._build()), [], "first boot: every card working, seeded silently")
        km._set_notify_card(self.G, False, API)           # the user mutes api's card
        self.assertEqual(self._diff(self._build()), [])
        self.assertIs(self._bells().get(self.G), False)
        self._restart()
        facts = {"fired on the failing build": self._diff(self._failing_build()), "mute kept": self._bells().get(self.G)}
        self._complete(API)                               # api's card completes after it recovers
        facts["fired when the muted card completes"] = self._diff(self._build())
        self.assertEqual(facts, {"fired on the failing build": [], "mute kept": False,
                                 "fired when the muted card completes": []})


class AWarmEntryIsNeverDerivedCold(_Board):
    """A living session the memo holds WARM is never derived COLD when its transcript moves past the parse the chat's
    build stored (2026-09-18). The feed reads the parse cache-only, so on the build after an append with no parse in
    between (the stream lands after the chat's build, before the feed's) the read missed, and the key's parse
    component fell to (False, None): the entry lost its parse-derived half for one build (sessState unknown, no
    working dot, bg None, the closer off), then the next build, after the chat re-parsed, derived it warm again.
    Two derivations and a blink per append, a card move on no new information. Now the key re-reads through _parse
    in place for a session whose memoized key was warm, and only for one: a cold kernel's first paint still parses
    nothing. The fixture's appended exchange ENDS the turn (an assistant reply with stop_reason end_turn), so
    who_working stays False and the discriminator is sessState quiet (warm) against unknown (cold) on the working
    card, independent of idle synthesis (which reads states rows this board never writes).

    The re-read runs only for a transcript the kernel can stat (2026-09-21). A warm entry whose leaf is gone from disk
    has no key in the shared store (jd.parse_cached returns None because its stat raises), and jd.parsed_session
    parses the missing leaf under a None key and stores nothing, so an ungated re-read parsed nothing into nowhere
    on EVERY build: parses.kernel and coldFlip moved each cycle, and the empty parse painted the card quiet where the
    cache-only read reports unknown for a transcript it cannot read. Gated, the entry takes the cold road once, hits
    from then on with nothing parsed, and reads unknown until the transcript is back and something parses it. The
    same bit closes the COLD road too: with the re-read withheld the entry's parse is None, and the body asked the
    background warmer (_warm_fleet_bg) for it whenever _warm_wanted held, so under a feed-only client the warmer
    parsed the missing leaf every build (a None key, nothing stored), dropped the feed cache and woke the pusher,
    a build-warm-drop-wake loop at build speed for as long as the transcript was gone. The module's board has no
    client, so that test appends a fake feed client and stubs the live map the warmer reads.

    The warmer's OWN loop is gated too (the post-merge review of that gate, 2026-09-21). It filtered on _warm_wanted
    alone, which a gone leaf satisfies through its goal store's or states log's mtime since boot, so once any OTHER
    cold session kicked the warmer, the warm thread parsed the missing path once per kick (a None store key, nothing
    stored, one kernel parse counted, nothing on stderr); the body's ask being closed only kept the gone leaf from
    kicking it alone. The multi-cold test below leaves a second session unparsed before the removal, so its cold road
    asks, and reads a _parse recorder: the warm that answers parses the asker and never the gone path."""

    def test_an_append_after_the_chats_parse_derives_the_session_warm_once_and_the_chats_next_parse_hits(self):
        self._build()                                              # cold: three derivations, no parse
        km._parse(str(self.tpath[WEB]), WEB, NOW)                 # the chat's parse of web's tab warms the store
        d, f = self._delta(self._build)                            # the boot flip: web re-derives warm once
        self.assertEqual(self._cards(f)[WEB + ":g1"]["sessState"], "quiet")
        p0 = km._PERF_STATS.parses["kernel"]
        c0 = km._feed_memo_report()
        with self.tpath[WEB].open("a") as fh:                     # the stream lands AFTER the chat's build...
            fh.write(json.dumps(uline(NOW - 10, "and the pagination", "u2", "a1")) + "\n")
            fh.write(json.dumps(aline(NOW - 5, "Done.", "a2", "u2")) + "\n")
        self.assertIsNone(km._parse_cached(str(self.tpath[WEB])), "...so the cache-only read misses the grown file")
        d, f = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"]), (1, 2), d)
        self.assertEqual(self._cards(f)[WEB + ":g1"]["sessState"], "quiet",
                         "derived over the parse re-read in place, never cold")
        self.assertIs(km._feed_memo_get(WEB)[0][km._FEED_MEMO_LABELS.index("parse")][0], True,
                      "the stored key's parse bit stays warm")
        self.assertNotIn("bg", d["miss_by"], "bg no longer flips with the parse bit")
        self.assertTrue(set(d["miss_by"]) <= {"transcript", "parse"}, d)
        self.assertEqual(km._PERF_STATS.parses["kernel"] - p0, 1, "the one in-place parse")
        c1 = km._feed_memo_report()
        # coldLive counts EVERY living session whose cache-only read missed, per build: web (the flip) plus api and
        # tests, which nothing ever parses in this fixture and which ride coldLive every build by design
        self.assertEqual((c1["coldLive"] - c0["coldLive"], c1["coldFlip"] - c0["coldFlip"]), (3, 1),
                         "web flipped; api and tests are the standing cold reads")
        km._parse(str(self.tpath[WEB]), WEB, NOW)                 # the chat's next parse: a hit on the tree the feed stored
        self.assertEqual(km._PERF_STATS.parses["kernel"] - p0, 1)
        d, f = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"]), (0, 3), d)     # no warm re-derivation: the key already read warm

    def test_an_emptied_parse_store_under_a_warm_entry_re_reads_in_place_and_asks_for_no_background_warm(self):
        """The perf bench's build_feed_noparse row (tools/perf-bench.py) tripped on this in CI (2026-09-18): it emptied
        the parse store under a memo whose entries the steady-state row had memoized WARM, and read the warm request
        that never came as a lost cold branch. A store emptied with no file moved (live: an eviction) is the same
        warm-to-stale miss as an append: every warm entry re-reads its parse in place and stays exact, so there is no
        cold session to warm; a memo that holds nothing warm (a fresh kernel's) still asks, which is why the bench
        empties the memo with the store."""
        calls = []
        self.live[WEB]["state"] = "working"                    # warm-wanted on _warm_wanted's state leg, like the bench's web row
        with mock.patch.object(km, "_warm_fleet_bg", lambda now: calls.append(now)):
            self._build()
            self.assertEqual(len(calls), 1, "a cold kernel's first paint asks for the background warm")
            for sid in SIDS:
                km._parse(str(self.tpath[sid]), sid, NOW)      # every session parsed (the bench's warm_all_parses)
            d, _ = self._delta(self._build)                    # the steady state: every entry memoized under a warm key
            self.assertEqual((len(calls), d["derived"]), (1, 3), d)
            km._parse_cache.clear()                            # the store emptied, no file moved (the bench's noparse row)
            c0 = km._feed_memo_report()
            d, f = self._delta(self._build)
            c1 = km._feed_memo_report()
            self.assertEqual(len(calls), 1, "every warm entry re-read its parse in place: no cold session, no warm asked")
            self.assertEqual(c1["coldFlip"] - c0["coldFlip"], 3, "three in-place re-reads")
            self.assertEqual(self._cards(f)[WEB + ":g1"]["sessState"], "quiet", "and the entry stays exact")
            km._parse_cache.clear()
            km._feed_memo_forget(set())                        # ...and the memo emptied too: the shape of a fresh kernel
            d, _ = self._delta(self._build)
            self.assertEqual((len(calls), d["derived"]), (2, 3), "nothing is warm: web derives cold and asks again")

    def test_a_warm_entry_whose_transcript_is_gone_derives_cold_once_and_re_reads_nothing(self):
        self._build()                                              # cold: three derivations, no parse
        km._parse(str(self.tpath[WEB]), WEB, NOW)                 # the chat's parse of web's tab warms the store
        d, f = self._delta(self._build)                            # the boot flip: web re-derives warm once
        self.assertEqual(self._cards(f)[WEB + ":g1"]["sessState"], "quiet")
        self.tpath[WEB].unlink()                                   # the leaf is gone from disk while the session lives
        p0 = km._PERF_STATS.parses["kernel"]
        c0 = km._feed_memo_report()
        d, f = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"]), (1, 2), d)     # the one cold derivation
        self.assertTrue({"transcript", "parse"} <= set(d["miss_by"]), d)
        self.assertEqual(km._PERF_STATS.parses["kernel"] - p0, 0,
                         "no live key for a transcript that cannot be stat'ed: nothing to re-read into")
        c1 = km._feed_memo_report()
        self.assertEqual(c1["coldFlip"] - c0["coldFlip"], 0, "no re-read ran, so no flip is counted")
        self.assertEqual(c1["coldLive"] - c0["coldLive"], 3, "web joins api and tests as a standing cold read")
        self.assertEqual(c1["failed"], c0["failed"], "a missing leaf is a cold read, not a derivation fault")
        self.assertEqual(self._cards(f)[WEB + ":g1"]["sessState"], "unknown",
                         "the cache-only read's road: an unreadable transcript is not painted quiet")
        self.assertIs(km._feed_memo_get(WEB)[0][km._FEED_MEMO_LABELS.index("parse")][0], False,
                      "the stored key's parse bit is cold")
        p1, c1 = km._PERF_STATS.parses["kernel"], km._feed_memo_report()
        d, f = self._delta(self._build)                            # and the next build hits, parsing nothing
        self.assertEqual((d["derived"], d["hit"]), (0, 3), d)
        self.assertEqual(km._PERF_STATS.parses["kernel"] - p1, 0, "no parse per build while the leaf is gone")
        c2 = km._feed_memo_report()
        self.assertEqual((c2["coldLive"] - c1["coldLive"], c2["coldFlip"] - c1["coldFlip"]), (3, 0))
        self.assertEqual(self._cards(f)[WEB + ":g1"]["sessState"], "unknown")
        # the recovery: the transcript is back at its path, unparsed, then parsed. The store's slot from the parse
        # before the removal is never retired while the leaf is gone and keys on (mtime, size), so the rewrite must
        # differ in SIZE (the body plus an exchange that still ends the turn): a byte-identical rewrite under a coarse
        # mtime could hit that stale slot and derive warm here, and the cache-only miss is asserted, as the append
        # test asserts it, rather than assumed
        self.tpath[WEB].write_text(self._transcript_body(WEB)
                                   + json.dumps(uline(NOW - 10, "and the pagination", "u2", "a1")) + "\n"
                                   + json.dumps(aline(NOW - 5, "Done.", "a2", "u2")) + "\n")
        self.assertIsNone(km._parse_cached(str(self.tpath[WEB])), "the rewritten leaf's live key matches no slot")
        p2, c2 = km._PERF_STATS.parses["kernel"], km._feed_memo_report()
        d, f = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"]), (1, 2), d)
        self.assertEqual(d["miss_by"], {"transcript": 1}, "the file moved; nothing parsed it yet")
        self.assertEqual(km._PERF_STATS.parses["kernel"] - p2, 0, "a cold entry still reads cache-only")
        self.assertEqual(self._cards(f)[WEB + ":g1"]["sessState"], "unknown")
        km._parse(str(self.tpath[WEB]), WEB, NOW)                 # the chat's parse warms the store again
        p3, c3 = km._PERF_STATS.parses["kernel"], km._feed_memo_report()
        d, f = self._delta(self._build)
        self.assertEqual((d["derived"], d["hit"]), (1, 2), d)     # the existing cold-to-warm flip, not a re-read
        self.assertEqual(self._cards(f)[WEB + ":g1"]["sessState"], "quiet")
        self.assertIs(km._feed_memo_get(WEB)[0][km._FEED_MEMO_LABELS.index("parse")][0], True)
        self.assertEqual(km._PERF_STATS.parses["kernel"] - p3, 0)
        c4 = km._feed_memo_report()
        self.assertEqual(c4["coldFlip"] - c3["coldFlip"], 0, "a hit on the chat's parse flips nothing in place")

    def test_a_warm_entry_whose_transcript_is_gone_asks_the_warmer_for_nothing(self):
        """The cold road under a FEED-ONLY client (the warmer's reason to exist): a fake feed client on the client
        list and the live map stubbed to the board's rows, so the real _warm_fleet_bg runs its thread when asked. The
        recorder joins that thread (the warm flag falls when it ends), so every assertion reads a finished warm."""
        real, calls = km._warm_fleet_bg, []

        def recording_warm(now):
            calls.append(now)
            real(now)
            deadline = time.monotonic() + 10
            while km._warming[0] and time.monotonic() < deadline:
                time.sleep(0.01)
        with km._clients_lock:
            km._clients.append({"app": "feed", "wid": "w1", "send": lambda *a, **k: None, "alive": True})
        saved_feed = list(km._built_feed)

        def restore():
            with km._clients_lock:
                km._clients[:] = [c for c in km._clients if c.get("wid") != "w1"]
            km._built_feed[:] = saved_feed
            km._pusher_wake.clear()
        self.addCleanup(restore)
        with mock.patch.object(km, "_live_map", lambda: self.live), \
                mock.patch.object(km, "_warm_fleet_bg", recording_warm):
            self._build()                                          # cold: three derivations
            for sid in SIDS:
                km._parse(str(self.tpath[sid]), sid, NOW)          # every session parsed: the steady state, nothing cold
            d, f = self._delta(self._build)
            self.assertEqual(d["derived"], 3, d)                   # every entry memoized warm
            self.assertEqual(self._cards(f)[WEB + ":g1"]["sessState"], "quiet")
            self.tpath[WEB].unlink()                               # the leaf is gone from disk while the session lives
            self.assertTrue(km._warm_wanted({"sid": WEB, "path": str(self.tpath[WEB])}, self.live[WEB]),
                            "the gone leaf is still warm-wanted through its goal store's mtime since boot: the loop reaches the gate"
                            "  (2026-09-21, the post-merge review of #1955: without this the test goes vacuous under a predicate change)")
            n0, p0 = len(calls), km._PERF_STATS.parses["kernel"]
            for i in range(3):
                sentinel = {"probe": i}
                km._built_feed[1] = sentinel                       # the pusher's cached feed: a warm that parsed drops it
                km._pusher_wake.clear()
                d, f = self._delta(self._build)
                self.assertEqual((d["derived"], d["hit"]), ((1, 2) if i == 0 else (0, 3)), (i, d))
                self.assertEqual(len(calls) - n0, 0, "build %d: a leaf that cannot be stat'ed asks for no warm" % i)
                self.assertIs(km._built_feed[1], sentinel, "build %d: the feed cache stands" % i)
                self.assertFalse(km._pusher_wake.is_set(), "build %d: the pusher is not woken" % i)
                self.assertEqual(km._PERF_STATS.parses["kernel"] - p0, 0, "build %d: nothing parsed the gone leaf" % i)
                self.assertEqual(self._cards(f)[WEB + ":g1"]["sessState"], "unknown")

    def test_a_warm_that_another_cold_session_kicked_skips_the_gone_leaf(self):
        """The multi-cold shape under a FEED-ONLY client (the post-merge review of the leaf_ok gate, 2026-09-21): api
        is left unparsed before web's transcript is removed, so api's cold road asks for a warm, and the warm that
        answers walks every warm-wanted row, web among them (its goal store moved since boot). The gone leaf must be
        skipped on the warm thread, so a _parse recorder never sees its path and the kernel parse count moves by the
        stat-able sessions' misses alone (api's one; tests holds its slot and hits). The first two builds run under
        a swallowed warm ask, so the fixture, not the warmer, decides which sessions are parsed before the removal."""
        real, calls, parsed = km._warm_fleet_bg, [], []

        def recording_warm(now):
            calls.append(now)
            real(now)
            deadline = time.monotonic() + 10
            while km._warming[0] and time.monotonic() < deadline:
                time.sleep(0.01)
        real_parse = km._parse

        def recording_parse(path, sid, now):
            parsed.append(str(path))
            return real_parse(path, sid, now)
        with km._clients_lock:
            km._clients.append({"app": "feed", "wid": "w2", "send": lambda *a, **k: None, "alive": True})
        saved_feed = list(km._built_feed)

        def restore():
            with km._clients_lock:
                km._clients[:] = [c for c in km._clients if c.get("wid") != "w2"]
            km._built_feed[:] = saved_feed
            km._pusher_wake.clear()
        self.addCleanup(restore)
        with mock.patch.object(km, "_warm_fleet_bg", lambda now: None):
            self._build()                                          # cold: three derivations, the warm ask swallowed
            for sid in (WEB, TESTS):
                km._parse(str(self.tpath[sid]), sid, NOW)          # the chat's parses of web and tests; api left cold
            d, f = self._delta(self._build)
            self.assertEqual((d["derived"], d["hit"]), (2, 1), d)  # web and tests flip warm; api stays a cold read
            self.assertEqual(self._cards(f)[WEB + ":g1"]["sessState"], "quiet")
        self.tpath[WEB].unlink()                                   # the leaf is gone from disk while the session lives
        self.assertTrue(km._warm_wanted({"sid": WEB, "path": str(self.tpath[WEB])}, self.live[WEB]),
                        "the gone leaf is still warm-wanted through its goal store's mtime since boot: the loop reaches the gate"
                        "  (2026-09-21, the post-merge review of #1955: without this the test goes vacuous under a predicate change)")
        with mock.patch.object(km, "_live_map", lambda: self.live), \
                mock.patch.object(km, "_warm_fleet_bg", recording_warm), \
                mock.patch.object(km, "_parse", recording_parse):
            p0 = km._PERF_STATS.parses["kernel"]
            d, f = self._delta(self._build)
            self.assertEqual((d["derived"], d["hit"]), (1, 2), d)  # web's one cold derivation
            self.assertEqual(len(calls), 1, "api, unparsed and stat-able, kicks the warmer once")
            self.assertIn(str(self.tpath[API]), parsed, "the warm parsed the session that asked")
            self.assertNotIn(str(self.tpath[WEB]), parsed,
                             "a leaf the warm thread cannot stat is skipped, never handed to _parse")
            self.assertEqual(km._PERF_STATS.parses["kernel"] - p0, 1,
                             "the kernel parse count moves by the stat-able sessions' misses alone: api's")
            self.assertEqual(self._cards(f)[WEB + ":g1"]["sessState"], "unknown")
            p1, n1 = km._PERF_STATS.parses["kernel"], len(parsed)
            d, f = self._delta(self._build)                        # api flips warm on the warm's parse; web hits, gone
            self.assertEqual((d["derived"], d["hit"]), (1, 2), d)
            self.assertEqual(len(calls), 1, "nothing cold is left to ask")
            self.assertEqual((km._PERF_STATS.parses["kernel"] - p1, len(parsed) - n1), (0, 0),
                             "no parse per build while the leaf is gone")
            self.assertEqual(self._cards(f)[WEB + ":g1"]["sessState"], "unknown")

    def test_a_cold_kernels_first_paint_still_parses_nothing(self):
        p0 = km._PERF_STATS.parses["kernel"]
        c0 = km._feed_memo_report()
        self._build()
        self.assertEqual(km._PERF_STATS.parses["kernel"] - p0, 0, "no entry is warm yet, so nothing re-reads")
        for sid in SIDS:
            self.assertIsNone(km._parse_cached(str(self.tpath[sid])))
        c1 = km._feed_memo_report()
        self.assertEqual((c1["coldLive"] - c0["coldLive"], c1["coldFlip"] - c0["coldFlip"]), (3, 0),
                         "three living sessions read cold, none flipped")


# ── the card anchor walk's world (2026-10-06) ──
ANCHOR_PROSE = "the notes-api search now pages twenty results at a time and hands back a cursor for the next page"


def tline(t, uuid, parent, tid):
    """An assistant tool call: the turn stays open (stop_reason tool_use)."""
    return {"type": "assistant", "timestamp": iso(t), "uuid": uuid, "parentUuid": parent,
            "message": {"id": "msg_" + uuid, "role": "assistant", "stop_reason": "tool_use",
                        "content": [{"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": "make test"}}]}}


def rline(t, uuid, parent, tid, content):
    """A tool's result: a user record that opens nothing."""
    return {"type": "user", "timestamp": iso(t), "uuid": uuid, "parentUuid": parent,
            "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": content}]}}


def anchor_turn(i, t, parent):
    """Turn i of web's long history and its last uuid, the kind by i % 6 (tests/test_feed_seg_held.py's six): 0 a typed
    ask answered at length (a citable reply); 1 a typed ask whose work runs on past a check (the segment a seam splits at
    t + 30); 2 a typed reply to one card (the romp-goal-id marker: no plain prompt); 3 a second typed prompt mid-turn (two
    segments); 4 a bare "continue" (one segment key across turns: the later turn wins); 5 a "continue" with a second one
    mid-turn (two segments of one turn sharing a key)."""
    u, a, c, r, c2, r2, m = ("w-%s%02d" % (k, i) for k in ("u", "a", "c", "r", "d", "e", "m"))
    tid, tid2 = "toolu_w%02d" % i, "toolu_wx%02d" % i
    kind = i % 6
    if kind == 0:
        return [uline(t, "step %d: page the notes-api search" % i, u, parent),
                aline(t + 20, "Step %d: %s." % (i, ANCHOR_PROSE), a, u)], a
    if kind == 1:
        return [uline(t, "step %d: check the retry budget" % i, u, parent), tline(t + 10, c, u, tid),
                rline(t + 20, r, c, tid, "budget: 4096"), tline(t + 40, c2, r, tid2),
                rline(t + 50, r2, c2, tid2, "budget kept"), aline(t + 60, "Step %d: %s." % (i, ANCHOR_PROSE), a, r2)], a
    if kind == 2:
        return [uline(t, "answer for step %d <!-- romp-goal-id: %s:g2 -->" % (i, WEB), u, parent),
                aline(t + 20, "Noted.", a, u)], a
    if kind == 3:
        return [uline(t, "step %d: index the notes" % i, u, parent), tline(t + 10, c, u, tid),
                rline(t + 20, r, c, tid, "indexed"), uline(t + 30, "also check the cursor for step %d" % i, m, r),
                aline(t + 40, "Step %d: %s." % (i, ANCHOR_PROSE), a, m)], a
    if kind == 4:
        return [uline(t, "continue", u, parent), aline(t + 20, "Continued.", a, u)], a
    return [uline(t, "continue", u, parent), tline(t + 10, c, u, tid), rline(t + 20, r, c, tid, "next page"),
            uline(t + 30, "continue", m, r), aline(t + 40, "Continued again.", a, m)], a


def _fresh_parse_state():
    """A kernel restart's in-memory side of the parse (tests/test_build_road_equivalence.py's fresh): no reader entry,
    assembly entry, stored parse or read memo, so the next parse of a leaf with a document restores from it."""
    em = km.em
    with em._JSONL_CACHE_LOCK:
        em._JSONL_CACHE.clear()
    with em._ASM_LOCK:
        em._ASM_CACHE.clear()
    em._TRAILING_CACHE.clear()
    with em._ASM_CKPT_LOCK:
        em._HYDRATED.clear()
        em._HYDRATED_BYTES[0] = 0
    em._LAZY_FILES.clear()
    with em._MAT_LOCK:
        em._MAT_LRU.clear()
    memo = getattr(em, "_ASM_DOC_MEMO", None)
    if memo is not None:
        with em._ASM_CKPT_LOCK:
            memo.clear()
            getattr(em, "_ASM_DOC_MEMO_BYTES", [0])[0] = 0
    jd.parse_cache_clear()
    km._parse_mode.clear()


def _side_snapshot():
    """The tables a derivation reads and writes beside the memo: the warm-anchor table and its revisions, the brief
    landing's memo and its counters. A cold build starts from what the warm build started from."""
    return (dict(km._node_anchor_last), dict(km._node_anchor_rev),
            collections.OrderedDict(km._SUMMARY_ANCHOR_MEMO), dict(km._SUMMARY_ANCHOR_STATS))


def _side_restore(snap):
    last, rev, memo, stats = snap
    km._node_anchor_last.clear()
    km._node_anchor_last.update(last)
    km._node_anchor_rev.clear()
    km._node_anchor_rev.update(rev)
    km._SUMMARY_ANCHOR_MEMO.clear()
    km._SUMMARY_ANCHOR_MEMO.update(memo)
    km._SUMMARY_ANCHOR_STATS.clear()
    km._SUMMARY_ANCHOR_STATS.update(stats)


class TheCardAnchorWalkHoldsItsClosedTurns(_Board):
    """The card anchor walk holds its closed turns (2026-10-06, _feed_seg_walk). A card's click-to-jump anchors (the work,
    the prompt, the latest prose and its time, the citable uuids, the text-atom landing's turn) came from a walk over
    every segment of the session's parse on every derivation, and the re-check's plain-prompt time from a second walk
    over every turn; now the closed turns' part is held between derivations. Web carries a thirty-turn history of six
    kinds (anchor_turn) and an open turn, warm, and a goal store whose four goals name segments across it: g1 working
    (eight trail segments, eight log rows), g2 blocked after turn 28's plain prompt and before turn 29's (a cited brief),
    g3 a done child (two "continue" segments: the text-atom landing), g4 completed (its anchor is turn 13's reply, the
    segment a seam splits). Pinned: a streaming append and a republish with the same seams fold the open turn alone
    (every turn before the hold); after every step of a road and of a seeded random walk the board equals a derivation
    from cleared memos over the same inputs, byte for byte (_dump), the road's steps including web's leaf replaced by
    rename under standing turn keys (the inode in the head, the review after the merge); a rewind that takes the latest
    plain prompt drops the re-check, and a plain prompt in the open turn after a re-examined block raises it; each board
    build is one build number, which marks the entry a derivation used; a departed session's held aggregate leaves with
    it. tests/test_feed_seg_held.py pins the walk itself against the one-pass loop."""

    BLOCK_T = T0 + 2850                    # g2's block: after turn 28's plain prompt, before turn 29's

    @staticmethod
    def _transcript_body(sid):
        if sid != WEB:
            return _Board._transcript_body(sid)
        recs, parent = [], None
        for i in range(30):
            rs, parent = anchor_turn(i, T0 + 100 * i, parent)
            recs += rs
        t = T0 + 3000
        recs += [uline(t, "ship step 30", "w-u30", parent), tline(t + 10, "w-c30", "w-u30", "toolu_w30")]
        return "".join(json.dumps(r) + "\n" for r in recs)

    def setUp(self):
        super().setUp()
        em = km.em
        td = Path(self.td.name)
        (td / "session-hosts").write_text("off\n")       # this state root is the test's own: no host spawns
        (td / "checkpoints").mkdir(exist_ok=True)
        ckpt = (em._CKPT_DIR_FN, dict(em._CKPT_CYCLE))
        em.set_checkpoint_dir(lambda: jd.STATE / "checkpoints")
        em.checkpoint_cycle_begin(1 << 40)               # a document write is never deferred by an earlier test's spend

        def restore_ckpt():
            em.set_checkpoint_dir(ckpt[0])
            em._CKPT_CYCLE.clear()
            em._CKPT_CYCLE.update(ckpt[1])
        self.addCleanup(restore_ckpt)
        self.cut = {}                                    # the armed rollback's cut uuid per session: the key's and the parse's
        cut_fn = lambda sid: self.cut.get(sid, "")
        self.addCleanup(jd.set_pending_cut_provider, jd._PENDING_CUT_FN)
        jd.set_pending_cut_provider(cut_fn)
        be = km._sdk()
        if be is not None:
            p = mock.patch.object(be, "pending_cut", cut_fn)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(km, "_warm_fleet_bg", lambda now: None)   # every tab is parsed by the test (_settle)
        p.start()
        self.addCleanup(p.stop)
        self.web_last, self.web_t, self.web_tid, self.n = "w-c30", T0 + 3010, "toolu_w30", 0
        tree = km._parse(str(self.tpath[WEB]), WEB, NOW)
        self.seg = {(ti, si): seg["id"] for ti, turn in enumerate(tree["turns"])
                    for si, seg in enumerate(km._segs_seam(turn, {}))}
        self.seams, self.rev = [], 1
        self._publish_web()
        self._settle()
        self._build()                                    # web derives warm and its closed turns are held

    # ── the world's writers ──
    def _t(self, dt=2):
        self.web_t += dt
        return self.web_t

    def _append(self, recs):
        with self.tpath[WEB].open("a") as fh:
            fh.write("".join(json.dumps(r) + "\n" for r in recs))
        self.web_last = recs[-1]["uuid"]

    def _stream(self, k):
        """One record of the open turn: the pending tool call's result, else another tool call."""
        if self.web_tid:
            self._append([rline(self._t(), "w-z%04d" % k, self.web_last, self.web_tid, "step %d ran" % k)])
            self.web_tid = None
        else:
            self.web_tid = "toolu_z%04d" % k
            self._append([tline(self._t(), "w-z%04d" % k, self.web_last, self.web_tid)])

    def _close_and_open(self, text):
        """The open turn's reply lands (end_turn) and a new typed ask opens the next turn with a running tool call."""
        self.n += 1
        a, u, c = "w-ya%02d" % self.n, "w-yu%02d" % self.n, "w-yc%02d" % self.n
        self._append([aline(self._t(), "Shipped: %s." % ANCHOR_PROSE, a, self.web_last)])
        t = self._t(4)
        self.web_tid = "toolu_y%02d" % self.n
        self._append([uline(t, text, u, a), tline(self._t(), c, u, self.web_tid)])

    def _compact(self):
        """The open turn's reply lands, then an auto compaction (its boundary and summary) and a new ask after it."""
        self.n += 1
        a, b, sm = "w-ya%02d" % self.n, "w-b%02d" % self.n, "w-s%02d" % self.n
        u, c = "w-yu%02d" % self.n, "w-yc%02d" % self.n
        self._append([aline(self._t(), "Closed out: %s." % ANCHOR_PROSE, a, self.web_last)])
        t = self._t(4)
        self.web_tid = "toolu_y%02d" % self.n
        self._append([{"type": "system", "subtype": "compact_boundary", "timestamp": iso(t), "uuid": b, "parentUuid": None,
                       "logicalParentUuid": a, "isMeta": False,
                       "compactMetadata": {"trigger": "auto", "preTokens": 160000, "postTokens": 9000}},
                      {"type": "user", "timestamp": iso(t + 1), "uuid": sm, "parentUuid": b, "isCompactSummary": True,
                       "isVisibleInTranscriptOnly": True,
                       "message": {"role": "user", "content": "summary so far: the notes-api search is paged"}},
                      uline(t + 2, "after the compaction: what remains of the search?", u, sm),
                      tline(t + 3, c, u, self.web_tid)])
        self.web_t = t + 3

    def _restore(self, k):
        """A document written from web's whole parse, a restart's in-memory state, and a record landing: the next parse
        restores the closed turns from the document."""
        leaf = str(self.tpath[WEB])
        km.em.asm_checkpoint_write(leaf, WEB, sdk_human=bool(km._display_sdk_human(WEB)), tree=km._parse(leaf, WEB, NOW))
        _fresh_parse_state()
        self._stream(k)

    def _replace_leaf(self, old, new):
        """Web's transcript replaced by rename (a new inode at the same path), the record `old` re-recorded under `new`:
        an in-turn uuid (turn 3's first segment's work anchor), so every closed turn's key stands and only the leaf's
        inode, which the key stats before the parse (ctx leaf_head), tells the held aggregate it no longer stands."""
        held = getattr(km, "_FEED_SEG_HELD", {})
        keys = held[WEB][2] if WEB in held else None
        recs = [json.loads(x) for x in self.tpath[WEB].read_text().splitlines() if x.strip()]
        for r in recs:
            if r.get("uuid") == old:
                r["uuid"] = new
            if r.get("parentUuid") == old:
                r["parentUuid"] = new
        ino = self.tpath[WEB].stat().st_ino
        tmp = self.tpath[WEB].with_name(self.tpath[WEB].name + ".new")
        tmp.write_text("".join(json.dumps(r) + "\n" for r in recs))
        os.replace(tmp, self.tpath[WEB])
        self.web_last = recs[-1]["uuid"]
        self.assertNotEqual(self.tpath[WEB].stat().st_ino, ino, "the premise: a new file under the path")
        if keys is not None:
            turns = km._parse(str(self.tpath[WEB]), WEB, NOW)["turns"]
            self.assertEqual(tuple(km._turn_hold_key(x) for x in turns[:len(keys)]), keys,
                             "the premise: every held turn key stands")

    def _seam13(self):
        """A seam that splits turn 13's segment between its two checks (t + 30): its reply moves into the tail."""
        return {"segs": [jd._seg_key(self.seg[(13, 0)])], "t": T0 + 1330, "top": WEB + ":g4", "text": "Paged the results"}

    def _publish_web(self, check_t=None, mt_bump=0, seams=None):
        """Web's goal store, in the judge's file shape, its goals' trails and log rows naming segments across the
        history (the ids of the first parse, which a seam's head keeps); `seams`, when given, is the field as written,
        whatever its type."""
        g = lambda n: WEB + ":g%d" % n
        s = lambda ti, si=0: self.seg.get((ti, si)) or self.seg[(ti, 0)]
        trail1 = [s(0), s(3), s(7), s(9, 1), s(13), s(15, 1), s(19), s(21)]
        nodes = {
            g(1): {"id": g(1), "parentId": None, "t": T0, "mt": T0 + 2100 + mt_bump, "text": GOAL_OF[WEB],
                   "nodeComplete": False, "blocked": False, "cleared": False, "trail": trail1,
                   "log": [{"kind": "verdict", "src": "planner", "why": "progress at step %d" % k, "at": T0 + 100 * k + 50,
                            "ev_t": T0 + 100 * k + 50, "seg": x} for k, x in enumerate(trail1)]},
            g(2): {"id": g(2), "parentId": None, "t": T0 + 600, "mt": self.BLOCK_T, "text": "pick the notes-api cursor format",
                   "nodeComplete": False, "blocked": True, "blockWhy": "offset or cursor", "cleared": False,
                   "blockSummary": "Pick offset or cursor paging. The cursor keeps pages stable while notes are added.",
                   "summaryAnchor": "w-a06", "briefedMt": NOW, "blockCheckT": check_t or self.BLOCK_T,
                   "trail": [s(6), s(27, 1)],
                   "log": [{"kind": "block", "src": "planner", "why": "needs the user's call", "at": self.BLOCK_T,
                            "ev_t": self.BLOCK_T, "seg": s(27, 1)}]},
            g(3): {"id": g(3), "parentId": g(1), "t": T0 + 400, "mt": T0 + 1000, "text": "keep the cap work going",
                   "nodeComplete": True, "blocked": False, "cleared": False, "summary": "Continued the cap work.",
                   "trail": [s(4), s(10)], "log": []},
            g(4): {"id": g(4), "parentId": None, "t": T0 + 1200, "mt": T0 + 1300, "text": "page the notes-api search results",
                   "nodeComplete": True, "blocked": False, "cleared": False,
                   "summary": "Paged the search results and checked the cursor.", "settledAt": T0 + 1900,
                   "trail": [s(12), s(13)], "log": []},
        }
        store = {"rompUuid": WEB, "seq": self.rev, "rev": self.rev, "placementsV": jd.PLACEMENTS_V, "placements": {},
                 "nodes": nodes, "status": {g(1): "working", g(2): "blocked", g(4): "completed"}, "lastNode": g(1),
                 "seams": list(self.seams) if seams is None else seams}
        p = jd.GOALDIR / (WEB + ".json")
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(store))
        os.replace(tmp, p)

    # ── the reads ──
    def _settle(self):
        """The chat's parse of every tab (the feed reads the parse cache-only)."""
        for sid in SIDS:
            km._parse(str(self.tpath[sid]), sid, NOW)

    def _warm_cold(self, label):
        """The board as the warm memos give it, asserted equal (_dump) to a build from cleared memos over the same inputs
        and the same side tables; the warm memos are put back, so the next step builds on the warm chain."""
        self._settle()
        side = _side_snapshot()
        warm = self._build()
        side_after, memo = _side_snapshot(), _memo_snapshot()
        _side_restore(side)
        _reset_memo()
        cold = self._build()
        _memo_restore(memo)
        _side_restore(side_after)
        self.assertEqual(_dump(warm), _dump(cold), "%s: the warm board is the cold one" % label)
        return warm

    def _folded(self, fn):
        """(the indexes of web's turns whose segments the card anchor walk folded during fn(), fn's result): the walk's
        latest-prose read (_seg_last_text, which no other reader on the feed's path calls) mapped to its turn."""
        tree = km._parse(str(self.tpath[WEB]), WEB, NOW)
        idx = {id(a): ti for ti, turn in enumerate(tree["turns"]) for a in turn["atoms"]}
        seen, real = set(), km._seg_last_text

        def spy(atoms):
            ti = next((idx[id(a)] for a in atoms if id(a) in idx), None)
            if ti is not None:
                seen.add(ti)
            return real(atoms)
        with mock.patch.object(km, "_seg_last_text", spy):
            out = fn()
        return seen, out

    def _tree_row(self, feed, nid):
        card = self._cards(feed)[nid]
        return next(r for r in card["tree"] if r["id"] == nid)

    # ── the tests ──
    def test_a_streaming_append_folds_the_open_turn_alone(self):
        self._stream(1)
        self._settle()
        folded, f = self._folded(self._build)
        self.assertEqual(folded, {30}, "only the open turn's segments were folded (before the hold: every one of the 31 "
                                       "turns, on every derivation)")
        self.assertIn(WEB + ":g1", self._cards(f))
        self._close_and_open("next: page the archive")
        self._settle()
        folded, f = self._folded(self._build)
        self.assertEqual(folded, {30, 31}, "a turn boundary folds the turn that closed and the one that opened")
        self._warm_cold("after the boundary")

    def test_a_republish_with_the_same_seams_folds_the_open_turn_alone(self):
        self.rev += 1
        self._publish_web(mt_bump=7)                     # a planner's write: a node moved, the seams as they were
        self._settle()
        folded, f = self._folded(self._build)
        self.assertEqual(folded, {30}, "the store moved but not its seams: the held turns stand")
        self.assertEqual(self._cards(f)[WEB + ":g1"]["t"], T0 + 2107, "the premise: the republish reached the card")
        self.seams = [self._seam13()]
        self.rev += 1
        self._publish_web()
        self._settle()
        folded, f = self._folded(self._build)
        self.assertEqual(folded, set(range(31)), "a seam stamped: every turn folded again")

    def test_the_board_equals_a_cold_derivation_after_every_road_step(self):
        f = self._warm_cold("the history at rest")
        self.assertEqual(sorted(self._cards(f)),
                         sorted([WEB + ":g1", WEB + ":g2", WEB + ":g4", API + ":g1", TESTS + ":g1"]))
        self.assertIn((9, 1), self.seg, "the premise: a second typed prompt mid-turn opens a second segment")
        self.assertEqual(self._tree_row(f, WEB + ":g4")["anchorUuid"], "w-a13", "the premise: g4 lands on turn 13's reply")
        log1 = [r["anchorUuid"] for r in self._tree_row(f, WEB + ":g1")["log"]]
        self.assertEqual(len(log1), 8)
        self.assertTrue(all(log1), "the premise: every log row of g1 resolves to an anchor: %r" % log1)
        self.assertEqual(self._cards(f)[WEB + ":g2"]["summaryAnchorUuid"], "w-a06",
                         "the premise: the cited tier holds (the citation is in the citable set)")
        self._stream(1)
        self._warm_cold("an append to the open turn")
        self._stream(2)
        self._warm_cold("its tool call")
        self._close_and_open("next: page the archive")
        self._warm_cold("the open turn closes and another opens")
        self.rev += 1
        self._publish_web(mt_bump=5)
        self._warm_cold("a republish with the same seams")
        self.seams = [self._seam13()]
        self.rev += 1
        self._publish_web()
        f = self._warm_cold("a seam splits turn 13's segment")
        self.assertEqual(self._tree_row(f, WEB + ":g4")["anchorUuid"], "w-c13",
                         "the premise: the seam moved turn 13's reply into its tail")
        self.seams = []
        self.rev += 1
        self._publish_web()
        f = self._warm_cold("the seam removed")
        self.assertEqual(self._tree_row(f, WEB + ":g4")["anchorUuid"], "w-a13")
        self._replace_leaf("w-c03", "w-x03")
        f = self._warm_cold("the leaf replaced by rename, every turn key standing")
        log1 = [r["anchorUuid"] for r in self._tree_row(f, WEB + ":g1")["log"]]
        self.assertIn("w-x03", log1, "the premise: the replaced file moved a log row's work anchor: %r" % log1)
        self._compact()
        self._warm_cold("an auto compaction")
        self._restore(3)
        self._settle()
        self.assertEqual(km._parse_mode.get(str(self.tpath[WEB])), "restore", "the premise: the parse restored")
        self._warm_cold("a restart that restores from the document")
        self._stream(4)
        self._warm_cold("an append over the restored turns")
        self._close_and_open("after the restart: the archive's cursor")
        self._warm_cold("a turn boundary over the restored turns")

    def test_the_plain_prompt_time_drops_when_a_rewind_removes_the_latest_plain_reply(self):
        f = self._warm_cold("at rest")
        self.assertTrue(self._cards(f)[WEB + ":g2"]["rejudging"], "the premise: the latest plain prompts came after the block")
        self.cut[WEB] = "w-a28"                          # the rolled-back world ends at turn 28's reply
        f = self._warm_cold("a rewind cut at turn 28's reply")
        card = self._cards(f)[WEB + ":g2"]
        self.assertFalse(card["rejudging"], "the rewind took the plain prompt the latch read")
        self.assertEqual(card["column"], "needs_input")
        self.cut[WEB] = ""
        f = self._warm_cold("the cut released")
        self.assertTrue(self._cards(f)[WEB + ":g2"]["rejudging"])

    def test_a_plain_prompt_in_the_open_turn_after_a_re_examined_block_raises_the_re_check(self):
        self.rev += 1
        self._publish_web(check_t=T0 + 2950)             # the unblocker examined evidence up to T0+2950 (the seams as they were)
        f = self._warm_cold("the block re-examined past turn 29's prompt")
        self.assertTrue(self._cards(f)[WEB + ":g2"]["rejudging"],
                        "the open turn's plain prompt (T0+3000) came after the re-examination")

    def test_each_board_build_is_one_build_number_and_a_derivation_marks_the_entry_it_used(self):
        """Past the byte bound a store sheds only entries no derivation of the current build used (the review after the
        merge; tests/test_feed_seg_held.py pins the shed): build_feed raises the build number once per build, never by a
        clock, and the derivation that uses or stores web's aggregate marks it with that number. A kernel without the
        number (the base commit this change's red-first run pins against) reads 0 here and runs red on the assertions."""
        num = lambda: getattr(km, "_FEED_SEG_BUILD", [0])[0]
        b0 = num()
        self._build()
        self._build()
        self.assertEqual(num() - b0, 2, "one build number per build_feed")
        self._stream(1)
        self._settle()
        self._build()                                    # web derives: its held entry is reused and marked
        held = getattr(km, "_FEED_SEG_HELD", {})
        self.assertIn(WEB, held, "the premise: web's closed turns are held")
        self.assertEqual(held[WEB][6:], (num(),), "the entry carries the number of the build that used it")

    def test_a_departed_sessions_held_aggregate_leaves_with_it(self):
        held = getattr(km, "_FEED_SEG_HELD", None)
        self.assertIsNotNone(held, "the kernel holds the card anchor walk's closed turns")
        self.assertIn(WEB, held, "the premise: web's closed turns are held")
        self.live.pop(WEB)                               # the session is gone from the backend's live map ...
        (jd.NAMES / WEB).unlink()                        # ... and from the names registry
        jd._discover_cache.clear()
        f = self._build()
        self.assertNotIn(WEB + ":g1", self._cards(f))
        self.assertNotIn(WEB, held, "the departed session's aggregate left with it")
        self.assertEqual(km._feed_memo_report()["segEntries"], len(held))

    def test_a_goal_store_whose_seams_is_a_truthy_scalar_keeps_its_cards_on_a_cold_build(self):
        """Web's store with its seams field a truthy scalar where a list belongs (1, True, 1.5), each on a cold kernel
        (no earlier entry to serve in a failure's place). The held walk read the seams' fingerprint before the fold's
        try, so the raise left web's derivation: build_feed's guard said so, and with nothing memoized web's cards left
        the board. The one-pass loop it replaced met such seams inside its try and cost only the anchors. Now no
        derivation raises, web keeps its cards, and nothing is held for it. tests/test_feed_seg_held.py pins the walk."""
        bells = []                                       # the rows the build's failure guard rings, nothing on the ring
        p = mock.patch.object(km, "_sync_notice", lambda text, ok=True, kind="sync":
                              bells.append(str(text)) if str(text).startswith("feed: the cards for") else None)
        p.start()
        self.addCleanup(p.stop)
        want = {WEB + ":g1", WEB + ":g2", WEB + ":g4"}
        self.assertLessEqual(want, set(self._cards(self._build())), "the premise: web's cards with its seams a list")
        for bad in (1, True, 1.5):
            self.rev += 1
            self._publish_web(seams=bad)
            self._settle()
            _reset_memo()                                # a cold kernel: no earlier entry, no held aggregate
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                f = self._build()
            self.assertEqual(km._feed_memo_report()["failed"], 0,
                             "%r: no derivation raised: %s" % (bad, err.getvalue()[-800:]))
            self.assertLessEqual(want, set(self._cards(f)), "%r: web keeps its cards" % (bad,))
            self.assertNotIn(WEB, km._FEED_SEG_HELD, "%r: nothing is held under seams the walk cannot read" % (bad,))
            self.assertEqual(bells, [], "%r: no failure was rung" % (bad,))

    def test_a_seeded_random_walk_matches_a_cold_derivation_after_every_step(self):
        rng = random.Random(20261006)
        ops = ("stream", "stream", "stream", "close", "republish", "seam", "rewind", "rewind", "restore", "compact")
        plan = ["stream", "close", "republish", "seam", "rewind", "rewind", "restore", "compact"]   # every kind once,
        plan += [rng.choice(ops) for _ in range(26)]                                             # then the seeded draw
        seen = collections.Counter()
        for step, op in enumerate(plan):
            seen[op] += 1
            if op != "rewind" and self.cut.get(WEB):
                self.cut[WEB] = ""                       # a record landing spends an armed rollback: release it before a write
            if op == "stream":
                self._stream(100 + step)
            elif op == "close":
                self._close_and_open(rng.choice(("next: page step %d" % step, "continue",
                                                 "answer %d <!-- romp-goal-id: %s:g2 -->" % (step, WEB))))
            elif op == "republish":
                self.rev += 1
                self._publish_web(check_t=rng.choice((None, T0 + 2950)), mt_bump=step)
            elif op == "seam":
                self.seams = [] if self.seams else [self._seam13()]
                self.rev += 1
                self._publish_web()
            elif op == "rewind":
                self.cut[WEB] = "" if self.cut.get(WEB) else "w-a%02d" % rng.randrange(5, 30)
            elif op == "restore":
                self._restore(100 + step)
            else:
                self._compact()
            self._warm_cold("step %d (%s)" % (step, op))
        self.assertTrue(all(seen[o] for o in ("stream", "close", "republish", "rewind", "restore")),
                        "the premise: the walk took every kind of step: %r" % dict(seen))


if __name__ == "__main__":
    unittest.main()

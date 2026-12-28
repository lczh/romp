#!/usr/bin/env python3
"""The timeline's page made by romp-read from what only the kernel knows (rust/crates/romp-read/src/page.rs): every session's bars, marks and row,
the arrows and the judges' band, over the random sessions of test_rust_row.py with the logs of test_rust_timeline.py around them."""
import collections
import json
import os
import random
import tempfile
import time
import unittest
from unittest import mock
from romp_load import load_source

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
D = os.path.dirname(os.path.realpath(__file__))
rr = load_source("rust_rows_for_the_page", os.path.join(D, "test_rust_row.py"))
km, jd, fm, rsh, NOW, REAL, slept = rr.km, rr.jd, rr.fm, rr.rsh, rr.NOW, rr.REAL, rr.slept
ROUNDS = int(os.environ.get("ROMP_FUZZ_ROUNDS", "50"))


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class Pages(rr.Rows):
    locals().update({name: None for name in dir(rr.Rows) if name.startswith("test_")})     # the parent's own run in its file

    def setUp(self):
        super().setUp()
        self.pages, self.had = [], collections.Counter()

    def logs(self, r):
        """The judges' log, a call of every judge now and then, and captions of some segments."""
        with open(jd.STATE / "judge-usage.jsonl", "a") as f:
            for _ in range(r.randrange(12)):
                t = NOW - r.choice((r.randrange(900), r.randrange(2 * km.TL_HORIZON)))
                f.write(json.dumps({"fsid": r.choice(fm.SIDS), "judge": r.choice(("gister", "opener", "closer", "briefer", None)), "sent": t, "recv": t + r.choice((0.5, 9)), "ms": 9, "in": r.randrange(3)}) + "\n")
        jd.CAPDIR.mkdir(parents=True, exist_ok=True)
        for sid in fm.SIDS:
            if r.random() < 0.6:                           # a letter taken in, by the id it has in the postal log
                self.say(sid, 3, type="user", message={"role": "user", "content": "from api: look\n<!-- romp-msg-id: q%d -->" % r.randrange(6)})
            segs = [g["id"] for t in km._parse(str(self.tpath[sid]), sid, NOW)["turns"] for g in km._segs_seam(t, {})]
            (jd.CAPDIR / (sid + ".jsonl")).write_text("".join(json.dumps({"id": g + r.choice(("", "", "#p")), "grain": "segment", "t": NOW - r.choice((r.randrange(900), r.randrange(900), km.TL_HORIZON + r.randrange(-90, 900))), "caption": r.choice(("did it", "")), "live": False}) + "\n"
                                                              for g in [*segs, *("gone:%d" % i for i in range(r.choice((0, 0, 200))))] if r.random() < 0.95))

    def warm_up(self):
        """The process holds the living sessions, as the feed's parts leave it."""
        with mock.patch.object(rsh, "BOARD_S", 1e12):
            self.feed(); self.rest()
        self.assertTrue(rr.until(lambda: self.sh.holds >= set(self.live)), (self.sh.holds, self.sh.report()))

    def round(self, r):
        super().round(r)
        self.logs(r)
        for sid in fm.SIDS:
            if r.random() < 0.15:
                self.live.pop(sid, None)                     # ended a moment ago: its lane stands, struck
        for again in range(2):                             # and once more: an ended lane from what is kept of it
            if not again:
                self.warm_up()
            with mock.patch.object(rsh, "BOARD_S", -1.0):
                frame = km.build_timeline(NOW + 7 + again, self.live)
            self.rest()
            self.had["none living"] += not self.live
            self.had["ended"] += sum(not s["live"] for s in frame["sessions"]); self.had["arrows"] += len(frame["messages"])
            self.had["calls"] += sum(map(len, frame["judging"].values())); self.had["bars"] += sum(map(len, frame["turns"].values()))
            self.had["letters"] += sum(1 for v in frame["turns"].values() for b in v if b.get("d"))
            self.had["words"] += sum(1 for v in frame["judging"].values() for c in v if c.get("x")); self.had["pages"] += 1

    def count(self):
        return {k: v for k, v in self.sh.n.items() if k.startswith("page ")}

    def compared(self):
        return {k: v for k, v in self.count().items() if k != "page lanes stood"}

    def test_random_pages_are_the_kernels_to_the_byte(self):
        r = random.Random(int(os.environ.get("ROMP_FUZZ_SEED", "11")))
        self.rounds(r.randrange(999), ROUNDS, "on", lambda: self.round(r))
        n = self.count()
        log = (jd.STATE / rsh.LOG).read_text()[-900:] if (jd.STATE / rsh.LOG).exists() else ""
        refused = n.pop("page refused", 0)                 # a transcript written anew in place, as no session's is
        kept = n.pop("page lanes kept", 0); self.assertGreater(n.pop("page lanes stood"), ROUNDS)
        self.assertEqual(n, {"page same": 2 * ROUNDS - refused - self.had["none living"]}, "%s %s" % (dict(self.sh.reasons), log))
        self.assertLessEqual(kept, ROUNDS // 5, dict(self.sh.reasons))
        self.assertLessEqual(refused, ROUNDS // 10)
        for k in ("ended", "arrows", "calls", "bars", "words", "letters"):
            self.assertGreater(self.had[k], ROUNDS // 3, dict(self.had))

    def test_a_lane_that_cannot_be_asked_about_goes_along_as_made_and_the_others_are_compared(self):
        self.begin(); self.warm_up()
        with mock.patch.object(rsh, "BOARD_S", -1.0):
            before = dict(self.sh.n)
            km.build_timeline(NOW, self.live); self.rest()
            self.assertEqual({k: v for k, v in self.sh.n.items() if k.split()[0] in ("page", "timeline", "row") and k != "page lanes stood" and v != before.get(k)}, {"page same": 1}, self.sh.report())
            real_tree, other = self.sh.tree, fm.SIDS[1]
            with mock.patch.object(self.sh, "tree", lambda sid, *a: "a parse no longer held" if sid == other else real_tree(sid, *a)):
                km.build_timeline(NOW + 1, self.live); self.rest()
            with mock.patch.object(self.sh, "tree", lambda *a: "a parse no longer held"):      # none to ask about: nothing to learn
                km.build_timeline(NOW + 1, self.live); self.rest()
            real = km._merge_live_atoms

            def merge(p, sid, *a, **k):
                self.word_of[sid] = True                    # a compaction begins once the lane has begun
                return real(p, sid, *a, **k)
            with mock.patch.object(km, "_merge_live_atoms", merge):
                km.build_timeline(NOW + 2, self.live); self.rest()
        # every lane met a compaction that began meanwhile in the last build: none was asked about
        self.assertEqual(self.compared(), {"page same": 2, "page skipped": 2, "page lanes kept": 7})
        self.assertEqual(dict(self.sh.reasons), {"page lane kept: a parse no longer held": 4, "page lane kept: raced": 3})

    def test_no_session_is_read_for_a_page_and_none_kept_in_use_by_one(self):
        """In both modes: a page is asked about once the process holds a session, of those it holds."""
        for word in ("on", "serve"):
            self.begin(word); self.sh.enabled()
            with mock.patch.object(rsh, "BOARD_S", -1.0), mock.patch.object(rsh, "ROW_S", 1e12):
                n = self.sh.n["page same"]
                self.sh.holds = frozenset()
                km.build_timeline(NOW, self.live); self.rest()
                self.assertEqual(self.sh.n["page same"], n, word)
                self.warm_up()
                self.sh.holds = frozenset(self.live) - {fm.API}     # let go of since: its lane goes along as made
                k = self.sh.n["page lanes kept"]
                with mock.patch.object(rsh, "LANE_S", 1e12):
                    km.build_timeline(NOW + 1, self.live); self.rest()
                self.assertEqual((self.sh.n["page same"], self.sh.n["page lanes kept"]), (n + 1, k + 1), self.sh.report())

    def test_the_rows_keep_their_turn_from_page_to_page(self):
        """At the paces it ships with, over more than one page's interval: no session's row is left out."""
        got, clock = self.asked(), [1000.0]
        self.begin(); self.warm_up()
        with mock.patch.object(rsh, "ROW_S", 1.0), mock.patch.object(rsh, "BOARD_S", 10.0), mock.patch.object(rsh.time, "monotonic", lambda: clock[0]):
            self.sh.paged = self.sh.framed = self.sh.lined = 990.0
            del got[:]
            for _ in range(30):
                clock[0] += 5.05
                km.build_timeline(NOW, self.live); self.rest()
        turns = collections.Counter(got)
        self.assertEqual(set(turns), set(fm.SIDS))
        self.assertLessEqual(max(turns.values()) - min(turns.values()), 1, turns)
        self.assertGreater(self.sh.n["page same"], 5, self.sh.report())

    def test_a_lane_stands_until_what_it_is_made_of_moves(self):
        self.begin(); self.warm_up()
        sid, tail, branch = fm.WEB, [], {}
        def page():
            n, was = self.sh.n["page lanes stood"], self.sh.n["page same"]
            with mock.patch.object(rsh, "BOARD_S", -1.0):
                km.build_timeline(NOW, self.live); self.rest()
            self.assertEqual((self.sh.n["page same"], self.count().get("page diff")), (was + 1, None), self.sh.report())
            return self.sh.n["page lanes stood"] - n
        def cards():
            f = jd.STATE / "goals" / (sid + ".json"); st = json.loads(f.read_text())
            next(iter(st["nodes"].values()))["title"] = "another name"
            f.with_suffix(".tmp").write_text(json.dumps(st)); os.replace(f.with_suffix(".tmp"), f)
        def captions():
            g = km._segs_seam(km._parse(str(self.tpath[sid]), sid, NOW)["turns"][-1], {})[0]["id"]
            jd.CAPDIR.mkdir(parents=True, exist_ok=True)
            (jd.CAPDIR / (sid + ".jsonl")).write_text(json.dumps({"id": g, "grain": "segment", "t": NOW - 5, "caption": "what it was"}) + "\n")
        def archive():
            (jd.STATE / "archive").mkdir(exist_ok=True)
            (jd.STATE / "archive" / (sid + ".json")).write_text(json.dumps({"t": NOW - 4, "headline": "all of it"}))
        def live():
            last = [json.loads(x) for x in self.tpath[sid].read_text().splitlines() if '"uuid"' in x][-1]["uuid"]
            tail.append({"type": "assistant", "uuid": "live1", "session_id": sid, "parentUuid": last, "t": NOW - 3, "message": {"role": "assistant", "content": [{"type": "text", "text": "on its way"}]}})
        def fork():
            t = [x["t"] for x in km._parse(str(self.tpath[sid]), sid, NOW)["turns"]][-1]
            branch[fm.API] = [{"sid": sid, "t": t, "cut": ""}]
        def mark():                                        # a verdict without its time, which Python drops at the horizon
            f = jd.STATE / "goals" / (sid + ".json"); st = json.loads(f.read_text())
            next(iter(st["nodes"].values())).setdefault("log", []).append({"src": "closer", "kind": "done", "why": "x"})
            f.with_suffix(".tmp").write_text(json.dumps(st)); os.replace(f.with_suffix(".tmp"), f)
        be = km._sdk() or mock.Mock(spec=[])
        with mock.patch.object(km, "_sdk", lambda: be), mock.patch.object(be, "fork_children", lambda: branch, create=True), \
                mock.patch.object(km._UNOWNED, "live_atoms", lambda s: list(tail) if s == sid else [], create=True), mock.patch.object(km._UNOWNED, "prune_live", lambda *a, **k: None, create=True):
            page()
            for what, stand in ((lambda: None, 3), (cards, 2), (mark, 2), (captions, 2), (archive, 2), (fork, 2), (branch.clear, 2), (lambda: self.say(sid, 9, type="user", message={"role": "user", "content": "and this"}), 2),
                                (live, 2), (lambda: slept((NOW - 400, NOW - 300)), 0)):
                what(); time.sleep(0.02)
                self.assertEqual((page(), page()), (stand, 3), what)

    def test_the_hosts_sleeps_are_those_the_kernel_knew_of(self):
        self.begin(); self.warm_up()
        def page():
            n = self.sh.n["page same"]
            with mock.patch.object(rsh, "BOARD_S", -1.0):
                km.build_timeline(NOW, self.live); self.rest()
            return self.sh.n["page same"] - n
        spans = [(t["t"] + 0.1, (t.get("end") or NOW) - 0.1) for t in km._parse(str(self.tpath[fm.WEB]), fm.WEB, NOW)["turns"]]
        slept((NOW - 5000, NOW - 4000))
        log = jd.STATE / "kernel-downtime.jsonl"
        with open(log, "a") as f:                          # one it has yet to hear of, over all a session did
            f.write("".join(json.dumps({"start": a, "end": b}) + "\n" for a, b in spans if b > a))
        self.assertEqual(page(), 1, self.sh.report())
        slept((NOW - 5000, NOW - 4000)); log.rename(log.with_suffix(".away")); log.mkdir()
        km._record_suspend((NOW - 3000, NOW - 2900))       # the log could not take it
        log.rmdir(); log.with_suffix(".away").rename(log); time.sleep(0.02)
        self.assertEqual(page(), 0)
        self.assertIn("behind the kernel", str(dict(self.sh.reasons)))
        km._record_suspend((NOW - 2000, NOW - 1900)); time.sleep(0.02)     # the next takes both
        self.assertEqual([json.loads(x)["start"] for x in log.read_text().splitlines()], [NOW - 5000, NOW - 3000, NOW - 2000])
        self.sh.unfit.clear()
        self.assertEqual(page(), 1, self.sh.report())

    def test_mail_a_comment_or_a_clear_that_comes_meanwhile_is_raced(self):
        self.begin(); self.warm_up()
        real = km._judge_usage_rows
        for path in (jd.STATE / "timeline" / "messages.jsonl", jd.STATE / "comments" / (fm.WEB + ".json"), jd.STATE / "episodes" / (fm.WEB + ".jsonl")):
            def later():
                time.sleep(0.02)                           # a file's time is a few ms coarse on Linux
                path.write_text("{}\n")                    # after the lanes were made, before the page is asked about
                return real()
            with mock.patch.object(rsh, "BOARD_S", -1.0), mock.patch.object(km, "_judge_usage_rows", later):
                km.build_timeline(NOW, self.live); self.rest()
        n = self.count()
        self.assertEqual((n.get("page raced"), n.get("page diff")), (3, None), self.sh.report())

    def test_too_much_to_write_down_is_not_and_a_refusal_that_lasts_is_logged_once(self):
        self.begin(); self.warm_up()
        with mock.patch.object(rsh, "BOARD_S", -1.0):
            with mock.patch.object(rsh, "FRAME_CHARS", -1):
                km.build_timeline(NOW, self.live); self.rest()
            self.assertEqual(self.compared(), {"page long": 1})
            self._publish_raw(fm.WEB, "wire it", blocked=False)
            jd._overrides_dir().mkdir(exist_ok=True)
            (jd._overrides_dir() / (fm.WEB + ".jsonl")).write_text(json.dumps({"t": NOW, "op": "restore", "nodes": {fm.WEB + ":gone": {"id": fm.WEB + ":gone"}}}) + "\n")
            for i in range(3):                             # refused for one session: the others' lanes are compared from then on
                km.build_timeline(NOW + i, self.live); self.rest()
            self.assertEqual(self.compared(), {"page long": 1, "page refused": 1, "page same": 2, "page lanes kept": 2}, self.sh.report())
            for _ in range(2):                             # and where it goes on being asked about
                self.sh.unfit.clear()
                km.build_timeline(NOW, self.live); self.rest()
            self.assertEqual((len(self.logged()), self.count()["page refused"]), (1, 3))
            self.sh.unfit.clear(); self.sh.told.clear()    # the setting written again
            km.build_timeline(NOW, self.live); self.rest()
        self.assertEqual([(r["page"], r["sid"]) for r in self.logged()], [("refused", fm.WEB)] * 2)
        self.assertEqual(sum(v for k, v in self.sh.reasons.items() if "restore" in k), 4, self.sh.report())

    def logged(self):
        return [r for r in map(json.loads, (jd.STATE / rsh.LOG).read_text().splitlines()) if "page" in r]

    def why(self):
        return self.logged()[-1]["why"]

    def test_a_process_that_ends_or_begins_anew_holds_nothing(self):
        self.begin(); self.warm_up()
        self.word("serve"); self.sh.enabled()
        self.assertEqual(self.sh.holds, frozenset())
        with mock.patch.object(rsh, "BOARD_S", -1.0):
            km.build_timeline(NOW, self.live); self.rest()
        self.assertEqual({k: v for k, v in self.compared().items() if k != "page same"}, {}, self.sh.report())


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class Drawn(Pages):
    """The page made there to be sent (kernel._timeline_drawn): put together from what moved, it is what build_timeline and _delta_parts make."""
    locals().update({name: None for name in dir(Pages) if name.startswith("test_")})

    def setUp(self):
        super().setUp()
        km._tl_held[:] = [None, {}]; km._built_timeline[:] = [None, None, 0.0, 0.0]
        self.addCleanup(lambda: km._built_timeline.__setitem__(slice(None), [None, None, 0.0, 0.0]))
        self.went = {}
        self.known = {"runs": [], "threads": {}, "usage": None, "forks": {}}
        q = mock.patch.object(km, "_client_send", lambda c, s, key=None: self.went.setdefault(c["n"], []).append(s) or True); q.start(); self.addCleanup(q.stop)
        self.pair = [{"n": n, "alive": True, "delta": True, "ledgers": True, "app": "timeline", "lock": km.threading.RLock(), "send": lambda s: None} for n in ("python", "drawn")]

    def begin(self, word="serve timeline"):
        super().begin(word)

    def both(self, now):
        """The page as Python makes it and as it is drawn, at one moment."""
        clock = time.time()
        with mock.patch.object(km.time, "time", lambda: clock):
            mine = km.build_timeline(now, self.live)
            theirs = km._timeline_drawn(now, self.live, self.sh)
        return mine, theirs

    def same(self, mine, theirs, typed=True):
        bars = {"type": "bars", "turns": mine["turns"], "judging": mine["judging"], "messages": mine["messages"], "now": mine["now"], "warming": False}
        (colls, rest, sig), (_, whole, mark, parts) = km._delta_parts("bars", bars), km._bars_fill(theirs, False)
        self.assertEqual(json.dumps({k: v for k, v in km._timeline_skeleton(mine).items() if typed or k != "type"}, default=str), json.dumps(km._timeline_skeleton(theirs)))
        self.assertEqual((parts[1], parts[2]), (rest, sig))
        for name in ("turns", "judging", "messages"):
            self.assertEqual(parts[0][name][1], colls[name][1], name)
            self.assertEqual({k: (e[0], e[1]) for k, e in parts[0][name][0].items()}, {k: (json.loads(e[1]), e[1]) for k, e in colls[name][0].items()}, name)
            self.assertEqual(list(parts[0][name][0]), list(colls[name][0]))
        self.assertEqual(mark, km._parts_sig((colls, rest, sig)))
        self.assertEqual(whole.text(), json.dumps(bars, default=str))
        for c, tl in zip(self.pair, (mine, theirs)):       # and a browser is sent the same, whole or what changed
            km._send_slot(c, "bars", *km._bars_fill(tl, False))
        self.assertEqual(self.went.get("python"), self.went.get("drawn"))

    def world(self, r):
        """What only the kernel knows, some of it moved: flags, a model picked, calls in flight, threads, a fork, the usage. (To mute a
        session clears its cards, in the journal alone until the judge's next save: its store is refused until then.)"""
        if r.random() < 0.7:
            for sid in fm.SIDS:
                (jd._overrides_dir() / (sid + ".jsonl")).unlink(missing_ok=True)
        for sid in fm.SIDS:
            for flag in ("hideFromFeed", "notify", "postalServiceOff"):
                if r.random() < 0.15:
                    km._set_session_flag(sid, flag, r.random() < 0.5)
            if sid in self.live:
                self.live[sid]["modelPending"] = r.random() < 0.2
        if r.random() < 0.3:
            self.sh.holds -= {r.choice(fm.SIDS)}               # put out for want of room
        a, b = r.sample(fm.SIDS, 2)
        self.known = {"runs": [{"fsid": r.choice(fm.SIDS), "judge": r.choice(("gister", "opener")), "sent": NOW - r.randrange(60)} for _ in range(r.choice((0, 0, 1, 3)))],
                      "threads": {rr.FAR: (r.choice(fm.SIDS), NOW - 90, r.choice(("a thread", None)))} if r.random() < 0.5 else {}, "usage": r.choice((None, {"pct": r.randrange(99)})),
                      "forks": {a: [{"sid": b, "t": NOW - r.randrange(400), "cut": ""}]} if r.random() < 0.4 else {}}
        for k, v in self.known.items():
            self.had[k] += bool(v)

    def round(self, r):
        km._task_seg_cache.clear(); km._BG_TOPS_CACHE.clear()      # a round's transcripts have the ids of the last one's with other words, as none has
        rr.Rows.round(self, r)
        self.logs(r)
        for sid in fm.SIDS:
            if r.random() < 0.15:
                self.live.pop(sid, None)
        with mock.patch.object(jd, "active_runs", lambda: self.known["runs"]), mock.patch.object(km, "_thread_anchors", lambda _s: self.known["threads"]), \
                mock.patch.object(km, "_usage_for_client", lambda: self.known["usage"]), mock.patch.object(km, "_sdk", lambda: self.be), mock.patch.object(rsh, "FETCH_S", 0.0):
            for again in range(3):
                self.world(r)
                if not again:
                    self.feed(); self.rest()               # a muted session is not held by this
                elif r.random() < 0.5:                     # and of a lane that ended, what it is kept under
                    for sid in set(fm.SIDS) - set(self.live):
                        (jd.CAPDIR / (sid + ".jsonl")).write_text(json.dumps({"id": "x%d" % again, "grain": "segment", "t": NOW - 5, "caption": "c"}) + "\n"); self.had["moved"] += 1
                if again == 2:                             # drawn first: nothing is kept of a lane that ended since
                    clock = time.time()
                    with mock.patch.object(km.time, "time", lambda: clock):
                        theirs = km._timeline_drawn(NOW + 9, self.live, self.sh); mine = km.build_timeline(NOW + 9, self.live)
                else:
                    mine, theirs = self.both(NOW + 7 + again)
                if theirs is not None:
                    self.same(mine, theirs)
                self.rest()                                # what it did not hold is read
                self.had["drawn"] += theirs is not None; self.had["ended"] += sum(not s["live"] for s in mine["sessions"])

    def test_random_pages_are_drawn_as_python_makes_them(self):
        self.be = km._sdk() or mock.Mock(owns=lambda sid: False)
        q = mock.patch.object(self.be, "fork_children", lambda: self.known["forks"], create=True); q.start(); self.addCleanup(q.stop)
        r = random.Random(int(os.environ.get("ROMP_FUZZ_SEED", "12")))
        self.rounds(r.randrange(999), ROUNDS, "serve timeline", lambda: self.round(r))
        self.assertGreater(self.had["drawn"], ROUNDS * 2, "%s %s" % (dict(self.had), dict(self.sh.reasons)))
        self.had["kept"] = self.sh.n["drawn lanes kept"]
        for k in ("ended", "runs", "threads", "usage", "forks", "moved", "kept"):
            self.assertGreater(self.had[k], ROUNDS // (5 if k != "kept" else 20), dict(self.had))
        self.assertGreater(self.sh.n["page lanes stood"], ROUNDS // 2)
        self.assertGreater(sum(s.startswith('{"type": "delta"') for s in self.went["drawn"]), ROUNDS // 4)

    def serve(self, now):
        """The page as a push gets it, whatever was made before it."""
        km._built_timeline[:] = [None, {"an": "older one"}, 0.0, 0.0]
        with mock.patch.object(rsh, "BOARD_S", 10.0):
            return km._cached_timeline(now, self.live, ("sig", now))

    def drawn(self, now, kept=0):
        n = self.sh.n["drawn lanes kept"]
        tl = self.serve(now)
        self.assertIsInstance(tl, km._TimelineDrawn, self.sh.report())
        self.assertEqual(self.sh.n["drawn lanes kept"] - n, kept, self.sh.report())
        self.rest()
        self.same(km.build_timeline(now, self.live), tl)

    def test_the_page_a_push_serves_is_drawn_and_python_makes_it_where_that_fails(self):
        self.begin(); self.warm_up()
        self.sh.paged = time.monotonic()
        self.drawn(NOW)
        self.assertEqual(km._tl_held[0], 1)
        broken = (("late", True, mock.patch.object(rsh, "DRAW_S", -1.0)), ("raised", True, mock.patch.object(self.sh, "draw", lambda *a: {"n": 9, "base": 8})),
                  ("no room", True, mock.patch.object(self.sh.q, "put_nowait", mock.Mock(side_effect=rsh.queue.Full))), ("mail", False, mock.patch.object(km, "_timeline_note", lambda sids: None)))
        for what, rests, q in broken:
            n = self.sh.n["undrawn"]
            with q:
                tl = self.serve(NOW + 1)
            self.assertNotIsInstance(tl, km._TimelineDrawn, what)
            self.assertEqual((self.sh.n["undrawn"], len(tl["sessions"])), (n + 1, 3), (what, self.sh.report()))
            self.rest()
            self.assertEqual(self.sh.draw_due() == "", rests, what)      # not again at once what will not be better in a moment
            if rests:
                self.assertNotIsInstance(self.serve(NOW + 1), km._TimelineDrawn)
                self.sh.resting = -9.0
            self.drawn(NOW + 1)                            # and the next is drawn again, whole where the two no longer hold the same
        waits = []
        for _ in range(12):
            t = time.monotonic(); self.sh.rest_from_drawing("late"); waits.append(round(self.sh.resting - t))
        self.assertEqual((waits[:3], waits[-1]), ([5, 10, 20], 600))
        self.sh.resting = -9.0; self.drawn(NOW + 2)
        self.assertEqual(self.sh.failed, 0)
        self.sh.distrust = True
        self.assertEqual(self.sh.draw_due(), "")

    def test_a_file_that_moves_while_the_kernel_looks_does_not_undo_the_page(self):
        self.begin(); self.warm_up(); self.sh.paged = time.monotonic()
        real = km._timeline_note
        def note(sids):
            for sid in fm.SIDS:
                jd.CAPDIR.mkdir(parents=True, exist_ok=True)
                (jd.CAPDIR / (sid + ".jsonl")).write_text(json.dumps({"id": "x", "grain": "segment", "t": NOW - 5, "caption": "c"}) + "\n")
            return real(sids)
        with mock.patch.object(km, "_timeline_note", note):
            self.drawn(NOW)

    def test_the_lane_of_a_session_that_cannot_be_asked_about_is_pythons_and_the_page_is_drawn(self):
        self.begin(); self.warm_up(); self.sh.paged = time.monotonic()
        self._publish_raw(fm.WEB, "wire it", blocked=False)
        jd._overrides_dir().mkdir(exist_ok=True)
        (jd._overrides_dir() / (fm.WEB + ".jsonl")).write_text(json.dumps({"t": NOW, "op": "restore", "nodes": {fm.WEB + ":gone": {"id": fm.WEB + ":gone"}}}) + "\n")
        time.sleep(0.02)
        self.assertNotIsInstance(self.serve(NOW), km._TimelineDrawn)     # refused for one session, which is then not asked about
        self.assertEqual(set(self.sh.unfit), {fm.WEB}, self.sh.report())
        self.drawn(NOW + 1, kept=1)
        self.assertEqual(self.sh.unfit[fm.WEB][1], 1)
        waits = []
        for _ in range(7):
            t = time.monotonic(); self.sh.misfit(fm.API); waits.append(round(self.sh.unfit[fm.API][0] - t))
        self.assertEqual(waits, [120, 240, 480, 960, 1920, 3600, 3600])
        self.sh.unfit.clear()                              # its time is over: refused still, then not
        self.assertNotIsInstance(self.serve(NOW + 1), km._TimelineDrawn)
        self.sh.unfit[fm.WEB] = (-9.0, 1)
        (jd._overrides_dir() / (fm.WEB + ".jsonl")).unlink(); time.sleep(0.02)
        self.drawn(NOW + 1)
        self.assertEqual(self.sh.unfit, {}, self.sh.report())
        (jd.STATE / "archive").mkdir(exist_ok=True); (jd.STATE / "archive" / (fm.WEB + ".json")).write_text("[]"); time.sleep(0.02)
        self.assertNotIsInstance(self.serve(NOW + 1), km._TimelineDrawn)     # its lane is refused, and its part of the feed is not
        n = self.sh.n["entry same"] + self.sh.n["served"]
        self.say(fm.WEB, 3, type="user", message={"role": "user", "content": "and this"}); self.feed(); self.rest()
        self.assertGreater(self.sh.n["entry same"] + self.sh.n["served"], n, self.sh.report())
        self.assertEqual(set(self.sh.unfit), {fm.WEB})     # which says nothing of its lane
        self.drawn(NOW + 1, kept=1)
        (jd.STATE / "archive" / (fm.WEB + ".json")).unlink(); self.sh.unfit.clear()
        with mock.patch.object(self.sh, "tree", lambda *a: "a parse no longer held"):      # none can be
            self.drawn(NOW + 2, kept=3)

    def test_a_session_the_process_does_not_hold_is_read_for_the_page(self):
        """A muted one has no part of the feed made, and a silent one none made again: each lane is Python's until the process has read it."""
        self.begin(); self.sh.enabled(); self.sh.paged = time.monotonic()
        self.assertEqual(self.sh.holds, frozenset())
        for i in range(3):
            self.drawn(NOW + i, kept=3 - i)
            self.assertEqual(len(self.sh.holds), i + 1, self.sh.report())
        self.drawn(NOW + 3)
        self.assertEqual({k: v for k, v in self.sh.n.items() if k.startswith("lane ")}, {"lane same": 3})
        self.sh.holds = frozenset({fm.WEB})                # put out for want of room: not read again at once
        n = self.sh.n["lane same"]
        self.drawn(NOW + 4, kept=2)
        self.assertEqual(self.sh.n["lane same"], n)
        self.sh.holds, self.sh.fetched[fm.API] = frozenset({fm.WEB}), (time.monotonic() - rsh.FETCH_S - 1, 1)
        self.drawn(NOW + 5, kept=2)
        self.assertEqual((self.sh.n["lane same"], self.sh.fetched[fm.API][1]), (n + 1, 2))
        clock, reads, waits = [time.monotonic()], [], []    # put out each time it was read: later and later
        self.sh.fetched.clear()
        with mock.patch.object(rsh.time, "monotonic", lambda: clock[0]), mock.patch.object(self.sh, "ask_lane", lambda sid, *a, **k: reads.append((sid, clock[0])) or True):
            for _ in range(3 * 3600):
                clock[0] += 2.0; self.sh.fetching = 0.0
                self.sh.fetch([(fm.API, "", {}, (), 0, {}, None)])
            waits = [round(b - a) for (_, a), (_, b) in zip(reads, reads[1:])]
            self.assertEqual(waits[:7], [120, 240, 480, 960, 1920, 3600, 3600])
            clock[0] += rsh.FETCH_AGAIN_S + 1; del reads[:]; self.sh.fetching = 0.0      # held for a good while, then put out
            for _ in range(70):
                self.sh.fetch([(fm.API, "", {}, (), 0, {}, None)]); clock[0] += 2.0; self.sh.fetching = 0.0
            self.assertEqual(len(reads), 2)
        self.sh.fetched.clear()
        with mock.patch.object(self.sh, "ask_lane", lambda *a, **k: True):     # asked, and never answered
            self.sh.fetch([(fm.API, "", {}, (), 0, {}, None)])
        self.assertTrue(0 < self.sh.fetching - time.monotonic() <= rsh.READ_S)
        self.sh.fetching = time.monotonic() + 9            # while it reads one it answers nothing else, and not for longer than that takes
        self.assertEqual(self.sh.draw_due(), "")
        self.sh.fetching = time.monotonic() - 0.01
        self.assertEqual(self.sh.draw_due(), "draw")
        q, self.sh.q = self.sh.q, rsh.queue.Queue(1)       # the question to read one put out by the feed's, before it was asked
        self.sh.q.put((1, fm.API, None, "", rsh._Made("lane", "", True))); self.sh.fetching = time.monotonic() + 9
        self.feed()
        self.sh.q = q
        self.assertEqual(self.sh.fetching, 0.0, self.sh.report())

    def test_a_line_written_between_the_parse_and_the_drawing_costs_no_page(self):
        self.begin(); self.warm_up(); self.sh.paged = time.monotonic()
        real, lines = km._timeline_note, [1]
        def note(sids):
            if lines[0]:
                lines[0] -= 1; self.say(fm.WEB, 5 + lines[0], type="user", message={"role": "user", "content": "and this"}); time.sleep(0.02)
            return real(sids)
        with mock.patch.object(km, "_timeline_note", note):
            self.drawn(NOW)
            self.assertEqual(self.sh.reasons["undrawn: raced"], 1)
            lines[0] = 2                                   # one each time: Python's
            self.assertNotIsInstance(self.serve(NOW), km._TimelineDrawn)
        self.assertEqual(self.sh.draw_due(), "draw")       # and no reason to wait
        self.drawn(NOW + 1)

    def test_an_ended_lane_that_cannot_be_kept_does_not_cost_each_page_twice(self):
        self.begin(); self.warm_up(); self.sh.paged = time.monotonic()
        self.live.pop(fm.WEB)
        for what in (lambda: None, lambda: km._set_session_flag(fm.API, "notify", True), lambda: slept((NOW - 400, NOW - 300))):
            what()                                         # what every ended lane is kept under moves with any session's bell, and a sleep
            self.assertNotIsInstance(self.serve(NOW), km._TimelineDrawn)
            self.assertEqual(self.sh.draw_due(), "draw")   # one page, which keeps it: no reason to rest
            self.drawn(NOW)
        (jd.STATE / "archive").mkdir(exist_ok=True); (jd.STATE / "archive" / (fm.WEB + ".json")).write_text("[]")
        self.assertNotIsInstance(self.serve(NOW), km._TimelineDrawn)
        self.assertEqual(self.sh.draw_due(), "draw")
        for wait in (5, 10, 20):                           # the page did not keep it either
            self.sh.resting = -9.0; t = time.monotonic()
            self.assertNotIsInstance(self.serve(NOW), km._TimelineDrawn)
            self.assertEqual(round(self.sh.resting - t), wait)

    def test_a_page_asked_for_once_more_does_not_wait_for_a_session_to_be_read(self):
        self.begin(); self.warm_up(); self.sh.paged = time.monotonic()
        real, draw, fetch, lines, order = km._timeline_note, self.sh.draw, self.sh.fetch, [1], []
        def note(sids):
            if lines[0]:
                lines[0] = 0; self.say(fm.WEB, 5, type="user", message={"role": "user", "content": "and this"}); time.sleep(0.02)
            return real(sids)
        def asked(*a):
            order.append("page")
            got = draw(*a); self.sh.holds -= {fm.API}      # as if it had been put out again
            return got
        self.sh.holds -= {fm.API}
        with mock.patch.object(km, "_timeline_note", note), mock.patch.object(self.sh, "draw", asked), \
                mock.patch.object(self.sh, "fetch", lambda lanes: order.append("session") or fetch(lanes)):
            tl = self.serve(NOW)
        self.assertIsInstance(tl, km._TimelineDrawn, self.sh.report())
        self.assertEqual(order, ["page", "page", "session"])
        self.assertIn(fm.API, self.sh.fetched)

    def test_failing_for_good_rests_for_good_and_the_setting_written_again_begins_anew(self):
        self.begin(); self.warm_up(); self.sh.paged = time.monotonic()
        self.sh.failed, self.sh.unfit[fm.WEB] = 5000, (-9.0, 5000)
        t = time.monotonic()
        with mock.patch.object(self.sh, "draw", mock.Mock(side_effect=ValueError)):
            self.assertNotIsInstance(self.serve(NOW), km._TimelineDrawn)
        self.assertEqual(round(self.sh.resting - t), 600)
        self.sh.misfit(fm.WEB); self.assertEqual(round(self.sh.unfit[fm.WEB][0] - t), 3600)
        self.sh.apart_for = rsh.RACED_MOST
        self.assertEqual(self.sh.draw_due(), "")
        self.word("serve timeline"); self.sh.looked = -9.0
        self.assertEqual((self.sh.draw_due(), self.sh.failed, self.sh.apart_for, self.sh.unfit), ("draw", 0, 0, {}))
        self.sh.drew("raced")
        self.assertTrue(self.sh.draws)
        self.drawn(NOW)

    def test_what_lasts_is_written_down_once_for_each_session(self):
        self.begin()
        for _ in range(3):
            for sid in fm.SIDS:
                self.sh.take_made(sid, {"entry": "refused", "why": "row 5 of 7"}, "lane", "")
                self.sh.apart(sid, {"why": "the turns, %d here" % _})
        rows = [json.loads(x) for x in (jd.STATE / rsh.LOG).read_text().splitlines()]
        self.assertEqual(sorted((r["sid"], "tree" in r) for r in rows), sorted((sid, t) for sid in fm.SIDS for t in (False, True)))

    def test_a_letter_makes_anew_only_the_lanes_that_name_it(self):
        """Any row of the postal log had every session's lane made anew. A letter a transcript names before the log has it is news to that
        one, and so is another sender of it in a log written anew."""
        self.begin(); self.sh.paged = time.monotonic()
        self.say(fm.WEB, 60, type="user", message={"role": "user", "content": "from api: look\n<!-- romp-msg-id: q77 -->"}); self.warm_up()
        log = jd.STATE / "timeline" / "messages.jsonl"; log.write_text(json.dumps({"ev": "sent", "id": "q1", "from_id": fm.API, "to_id": fm.WEB, "t": NOW - 90}) + "\n")
        def letter(how="a", **k):
            with open(log, how) as f:
                f.write(json.dumps({"ev": "sent", "t": NOW - 50, "body": "x", "kind": "question", **k}) + "\n")
        time.sleep(0.02); self.drawn(NOW)
        for what, stand in ((lambda: None, 3), (lambda: letter(id="z1", from_id=rr.FAR, to_id="s9"), 3), (lambda: letter(id="z2", from_id=fm.WEB, to_id=fm.API), 3),
                            (lambda: letter(id="q77", from_id=fm.API, to_id=fm.WEB), 2), (lambda: letter(id="z1", ev="bounced"), 3), (lambda: letter("w", id="q77", from_id=rr.FAR, to_id=fm.WEB), 2)):
            what(); time.sleep(0.02)
            n = self.sh.n["page lanes stood"]
            self.drawn(NOW)
            self.assertEqual(self.sh.n["page lanes stood"] - n, stand, (log.read_text()[-200:], self.sh.report()))
            self.feed(); self.rest()                       # who waits for whom, in the feed's parts
        self.assertEqual({k: v for k, v in self.sh.n.items() if "diff" in k}, {})

    def test_an_arrow_to_a_lane_that_ended_ends_at_the_bar_whose_prompt_names_the_sender(self):
        self.begin(); self.warm_up(); self.sh.paged = time.monotonic()
        self.say(fm.WEB, 50, type="user", message={"role": "user", "content": "look\nas api asks"}); time.sleep(0.02)
        (jd.STATE / "timeline" / "messages.jsonl").write_text(json.dumps({"ev": "sent", "id": "m1", "from_id": fm.API, "from": "api", "to_id": fm.WEB, "t": NOW - 60, "body": "please"}) + "\n")
        self.live.pop(fm.WEB)
        mine = km.build_timeline(NOW, self.live)           # and is kept
        self.assertEqual([m["exec"] for m in mine["messages"]], [NOW - 50])
        self.drawn(NOW)

    def test_a_process_begun_anew_draws_all_of_it(self):
        self.begin(); self.warm_up()
        self.same(*self.both(NOW)); self.same(*self.both(NOW + 1))
        self.assertEqual(km._tl_held[0], 2)
        self.word("on"); self.sh.enabled(); self.rest()
        self.assertEqual(self.sh.draw_due(), "")
        self.word("serve timeline"); self.sh.enabled(); self.warm_up()
        self.same(*self.both(NOW + 2))
        self.assertEqual(km._tl_held[0], 3)

    def test_the_setting_and_a_difference(self):
        for word, on, draws in (("serve", True, False), ("serve timeline", True, True), ("on timeline", True, False), ("serve feed", False, False), ("timeline", False, False)):
            self.word(word); self.sh.looked = -9.0
            self.assertEqual((self.sh.enabled(), self.sh.draws), (on, draws), word)
        self.begin(); self.warm_up()
        with mock.patch.object(rsh, "BOARD_S", 10.0):
            self.sh.paged = time.monotonic() - 99
            self.assertEqual(self.sh.draw_due(), "draw")
            self.sh.paged = time.monotonic() - 101         # a page to hold against Python's is due
            self.assertEqual(self.sh.draw_due(), "check")
        self.assertNotIsInstance(self.serve(NOW), km._TimelineDrawn)
        self.assertEqual(self.sh.draw_due(), "draw")
        real, faults, fault = km._timeline_take, [0], [lambda tl: tl["sessions"][0].update(notify="no")]
        def take(a):                                       # the page put together wrong, so many times
            tl = real(a)
            if faults[0]:
                faults[0] -= 1; tl["sessions"] = [dict(x) for x in tl["sessions"]]; fault[0](tl)
            return tl
        def check(n):
            faults[0], self.sh.paged = n, -1e9
            was, tl = dict(self.sh.n), self.serve(NOW)
            self.assertNotIsInstance(tl, km._TimelineDrawn)
            self.assertNotEqual(tl["sessions"][0]["notify"], "no")
            self.rest()
            return [k for k in ("drawn same", "drawn raced", "drawn diff") if self.sh.n[k] != was.get(k, 0)]
        with mock.patch.object(km, "_timeline_take", take):
            self.assertEqual([check(n) for n in (0, 1, 2)], [["drawn same"], ["drawn raced"], ["drawn raced"]])
            self.assertTrue(self.sh.draws)
            self.assertEqual(check(9), ["drawn diff"])
            self.assertFalse(self.sh.draws)
            self.assertIn("timeline", self.sh.why)
            def again(change, times=9):                    # the setting written again, and another fault
                self.word("serve timeline"); self.sh.looked = -9.0; self.assertTrue(self.sh.enabled() and self.sh.draws)
                fault[0] = change
                return check(times)
            self.assertEqual(again(lambda tl: tl["sessions"][0].update(live=1)), ["drawn diff"])       # equal to Python, and another thing to a browser
            self.assertEqual(again(lambda tl: tl.update(sessions=[dict(reversed(x.items())) for x in tl["sessions"]])), ["drawn diff"])
            with mock.patch.object(km, "_drawn_text", lambda tl, bars: "{}"):
                self.assertEqual(again(lambda tl: None), ["drawn diff"])
            self.assertEqual(again(lambda tl: None), ["drawn same"])
            trees = [{}]                                   # what Python read at the start of its cycle is no difference
            real_row = km._timeline_row
            def row(*a):
                return dict(real_row(*a), **({"faded": "as first seen"} if getattr(km._live_scope, "subagent_trees", None) is not None else {}))
            with mock.patch.object(km, "_timeline_row", row), mock.patch.object(km._live_scope, "subagent_trees", trees[0], create=True):
                self.assertEqual(check(0), ["drawn raced"])
                self.assertIs(km._live_scope.subagent_trees, trees[0])
            self.assertEqual(check(0), ["drawn same"])
            fault[0] = lambda tl: tl["sessions"][0].update(notify="no")
            self.assertEqual([check(1) for _ in range(rsh.RACED_MOST)], [["drawn raced"]] * (rsh.RACED_MOST - 1) + [["drawn diff"]])     # it lags for good
        self.assertEqual([r["why"] for r in map(json.loads, (jd.STATE / rsh.LOG).read_text().splitlines()) if "drawn" in r],
                         ["timeline.page.sessions[0].notify: a bool against a str", "timeline.page.sessions[0].live: a bool against a int", mock.ANY,
                          "timeline.whole: a str against a str", "never the same page in 8 looks"])
        self.sh.paged = time.monotonic()
        self.assertEqual(self.sh.draw_due(), "")
        self.word("serve  timeline"); self.sh.looked = -9.0  # written again
        self.assertTrue(self.sh.draw_due(), self.sh.report())

    def test_a_call_still_running_is_no_difference(self):
        """It ends at the clock, which moved between the two pages."""
        self.begin(); self.warm_up(); self.sh.paged = -1e9
        with mock.patch.object(jd, "active_runs", lambda: [{"fsid": fm.WEB, "judge": "closer", "sent": NOW - 3}]), mock.patch.object(km.time, "time", lambda c=iter(range(10 ** 6)): NOW + next(c) / 1000):
            tl = self.serve(NOW)
        self.assertTrue(any(c.get("u") for c in tl["judging"][fm.WEB]))
        self.assertEqual((self.sh.n["drawn same"], self.sh.draws), (1, True), self.sh.report())


if __name__ == "__main__":
    unittest.main()

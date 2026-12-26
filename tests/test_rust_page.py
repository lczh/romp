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
        with mock.patch.object(km._UNOWNED, "live_atoms", lambda s: list(tail) if s == sid else [], create=True), mock.patch.object(km._UNOWNED, "prune_live", lambda *a, **k: None, create=True):
            page()
            for what, stand in ((lambda: None, 3), (cards, 2), (captions, 2), (archive, 2), (lambda: self.say(sid, 9, type="user", message={"role": "user", "content": "and this"}), 2),
                                (live, 2), (lambda: slept((NOW - 400, NOW - 300)), 0)):
                what(); time.sleep(0.02)
                self.assertEqual((page(), page()), (stand, 3), what)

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
                self.sh.unfit.clear(); self.sh.said["page"] = self.sh.said.get("page") or (fm.WEB, self.why())
                km.build_timeline(NOW, self.live); self.rest()
            self.assertEqual((len(self.logged()), self.count()["page refused"]), (1, 3))
            self.sh.unfit.clear(); self.sh.said.clear()    # the setting written again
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


if __name__ == "__main__":
    unittest.main()

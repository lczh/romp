#!/usr/bin/env python3
"""The timeline's page made by romp-read from what only the kernel knows (rust/crates/romp-read/src/page.rs): every session's bars, marks and row,
the arrows and the judges' band, over the random sessions of test_rust_row.py with the logs of test_rust_timeline.py around them."""
import collections
import json
import os
import random
import tempfile
import unittest
from unittest import mock
from romp_load import load_source

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
D = os.path.dirname(os.path.realpath(__file__))
rr = load_source("rust_rows_for_the_page", os.path.join(D, "test_rust_row.py"))
km, jd, fm, rsh, NOW, REAL = rr.km, rr.jd, rr.fm, rr.rsh, rr.NOW, rr.REAL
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

    def round(self, r):
        super().round(r)
        self.logs(r)
        for sid in fm.SIDS:
            if r.random() < 0.15:
                self.live.pop(sid, None)                     # ended a moment ago: its lane stands, struck
        for again in range(2):                             # and once more: an ended lane from what is kept of it
            with mock.patch.object(rsh, "BOARD_S", -1.0):
                frame = km.build_timeline(NOW + 7 + again, self.live)
            self.rest()
            self.had["ended"] += sum(not s["live"] for s in frame["sessions"]); self.had["arrows"] += len(frame["messages"])
            self.had["calls"] += sum(map(len, frame["judging"].values())); self.had["bars"] += sum(map(len, frame["turns"].values()))
            self.had["letters"] += sum(1 for v in frame["turns"].values() for b in v if b.get("d"))
            self.had["words"] += sum(1 for v in frame["judging"].values() for c in v if c.get("x")); self.had["pages"] += 1

    def count(self):
        return {k: v for k, v in self.sh.n.items() if k.startswith("page ")}

    def test_random_pages_are_the_kernels_to_the_byte(self):
        r = random.Random(int(os.environ.get("ROMP_FUZZ_SEED", "11")))
        self.rounds(r.randrange(999), ROUNDS, "on", lambda: self.round(r))
        n = self.count()
        log = (jd.STATE / rsh.LOG).read_text()[-900:] if (jd.STATE / rsh.LOG).exists() else ""
        refused = n.pop("page refused", 0)                 # a transcript written anew in place, as no session's is
        self.assertEqual(n, {"page same": 2 * ROUNDS - refused}, "%s %s" % (dict(self.sh.reasons), log))
        self.assertLessEqual(refused, ROUNDS // 10)
        for k in ("ended", "arrows", "calls", "bars", "words", "letters"):
            self.assertGreater(self.had[k], ROUNDS // 3, dict(self.had))

    def test_a_page_is_asked_about_in_place_of_the_parts_and_not_when_a_lane_cannot_be(self):
        self.begin()
        with mock.patch.object(rsh, "BOARD_S", -1.0):
            self.sh.enabled()
            km.build_timeline(NOW, self.live); self.rest()
            self.assertEqual({k: v for k, v in self.sh.n.items() if k.split()[0] in ("page", "timeline", "row")}, {"page same": 1}, self.sh.report())
            with mock.patch.object(self.sh, "tree", lambda *a: "a parse no longer held"):
                km.build_timeline(NOW + 1, self.live); self.rest()
            real = km._merge_live_atoms

            def merge(p, sid, *a, **k):
                self.word_of[sid] = True                    # a compaction begins once the lane has begun
                return real(p, sid, *a, **k)
            with mock.patch.object(km, "_merge_live_atoms", merge):
                km.build_timeline(NOW + 2, self.live); self.rest()
        self.assertEqual(self.count(), {"page same": 1, "page skipped": 1, "page raced": 1})
        self.assertEqual(dict(self.sh.reasons), {"page skipped: a parse no longer held": 1})

    def test_while_parts_are_served_only_of_sessions_the_process_holds(self):
        self.begin("serve")
        with mock.patch.object(rsh, "BOARD_S", -1.0):
            self.sh.enabled()
            km.build_timeline(NOW, self.live); self.rest()
            self.assertEqual(self.count(), {})
            self.feed(); self.assertTrue(rr.until(lambda: len(self.sh.warm) == 3), self.sh.report()); self.rest()
            km.build_timeline(NOW + 1, self.live); self.rest()
        self.assertEqual(self.count(), {"page same": 1}, self.sh.report())


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""The units a session is cut into for the judges (jd.plan_units), cut by the Rust side too (rust/crates/romp-read/src/units.rs) over random
sessions, stores and placements. Compared under STATE/rust-shadow, never used."""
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
rows = load_source("rust_rows_for_units", os.path.join(os.path.dirname(os.path.realpath(__file__)), "test_rust_chat_rows.py"))
ts, km, jd, fm, rsh, NOW, T0, REAL, until = rows.ts, rows.km, rows.jd, rows.fm, rows.rsh, rows.NOW, rows.T0, rows.REAL, rows.until
MORE = ("/compact now", "/router\nplease", "<!-- romp-injected --> <!-- romp-goal-id: %s --> how is it going?", "> quoted\nand this <!-- romp-note: x --> stays <!-- a comment -->", "<!-- romp-clear-wrap --> wrap up",
        "from a peer <!-- romp-msg-id: m1 -->", "take it over <!-- romp-msg-id: m1 --><!-- romp-msg-kind: delegate --> and a note <!-- romp-msg-id: m2 --><!-- romp-msg-kind: coordinate -->", "<!-- romp-goal-id: %s -->go on with it", "word " * 900, "\u00e9\U0001f642 " * 1000, "<!-- romp-note: a > b --> kept")


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class Units(rows.ChatRows):
    test_the_rows_are_pythons = None

    def setUp(self):
        super().setUp()
        for q in (mock.patch.dict(os.environ, {"ROMP_READ_BIN": str(REAL)}), mock.patch.object(rsh, "UNITS_S", -1.0)):
            q.start(); self.addCleanup(q.stop)
        (jd.STATE / "states").mkdir(exist_ok=True); jd.EPIDIR.mkdir(parents=True, exist_ok=True)
        jd.MESSAGES.parent.mkdir(parents=True, exist_ok=True)
        jd.MESSAGES.write_text("".join(json.dumps({"id": m, "from": "api", "from_id": fm.API, "to": NAME, "to_id": sid, "t": T0, "kind": k, "body": "from a peer"}) + "\n" for m, k in (("m1", "delegate"), ("m2", "coordinate")) for sid, NAME in fm.NAME_OF.items()))

    def store(self, r, sid, ids):
        """Goals, some off the board, and placements: of these segments, of the same under an older or a drifted time, of others."""
        nodes = {}
        for k in range(r.randrange(1, 5)):
            nodes["%s:g%d" % (sid, k)] = {"id": "%s:g%d" % (sid, k), "text": "goal", "cleared": r.random() < .3, "parentId": r.choice((None, "%s:g0" % sid, "%s:gone" % sid)), "trail": [], "log": []}
        placed = {}
        for i in ids:
            for tail in ("", "#p", "#d", "#live"):
                if r.random() < .25:
                    head, at, h = i.rsplit(":", 2)
                    placed["%s:%s:%s%s" % (head, int(at) + r.choice((0, 0, 0, 3, -4000)), h, tail)] = r.choice((None, *nodes, "%s:gone" % sid))
        seams = [{"segs": [jd._seg_key(i) for i in ids], "t": r.randrange(T0, T0 + 2000), "top": sid + ":g0", "text": r.choice(("a cut", "", None))} for _ in range(r.randrange(3))]
        return {"rompUuid": sid, "nodes": nodes, "placements": r.choice((placed, placed, placed, {})), "status": {}, "seams": seams}

    def cuts(self, seed, n, mark=None):
        r, seen = random.Random(seed), collections.Counter()
        bodies = {sid: self.tpath[sid].read_text() for sid in fm.SIDS}
        self.word("on"); self.sh.enabled()
        for _ in range(n):
            for sid in fm.SIDS:
                self.tpath[sid].write_text(bodies[sid])
                with mock.patch.object(rows, "PROMPTS", rows.PROMPTS + tuple(m % (sid + ":g1") if "%s" in m else m for m in MORE)):
                    self.session(r, sid)
                (jd.EPIDIR / (sid + ".jsonl")).write_text("".join(json.dumps({"head": "h%d" % k, "t": t}) + "\n" for k, t in enumerate(sorted(r.randrange(T0 - 9000, T0 + 900) for _ in range(r.randrange(4))))))
                (jd.STATE / "cleared.jsonl").write_text("".join(json.dumps({"id": "%s:g%d" % (sid, r.randrange(4)), "t": NOW}) + "\n" for _ in range(r.randrange(3))))
                tree = jd.parsed_session(sid, [str(self.tpath[sid])], T0 + 10 ** 5)
                ids = [g["id"] for t in tree["turns"] for g in km.em.segments(t)]
                store = r.choice((None, *[self.store(r, sid, ids)] * 5))
                got = jd.plan_units(tree, store, **r.choice(({}, {"floor": None}, {"floor": T0 + 300})), lazy_text=r.random() < .5)
                for u in got:
                    seen[u[1]] += 1; seen["%s written" % u[1]] += u[3] is not None; seen["quote"] += bool(u[7]); seen["cut"] += " […] " in (u[3] or "")
                    seen.update(w for w in ("USER ASKED", "BACKGROUND REPORTED", "ASSISTANT SAID", "TOOLS USED", "one-time wrap-up", "automated romp notice", "everything below") if w in (u[3] or ""))
            self.assertTrue(until(lambda: self.sh.q.empty() and not self.sh.busy), self.sh.report())
        return seen

    def test_the_units_are_pythons(self):
        seen, n = self.cuts(3, 160), self.sh.n
        self.assertEqual({k: v for k, v in n.items() if k.startswith("units") and k != "units same"}, {}, self.sh.report())
        self.assertEqual(n["units same"], 480, self.sh.report())
        for k in ("work", "prompt", "delegation", "live", "nudge", "work written", "prompt written", "delegation written", "live written", "nudge written", "quote", "cut", "USER ASKED", "BACKGROUND REPORTED", "ASSISTANT SAID",
                  "TOOLS USED", "one-time wrap-up", "automated romp notice", "everything below"):
            self.assertGreater(seen[k], 3, (k, dict(seen)))

    def test_the_list_of_tools_ends_where_pythons_does(self):
        """At 400 characters or fifteen tools, a separator counted with each."""
        self.word("on"); self.sh.enabled(); sid, seen = fm.WEB, []
        for sizes in ([38] * 10, [38] * 9 + [39], [38] * 9 + [40, 1], [8] * 20, [60] * 3):
            calls = [{"type": "tool_use", "id": "k%d" % i, "name": "Bash", "input": {"description": ("%02d" % i + "x" * 90)[:n - 6]}} for i, n in enumerate(sizes)]
            a = fm.aline(T0 + 70, "", "x2", "x1"); a["message"]["content"] = calls + [{"type": "tool_use", "id": "e", "name": "Edit", "input": {"file_path": "/a/b/c.py"}}, {"type": "text", "text": "Done."}]
            self.tpath[sid].write_text(json.dumps(fm.uline(T0 + 60, "go", "x1")) + "\n" + json.dumps(a) + "\n")
            seen.append(jd.plan_units(jd.parsed_session(sid, [str(self.tpath[sid])], NOW), {"nodes": {}, "placements": {}})[0][3].split("TOOLS USED: ")[1].count(","))
            self.assertTrue(until(lambda: self.sh.q.empty() and not self.sh.busy))
        self.assertEqual((seen, dict(self.sh.reasons), self.sh.n["units same"]), ([9, 8, 8, 14, 3], {}, 5), self.sh.report())


if __name__ == "__main__":
    unittest.main()

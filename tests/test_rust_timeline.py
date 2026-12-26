#!/usr/bin/env python3
"""The timeline's whole frame, made by romp-read too (rust/crates/romp-read/src/frame.rs): the arrows between sessions, where each ends, the
judges' band and the frame around them, over the bars the kernel drew and its two logs read up to where it had read them."""
import json
import os
import random
import sys
import tempfile
import time
import unittest
from unittest import mock
from romp_load import load_source

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
D = os.path.dirname(os.path.realpath(__file__))
ho = load_source("rust_handover_for_the_timeline", os.path.join(D, "test_rust_handover.py"))
km, jd, fm, rsh, NOW, REAL = ho.km, ho.jd, ho.fm, ho.rsh, ho.NOW, ho.REAL
FRAMES = int(os.environ.get("ROMP_FUZZ_FRAMES", "120"))
LANES = ["aaaaaaaa-0001", "bbbbbbbb-0002", "cccccccc-0003", "dddddddd-0004"]
THREADS, FAR = ["thread-1", "thread-2"], ["ffffffff-0009", "eeeeeeee-0008"]
NAMES = ["web", "api", "", "é-lane 🎈", "TESTHOST:web"]
JUDGES = ["planner", "gister", "opener", "placer", "briefer", "staller", "consolidator", "courier", "closer", None, "new one"]
NEAR = []                   # times given out lately: others are drawn at the edges of what is measured from them
WORDS = ["y" * 239, "y" * 240 + "é", "z" * 89 + "🎈b", "\x1c from web \x1f", "fix the bell", "from web: go", "api said \x1f so", "", None, "x" * 95, "🎈" * 93, "  é\u2028  ", "TESTHOST:web asks", "a\nb"]


def when(r, now, wide=3 * 86400):
    if NEAR and r.random() < 0.4:
        return r.choice(NEAR) + r.choice([-3601, -3600, -3599, -6, -5, -1, 0, 0, 1, 2, 4, 5, 6, 3599, 3600, 3601])
    t = now - r.choice([r.randrange(0, 9000), r.randrange(0, wide), km.TL_HORIZON, km.TL_HORIZON + 1])
    NEAR.append(t); del NEAR[:-12]
    return r.choice([t, t, float(t), t + 0.25])


def letter(r, now, ids):
    """One line of the postal log: sent, sent again, read, read and put back, recalled, bounced, or not one of these."""
    ends = LANES + THREADS + FAR
    ev = r.choice(["sent"] * 5 + ["exec"] * 3 + ["unexec", "recall", "bounced", "seen", None])
    row = {"ev": ev, "id": r.choice(ids + ["", None]) if r.random() < 0.05 else r.choice(ids), "t": when(r, now)}
    if ev == "sent":
        row.update(from_id=r.choice(ends), to_id=r.choice(ends + ["peer:TESTHOST"] * 3), body=r.choice(WORDS))
        for k, v in (("from", r.choice(["web", "api", ""])), ("to_sid", r.choice(FAR + LANES + [""])), ("toName", r.choice(["TESTHOST:web", "", None])),
                     ("originMid", r.choice(["m1", "", None])), ("from_id", None), ("t", r.choice([None, 0]))):
            if r.random() < (0.5 if k in ("from", "to_sid", "toName") else 0.04):
                row[k] = v
    if ev == "exec":
        row.update({"dmid": r.choice(["far-1", "", None])} if r.random() < 0.3 else {"t": 0} if r.random() < 0.05 else {})
    return row


def call(r, now):
    """One line of the judges' log."""
    row = {"fsid": r.choice(LANES + FAR + [None]), "judge": r.choice(JUDGES), "t": when(r, now)}
    if r.random() < 0.85:
        row["sent"] = when(r, now) if r.random() < 0.98 else 0
        row["recv"] = r.choice([row["sent"] + r.choice([0, 1.5, 40]), None, "late"])
    for k in ("ms", "in", "out"):
        if r.random() < 0.8:
            row[k] = r.choice([0, 7, 1234, 12.9, None, True])
    if r.random() < 0.05:
        row.pop("judge")
    return row


def lines(r, make, n):
    odd = ["", "   ", "[1, 2]", "not json", '{"cut": ', "7"]
    return "".join((r.choice(odd) if r.random() < 0.04 else json.dumps(make(), ensure_ascii=r.random() < 0.5)) + "\n" for _ in range(n))


def drawn(r, now, ids):
    """Bars by lane, the whole prompts of some, and the judges' marks."""
    turns, prompts, marks = {}, {}, []
    for sid in r.sample(LANES, r.randrange(1, 5)):
        bars = turns[sid] = []
        for i in range(r.randrange(0, 14)):
            bar = {"id": "%s:%d" % (sid[:4], i), "start": when(r, now, 86400), "end": now}
            for k, v in (("d", r.sample(ids, r.randrange(0, 3))), ("mids", r.sample(ids, 1)), ("q", r.choice(WORDS)), ("prompt", r.choice(WORDS))):
                if r.random() < 0.35:
                    bar[k] = v
            if r.random() < 0.4:
                prompts[bar["id"]] = r.choice([w for w in WORDS if w is not None])
            bars.append(bar)
        for _ in range(r.randrange(0, 25)):
            marks.append({"judge": km._JUDGE_FAMILY.get(j := r.choice(JUDGES[:9]), j), "sid": sid, "t": when(r, now), "kind": r.choice(["mint", "run", "", "close"]), "text": r.choice(WORDS)})
    return turns, prompts, marks


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class WholeFrame(ho.HandOver):
    # the parent's own tests run in its file
    locals().update({name: None for name in dir(ho.HandOver) if name.startswith("test_")})

    def setUp(self):
        super().setUp()
        self.real(); NEAR.clear()
        for p in (mock.patch.object(rsh, "LANE_S", 1e12),   # a lane's question in the queue puts the frame's off
                  mock.patch.object(rsh.Shadow, "page_begin", lambda *_: None)):     # and the whole page, where it can be asked about, takes its place
            p.start(); self.addCleanup(p.stop)
        self.mail, self.usage = jd.STATE / "timeline" / "messages.jsonl", jd.STATE / "judge-usage.jsonl"
        self.mail.parent.mkdir(exist_ok=True)
        km._postal_log_cache.clear(); self.fresh()
        self.addCleanup(self.fresh)

    def fresh(self):
        km._JUDGE_USAGE_CACHE.update(path=None, size=-1, mtime=0.0, rows=[]); km._judging_band = None

    def counts(self):
        return {k: v for k, v in self.sh.n.items() if k.startswith("timeline")}, dict(self.sh.reasons)

    def one(self, r, now, ids, change=None):
        """A frame of the kernel's own functions over a random state, handed over as build_timeline does."""
        self.assertTrue(self.sh.enabled())
        names = {sid: r.choice(NAMES) for sid in r.sample(LANES, r.randrange(1, 5))}
        live = {sid for sid in names if r.random() < 0.7}
        turns, prompts, marks = drawn(r, now, ids)
        runs = [{"fsid": r.choice(LANES), "judge": r.choice(JUDGES), "sent": r.choice([when(r, now), None])} for _ in range(r.randrange(0, 4))]
        runs += [{"fsid": o.get("fsid"), "judge": o.get("judge"), "sent": o.get("sent")} for o in km._judge_usage_rows()[-3:]]
        anchors = {t: (r.choice(LANES), int(when(r, now)), r.choice(["", "the thread"])) for t in THREADS if r.random() < 0.6}
        clock = now + r.choice([0.5, 0, -5000.25])           # the running calls' own: marks may be newer
        said, note, cmap = {i: r.choice(WORDS) for i in ids if r.random() < 0.3}, {}, r.choice(["viridis", "plasma", None])
        with mock.patch.object(jd, "active_runs", lambda: runs), mock.patch.object(km, "_thread_anchors", lambda _sids: anchors), \
                mock.patch.object(km, "_msg_summaries_scoped", lambda: said), mock.patch.object(km.time, "time", lambda: clock):
            messages = km._postal_messages(now, set(names), names, live, note=note)
            km._bind_message_execs(messages, turns, prompts)
            for m in messages:
                m.pop("fromOrig", None)
            judging = km._compact_judging(km._run_judging(now - km.TL_HORIZON, set(names), marks, note=note))
        stops = km.cm.stops_for(cmap)
        frame = {"type": "timeline", "now": now, "sessions": [{"id": s, "é": 1.0} for s in names], "turns": turns, "messages": messages, "judging": judging,
                 "cmapGrad": [list(km.cm.ramp(v, stops)) for v in (0.12, 0.34, 0.56, 0.78, 1.0)], "usage": None}
        if change:
            frame = change(json.loads(json.dumps(frame)))
        self.sh.timeline(frame, now - km.TL_HORIZON, cmap, [(s, n, s in live) for s, n in names.items()], note, marks, prompts)
        return frame

    def test_random_frames_are_the_kernels_to_the_byte(self):
        """Both logs grow between the builds, a line of one is cut in the middle now and then, and either is written anew at times."""
        r = random.Random(int(os.environ.get("ROMP_FUZZ_SEED", "7")))
        now, ids, arrows, runs = NOW, ["m%d" % i for i in range(40)], 0, 0
        for _ in range(FRAMES):
            now += r.randrange(0, 5) if r.random() < 0.9 else -r.randrange(0, 9)
            for path, make in ((self.mail, lambda: letter(r, now, ids)), (self.usage, lambda: call(r, now))):
                if r.random() < 0.06:
                    path.write_text(""); km._postal_log_cache.clear() if path == self.mail else self.fresh()
                if r.random() < 0.8:
                    with open(path, "a") as f:
                        f.write(lines(r, make, r.choice([1, 3, 60])))
            frame = self.one(r, now, ids)
            arrows += len(frame["messages"]); runs += sum(map(len, frame["judging"].values()))
            self.rest()
        self.assertEqual(self.counts(), ({"timeline same": FRAMES}, {}), (jd.STATE / rsh.LOG).read_text()[-600:] if (jd.STATE / rsh.LOG).exists() else "")
        self.assertGreater(arrows, FRAMES); self.assertGreater(runs, 10 * FRAMES)

    def test_the_edges_chance_seldom_meets(self):
        """A bar just an hour after a message, one with two texts, a sender named only as its row had it, a mark of the second after the clock."""
        a, b, c, d = LANES
        names = {a: "web", b: "api", c: "é", d: "x"}
        sent = [{"ev": "sent", "id": "m%d" % i, "t": NOW - 9000 + 10 * i, "from_id": a, "to_id": to, "from": "old name", "body": "b"} for i, to in enumerate((b, c, d))]
        self.mail.write_text("".join(json.dumps(x) + "\n" for x in sent)); self.usage.write_text("")
        turns = {b: [{"id": "b1", "start": NOW - 9000 + 3600, "q": "from web"}], c: [{"id": "c1", "start": NOW - 8900, "q": "nobody", "prompt": "web"}, {"id": "c2", "start": NOW - 8800, "q": "web"}],
                 d: [{"id": "d1", "start": NOW - 8900, "q": "old name says"}]}
        marks = [{"judge": "closer", "sid": a, "t": NOW + 1, "kind": "close", "text": "just now"}]
        note = {}
        self.assertTrue(self.sh.enabled())
        with mock.patch.object(jd, "active_runs", lambda: [{"fsid": a, "judge": "closer", "sent": NOW - 3}]), mock.patch.object(km.time, "time", lambda: NOW), \
                mock.patch.object(km, "_msg_summaries_scoped", lambda: {}), mock.patch.object(km, "_thread_anchors", lambda _s: {}):
            messages = km._postal_messages(NOW, set(names), names, set(names), note=note)
            km._bind_message_execs(messages, turns, {})
            judging = km._compact_judging(km._run_judging(NOW - km.TL_HORIZON, set(names), marks, note=note))
        self.assertEqual([m["exec"] for m in messages], [NOW - 5400, NOW - 8800, NOW - 8900])
        self.assertEqual(judging[a][0]["x"], "just now")
        frame = {"now": NOW, "turns": turns, "messages": [{k: v for k, v in m.items() if k != "fromOrig"} for m in messages], "judging": judging}
        self.sh.timeline(frame, NOW - km.TL_HORIZON, None, [(s, n, True) for s, n in names.items()], note, marks, {}); self.rest()
        self.assertEqual(self.counts(), ({"timeline same": 1}, {}))

    def test_a_band_past_its_limit_keeps_the_newest(self):
        r = random.Random(3)
        self.usage.write_text("".join('{"fsid": "%s", "judge": "closer", "t": %d}\n' % (r.choice(LANES), NOW - r.randrange(0, 9000)) for _ in range(90000)))
        self.mail.write_text("")
        with mock.patch.object(sys, "stderr"):
            while sum(map(len, (frame := self.one(r, NOW, ["m1", "m2"]))["judging"].values())) < km._JUDGING_ROW_CAP:
                self.rest()
        self.rest()
        self.assertEqual(sum(map(len, frame["judging"].values())), km._JUDGING_ROW_CAP)
        self.assertEqual((self.counts()[0].keys(), self.counts()[1]), ({"timeline same"}, {}))

    def test_a_frame_that_differs_is_logged_by_its_place(self):
        r = random.Random(5)
        self.mail.write_text("".join(json.dumps({"ev": "sent", "id": "m%d" % i, "t": NOW - 60 * i, "from_id": LANES[i % 4], "to_id": LANES[(i + 1) % 4], "from": "web", "body": "b"}) + "\n" for i in range(9)))
        self.usage.write_text("".join(json.dumps({"fsid": s, "judge": "closer", "sent": NOW - 9, "recv": NOW - 5}) + "\n" for s in LANES))

        def flip(frame):
            frame["messages"][0]["pending"] = not frame["messages"][0]["pending"]
            return frame

        def later(frame):
            next(iter(frame["judging"].values()))[0]["t1"] += 1
            return frame
        for i, (change, place) in enumerate(((flip, "messages[0].pending"), (later, "judging."))):
            with mock.patch.object(sys, "stderr"):
                self.one(r, NOW, ["m1", "m2"], change); self.rest()
            self.assertEqual(self.counts()[0], {"timeline diff": i + 1})
            self.assertIn(place, json.loads((jd.STATE / rsh.LOG).read_text().splitlines()[-1])["why"])

    def test_the_kernels_own_build_is_asked_about_now_and_then(self):
        """build_timeline itself: every build at an interval of none, none before the interval is over, and never the lanes alone."""
        self.mail.write_text(json.dumps({"ev": "sent", "id": "m1", "t": NOW - 60, "from_id": fm.WEB, "to_id": fm.API, "from": "web", "body": "hello"}) + "\n")
        self.usage.write_text(json.dumps({"fsid": fm.WEB, "judge": "gister", "sent": NOW - 9, "recv": NOW - 5, "ms": 4000}) + "\n")
        with mock.patch.object(rsh, "BOARD_S", -1.0):
            for i in range(3):
                frame = km.build_timeline(NOW + i, self.live); self.rest()
            km.build_timeline(NOW + 3, self.live, with_bars=False); km.build_timeline(NOW + 4, self.live, live_only=True); self.rest()
        self.assertEqual(len(frame["messages"]), 1); self.assertEqual(list(frame["judging"]), [fm.WEB])
        self.assertEqual(self.counts(), ({"timeline same": 3}, {}))
        with mock.patch.object(rsh, "BOARD_S", 1e12):
            km.build_timeline(NOW + 5, self.live); self.rest()
        self.assertEqual(self.counts()[0], {"timeline same": 3})

    def world(self):
        self.mail.write_text(json.dumps({"ev": "sent", "id": "m1", "t": NOW - 60, "from_id": fm.WEB, "to_id": fm.API, "from": "web", "body": "hello"}) + "\n")
        self.usage.write_text(json.dumps({"fsid": fm.WEB, "judge": "gister", "sent": NOW - 9, "recv": NOW - 5, "ms": 4000}) + "\n")

    def test_a_stage_that_raises_is_not_held_against_the_other_side(self):
        self.world()
        with mock.patch.object(rsh, "BOARD_S", -1.0), mock.patch.object(sys, "stderr"):
            for name, part in (("_thread_anchors", "messages"), ("_msg_summaries_scoped", "messages"), ("_bind_message_execs", "messages"),
                               ("_judge_usage_rows", "judging"), ("_compact_judging", "judging")):
                with mock.patch.object(km, name, side_effect=ValueError("no luck")):
                    frame = km.build_timeline(NOW, self.live); self.rest()
                self.assertFalse(frame[part], name)
                self.assertEqual(self.counts(), ({}, {}), name)
            km.build_timeline(NOW, self.live); self.rest()
        self.assertEqual(self.counts()[0], {"timeline same": 1}, "and the next whole one is asked about")

    def test_what_moves_while_the_build_runs_is_no_difference(self):
        """Another thread reads the usage log on and lets as many old rows go; a colormap is picked; the setting is turned off."""
        self.world()
        real, cuts = km._run_judging, []

        def read_on(*a, **k):
            rows = km._judge_usage_rows()

            class Moving(list):
                def __getitem__(self, i):                  # the slice the band scans: the other thread was here just before
                    if isinstance(i, slice) and not cuts:
                        cuts.append(1); km._JUDGE_USAGE_CACHE["size"] += 9; km._JUDGE_USAGE_CACHE["pruned"] = km._JUDGE_USAGE_CACHE.get("pruned", 0) + 1
                    return list.__getitem__(self, i)
            with mock.patch.object(km, "_judge_usage_rows", lambda: Moving(rows)):
                return real(*a, **k)
        with mock.patch.object(rsh, "BOARD_S", -1.0):
            with mock.patch.object(km, "_run_judging", read_on):
                km.build_timeline(NOW, self.live); self.rest()
            self.assertEqual((cuts, self.counts()), ([1], ({"timeline skipped": 1}, {})))
            self.fresh()
            maps = ["viridis"]

            def picked(*a, **k):
                maps[0] = "plasma"
                return real(*a, **k)
            with mock.patch.object(km, "_colormap", lambda: maps[0]), mock.patch.object(km, "_run_judging", picked):
                km.build_timeline(NOW, self.live); self.rest()
            self.assertEqual(self.counts()[0], {"timeline skipped": 1, "timeline same": 1})

            def off(*a, **k):
                self.word("off"); self.sh.enabled()
                return real(*a, **k)
            with mock.patch.object(km, "_run_judging", off):
                km.build_timeline(NOW, self.live)
            self.assertEqual((self.sh.on, self.sh.q.qsize()), (False, 0))

    def test_only_the_prompts_a_bar_can_be_bound_by_go_along_and_not_past_a_limit(self):
        self.world()
        seen = []
        turns = {fm.API: [{"id": "old", "start": NOW - km.TL_HORIZON - 6}, {"id": "edge", "start": NOW - km.TL_HORIZON - 5}, {"id": "new", "start": NOW - 50}, {"id": "bare", "start": NOW}]}
        note = {"mail": [str(self.mail), 1], "usage": [str(self.usage), 0], "clock": NOW, "runs": []}
        self.assertTrue(self.sh.enabled())
        for size in (3, rsh.FRAME_CHARS):
            with mock.patch.object(self.sh.q, "put_nowait", seen.append):
                self.sh.timeline({"now": NOW, "turns": turns}, NOW - km.TL_HORIZON, None, [], note, [], {k: "p" * size for k in ("old", "edge", "new")})
        self.assertEqual([json.loads(q[3])["timeline"]["prompts"] for q in seen], [{"edge": "ppp", "new": "ppp"}])
        self.assertEqual(self.counts()[0], {"timeline long": 1})

    def test_a_row_no_romp_writes_is_a_refusal_with_its_reason(self):
        r, good = random.Random(9), {"fsid": LANES[0], "judge": "closer", "sent": NOW - 9, "recv": NOW - 5}
        names = {LANES[0]: "web"}
        for log, row, why in ((self.usage, {**good, "sent": True}, "another type"), (self.usage, {**good, "judge": 1}, "a judge"), (self.usage, {**good, "ms": 1e300}, "past reading"),
                              (self.mail, {"ev": "sent", "id": "m", "t": NOW - 5, "from_id": LANES[0], "to_id": LANES[1], "body": "cut \ud83d"}, "surrogate"),
                              (self.mail, {"ev": "sent", "id": "m", "t": NOW - 5, "from_id": LANES[0], "to_id": LANES[1], "body": 7}, "another shape")):
            self.mail.write_text(""); self.usage.write_text(""); km._postal_log_cache.clear(); self.fresh(); self.sh.reasons.clear()
            log.write_text(json.dumps(row) + "\n")
            frame = {"type": "timeline", "now": NOW, "turns": {}, "messages": [], "judging": {}, "cmapGrad": []}
            note = {"mail": [str(self.mail), int(log == self.mail)], "usage": [str(self.usage), self.usage.stat().st_size], "clock": NOW, "runs": []}
            self.assertTrue(self.sh.enabled())
            self.sh.timeline(frame, NOW - km.TL_HORIZON, None, [(s, n, True) for s, n in names.items()], note, [], {}); self.rest()
            self.assertIn(why, " ".join(self.sh.reasons), row)
        self.assertEqual(self.counts()[0], {"timeline refused": 5})

    def test_two_threads_reading_the_judges_log_add_a_row_once(self):
        import threading
        self.usage.write_text("".join(json.dumps({"fsid": "x", "judge": "closer", "t": NOW, "n": i}) + "\n" for i in range(3000)))
        go, got = threading.Barrier(4), []

        def read():
            go.wait(); got.append(len(km._judge_usage_rows()))
        for round_ in range(5):
            self.fresh(); got.clear()
            ts_ = [threading.Thread(target=read) for _ in range(4)]
            [t.start() for t in ts_]; [t.join() for t in ts_]
            self.assertEqual(got, [3000] * 4)
            self.assertEqual(len(km._judge_usage_rows()), 3000)


if __name__ == "__main__":
    unittest.main()

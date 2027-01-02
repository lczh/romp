#!/usr/bin/env python3
"""The rows of an open chat as it is sent, from its render floor to its end, against those the Rust side makes of the transcript alone
(_live_rows_check): over the random sessions of test_rust_chat_page.py, tabs that grew and were kept in part among them. Nothing of the other
side's is shown. Where the two differ the kernel makes the rows once more from nothing, and a chat whose kept rows were the wrong ones is
drawn anew."""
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
pg = load_source("rust_chat_page_for_live", os.path.join(os.path.dirname(os.path.realpath(__file__)), "test_rust_chat_page.py"))
cf, fm, km, jd, rsh, NOW, T0, REAL, until = pg.cf, pg.fm, pg.km, pg.jd, pg.rsh, pg.NOW, pg.T0, pg.REAL, pg.until
TESTS = [k for k in vars(pg.Pages) if k.startswith("test_")] + [k for k in vars(cf.Finished) if k.startswith("test_")]


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class Live(pg.Pages):
    vars().update(dict.fromkeys(TESTS))                                               # their own files'

    def setUp(self):
        super().setUp()
        for q in (mock.patch.object(rsh, "LIVE_S", -1.0), mock.patch.object(rsh, "BEGIN_S", 30.0), mock.patch.object(rsh, "ROWS_S", 1e9)):
            q.start(); self.addCleanup(q.stop)

    def open(self, sid):
        """The chat built as a push builds it, and looked at; what came of it."""
        self.sh.mode, self.sh.holds, self.sh.live_note, self.sh.live_at, self.sh.live_seen = "serve", frozenset(fm.SIDS), None, -1e9, {}; before = collections.Counter(self.sh.n)
        m = km.build_session(sid, NOW, self.live); self.assertIsNotNone(self.sh.live_note); km._live_rows_check(NOW, self.live)
        self.assertIsNone(self.sh.live_note); return m, {k: v - before[k] for k, v in self.sh.n.items() if k.startswith("live ") and v != before[k]}

    def test_an_open_chats_rows_are_what_the_transcript_says(self):
        seen = collections.Counter(); real = km._thread_reg

        def each(r, sid, t, uuids):
            self.mail(r); store_of = jd.load_goals_shared_or_fault; turns = km._parse(str(self.tpath[sid]), sid, NOW)["turns"]
            ids = [g["id"] for x in turns for g in km._segs_seam(x, {})]
            seams = [{"segs": [jd._seg_key(i) for i in r.sample(ids, min(len(ids), 2))], "t": T0 + 5, "top": "g", "text": ""} for _ in range(r.randrange(3))]
            fork = r.choice((None, {"sid": fm.SIDS[0], "cut": r.choice((*uuids, "")), "t": T0 + 5, "name": "old"})); marks = {u: {0} for u in uuids if r.random() < .3}

            def store(s, *a, **k):
                got, fault = store_of(s, *a, **k)
                return (dict(got, seams=seams) if got is not None else got), fault
            floor = r.choice((0, 0, r.randrange(len(turns))))
            with mock.patch.object(jd, "load_goals_shared_or_fault", store), mock.patch.object(km, "_thread_reg", lambda s: dict(real(s), **({"forkedFrom": fork} if fork else {}))), \
                    mock.patch.object(km, "_msg_summaries", lambda: {"m%d" % i: "about %d" % i for i in range(0, 27, 2)}), mock.patch.object(km.nar, "narration_marks", lambda *_: marks), \
                    mock.patch.object(km, "_asm_cut_turn", lambda s: min(floor, len(s["turns"]) - 1)):
                km._chat_fold.pop(sid, None); km._RENDER_FLOOR.pop(sid, None)
                text = self.tpath[sid].read_text(); lines = text.splitlines(True)
                for cut in sorted(r.sample(range(2, len(lines)), min(2, max(0, len(lines) - 2)))):           # a tab that grew, twice
                    self.tpath[sid].write_text("".join(lines[:cut])); km.build_session(sid, NOW, self.live)
                self.tpath[sid].write_text(text)
                if r.random() < .5:
                    self.tails[sid] = self.tail(r, sid, t)
                m, came = self.open(sid)
            if came != {"live same": 1}:                     # the random cuts of the spend guard stop nothing: one that lies in a kept turn is passed over there, and by a page, and taken for a later stop by neither side alone
                self.assertEqual((came, self.log()[-1]["why"].split(": ", 2)[2]), ({"live fold": 1}, "interruptCause, interruptSpend"), dict(self.sh.reasons)); seen["a cut that stopped nothing"] += 1
            info = km._chat_fold_last_info(); seen["kept in part"] += (info.get("k") or 0) > (m.get("floor") or 0); seen["above a floor"] += (m.get("floor") or 0) > 0
            for e in m["events"]:
                seen[e["kind"]] += 1; seen.update(k for k in ("streamed", "running", "orphaned", "agentId", "narration", "undelivered") if e.get(k))
        self.chats(23, 60, each)
        self.assertLess(seen["a cut that stopped nothing"], 6)
        for k in ("kept in part", "above a floor", "tool", "user", "assistant", "thinking", "postal-service", "streamed", "agentId", "narration", "undelivered", "retried", "cmdGesture"):
            with self.subTest(k):
                self.assertGreater(seen[k], 9, {k: v for k, v in seen.items() if v})

    def chat(self):
        """An open chat of twelve turns of which the closed ones are kept."""
        page, n = self.asked("serve"); sid = fm.SIDS[0]
        rec = lambda i, k: json.dumps({"type": k, "uuid": "p%d" % i, "parentUuid": "p%d" % (i - 1) if i else None, "timestamp": fm.iso(T0 + 60 * i), "promptSource": "typed", "message": {      # noqa: E731
            "role": k, "id": "p%d" % i, "model": "m1", "content": [{"type": "text", "text": "words %d" % i}], "stop_reason": "end_turn"}}) + "\n"
        recs = [rec(i, k) for i, k in enumerate(("user", "assistant") * 12)]
        self.tpath[sid].write_text("".join(recs[:20])); km._chat_fold.pop(sid, None); km.build_session(sid, NOW, self.live); self.tpath[sid].write_text("".join(recs))
        return sid, lambda: self.open(sid)[1]

    def log(self):
        return [json.loads(x) for x in (jd.STATE / rsh.LOG).read_text().splitlines()]

    def test_a_kept_row_that_is_old_is_found_and_the_chat_drawn_anew(self):
        sid, look = self.chat(); self.assertEqual(look(), {"live same": 1}); pushed = []
        km._chat_fold[sid]["events"][3]["md"] = "what it said before"; km._built_chat[sid] = ("sig", {"events": []}, None, None)
        self.assertEqual(next(e for e in km.build_session(sid, NOW, self.live)["events"] if e.get("uuid") == "p3")["md"], "what it said before", "the kept row is what is shown")
        with mock.patch.object(km, "_push_session_soon", pushed.append):
            self.sh.live_note = None; self.assertEqual(look(), {"live fold": 1}); self.assertEqual((pushed, sid in km._chat_fold, sid in km._built_chat), ([sid], False, False))
            self.assertRegex(self.log()[-1]["why"], r"^live rows: row 3 of \d+ and \d+, assistant: md$")
            self.assertEqual((sid in self.sh.live_seen, self.sh.live_at - time.monotonic() < 3), (False, True), "and is looked at again at once")
            self.assertEqual(look(), {"live same": 1}, "drawn from nothing it is right")
            for times in (2, 2):                             # a second time at once: a build under way may put the old row back. Then not for ten minutes
                look(); km._chat_fold[sid]["events"][3]["md"] = "and again"; self.assertEqual(look(), {"live fold": 1}); self.assertEqual(pushed, [sid] * times)
            waits = []
            for _ in range(8):                               # one that differs every time: after ten minutes, twenty, up to a day
                at, times = self.sh.healed[sid]; wait = next(w for w in range(600, 90000, 600) if (self.sh.healed.update({sid: (time.monotonic() - w, times)}), self.sh.heal(sid))[1]); waits.append(wait)
            self.assertEqual(waits, [600, 1200, 2400, 4800, 9600, 19200, 38400, 76800])
            self.sh.healed[sid] = (time.monotonic() - 86401, 9); self.assertTrue(self.sh.heal(sid)); self.assertEqual(self.sh.healed[sid][1], 1, "a day later it is as if nothing had been")
        self.assertEqual(sum(x.get("live") == "fold" for x in self.log()), 1, "and is written down once")

    def test_a_row_the_other_side_makes_otherwise_ends_it_and_a_page_goes_on(self):
        sid, look = self.chat(); real = self.sh.chat_page

        def other(*a, **k):
            rows, size = real(*a, **k); rows[5] = dict(rows[5], md="of its own"); return rows, size
        with mock.patch.object(self.sh, "chat_page", other):
            self.assertEqual(look(), {"live diff": 1})
        self.sh.live_at = -1e9
        self.assertNotIn("own", self.log()[-1]["why"]); self.assertFalse(self.sh.live_due(sid, 9), "none is asked for any more"); self.assertFalse(self.sh.chat_over); self.assertIn(sid, km._chat_fold, "what is kept was right")
        self.word("serve"); self.sh.look(); self.sh.mode = ""; self.word("serve timeline"); self.sh.look(); self.sh.holds = frozenset((sid,)); self.assertTrue(self.sh.live_due(sid, 9))

    def test_rows_more_or_less_and_rows_that_move(self):
        sid, look = self.chat(); real = self.sh.chat_page; cut = lambda n: lambda *a, **k: (lambda g: (g[0][:n], g[1]))(real(*a, **k))      # noqa: E731
        with mock.patch.object(self.sh, "chat_page", cut(-1)):
            self.assertEqual(look(), {"live diff": 1}); self.assertIn("a row more or less", self.log()[-1]["why"])
        self.sh.chat_afresh(); build = km.build_session

        def moved(*a, **k):                                  # from nothing it is a third thing
            m = build(*a, **k)
            if k.get("page"):
                m["events"][5]["md"] = "something else again"
            return m

        def read(*a, **k):                                   # a letter was read since: the next build, kept rows and all, says what the other side says
            m = build(*a, **k)
            if not k.get("page"):
                km._live_take.rows[0][5] = dict(km._live_take.rows[0][5], md="x")
            return m

        def other(*a, **k):
            rows, size = real(*a, **k); rows[5] = dict(rows[5], md="x"); return rows, size
        self.open(sid)
        with mock.patch.object(self.sh, "chat_page", other), mock.patch.object(km, "build_session", moved):
            self.assertEqual(look(), {"live raced": 1}); self.assertFalse(self.sh.live_over)
        m, _ = self.open(sid); self.sh.live_at, self.sh.live_seen = -1e9, {}; km.build_session(sid, NOW, self.live); kept = km._chat_fold[sid]
        with mock.patch.object(self.sh, "chat_page", other), mock.patch.object(km, "build_session", read):
            before = self.sh.n["live raced"]; km._live_rows_check(NOW, self.live); self.assertEqual((self.sh.n["live raced"] - before, self.sh.healed, self.sh.live_over), (1, {}, False), "nothing kept was wrong")
        with mock.patch.object(self.sh, "chat_page", lambda *a, **k: None), mock.patch.object(rsh, "LIVE_S", 30.0):
            self.assertEqual(look(), {"live unmade": 1}); self.assertLess(self.sh.live_at - time.monotonic(), 6, "another chat may have the turn")
        self.assertIsNone(km._page_dep_scope.rec)

    def test_what_is_held_together_of_a_row(self):
        bare = lambda **k: json.loads(km._row_bare(dict({"kind": "tool", "uuid": "u1", "ts": "t"}, **k)))      # noqa: E731
        self.assertEqual(bare(name="Bash", output="o", isError=True, pathLinks={}, key="u1#2"), {"kind": "tool", "uuid": "u1", "ts": "t", "name": "Bash", "output": "o", "isError": True}, "what a command said is the transcript's")
        self.assertEqual(bare(name="Agent", output="o", isError=True, agentId="a", input="i", _past=True), {"kind": "tool", "uuid": "u1", "ts": "t", "name": "Agent", "input": "i"}, "an agent's report is the kernel's")
        self.assertEqual((bare(kind="postal-service", summary="s", body="b"), bare(kind="compact", summary="s")), ({"kind": "postal-service", "uuid": "u1", "ts": "t", "body": "b"}, {"kind": "compact", "uuid": "u1", "ts": "t", "summary": "s"}))
        self.assertEqual((bare(uuid="ev:12"), bare(uuid=None)), ({"kind": "tool", "ts": "t"},) * 2)

    def test_when_one_is_noted(self):
        sid, look = self.chat(); sh = self.sh; look(); sh.live_at, sh.live_seen = -1e9, {}; due = lambda n=9: sh.live_due(sid, n)      # noqa: E731
        self.assertTrue(due()); self.assertFalse(due(rsh.LIVE_ROWS + 1)); sh.live_note = (); self.assertFalse(due(), "one waits already"); sh.live_note = None
        for name, v in (("distrust", True), ("live_over", True), ("mode", "on"), ("holds", frozenset()), ("chat_rest", [time.monotonic() + 9, 1]), ("live_unfit", {sid: (time.monotonic() + 9, 1)})):
            with mock.patch.object(sh, name, v):
                sh.live_seen = {}; self.assertFalse(due(), name)
        with mock.patch.object(sh, "chat_unfit", {sid: (time.monotonic() + 9, 1)}):
            self.assertTrue(due(), "a page that is refused is another matter"); self.open(sid); self.assertIn(sid, sh.chat_unfit, "and its rest goes on")
        with mock.patch.object(rsh, "LIVE_S", 30.0):
            real = sh.chat_page; self.open(sid); self.assertFalse(due()); self.assertAlmostEqual(sh.live_at - time.monotonic(), 30, delta=2); sh.live_at -= 31; self.assertTrue(due())
            with mock.patch.object(sh, "chat_page", lambda *a, **k: (time.sleep(.5), real(*a, **k))[1]):
                self.open(sid); self.assertGreater(sh.live_at - time.monotonic(), 45, "a long one is followed by a longer rest"); sh.live_at = -1e9
        for how in (dict(page=(0, 4)), dict(path_override=str(self.tpath[sid])), dict(path_override=str(self.tpath[sid]), sidechain=True)):
            km.build_session(sid, NOW, self.live, **how); self.assertIsNone(sh.live_note, how)

    def test_the_chats_at_work_take_turns(self):
        self.asked("serve"); sh, clock = self.sh, [1000.0]; sh.holds = frozenset("abcde"); took = []
        with mock.patch.object(rsh, "LIVE_S", 30.0), mock.patch.object(rsh.time, "monotonic", lambda: clock[0]), mock.patch.object(sh, "enabled", lambda: True):
            for rest in (30, 48, {"a": 100}):                # a long chat's check is followed by a longer rest
                took.clear(); sh.live_at, sh.live_seen, sh.live_built, sh.chat_rest = -1e9, {}, {}, [-9.0, 0]
                for cycle in range(2400):                    # twenty minutes of them at a half second: a to d are built in each, in the same order; e at times
                    clock[0] += .5
                    for sid in "abcd" + "e" * (cycle % 40 == 0):
                        if sh.live_due(sid, 9):
                            took.append(sid); sh.live_at = clock[0] + (rest if isinstance(rest, int) else rest.get(sid, 30)); sh.live_seen[sid] = clock[0]
                self.assertGreater(len(took), 15); self.assertEqual(set(took), set("abcde")); self.assertLessEqual(max(map(took.count, "abcd")) - min(map(took.count, "abcd")), 1, (rest, took))
            clock[0] += 3600; self.assertTrue(sh.live_due("a", 9), "the others are quiet: none is waited for")
            sh.live_seen, sh.live_built = {"a": 5.0}, {"b": clock[0]}; self.assertFalse(sh.live_due("a", 9))
            for name, v in (("holds", frozenset("a")), ("live_unfit", {"b": (clock[0] + 9, 1)})):
                with mock.patch.object(sh, name, v):
                    self.assertTrue(sh.live_due("a", 9), "nor one that cannot be asked about: " + name)

    def test_a_build_under_way_does_not_put_the_old_row_back(self):
        sid, look = self.chat(); look(); threading = __import__("threading"); order = []; taken = threading.Event()
        km._chat_fold[sid]["events"][3]["md"] = "what it said before"; kept, built = km._chat_fold[sid], ("sig", {"events": []}, None, None)

        def builder():                                       # the pusher's build: it holds the chat's claim, has the kept rows, and stores them as it ends
            self.assertIsNone(km._chat_inflight_claim(sid)); taken.set(); time.sleep(.3); km._chat_fold[sid], km._built_chat[sid] = kept, built; order.append("stored"); km._chat_inflight_done(sid)
        t = threading.Thread(target=builder); t.start(); taken.wait(5)
        with mock.patch.object(km, "_push_session_soon", lambda s: order.append("named")):
            km._draw_anew(sid)
        t.join(5); self.assertEqual((order, sid in km._chat_fold, sid in km._built_chat, sid in km._CHAT_INFLIGHT), (["stored", "named"], False, False, False))

    def test_what_a_late_or_cured_one_leaves(self):
        sid, look = self.chat(); sh = self.sh; look(); sh.live_at, sh.live_seen = -1e9, {}
        self.assertGreater(len(km._live_rows_now(sid, NOW, self.live)), 20); self.assertIsNone(sh.live_note, "its rows are the thread's own: the turn is another chat's"); self.assertTrue(sh.live_due(sid, 9))
        with mock.patch.object(rsh, "DRAW_S", 0.0), mock.patch.object(sh, "chat_unfit", {}):
            self.assertEqual(look(), {"live unmade": 1}); self.assertLess(sh.chat_rest[0], 0, "no page rests for it"); self.assertEqual((sid in sh.live_unfit, sh.chat_unfit), (True, {}))
        self.assertTrue(until(lambda: sh.q.empty() and not sh.busy)); sh.live_unfit = {}
        sh.healed = {sid: (time.monotonic() - 30, 2)}; self.assertEqual(look(), {"live same": 1}); self.assertIn(sid, sh.healed)
        with mock.patch.object(sh, "chat_page", lambda *a, **k: None):
            look(); self.assertNotIn(sid, sh.live_seen, "one just drawn anew is looked at again, whoever's turn it is"); sh.healed = {}; look(); self.assertIn(sid, sh.live_seen)
        sh.healed = {sid: (time.monotonic() - 601, 2)}; look(); self.assertEqual(sh.healed, {}, "right for ten minutes: forgotten")

    def test_the_pusher_wakes_the_thread_and_a_late_pusher_lets_it_go(self):
        sid, look = self.chat(); sh = self.sh; ran = []; sh.holds = frozenset((sid,)); km.build_session(sid, NOW, self.live); note = sh.live_note; self.assertEqual(note[0], sid)
        with mock.patch.object(km, "_live_rows_check", lambda *a: ran.append(1)), mock.patch.object(km, "_warm_stands_down", lambda: True):
            km._live_rows_pass(); self.assertEqual((ran, sh.live_note), ([], None))
        sh.live_note = note
        with mock.patch.object(km, "_live_rows_check", mock.Mock(side_effect=ValueError)):
            km._live_rows_pass(); self.assertEqual(sh.n["live unheld"], 1)


op = load_source("outline_places_for_live", os.path.join(os.path.dirname(os.path.realpath(__file__)), "test_outline_places.py"))


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class ThroughThePush(op.Board):
    """The pusher's own cycle, the thread it wakes, the process, and what a page is sent."""
    vars().update(dict.fromkeys(k for k in vars(op.Board) if k.startswith("test_")))

    def test_an_old_row_is_found_and_taken_off_the_page(self):
        kern, rs = op.km, op.km.rsh; sid = op.SIDS[0]; kern._RUST_SHADOW[0] = None; kern._LOOPS_STOP.clear()
        for q in (mock.patch.dict(os.environ, {"ROMP_READ_BIN": str(REAL)}), mock.patch.object(rs, "BEGIN_S", 20.0), mock.patch.object(rs, "DRAW_S", 20.0), mock.patch.object(kern, "_warm_stands_down", lambda: False),
                  mock.patch.object(kern, "_asm_cut_turn", lambda session: 2)):
            q.start(); self.addCleanup(q.stop)
        (op.jd.STATE / rs.SETTING).write_text("serve"); sh = kern._rust_shadow(); sh.looked = -9.0; self.assertTrue(sh.enabled(), sh.why)
        thread = __import__("threading").Thread(target=kern._warm_loop, daemon=True); kern._WARM_ON[0] = True; thread.start()

        def over():
            kern._LOOPS_STOP.set(); kern._WARM_GO.set(); thread.join(10); kern._WARM_ON[0] = False; kern._LOOPS_STOP.clear(); kern._WARM_GO.clear(); sh.uninstall(); kern._RUST_SHADOW[0] = None
        self.addCleanup(over)
        page = self.page("chat", ready=True, proto=2, active=sid, recent=(sid,)); outline = self.page("fleet"); cl = [page, outline, self.page("feed")]; self.push(cl)
        self.assertTrue(until(lambda: sh.q.empty() and not sh.busy and sid in sh.holds), sh.report()); said = [0]

        def say(text):                                       # the session goes on by a turn
            last = self.path[sid].read_text().splitlines()[-1]; said[0] += 2; at = self.now - 80000 + 30 * said[0]
            with open(self.path[sid], "a") as f:
                for k, role in enumerate(("user", "assistant")):
                    f.write(json.dumps({"type": role, "timestamp": op.iso(at + k), "uuid": "n%d" % (said[0] + k), "parentUuid": json.loads(last)["uuid"] if not k else "n%d" % said[0], "promptSource": "typed", "version": "2",
                                        "message": {"role": role, **({"model": "m", "stop_reason": "end_turn", "content": [{"type": "text", "text": text}]} if k else {"content": "go on"})}}) + "\n")

        def cycle(text=None):
            if text:
                say(text)
            sh.live_at, sh.live_seen = -1e9, {}; before = collections.Counter(sh.n); page["frames"].clear(); self.push(cl)
            until(lambda: sh.live_note is None and (not text or any(k.startswith("live ") and sh.n[k] != before[k] for k in sh.n)))
            return {k: v - before[k] for k, v in sh.n.items() if k.startswith("live ") and v != before[k]}, [f for f in page["frames"] if f["type"] in ("session", "chatTail") and f["id"] == sid]
        came, frames = cycle("one"); self.assertEqual(came, {"live same": 1}, sh.report())
        kept = kern._chat_fold[sid]["events"]; at = next(i for i, e in enumerate(kept) if e["kind"] == "assistant"); kept[at] = dict(kept[at], md="an old row")
        came, frames = cycle("two"); self.assertEqual(came, {"live fold": 1}); self.assertTrue(until(lambda: sid not in kern._built_chat)); self.assertIn("an old row", json.dumps(frames), "the page was sent it: that is the fault")
        came, frames = cycle(); self.assertEqual(len(frames), 1, "and the next push draws the chat anew"); self.assertNotIn("an old row", json.dumps(frames)); self.assertIn(kept[at]["uuid"], [e.get("uuid") for e in frames[0]["events"]])
        came, frames = cycle(); self.assertEqual(frames, [], "once"); self.assertEqual(cycle("three")[0], {"live same": 1})
        self.assertTrue(until(lambda: sh.n["status same"] >= 4)); self.assertEqual([k for k in sh.n if k.startswith("status ") and k != "status same"], [], "and its status each time (test_rust_chat_status.py)")


if __name__ == "__main__":
    unittest.main()

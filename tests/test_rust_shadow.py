#!/usr/bin/env python3
"""The Rust read side's shadow (kernel/rust_shadow.py, STATE/rust-shadow, 2026-12-24): off it touches nothing, on it hands each
derived part of the feed to a process and counts the answers, and whatever that process does the feed's bytes are the same. The
process here is a script that answers as told; the real one is compared by tools/rust-spike/check_shadow.py, and by the last class
where it is built."""
import collections
import io
import json
import os
import random
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from romp_load import load_source

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
fm = load_source("rust_shadow_board", os.path.join(os.path.dirname(os.path.realpath(__file__)), "test_feed_session_memo.py"))   # its board
km, jd, NOW, T0 = fm.km, fm.jd, fm.NOW, fm.T0
rsh = km.rsh
REAL = Path(__file__).resolve().parent.parent / "rust" / "target" / "ext" / "romp-read"
FAKE = '''#!%s
import json, os, sys, time
how = %r
with open(%r, "a") as log:
    for line in sys.stdin:
        m = json.loads(line)
        log.write(line); log.flush()
        if how == "die":
            sys.exit(3)
        if how == "hang":
            time.sleep(600)
        if how == "noise":
            print("not json", flush=True); continue
        print(json.dumps({"id": m["id"], "tree": "same", "entry": how, "why": "" if how == "same" else "items[3].title: differs",
                          "ms": [1.5, 0.5], "held": 7}), flush=True)
'''


def until(fn, s=8.0):
    end = time.monotonic() + s
    while time.monotonic() < end:
        if fn():
            return True
        time.sleep(0.01)
    return False


def threads():
    return [t for t in threading.enumerate() if t.name == "rust-shadow"]


class _Shadowed(fm._Board):
    def setUp(self):
        super().setUp()
        self.addCleanup(super().tearDown)
        self.addCleanup(self.off)
        km._RUST_SHADOW[0] = None
        self.sh = km._rust_shadow()
        self.names = [(km, n) for n in (*rsh.RECORDED, "_captions")] + [(jd, "load_goals_shared"), (jd, "load_goals")]
        self.before = [getattr(m, n) for m, n in self.names]

    def tearDown(self):
        pass                                             # the board's own runs as a cleanup, after the shadow is off

    def off(self):
        sh = self.sh
        if sh.on:
            sh.uninstall()

        def gone():
            for t in threading.enumerate():
                if isinstance(t, threading.Timer) and getattr(t.function, "__name__", "") == "kill":
                    t.cancel(); t.function()             # a program that hangs ends now, not at its minute
            return not threads()
        self.assertTrue(until(gone), "its thread ends with it")
        km._RUST_SHADOW[0] = None

    def fake(self, how):
        d = Path(self.td.name)
        self.log = d / "asked.jsonl"
        p = d / "fake-read"
        p.write_text(FAKE % (sys.executable, how, str(self.log)))
        p.chmod(0o755)
        q = mock.patch.dict(os.environ, {"ROMP_READ_BIN": str(p)}); q.start(); self.addCleanup(q.stop)

    def word(self, w):
        (jd.STATE / rsh.SETTING).write_text(w)
        self.sh.looked = -9.0

    def feed(self, warm=True):
        if warm:                                         # the feed reads parses the chat made; without one there is no tree to compare
            for sid in fm.SIDS:
                km._parse(str(self.tpath[sid]), sid, NOW)
        fm._reset_memo()
        return fm._dump(self._build())


class Off(_Shadowed):
    def test_absent_the_setting_nothing_is_patched_and_no_thread_runs(self):
        self.feed()
        self.assertEqual([getattr(m, n) for m, n in self.names], self.before)
        self.assertEqual((self.sh.on, dict(self.sh.n), threads()), (False, {}, []))

    def test_only_the_word_on_turns_it_on(self):
        self.fake("same")
        for w in ("off", "", "1", "yes", "no"):
            self.word(w + " ")
            self.assertFalse(self.sh.enabled(), w)
        self.word(" ON\n")
        self.assertTrue(self.sh.enabled())

    def test_without_the_program_it_stays_off_and_says_so(self):
        with mock.patch.dict(os.environ, {"ROMP_READ_BIN": str(Path(self.td.name) / "absent")}):
            self.word("on")
            self.assertFalse(self.sh.enabled())
        self.assertIn("build-rust-ext.sh", self.sh.report()["why"])


class On(_Shadowed):
    def test_every_derived_part_is_asked_and_the_feed_is_the_same_bytes(self):
        want = self.feed()
        self.fake("same"); self.word("on")
        self.assertEqual(self.feed(), want)
        n = self.sh.n
        self.assertTrue(until(lambda: n["answered"] == len(fm.SIDS)), dict(n))
        self.assertEqual((n["derived"], n["tree same"], n["entry same"], n["skipped"], n["unsent"]), (3, 3, 3, 0, 0))
        asked = [json.loads(x) for x in self.log.read_text().splitlines()]
        self.assertEqual({m["sid"] for m in asked}, set(fm.SIDS))
        for m in asked:
            self.assertEqual(len(m["seen"]), len(m["files"]) + 1)
            self.assertEqual((m["ask"], m["want"]), (True, None), "it is asked for the part, not shown it")
            self.assertEqual(m["case"]["snapshot"]["sessions"], {m["sid"]: {"leafOk": True}}, "and handed nothing it can read")
            self.assertEqual(m["case"]["snapshot"]["peers"], {})
        self.assertEqual(self.sh.report()["heldBytes"], 7)

    def test_a_part_derived_before_any_parse_is_skipped(self):
        for sid in fm.SIDS:
            jd.parse_cache_drop(sid)
        self.fake("same"); self.word("on"); self.feed(warm=False)
        self.assertEqual((self.sh.n["skipped"], self.sh.report()["reasons"]), (3, {"skipped: no parse": 3}))

    def test_a_states_log_is_named_by_its_stamp_or_by_its_absence(self):
        sid = fm.SIDS[0]
        d = jd.STATE / "states"; d.mkdir(exist_ok=True)
        (d / (sid + ".jsonl")).write_text(json.dumps({"t": fm.T0, "state": "working"}) + "\n")
        self.fake("same"); self.word("on"); self.feed()
        self.assertTrue(until(lambda: self.sh.n["answered"] == 3))
        for m in map(json.loads, self.log.read_text().splitlines()):
            row = next(r for r in m["seen"] if r[0] == m["states"])
            self.assertEqual(row[1] is not None, m["sid"] == sid, m["seen"])

    def test_a_part_served_from_the_memo_is_not_asked(self):
        self.fake("same"); self.word("on"); self.feed()
        self._build()
        self.assertEqual(self.sh.n["derived"], 3)

    def test_off_again_puts_every_function_back(self):
        self.fake("same"); self.word("on"); self.feed()
        self.assertNotEqual([getattr(m, n) for m, n in self.names], self.before)
        self.word("off"); self.feed()
        self.assertEqual([getattr(m, n) for m, n in self.names], self.before)
        self.assertTrue(until(lambda: not threads()))

    def test_flipped_quickly_one_thread_is_left(self):
        self.fake("same")
        for _ in range(5):
            self.word("on"); self.assertTrue(self.sh.enabled())
            self.word("off"); self.assertFalse(self.sh.enabled())
        self.word("on"); self.feed()
        self.assertTrue(until(lambda: len(threads()) == 1))

    def test_a_difference_is_counted_and_logged_by_its_place(self):
        self.fake("diff"); self.word("on"); self.feed()
        self.assertTrue(until(lambda: self.sh.n["entry diff"] == 3))
        self.assertEqual(self.sh.report()["reasons"], {"items[].title: differs": 3})
        rows = [json.loads(x) for x in (jd.STATE / rsh.LOG).read_text().splitlines()]
        self.assertEqual({r["entry"] for r in rows}, {"diff"})
        self.assertFalse(any(fm.GOAL_OF[s] in (jd.STATE / rsh.LOG).read_text() for s in fm.SIDS))


class WhateverTheProcessDoes(_Shadowed):
    def broken(self, how):
        want = self.feed()
        self.fake(how); self.word("on")
        for _ in range(3):
            self.assertEqual(self.feed(), want)

    def test_one_that_dies_five_times_is_not_started_again_and_the_recorders_go(self):
        self.broken("die")
        self.assertTrue(until(lambda: self.sh.stopped), dict(self.sh.n))
        self.assertEqual((self.sh.n["lost"], self.sh.n["spawned"]), (5, 5))
        self.sh.looked = -9.0; self.feed()
        self.assertEqual([getattr(m, n) for m, n in self.names], self.before)
        self.assertIn("five failures", self.sh.report()["why"])
        self.word("on "); self.assertTrue(self.sh.enabled(), "a new write tries again")

    def test_noise_counts_as_lost(self):
        self.broken("noise")
        self.assertTrue(until(lambda: self.sh.n["lost"] >= 3))

    def test_one_that_never_answers_is_ended(self):
        with mock.patch.object(rsh, "ANSWER_S", 0.2):
            self.broken("hang")
            self.assertTrue(until(lambda: self.sh.n["lost"] >= 2))

    def test_a_full_queue_drops_the_oldest_and_never_waits(self):
        with mock.patch.object(rsh, "QUEUE", 2):
            self.fake("hang"); self.word("on")
            t = time.monotonic()
            for _ in range(4):
                self.feed()
            self.assertLess(time.monotonic() - t, 10)
        self.assertGreaterEqual(self.sh.n["dropped"], 12 - 2 - 1)
        self.assertLessEqual(self.sh.q.qsize(), 2)

    def test_a_recorder_that_fails_skips_the_part_only(self):
        want = self.feed()
        self.fake("same"); self.word("on")
        with mock.patch.object(rsh.Record, "answer", side_effect=ValueError):
            self.assertEqual(self.feed(), want)
        self.assertEqual((self.sh.n["skipped"], self.sh.n["answered"]), (3, 0))

    def test_a_message_that_cannot_be_made_is_counted_only(self):
        want = self.feed()
        self.fake("same"); self.word("on")
        with mock.patch.object(self.sh, "message", side_effect=KeyError("x")):
            self.assertEqual(self.feed(), want)
        self.assertEqual(self.sh.n["unsent"], 3)


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class TheStoreAsRustReadsIt(_Shadowed):
    """romp-read's own reading of a goal store and its journal, against jd.load_goals over random ones. It may refuse a journal that
    changes the store; what it does answer must be Python's store to the letter, and it must refuse whenever Python wrote."""
    OPS = ("resolve", "followup", "move", "unclear", "clear", "block", "redistill", "restore", "other")

    def store(self, r, sid):
        nodes = {}
        for i in range(r.randrange(1, 6)):
            nid = "%s:g%d" % (sid, i)
            log = [{"src": r.choice(("user", "user", "planner", "nudge", "closer")), "kind": r.choice(("done", "reopen", "clear", "block")),
                    "ev_t": r.randrange(1, 5), "at": r.choice((r.randrange(1, 5), r.randrange(1, 5) + 0.5)),
                    **({"undo": True} if r.random() < .3 else {}), **({"msg": True} if r.random() < .4 else {})} for _ in range(r.randrange(5))]
            nodes[nid] = {"id": nid, "text": "goal \u00e9 %d" % i, "t": 1, "mt": 2, "trail": [], "log": log,
                          "parentId": r.choice([None] + list(nodes)), "nodeComplete": r.random() < .3, "blocked": False, "cleared": r.random() < .3,
                          "summary": r.choice(("", None, "line")), "distilledMt": r.choice((None, 3)),
                          "warns": r.choice(([], [{"kind": "summary-failed", "t": r.randrange(5)}], [{"kind": "stall-failed", "t": 2.5}, "x"]))}
        return {"rompUuid": sid, "seq": 9, "placementsV": jd.PLACEMENTS_V, "nodes": nodes, "placements": {}, "status": {}, "rev": 3}

    def journal(self, r, sid, store):
        rows = []
        for _ in range(r.randrange(5)):
            op, node = r.choice(self.OPS), "%s:g%d" % (sid, r.randrange(7))
            row = {"op": op, "node": node, "t": r.choice((r.randrange(1, 6), r.randrange(1, 5) + 0.25))}
            if op == "restore":
                row = {"op": op, "t": 2, "nodes": {node: dict(r.choice(list(store["nodes"].values())), id=node)}}
            if op == "block" and r.random() < .5:
                row["src"] = r.choice(("nudge", "planner"))
            rows.append(json.dumps(row))
        return rows + (["not json"] if r.random() < .2 else [])

    def test_every_answer_is_pythons_store_and_every_write_is_refused(self):
        r = random.Random(11)
        want, kept = {}, 0
        jd.GOALDIR.mkdir(exist_ok=True); jd._overrides_dir().mkdir(exist_ok=True)

        def clean(st):
            return {k: v for k, v in dict(st).items() if not k.startswith("_")}
        with mock.patch.object(sys, "stderr", io.StringIO()):
            for n in range(1500):
                sid = "%08d-aaaa-bbbb-cccc-dddddddddddd" % n
                st = self.store(r, sid); f, j = jd.GOALDIR / (sid + ".json"), jd._overrides_dir() / (sid + ".jsonl")
                f.write_text(json.dumps(st)); j.write_text("".join(x + "\n" for x in self.journal(r, sid, st)))
                got = clean(jd.load_goals(sid))
                if n % 2:                                 # as a save leaves it: the journal's effects are in the file already
                    f.write_text(json.dumps(got)); st, got = json.loads(json.dumps(got)), clean(jd.load_goals(sid))
                want[sid] = (json.dumps(got), json.dumps(got) != json.dumps(st))
        want["%08d-aaaa-bbbb-cccc-dddddddddddd" % 9999] = (json.dumps(clean(jd.load_goals("%08d-aaaa-bbbb-cccc-dddddddddddd" % 9999))), False)
        out = subprocess.run([str(REAL), "--stores", str(jd.GOALDIR), str(jd._overrides_dir())], input="\n".join(want) + "\n",
                             capture_output=True, text=True, timeout=60).stdout.split("\n")
        seen = {"kept": 0, "refused": 0, "refused idle": 0}
        for (sid, (text, wrote)), line in zip(want.items(), out):
            if line.startswith("refused "):
                seen["refused" if wrote else "refused idle"] += 1
                continue
            seen["kept"] += 1
            self.assertFalse(wrote, "%s: Python changed the store and Rust said nothing would" % sid)
            self.assertEqual(json.dumps(json.loads(line)), text, sid)
        self.assertGreater(seen["kept"], 600, seen); self.assertGreater(seen["refused"], 200, seen)
        self.assertLess(seen["refused idle"], 60, seen)


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class TheHelpersAsRustAnswersThem(_Shadowed):
    """Each helper romp-read answers for itself, against the kernel's own over random sessions where things go wrong: API errors of
    every kind, retries, refusals, stops, restarts, the spend guard's cuts, retry storms, turns the closer has or has not judged."""
    ERRORS = ("API Error: 500 server_error", "Request timed out", "Prompt is too long", "You hit your spend limit", "raise it at settings/usage",
              "You've reached your Fable 5 limit. Run /usage-credits", "Not logged in \u00b7 Please run /login", "OAuth token expired",
              "The model's safeguards flagged this message", "Rate limit reached", "")
    PROMPTS = ("do the thing", km.RETRY_MSG, "a notice\n\n" + km.RETRY_MSG, "nudge\n\n<!-- romp-injected -->", "[Request interrupted by user]",
               "[Request interrupted by user for tool use]", "The kernel restarted and cut your turn.\n\n<!-- romp-injected -->",
               "Your process died mid-turn.\n\n<!-- romp-injected -->", "<task-notification>done</task-notification>", "  ", "\u00e9 \U0001f600")

    def session(self, r, n):
        """One random transcript, states log and store on disk."""
        sid, t, prev, out = "%08d-eeee-4444-8888-ffffffffffff" % n, T0, None, []
        storm = n % 2                                    # a cap, romp's retries of it, and what comes between
        for i in range(r.randrange(1, 14)):
            t += r.choice((0, 1, 1, 7, 60)); u = "u%d-%d" % (n, i)
            o = {"uuid": u, "parentUuid": prev, "sessionId": sid, "isSidechain": False,
                 "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(t)) + r.choice(("Z", ".123Z", ".000Z", ".999999Z"))}
            k = r.randrange(12)
            if k < 5:
                text = r.choice(self.PROMPTS[:5] if storm else self.PROMPTS)
                o.update(type="user", message={"role": "user", "content": text if r.random() < .5 else [{"type": "text", "text": text}]})
                if r.random() < .3:
                    o["promptSource"] = r.choice(("sdk", "typed", "system"))
                if r.random() < .1:
                    o["isMeta"] = True
            elif k == 5:
                o.update(type="user", message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": "x", "content": "ok"}]})
            elif k < 9:
                o.update(type="assistant", isApiErrorMessage=True, error=r.choice(("server_error", "", None)), apiErrorStatus=r.choice((500, None)),
                         message={"role": "assistant", "model": "<synthetic>", "id": "m" + u, "content": [{"type": "text", "text": r.choice(self.ERRORS[3:5] if storm else self.ERRORS)}]})
                if r.random() < .1:
                    o["rompNoRetry"] = True
            elif k < 11:
                o.update(type="assistant", message={"role": "assistant", "model": r.choice(("claude-x", "claude-x", "<synthetic>")), "id": "m" + u,
                                                    "stop_reason": r.choice(("end_turn", None)),
                                                    "content": r.choice(([{"type": "text", "text": "Done."}], [{"type": "thinking", "thinking": "hm"}], []))})
            else:
                o.update(type="system", subtype=r.choice(("model_refusal_no_fallback", "model_refusal_fallback", "other")))
                o["parentUuid"] = r.choice([prev] + [x["parentUuid"] for x in out[-2:]])
            if r.random() < (.35 if storm else .07) and k >= 5:
                o["isSidechain"] = True
            out.append(o)
            if not o["isSidechain"] and o["type"] != "system":
                prev = u
        rows = []
        for _ in range(r.randrange(6)):
            at = r.choice((r.randrange(T0, t + 5), r.randrange(T0, t + 5) + 0.5))
            rows.append(r.choice(({"t": at, "state": "retrying"}, {"t": at, "state": "retrying"}, {"t": at, "state": "working"}, {"t": at, "overlay": 1},
                                  {"t": at, "machineCut": r.choice(("restart", "crash"))}, {"t": at, "spendCut": {"rate": "9"}})))
        rows.sort(key=lambda x: x["t"])
        return sid, t, out, rows

    def test_every_answer_is_the_kernels_over_sessions_where_things_go_wrong(self):
        r, d = random.Random(5), Path(self.td.name) / "wild"
        d.mkdir(); (jd.STATE / "states").mkdir(exist_ok=True)
        (jd.STATE / "usage.json").write_text(json.dumps({"five_hour": {"pct": 100, "resets_at": NOW + 50.5}, "seven_day": {"pct": 100, "resets_at": NOW + 900}}))
        msgs, want, seen = [], [], collections.Counter()
        mail = d / "mail.jsonl"; mail.write_text("")
        with mock.patch.object(km, "_auth_key_present", lambda: True), mock.patch.object(km, "_live_map", lambda: self.live):
            for n in range(1600):
                sid, end, recs, rows = self.session(r, n)
                leaf, st = d / (sid + ".jsonl"), jd.STATE / "states" / (sid + ".jsonl")
                leaf.write_text("".join(json.dumps(o) + "\n" for o in recs)); st.write_text("".join(json.dumps(o) + "\n" for o in rows))
                tree = jd.parsed_session(sid, [str(leaf)], NOW, states=str(st), sdk_human=False)
                turns, last = tree["turns"], (tree["turns"] or [None])[-1]
                store = {"nodes": {}, "status": {}}
                if last and r.random() < .7:
                    store["closedTurns"] = [x["id"] for x in turns if r.random() < .8]
                    store["closedSig"] = {last["id"]: len(last["atoms"]) + r.choice((0, 0, 1))} if r.random() < .8 else {}
                live = self.live[sid] = dict(self._row(), state=r.choice(("idle", "retrying", "working")), retryCount=r.choice((None, 3, 2.0)),
                                             retryInfo=r.choice((None, {"max": 10, "status": 529, "networkDown": False})),
                                             authLive=r.choice(("login", "", "key")), auth=r.choice(("login", "key")), authPending=r.random() < .2)
                if r.random() < .5:
                    live["interrupting"] = r.random() < .5
                clicked = r.choice((None, end - 1.5, end + 0.5, NOW - 119.0, NOW - 121.0))
                if r.random() < .3:
                    live["snapT"] = (clicked or end) + r.choice((-1, 1))
                boot = r.choice((0.0, time.time() + 1e6))
                if clicked is not None:
                    km._interrupt_clicked[sid] = clicked
                km._intr_marks_memo.clear()
                err = km._api_error(str(leaf))
                with mock.patch.object(km, "_STARTED", boot):
                    got = {"interrupting": km._interrupting(sid, tree, NOW, live), "sessionRetrying": km._session_retrying(sid, live),
                           "apiError": err, "closerPending": km._closer_pending(sid, str(leaf), NOW, store),
                           "interruptedBy": km._interrupted_by(turns, sid), "capSwitchOffer": km._cap_switch_offer(sid, err, NOW),
                           "warmWanted": km._warm_wanted({"sid": sid, "path": str(leaf)}, live)}
                km._interrupt_clicked.pop(sid, None)
                want.append(got)
                for k, v in got.items():
                    seen["%s %s" % (k, "yes" if v else "no")] += 1
                for k in ("tooLong", "spendLimit", "modelLimit", "authErr", "refusal", "noRetry", "afterRetry"):
                    seen[k] += bool((err or {}).get(k))
                seen["spend"] += got["interruptedBy"] == "spend"
                msgs.append({"id": n, "sid": sid, "leaf": str(leaf), "files": [str(leaf)], "sdk": False, "cut": None, "now": NOW, "states": str(st),
                             "postal": str(mail), "seen": [], "turns": None, "want": None, "own": {"goals": str(jd.GOALDIR)},
                             "mem": {"clicked": clicked, "boot": boot, "closerOn": True, "keyPresent": True, "usage": str(jd.STATE / "usage.json")},
                             "case": {"snapshot": {"world": {"now": NOW}, "liveMap": {sid: live}, "peers": {},
                                                   "sessions": {sid: {"store": None, "recorded": got}}}}, "judged": store})
        for m in msgs:                                    # the store the closer is read against, handed as the snapshot's
            m["case"]["snapshot"]["sessions"][m["sid"]]["store"] = m.pop("judged"); m["own"] = None
        out = subprocess.run([str(REAL)], input="".join(json.dumps(m) + "\n" for m in msgs), capture_output=True, text=True, timeout=100).stdout
        bad = []
        for line, m, got in zip(out.splitlines(), msgs, want):
            a = json.loads(line)
            self.assertEqual(set(a["helpers"]), set(got), a)
            bad += [(m["id"], k, v, a["why"][:300], got[k]) for k, v in a["helpers"].items() if v != "same"]
        self.assertEqual(len(out.splitlines()), len(msgs))
        self.assertEqual(bad[:6], [], "%d of %d differ" % (len(bad), 7 * len(msgs)))
        for k, v in seen.items():
            self.assertGreater(v, 4, "too few of %r to mean anything: %r" % (k, dict(seen)))


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class BackgroundWorkAsRustReadsIt(_Shadowed):
    """The launches still out, the tops a session started itself, and who still waits on whom, against the kernel's over random
    transcripts, stores and mail."""
    WORDS = "review parser tests docs build index deploy audit fuzz notes schema launch agents report tidy".split()

    def ask(self, msgs):
        out = subprocess.run([str(REAL)], input="".join(json.dumps(m) + "\n" for m in msgs), capture_output=True, text=True, timeout=100).stdout
        self.assertEqual(len(out.splitlines()), len(msgs))
        return [json.loads(x) for x in out.splitlines()]

    def msg(self, n, sid, leaf, mail, live, store, got):
        return {"id": n, "sid": sid, "leaf": str(leaf), "files": [str(leaf)], "sdk": False, "cut": None, "now": NOW, "states": str(leaf) + ".none",
                "postal": str(mail), "seen": [], "turns": None, "want": None, "own": None, "mem": {"state": str(jd.STATE)},
                "case": {"snapshot": {"world": {"now": NOW}, "liveMap": {sid: live}, "peers": {}, "sessions": {sid: {"store": store, "recorded": got}}}}}

    def words(self, r, n=6):
        return " ".join(r.sample(self.WORDS, r.randrange(1, n)))

    def transcript(self, r, chained=False):
        """Random launches, acks and returns; `chained`: one conversation, whose prompts open turns."""
        out, ids = [], ["t%d" % i for i in range(7)]
        note = lambda tid, status, result="": "<task-notification>\n<tool-use-id>%s</tool-use-id>%s<summary>%s</summary><output-file>/o</output-file>%s</task-notification>" % (   # noqa: E731
            tid, "<status>%s</status>" % status if status else "", r.choice(("", self.words(r))), result)
        t = int(time.time()) - r.choice((100, 5000))
        for i in range(r.randrange(2, 16)):
            t += r.randrange(0, 9); tid, k = r.choice(ids), r.randrange(12)
            o = {"uuid": "u%d" % i, "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))}
            if k < 6:
                name = r.choice(("Agent", "Task", "Workflow", "Bash", "Monitor"))
                inp = {}
                if r.random() < .7:
                    inp["description"] = r.choice(("", " ", "Running ")) + self.words(r)
                if name == "Workflow" and r.random() < .8:
                    inp["script"] = r.choice(("export const meta = {name: 'n%d', phases: [{title: 'x'}], description: \"%s\"}\nx" % (i, self.words(r)),
                                              "export  const meta={ name :'%s' } ; const y = {description: 'not me'}" % self.words(r), "no meta here"))
                if name == "Workflow" and r.random() < .3:
                    inp["scriptPath"] = r.choice(("/a/b.c/audit.run.js", "/x/.hidden", "plain"))
                if r.random() < .5:
                    inp["run_in_background"] = r.random() < .8
                if name == "Monitor":
                    inp.update(r.choice(({}, {"persistent": True}, {"timeout_ms": 5}, {"timeout_ms": 9e9}, {"timeout_ms": 60000.0})))
                o.update(type="assistant", message={"content": [{"type": "text", "text": "x"}, {"type": "tool_use", "id": tid, "name": name, "input": inp}]})
            elif k < 9:
                tur = r.choice(({}, {}, "text", {"isAsync": True, "agentId": "a" + "0" * 16, "description": self.words(r)}, {"status": "async_launched"},
                                {"status": "async_launched", "taskType": "local_workflow", "workflowName": "wf"}, {"isAsync": True, "summary": self.words(r)}))
                c = r.choice(("ok", note(tid, r.choice(("completed", "failed", "", "Killed"))), [{"type": "text", "text": note(tid, "completed")}]))
                o.update(type="user", toolUseResult=tur, message={"content": [{"type": "tool_result", "tool_use_id": tid, "content": c,
                                                                               **({"is_error": True} if r.random() < .3 else {})}]})
            elif k == 9:
                o.update(type="user", message={"content": note(tid, r.choice(("completed", "", "running")), "<result>r</result>")})
            elif k == 10:
                o.update(type="queue-operation", operation=r.choice(("enqueue", "remove")), content=note(tid, "stopped"))
            else:
                o.update(type="user", message={"content": "plain"})
            if chained:
                if r.random() < .25 or not out:
                    o = {"uuid": o["uuid"], "timestamp": o["timestamp"], "type": "user", "promptSource": "typed", "message": {"role": "user", "content": self.words(r)}}
                o.update(parentUuid=out[-1]["uuid"] if out else None, sessionId="x", isSidechain=False)
                if o["type"] == "queue-operation":
                    del o["uuid"], o["parentUuid"]; o["uuid"] = out[-1]["uuid"]
            out.append(o)
        return out

    def goals(self, r, sid):
        nodes = {}
        for i in range(r.randrange(1, 9)):
            nid = "%s:g%d" % (sid, i)
            nd = nodes[nid] = {"id": nid, "text": self.words(r, 9).title(), "t": r.randrange(5), "parentId": r.choice([None, None, None] + list(nodes)),
                               "blocked": r.random() < .2, "cleared": r.random() < .1, "log": []}
            for _ in range(r.randrange(3)):
                nd["log"].append({"kind": r.choice(("block", "done")), "src": r.choice(("nudge", "closer", "interrupt", "planner"))})
            nd["askAnchor"] = r.choice(("machine", "machine", "human", None))
            nd.update(r.choice(({}, {}, {"born": {"kind": "x"}}, {"handoff": {"peer": "p"}}, {"origin": {"peer": "p"}, "userAsk": {"t": 1}}, {"origin": {"peer": "p"}})))
            nd.update(r.choice(({}, {"promptUuid": "p1"}, {"promptUuid": "p2"}, {"followupAt": 3}, {"clearWrap": True})))
            if r.random() < .3:
                nd["askAnchorRecord"] = r.choice(({"kind": "skill-load", "skill": "tidy"}, {"kind": "skill-load"}, {"kind": "mail"}))
        return {"nodes": nodes, "status": {k: r.choice(("blocked", "working", "completed")) for k in nodes if r.random() < .5}}

    def test_tasks_and_the_tops_a_session_started(self):
        r, d = random.Random(3), Path(self.td.name) / "tasks"
        d.mkdir(); (jd.STATE / "sdk").mkdir(exist_ok=True); (jd.STATE / "gone").mkdir(exist_ok=True)
        mail = d / "none"; msgs, want, seen = [], [], collections.Counter()
        for n in range(3000):
            sid = "%08d-abab-4444-8888-ffffffffffff" % n
            leaf = d / (sid + ".jsonl"); recs = self.transcript(r)
            leaf.write_text("".join(json.dumps(o) + "\n" for o in recs))
            now = int(time.time()); reg = {}
            if r.random() < .5:
                reg["spawnedAt"] = now - r.choice((60, 3000, 90000))
            if r.random() < .5:
                reg["bgLedger"] = [{"toolUseId": "t%d" % i, "deadlineEpoch": r.choice((None, now + 500, now - 500)), "agentId": r.choice((None, "helper"))} for i in range(4)]
            (jd.STATE / "sdk" / (sid + ".json")).write_text(json.dumps(reg))
            if r.random() < .2:
                (jd.STATE / "gone" / (sid + ".json")).write_text(json.dumps({"t": now - r.choice((50, 4000))}))
            live = r.choice((None, {"state": "idle"}, {"state": "idle"}, {"bgTasks": [
                {"toolUseId": "t%d" % i, "taskId": r.choice(("a" + "1f" * 8, "b1", None)), "desc": r.choice(("Running it", "x ", None)), "since": r.choice((5, 6.5, None)),
                 "type": r.choice(("local_agent", "shell", "local_workflow", None))} for i in range(r.randrange(4))]}))
            store = self.goals(r, sid)
            with mock.patch.object(km, "_live_map", lambda: {sid: live} if live is not None else {}):
                got = {"bgLive": km._bg_live_norm(sid, str(leaf)), "healSessionTops": km._heal_session_tops(str(leaf), store["nodes"], store["status"])}
            got = json.loads(json.dumps(got))
            for k, v in got.items():
                seen[k] += bool(v)
            for parent, born in got["healSessionTops"].values():
                seen["nested" if parent else "alone"] += 1; seen["via " + born["via"]] += 1; seen["hidden"] += bool(born.get("hidden"))
            seen["from the transcript"] += bool(got["bgLive"]) and "bgTasks" not in live
            msgs.append(self.msg(n, sid, leaf, mail, live, store, got)); want.append(got)
        bad = [(m["id"], a["helpers"], a["why"][:400]) for a, m in zip(self.ask(msgs), msgs) if set(a["helpers"].values()) != {"same"} or len(a["helpers"]) != 2]
        self.assertEqual(bad[:4], [], "%d of %d" % (len(bad), len(msgs)))
        for k, v in seen.items():
            self.assertGreater(v, 8, dict(seen))

    def test_which_card_owns_a_task_and_what_the_session_waits_on(self):
        r, d = random.Random(12), Path(self.td.name) / "wait"
        d.mkdir(); jd.GOALDIR.mkdir(exist_ok=True); (jd.STATE / "states").mkdir(exist_ok=True); (jd.STATE / "sdk").mkdir(exist_ok=True)
        mail = d / "none"; msgs, seen = [], collections.Counter()
        A = ["a" + c * 16 for c in "123f"]
        for n in range(1500):
            sid = "%08d-eded-4444-8888-ffffffffffff" % n
            home = d / ("p%d" % n); home.mkdir(); leaf = home / (sid + ".jsonl"); recs = self.transcript(r, chained=True)
            leaf.write_text("".join(json.dumps(o) + "\n" for o in recs))
            rows = [r.choice(({"t": i, "awaiting": True, "why": r.choice(("a job", "")), "kind": r.choice(("job", "odd")), "count": r.choice((None, 2, 0))},
                              {"t": i, "awaiting": False}, {"t": i, "state": "working"}, {"t": i, "state": "idle"})) for i in range(r.randrange(4))]
            st = jd.STATE / "states" / (sid + ".jsonl"); st.write_text("".join(json.dumps(o) + "\n" for o in rows))
            (jd.STATE / "sdk" / (sid + ".json")).write_text(json.dumps({"bgLedger": [{"toolUseId": "t%d" % i, "agentId": r.choice([None] + A)} for i in range(3)]}))
            tree = km._parse(str(leaf), sid, NOW)
            segs = [g["id"] for t in tree["turns"] for g in km._segs_seam(t, {})]
            store = self.goals(r, sid); nodes = store["nodes"]; store["placements"] = {}
            for g in segs:
                if r.random() < .75:
                    parts = g.split(":")
                    key = g if r.random() < .7 else ":".join([parts[0], str(r.randrange(99)), parts[-1]])   # placed under another start time
                    store["placements"][key + r.choice(("", "", "#p", "#d", "#live"))] = r.choice(list(nodes) + [None, "gone"])
            for nd in nodes.values():
                if r.random() < .3:
                    nd.update(awaitingWhy="w", awaitingAt=r.choice((None, 5)), awaitingKind=r.choice((None, "peer", "task")), rolledUp=r.random() < .2)
            store.update(rompUuid=sid, seq=9, placementsV=jd.PLACEMENTS_V, rev=1)
            (jd.GOALDIR / (sid + ".json")).write_text(json.dumps(store))
            # the agents' own files: a sidecar for some launches, and the launches each made itself, some one level down, some beside a sibling
            for a in A:
                root = home / (sid if r.random() < .8 else "older") / "subagents"
                root = root / "workflows" / "wf_1" if r.random() < .3 else root
                if r.random() < .5:
                    root.mkdir(parents=True, exist_ok=True)
                    (root / ("agent-%s.meta.json" % a)).write_text(json.dumps({"toolUseId": r.choice(("t%d" % r.randrange(7), "")),
                                                                                "parentAgentId": r.choice([None, None] + A)}))
                if r.random() < .5:
                    root.mkdir(parents=True, exist_ok=True)
                    (root / ("agent-%s.jsonl" % a)).write_text("".join(json.dumps({"type": "assistant", "message": {"content": [
                        {"type": "tool_use", "id": "t%d" % r.randrange(7), "name": r.choice(("Bash", "Agent", "Read")), "input": {"run_in_background": True}}]}}) + "\n"
                        for _ in range(r.randrange(3))))
            live = {"state": "idle"}
            if r.random() < .6:
                live["bgTasks"] = [{"toolUseId": r.choice(("t%d" % i, None)), "taskId": r.choice(A + ["b1", None]), "desc": r.choice((self.words(r), "Running it", "")),
                                    "since": r.choice((5, 90, None)), "type": r.choice(("local_agent", "local_agent", "shell", "shell", "local_workflow"))} for i in range(r.randrange(5))]
            if r.random() < .6:
                live["subagents"] = [{"agentId": a, "type": r.choice(("Explore", "")), "since": r.choice((50, 0, 7.5))} for a in r.sample(A, r.randrange(4))]
                if r.random() < .1:
                    live["subagents"].append({"type": "old"})
            some = r.random() < .3
            watches = [{"id": r.choice(("w1", None)), "sid": sid, "cmd": "x" * r.choice((3, 90)), "note": r.choice(("", " a note ")), "at": r.choice((9, 9.5, None))}
                       for _ in range(r.randrange(3))] if some else []
            prs = [{"sid": sid, "pr": 7, "repo": "o/r", "at": 3, "sent": r.choice((None, "merged", "lost"))} for _ in range(r.randrange(2))] if some else []
            tree2 = km._parse(str(leaf), sid, NOW)
            with mock.patch.object(km, "_live_map", lambda: {sid: live}), mock.patch.object(km, "_watches", watches), mock.patch.object(km, "_pr_watches", prs):
                tasks = km._bg_live_norm(sid, str(leaf))
                got = {"bgLive": tasks, "bgOwnerTops": km._bg_owner_tops(sid, str(leaf), tasks), "awaitingTaskDescs": km._awaiting_task_descs(sid, str(leaf)),
                       "bgServiceDescs": km._bg_service_descs(sid, str(leaf)),
                       "sessionAwaiting": {"idle=true": km._session_awaiting(sid, str(leaf), True), "idle=false": km._session_awaiting(sid, str(leaf), False)}}
            self.assertIs(tree2, tree)
            got = json.loads(json.dumps(got)); w = got["sessionAwaiting"]["idle=true"]
            for k in ("bgOwnerTops", "awaitingTaskDescs", "bgServiceDescs"):
                seen[k] += bool(got[k])
            seen["waits: %s" % (w or {}).get("kind")] += 1
            seen["nested"] += '"waits"' in json.dumps(w); seen["overlay"] += bool(w and not w["items"])
            m = self.msg(n, sid, leaf, mail, live, json.loads((jd.GOALDIR / (sid + ".json")).read_text()), got)
            m["states"] = str(st); m["sdk"] = bool(km._display_sdk_human(sid)); m["mem"].update(watches=watches, prWatches=prs)
            msgs.append(m)
        bad = [(m["id"], a["helpers"], a["why"][:500]) for a, m in zip(self.ask(msgs), msgs) if set(a["helpers"].values()) != {"same"} or len(a["helpers"]) != 5]
        self.assertEqual(bad[:4], [], "%d of %d" % (len(bad), len(msgs)))
        for k, v in seen.items():
            self.assertGreater(v, 12, dict(seen))

    def test_a_transcript_that_grows_is_paired_as_one_read_whole(self):
        r, d = random.Random(8), Path(self.td.name) / "grow"
        d.mkdir(); msgs = []
        for n in range(60):
            sid = "%08d-cdcd-4444-8888-ffffffffffff" % n; recs = self.transcript(r) + self.transcript(r); leaf = d / (sid + ".jsonl")
            store = self.goals(r, sid)
            for upto in sorted(r.sample(range(1, len(recs) + 1), 3)):
                leaf.write_text("".join(json.dumps(o) + "\n" for o in recs[:upto]))
                with mock.patch.object(km, "_live_map", lambda: {sid: {"state": "idle"}}):
                    got = json.loads(json.dumps({"bgLive": km._bg_live_norm(sid, str(leaf)), "healSessionTops": km._heal_session_tops(str(leaf), store["nodes"], store["status"])}))
                msgs.append((leaf, recs[:upto], self.msg(len(msgs), sid, leaf, d / "none", {"state": "idle"}, store, got)))
        p = subprocess.Popen([str(REAL)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(p.stdout.close); self.addCleanup(p.wait, 10); self.addCleanup(p.stdin.close)
        last = None
        for leaf, recs, m in msgs:                        # one process: each file grows between two questions about it
            text = "".join(json.dumps(o) + "\n" for o in recs)
            if last != leaf:
                leaf.write_text("")
            with open(leaf, "a") as f:
                f.write(text[leaf.stat().st_size:])
            last = leaf
            p.stdin.write(json.dumps(m) + "\n"); p.stdin.flush()
            a = json.loads(p.stdout.readline())
            self.assertEqual(set(a["helpers"].values()), {"same"}, a)

    def test_who_still_waits_on_whom(self):
        r, d, msgs, seen = random.Random(4), Path(self.td.name) / "mail", [], collections.Counter()
        d.mkdir(); leaf = d / "leaf.jsonl"; leaf.write_text("")
        for n in range(700):
            who, rows = ["s%d" % i for i in range(4)], []
            for i in range(r.randrange(1, 14)):
                f, t = r.sample(who, 2); ts = r.choice((r.randrange(1, 30), r.randrange(1, 30) + 0.5)); k = r.randrange(10)
                if k < 6:
                    o = {"id": r.choice(("m%d", "m%d", "px-m%d")) % i, "from_id": f, "to_id": t, "t": ts, "body": r.choice(("QUESTION: x", " ask why", "Quit", "q", "hello", ""))}
                    if r.random() < .7:
                        o["kind"] = r.choice(("question", "delegate", "coordinate"))
                    if r.random() < .35:
                        o.update(to_id="peer:far", toName=r.choice(("far:web", "far:api", "far:gone")))
                        if r.random() < .4:
                            o["to_sid"] = t
                elif k < 8:
                    o = {"from_host": "far", "from": r.choice(("web", "api")), "from_id": f, "to_id": t, "t": ts, "kind": "coordinate"}
                else:
                    o = {"ev": r.choice(("bounced", "recall", "relayed")), "id": r.choice(("m%d", "px-m%d")) % r.randrange(14), "t": ts}
                rows.append(o)
            mail = d / ("m%d.jsonl" % n); mail.write_text("".join(json.dumps(o) + "\n" for o in rows))
            with mock.patch.object(jd, "MESSAGES", mail), mock.patch.object(km, "_messages_rows", lambda path=None, rows=rows: rows):
                km._POSTAL_WAIT_CACHE[:] = [None, None]
                for sid in who:
                    got = json.loads(json.dumps({"peerAnswered": km._peer_answered(sid)})); seen[len(got["peerAnswered"][1])] += 1
                    msgs.append(self.msg(len(msgs), sid, leaf, mail, {"state": "idle"}, {"nodes": {}}, got))
        km._POSTAL_WAIT_CACHE[:] = [None, None]
        bad = [(m["id"], a["why"][:300]) for a, m in zip(self.ask(msgs), msgs) if a["helpers"] != {"peerAnswered": "same"}]
        self.assertEqual(bad[:4], [], "%d of %d" % (len(bad), len(msgs)))
        self.assertGreater(seen[1], 60, seen); self.assertGreater(seen[2], 10, seen)


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class MessagesNotYetOnDisk(_Shadowed):
    """A session in the middle of a reply: what the kernel shows ahead of the transcript is sent as an overlay (rust_shadow.overlay),
    and the part made over it is Python's."""

    def grow(self, r, sid):
        """Some turns more on disk, the last often still open. No two lines alike: a file whose old end is found where it was has
        grown, to either side's reader, and these are written anew."""
        recs, prev, t = [], "a1", T0 + 60
        for i in range(r.randrange(5)):
            recs.append(fm.uline(t, r.choice(("fix the parser", "and the docs", "[Request interrupted by user]")), "d%du" % i, prev)); t += r.randrange(1, 300)
            if r.random() < .8:
                recs.append(fm.aline(t, "Working on it.", "d%da" % i, "d%du" % i, r.choice(("end_turn", "end_turn", "tool_use")))); t += r.randrange(1, 300)
            prev = recs[-1]["uuid"]
        with open(self.tpath[sid], "a") as f:
            f.write("".join(json.dumps(dict(x, n=r.random())) + "\n" for x in recs))
        return t, [x["uuid"] for x in recs]

    def tail(self, r, sid, t, disk):
        """What a backend holds: the stream's messages (some landed since), sends not yet taken, a command's feedback."""
        out = []
        for i in range(r.randrange(1, 6)):
            t += r.choice((0, 1, 2.5, 40)); u = "l%d" % i
            a = {"uuid": u, "session_id": sid, "t": t, "fsid": sid, "parentUuid": None}
            say = lambda role, *c, **k: dict(a, type=role, message=dict({"role": role, "content": list(c)}, **k))      # noqa: E731
            text = {"type": "text", "text": r.choice(("Reading the code.", "Done: the endpoint lists notes.", "Which one do you want?"))}
            echo = lambda **k: dict(say("user", {"type": "text", "text": "one more %d" % i}), uuid="echo:%d" % i, author="human", _echo_text="one more %d" % i, **k)   # noqa: E731
            out.append(r.choice((
                lambda: say("assistant", text, model="m", stop_reason=r.choice((None, "end_turn", "tool_use"))),
                lambda: say("assistant", {"type": "tool_use", "id": "k%d" % i, "name": r.choice(("Bash", "Agent", "AskUserQuestion")), "input": {"command": "ls"}}, model="m", stop_reason=None),
                lambda: say("user", {"type": "tool_result", "tool_use_id": "k%d" % max(0, i - 1), "content": "ok"}),
                lambda: dict(say("user", {"type": "text", "text": "[Request interrupted by user]"})),
                lambda: dict(say("assistant", text, model="m", stop_reason=None), isApiError=True),
                lambda: dict(say("assistant", text, stop_reason="end_turn"), command=True),
                lambda: dict(say("user", text), author="human", command="/model"),
                echo, echo, lambda: echo(dropped=True),
                *[lambda: dict(echo(dropped=True), t=r.randrange(T0 - 50, int(t) + 1))] * 2,        # an old loss: placed among the turns
                lambda: dict(say("assistant", text, model="m", stop_reason=None), uuid=r.choice(disk or [u]))))())
        return out

    def rounds(self, seed, n):
        r, tails, be = random.Random(seed), {}, km._UNOWNED
        for p in (mock.patch.object(be, "live_atoms", lambda sid: tails.get(sid, []), create=True), mock.patch.object(be, "prune_live", lambda *a, **k: None, create=True),
                  mock.patch.dict(os.environ, {"ROMP_READ_BIN": str(REAL)})):
            p.start(); self.addCleanup(p.stop)
        bodies = {sid: self.tpath[sid].read_text() for sid in fm.SIDS}
        self.word("on")
        for _ in range(n):
            for sid in fm.SIDS:
                self.tpath[sid].write_text(bodies[sid])
                t, disk = self.grow(r, sid)
                tails[sid] = self.tail(r, sid, t, disk) if r.random() < .9 else []
                self.live[sid] = dict(self._row(), state=r.choice(("idle", "working")), since=t - 5)
                km._interrupt_clicked.pop(sid, None)
                if r.random() < .3:
                    km._interrupt_clicked[sid] = r.choice((t + 1.0, NOW - 60.0))
                self.addCleanup(km._interrupt_clicked.pop, sid, None)
                shown = km._merge_live_atoms(km._parse(str(self.tpath[sid]), sid, NOW), sid)["turns"]      # a card whose trail runs through them
                ids = [g["id"] for x in shown for g in km._segs_seam(x, {})]
                self._publish_raw(sid, "wire it", trail=r.sample(ids, min(len(ids), r.randrange(1, 4))), blocked=r.random() < .3)
            self.feed()
            self.assertTrue(until(lambda: self.sh.n["answered"] == self.sh.n["derived"] - self.sh.n["skipped"] - self.sh.n["unsent"]), self.sh.report())

    def test_the_part_over_them_is_pythons(self):
        self.rounds(3, 120)
        n, why = self.sh.n, self.sh.report()
        self.assertEqual({k: v for k, v in n.items() if k.endswith(("diff", "refused", "raced")) or k in ("lost", "unsent", "dropped")}, {}, why)
        self.assertGreater(n["live"], 200, why)
        self.assertEqual((dict(self.sh.reasons), n["skipped"]), ({}, 0), why)

    def test_one_left_out_or_altered_is_caught(self):
        real, over = self.sh.message, collections.Counter()

        def lie(*a):
            m = real(*a)
            for t in (m["shown"] or ()) if isinstance(m, dict) else ():
                mine = [i for i, x in enumerate(t["atoms"]) if isinstance(x, dict)] if isinstance(t, dict) else ()
                if mine:
                    over["left out"] += 1
                    del t["atoms"][mine[-1]]
                    break
            return m
        with mock.patch.object(self.sh, "message", side_effect=lie):
            self.rounds(4, 10)
        self.assertGreater(over["left out"], 10)
        self.assertEqual(self.sh.n["tree diff"], over["left out"], self.sh.report())


class Reasons(unittest.TestCase):
    def test_a_difference_is_named_by_its_place(self):
        a = {"x": [1, {"y": "secret"}], "z": 1}
        self.assertIsNone(rsh.differ(a, json.loads(json.dumps(a)), "$"))
        for b, at in (({"x": [1, {"y": "other"}], "z": 1}, "$.x[1].y"), ({"x": [1], "z": 1}, "$.x: 2 items"), ({"z": 1, "x": []}, "$: keys"),
                      ({"x": [True, {"y": "secret"}], "z": 1}, "$.x[0]"), ({"x": [1.0, {"y": "secret"}], "z": 1}, "$.x[0]")):
            got = rsh.differ(a, b, "$")
            self.assertTrue(got.startswith(at), got); self.assertNotIn("secret", got)

    def test_equal_causes_read_the_same(self):
        self.assertEqual(rsh.generic("a[12].b[x-y].c: 41 against 7"), rsh.generic("a[3].b[z].c: 9 against 100"))
        self.assertNotEqual(rsh.generic("a[1].b"), rsh.generic("a[1].c"))


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class TheRealProgram(_Shadowed):
    def test_the_part_it_makes_is_pythons_to_the_letter(self):
        with mock.patch.dict(os.environ, {"ROMP_READ_BIN": str(REAL)}):
            self.word("on"); self.feed(); n = self.sh.n
            self.assertTrue(until(lambda: n["answered"] == 3), dict(n))
            self.assertEqual((n["tree same"], n["entry same"]), (3, 3), self.sh.report())
            f = jd.GOALDIR / (fm.SIDS[0] + ".json")          # its own reading: a store changed behind the kernel's back is a difference, by place
            real = self.sh.message

            def later(*a, since=0):
                m = real(*a)
                if m["sid"] == fm.SIDS[0]:
                    st = json.loads(f.read_text()); next(iter(st["nodes"].values()))["text"] = "another %d" % since; f.write_text(json.dumps(st))
                m["own"]["since"] += since
                return m
            with mock.patch.object(self.sh, "message", side_effect=later):
                self.feed()
            self.assertTrue(until(lambda: n["answered"] == 6))
            self.assertEqual((n["entry raced"], n["entry diff"]), (1, 0), "a store saved since is another version, no difference: %r" % self.sh.report())
            with mock.patch.object(self.sh, "message", side_effect=lambda *a: later(*a, since=3600)):
                self.feed()
            self.assertTrue(until(lambda: n["answered"] == 9))
            self.assertEqual(n["entry diff"], 1, self.sh.report())
            self.assertTrue(any(".text" in w or "title" in w for w in self.sh.reasons), self.sh.report())
            self.assertNotIn("another", (jd.STATE / rsh.LOG).read_text())

    def test_it_agrees_with_python_and_a_planted_change_is_caught(self):
        self.sh.ask = False                                  # every input handed over, and each compared
        with mock.patch.dict(os.environ, {"ROMP_READ_BIN": str(REAL)}):
            self.word("on"); self.feed()
            n = self.sh.n
            self.assertTrue(until(lambda: n["answered"] == 3), dict(n))
            self.assertEqual((n["tree same"], n["entry same"]), (3, 3), self.sh.report())
            real = self.sh.message

            def lie(*a):
                m = real(*a)
                m["case"]["snapshot"]["alive"][0]["name"] = "renamed"
                return m
            with mock.patch.object(self.sh, "message", side_effect=lie):
                self.feed()
            self.assertTrue(until(lambda: n["answered"] == 6))
            self.assertEqual(n["entry diff"], 3, self.sh.report())
            self.assertEqual((n["inputs same"], n["inputs diff"]), (6, 0), self.sh.report())
            for what, change in (("store", lambda f: f["store"]["nodes"][next(iter(f["store"]["nodes"]))].update(text="another")),
                                 ("names", lambda f: f["names"].__setitem__(0, "another")), ("flags", lambda f: f.update(flags={"x": 1}))):
                def handed(*a):
                    m = json.loads(json.dumps(real(*a), default=rsh._plain))      # its own copy: the store is the shared, frozen one
                    change(m["case"]["snapshot"]["sessions"][m["sid"]]); m["own"]["since"] += 3600    # these files are seconds old
                    return m
                was = n["inputs diff"]
                with mock.patch.object(self.sh, "message", side_effect=handed):
                    self.feed()
                self.assertTrue(until(lambda: n["inputs diff"] == was + 3), (what, self.sh.report()))
                self.assertTrue(any(w.startswith(what) for w in self.sh.reasons), (what, self.sh.report()))


if __name__ == "__main__":
    unittest.main()

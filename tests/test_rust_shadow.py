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
            self.assertEqual(json.loads(m["want"])["sid"] if "sid" in json.loads(m["want"]) else m["sid"], m["sid"])
            self.assertEqual(set(m["case"]["snapshot"]["sessions"]), {m["sid"]})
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


class Reasons(unittest.TestCase):
    def test_equal_causes_read_the_same(self):
        self.assertEqual(rsh.generic("a[12].b[x-y].c: 41 against 7"), rsh.generic("a[3].b[z].c: 9 against 100"))
        self.assertNotEqual(rsh.generic("a[1].b"), rsh.generic("a[1].c"))


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class TheRealProgram(_Shadowed):
    def test_it_agrees_with_python_and_a_planted_change_is_caught(self):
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

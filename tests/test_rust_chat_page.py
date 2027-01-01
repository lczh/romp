#!/usr/bin/env python3
"""A page of older chat turns as the Rust side makes it and the kernel dresses it (build_session's `drawn`) against the page Python makes, every
field: over the random sessions of test_rust_chat_finish.py with agents' files, task outputs, file links, captions and queue ids added."""
import collections
import json
import os
import random
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from romp_load import load_source

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
cf = load_source("rust_chat_finish_for_page", os.path.join(os.path.dirname(os.path.realpath(__file__)), "test_rust_chat_finish.py"))
crows, fm, km, jd, rsh, NOW, T0, REAL, until = cf.crows, cf.fm, cf.km, cf.jd, cf.crows.rsh, cf.NOW, cf.T0, cf.REAL, cf.until


def said(page):
    return json.dumps(page["events"], sort_keys=True, default=str)


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class Pages(cf.Finished):
    test_the_finished_rows_are_pythons = test_a_quoted_marker_does_not_load_the_captions = None        # their own file's

    def setUp(self):
        super().setUp()
        q = mock.patch.object(rsh, "DRAW_S", 30.0); q.start(); self.addCleanup(q.stop)
        self.dir = Path(self.td.name) / "work"; (self.dir / "src").mkdir(parents=True)
        for f in ("src/my file.py", "src/main.rs", "notes.md", "b1.output", "b2.output", "shot.zip", "pic.png"):
            (self.dir / f).write_text("x = 1\n" * 3)
        q = mock.patch.object(km, "_cwd_of", lambda sid: str(self.dir)); q.start(); self.addCleanup(q.stop)
        for i, color in enumerate(("#101010", "#202020", "")):         # names more than one session wears
            for name in ("api", "web", "nobody"):
                (km.NAMES / ("%s-%d" % (name, i))).write_text("%s\t/w\t%s\n" % (name, color))
        # the backend's ids of what was queued: for some texts, by the record, its time and its blocks
        ids = lambda sid, u, texts, t=None: ["q:%s:%d:%d:%s" % (u, i, len(x), t) if u and len(x) % 3 else None for i, x in enumerate(texts)]      # noqa: E731
        q = mock.patch.object(km._UNOWNED, "qids_for_landing", ids, create=True); q.start(); self.addCleanup(q.stop)

    def session(self, r, sid):
        note = lambda i: "<task-notification>\n<task-id>b%d</task-id><tool-use-id>tool%d</tool-use-id><output-file>%s</output-file><status>completed</status><summary>s</summary></task-notification>" % (      # noqa: E731
            i, r.randrange(9), self.dir / ("b%d.output" % i))
        more = ("see notes.md, src/main.rs:2 and gone.md", "packed in shot.zip, drawn in pic.png", "`src/my file.py` and `no such file.py`", note(1), "look\n" + note(2) + "\n" + note(3))
        if r.random() < .6:                                            # with mail, over the first five prompts alone; else over them all
            with mock.patch.object(crows, "PROMPTS", more + crows.PROMPTS[:1]):
                t, uuids = super().session(r, sid)
        else:
            with mock.patch.object(crows, "PROMPTS", crows.PROMPTS + more):
                t, uuids = crows.ChatRows.session(self, r, sid)
        for kept in (km._PATH_LINK_CACHE, km._SPACE_PATH_CACHE):       # by session and record, and these records' names come again
            kept.clear()
        text = re.sub(r'"agentId": "ag(\d+)"', lambda m: '"agentId": "a%016x"' % int(m[1]), self.tpath[sid].read_text())
        agents = re.findall(r'"id": "(tool\d+)", "name": "Agent"', text)
        if len(agents) > 1 and r.random() < .6:                        # two agents' calls under one id
            a, b = r.sample(agents, 2); text = text.replace('"%s"' % b, '"%s"' % a)
        if r.random() < .3:                                            # a letter sent under the id of an agent's call before it
            sent = re.findall(r'"id": "(mail\d+)"', text); called = re.findall(r'"id": "(tool\d+)", "name": "Agent"', text)
            if sent and called:
                text = text.replace('"%s"' % r.choice(sent), '"%s"' % r.choice(called))
        if r.random() < .4:                                            # prompts taken in the middle of a turn whose record has no name of its own
            for x in [json.loads(x) for x in text.splitlines() if '"queued_command"' in x]:
                if r.random() < .7:
                    text = text.replace('"parentUuid": "%s"' % x["uuid"], '"parentUuid": "%s"' % x["parentUuid"]).replace('"uuid": "%s", ' % x["uuid"], "")
        self.live[sid] = {k: v for k, v in self.live[sid].items() if k not in ("subagents", "bgTasks")}
        if r.random() < .6:                                            # the live row names the agents at work: none, or some
            self.live[sid] = dict(self.live[sid], subagents=[{"agentId": a} for a in re.findall(r'"agentId": "(a\w{16})"', text) if r.random() < .4],
                                  bgTasks=[{"toolUseId": a} for a in agents if r.random() < .2])
        self.tpath[sid].write_text(text)
        log = jd.STATE / "states" / (sid + ".jsonl"); log.write_text(log.read_text().replace("a reply that was lost", "a lost one, see notes.md"))
        own = self.tpath[sid].with_suffix("") / "subagents"; own.mkdir(parents=True, exist_ok=True)
        for line in self.tpath[sid].read_text().splitlines():           # a file for some of the agents its results name
            tur = json.loads(line).get("toolUseResult")
            if isinstance(tur, dict) and tur.get("agentId") and r.random() < .7:
                (own / ("agent-%s.jsonl" % tur["agentId"])).write_text("".join(json.dumps(
                    {"type": "assistant", "uuid": "s%d" % i, "timestamp": fm.iso(t), "message": {"role": "assistant", "content": [
                        {"type": "tool_use", "id": "st%d" % i, "name": "Bash", "input": {"command": "ls"}}]}}) + "\n" for i in range(r.randrange(1, 4))))
        return t, uuids

    def more_mail(self, r):
        """The log grows: what came of letters it has and of some it has not, letters sent again, with other words too, and rows of no letter."""
        rows = [{"ev": r.choice(("exec", "unexec", "relayed", "bounced", "recall", "parked")), "id": "m%d" % r.randrange(29), "t": r.choice((T0 + 50, T0 + 60.5, None)), "why": r.choice(("", "no\x07\n such", None))} for _ in range(5)]
        rows += [{"ev": "sent", "id": "m%d" % r.randrange(20, 29), "from": "api", "from_id": fm.SIDS[1], "to_id": r.choice((*fm.SIDS, "")), "body": r.choice(cf.BODIES), "t": T0 + 70} for _ in range(2)]
        if r.random() < .3:
            rows.append(r.choice(({"ev": "bounced", "id": "odd", "t": T0 + 50, "why": ["a", "list"]}, {"ev": "exec", "id": "odd", "t": True}, {"ev": "sent", "id": "odd", "t": True, "body": "of no time"})))
        rows += r.sample([{"ev": "sent", "id": ""}, {"ev": "sent", "id": "bare"}, {"id": "m1"}, []], 2)
        r.shuffle(rows)
        with open(jd.STATE / "timeline" / "messages.jsonl", "a") as f:
            f.write("".join(json.dumps(x) + "\n" for x in rows))

    def both(self, sid, span):
        """The page from both sides, each from the same start: what a message's links were found to be is kept from one build to the next."""
        rec = []
        for how in ("", "only"):
            km._page_dep_scope.rec = {"agents": [], "outs": []}
            try:
                rec.append((km.build_session(sid, NOW, self.live, page=span, drawn=how), km._page_dep_scope.rec))
            finally:
                km._page_dep_scope.rec = None
        return rec

    def test_a_page_is_pythons(self):
        seen = collections.Counter(); real = km._thread_reg

        def each(r, sid, t, uuids):
            self.mail(r); store_of = jd.load_goals_shared_or_fault
            turns = km._parse(str(self.tpath[sid]), sid, NOW)["turns"]
            ids = [g["id"] for x in turns for g in km._segs_seam(x, {})]
            seams = [{"segs": [jd._seg_key(i) for i in r.sample(ids, min(len(ids), 2))], "t": T0 + 5, "top": "g", "text": ""} for _ in range(r.randrange(3))]
            fork = r.choice((None, {"sid": fm.SIDS[0], "cut": r.choice((*uuids, "")), "t": r.choice((0, T0 + 5)), "name": "old"}))
            marks = {u: {0} for u in uuids if r.random() < .3}

            def store(s, *a, **k):
                got, fault = store_of(s, *a, **k)
                return (dict(got, seams=seams) if got is not None else got), fault
            if r.random() < .5:
                self.tails[sid] = [{k: v for k, v in x.items() if k != "uuid" or "_echo_text" in x or r.random() < .7} for x in self.tail(r, sid, t)]
                if r.random() < .5:                          # an agent just called, in a message with no name yet
                    self.tails[sid].append({"session_id": sid, "t": t + 5, "fsid": sid, "parentUuid": None, "type": "assistant", "message": {"role": "assistant", "model": "m1", "stop_reason": None,
                                            "content": [{"type": "tool_use", "id": "live1", "name": "Agent", "input": {"description": "look"}}]}})
            # the cycle's names, which another thread may have changed on the disk since; or none, and the files' count
            names = r.choice((None, {**km._names_snapshot(), fm.SIDS[1]: ["renamed", "/w", "#123456"], "web-0": ["api", "/w", "#654321"]}))
            with mock.patch.object(jd, "load_goals_shared_or_fault", store), mock.patch.object(km, "_thread_reg", lambda s: dict(real(s), **({"forkedFrom": fork} if fork else {}))), \
                    mock.patch.object(km, "_msg_summaries", lambda: {"m%d" % i: "about %d" % i for i in range(0, 27, 2)}), mock.patch.object(km.nar, "narration_marks", lambda *_: marks), \
                    mock.patch.object(km, "_turn_open", lambda s, turns, tm=None, anchor="": bool((bool(tm) + len(anchor) + len(uuids)) % 2 and not any(t.get("echoTurn") for t in turns))), \
                    mock.patch.object(km._live_scope, "names", names, create=True):
                for i, span in enumerate([(0, len(turns))] + [(lo, r.randrange(lo, len(turns)) + 1) for lo in (r.randrange(len(turns)) for _ in range(3))]):
                    if i:
                        self.more_mail(r)
                    (mine, had), (theirs, has) = self.both(sid, span)
                    self.assertIsNotNone(theirs, dict(self.sh.reasons))
                    self.assertEqual(said(mine), said(theirs), (sid, span, km._page_first_difference(mine["events"], theirs["events"])))
                    self.assertEqual([mine[k] for k in ("type", "id", "lo", "hi", "n")], [theirs[k] for k in ("type", "id", "lo", "hi", "n")])
                    for k in had:                            # what a kept page is looked at again for; the turns past its end are none of it
                        self.assertLessEqual({json.dumps(x, default=str) for x in has[k]}, {json.dumps(x, default=str) for x in had[k]})
                    links = lambda evs: {(km._PATH_LINK_CACHE.get((sid, e["uuid"])) or (0, 0))[1] for e in evs if e["kind"] in ("user", "assistant")}      # noqa: E731
                    self.assertEqual(links(mine["events"]), links(theirs["events"]))
                    seen["pages"] += 1; seen["notes of agents"] += len(has["agents"]); seen["notes of outputs"] += len(has["outs"])
                    for e in theirs["events"]:
                        self.assertNotIn("_texts", e); self.assertNotIn("_past", e)
                        seen["%s %s" % (e["kind"], e.get("direction") or "")] += 1; seen["named by a digest"] += str(e["uuid"]).startswith("ev:")
                        seen.update(k for k in e if e[k])
                        seen["a caption, arrived"] += e.get("direction") == "in" and bool(e.get("summary")); seen["a caption, sent"] += e.get("direction") == "out" and bool(e.get("summary"))
                        seen["a color, arrived"] += e.get("direction") == "in" and bool(e.get("color")); seen["a color, sent"] += e.get("direction") == "out" and bool(e.get("color"))
        self.chats(17, 45, each)
        self.assertEqual({k: v for k, v in self.sh.reasons.items() if "unpaged" in k}, {})
        self.assertGreater(seen["pages"], 500)
        for k in ("pathLinks", "pathPreviewWhy", "spacePaths", "pathPins", "taskOutputs", "qid", "qids", "agentSteps", "agentId", "agentAsync", "narration", "running", "turn", "tlId", "key", "mids", "receipt",
                  "images", "skillMd", "askAnswer", "diffRows", "undelivered", "interruptCause", "interruptSettle", "branch ", "compact ", "teammate ", "notes of agents", "notes of outputs",
                  "agentRunning", "named by a digest", "a caption, arrived", "a caption, sent", "a color, arrived", "a color, sent"):
            with self.subTest(k):
                self.assertGreater(seen[k], 9)
        self.assertGreater(seen["orphaned"], 2)

    def waits(self):
        """Every question a thread waits for from here on, with its answer."""
        all_, real = [], rsh._Wait

        class Noted(real):
            def __init__(self):
                super().__init__(); all_.append(self)
        q = mock.patch.object(rsh, "_Wait", Noted); q.start(); self.addCleanup(q.stop)
        return all_

    def asked(self, word, **k):
        """One session with a page's worth of turns, held by the process, under this word; what makes a page of it through the kernel's own road."""
        r = random.Random(5); sid = fm.SIDS[0]; (jd.STATE / "states").mkdir(exist_ok=True)
        for q in (mock.patch.dict(os.environ, {"ROMP_READ_BIN": str(REAL)}), mock.patch.object(km, "_live_map", lambda: self.live), *(mock.patch.object(rsh, n, v) for n, v in k.items())):
            q.start(); self.addCleanup(q.stop)
        self.mail(r); self.session(r, sid); self.word(word)
        self.assertTrue(self.sh.enabled(), self.sh.why)
        self.sh.holds = frozenset((sid,))                    # the first question has it read
        sess = {"sid": sid, "path": str(self.tpath[sid]), "name": "web"}
        n = len(km._parse(sess["path"], sid, NOW)["turns"])

        def page(warm=True, lo=0):
            km._PAGE_CACHE.clear(); km._PAGE_DEPS.clear()
            return km._chat_history_page(sid, lo, n, NOW, sess=sess, live_map=self.live, warm=warm)
        return page, lambda: {k[5:]: v for k, v in self.sh.n.items() if k.startswith("chat ")}

    def letters(self, r, sid, odd=()):
        """A chat that sent and got many letters, each of its own words, and the log of what came of each, in any order."""
        rows, recs = [], []
        for i in range(60):
            mine, body, t = i % 2, "letter number %d" % i, T0 + 100 + i
            rows.append([{"ev": "sent", "id": "w%d" % i, "from": "api", "from_id": sid if mine else fm.SIDS[1], "to_id": fm.SIDS[1] if mine else sid, "body": body, "t": t}])
            rows[-1] += [{"ev": r.choice(("exec", "exec", "unexec", "relayed", "bounced", "recall")), "id": "w%d" % i, "t": t + k, "why": r.choice(("", "no\ttab\x01\x02 " + "é" * 210))} for k in range(r.randrange(6))]
            if r.random() < .2:
                rows[-1].append(dict(rows[-1][0], t=t + 9, body=r.choice((body, "other words")))); 
            if r.random() < .2:
                rows[-1].insert(0, rows[-1].pop())           # an outcome in the log before its letter, or the letter's second row first
            u = {"uuid": "w%d" % i, "parentUuid": "w%d" % (i - 1) if i else "a1", "timestamp": fm.iso(t)}
            recs.append(dict(u, type="assistant", message={"id": "w%d" % i, "role": "assistant", "model": "m1", "stop_reason": "tool_use", "content": [
                {"type": "tool_use", "id": "wt%d" % i, "name": "send_message", "input": {"to": "api", "body": body}}]}) if mine else dict(u, type="user", message={"role": "user", "content": "x\n" + cf.ID % ("w%d" % i)}))
        rows += [[x] for x in odd]; log = []
        while rows:                                          # each letter's rows in their order, the letters' among each other in any
            one = r.choice(rows); log.append(one.pop(0)); rows = [x for x in rows if x]
        (jd.STATE / "timeline").mkdir(exist_ok=True); (jd.STATE / "timeline" / "messages.jsonl").write_text("".join(json.dumps(x) + "\n" for x in log))
        with open(self.tpath[sid], "a") as f:
            f.write("".join(json.dumps(x) + "\n" for x in recs))
        return len(km._parse(str(self.tpath[sid]), sid, NOW)["turns"])

    def test_a_call_runs_beside_a_turn_of_lost_messages(self):
        """Whether the turn is open is asked of the turns the CLI ran, without the one a lost message makes between two of them."""
        page, n = self.asked("serve chat"); sid = fm.SIDS[0]; asked = []
        recs = [("user", "first", T0 + 100, None), ("assistant", [{"type": "text", "text": "done"}], T0 + 110, "end_turn"), ("user", "second", T0 + 9000, None),
                ("assistant", [{"type": "tool_use", "id": "run1", "name": "Bash", "input": {"command": "make"}}], T0 + 9010, "tool_use")]
        self.tpath[sid].write_text("".join(json.dumps({"type": k, "uuid": "e%d" % i, "parentUuid": "e%d" % (i - 1) if i else None, "timestamp": fm.iso(t), "promptSource": "typed",
                                                       "message": {"role": k, "id": "e%d" % i, "model": "m1", "content": c, "stop_reason": stop}}) + "\n" for i, (k, c, t, stop) in enumerate(recs)))
        lost = {"uuid": "old", "session_id": sid, "t": T0 + 4000, "fsid": sid, "parentUuid": None, "type": "user", "author": "human", "_echo_text": "lost", "dropped": True,
                "message": {"role": "user", "content": [{"type": "text", "text": "lost"}]}}

        def is_open(s, turns, *a, **k):
            asked.append([bool(t.get("echoTurn")) for t in turns]); return True
        with mock.patch.object(km._UNOWNED, "live_atoms", lambda s: [lost], create=True), mock.patch.object(km._UNOWNED, "prune_live", lambda *a, **k: None, create=True), \
                mock.patch.object(km, "_turn_open", is_open):
            (mine, _), (theirs, _) = self.both(sid, (0, 3))
        self.assertEqual(said(mine), said(theirs)); self.assertEqual(mine["n"], 3, "the lost message's turn is one of them")
        self.assertEqual(asked, [[False, False]] * 2); self.assertEqual([e["running"] for e in theirs["events"] if e["kind"] == "tool"], [True])

    def test_what_came_of_each_letter(self):
        page, n = self.asked("serve chat"); r = random.Random(3); seen = collections.Counter(); sid = fm.SIDS[0]; body = self.tpath[sid].read_text()
        for _ in range(8):
            self.tpath[sid].write_text(body); (mine, _), (theirs, _) = self.both(sid, (0, self.letters(r, sid)))
            self.assertIsNotNone(theirs, dict(self.sh.reasons)); self.assertEqual(said(mine), said(theirs))
            seen.update(k for e in theirs["events"] for k in (e.get("receipt") or {})); seen.update("%s %s" % (e["kind"], e.get("direction")) for e in theirs["events"])
        for k in ("read", "relayed", "bounced", "recalled", "why", "postal-service in", "postal-service out"):
            self.assertGreater(seen[k], 20, seen)

    def test_a_letter_it_cannot_read_as_python_does_is_refused_where_it_is_shown(self):
        page, n = self.asked("serve chat"); r = random.Random(4)
        for odd, why in (({"ev": "bounced", "id": "w4", "t": T0, "why": ["a", "list"]}, "what came of a letter"), ({"ev": "exec", "id": "w4", "t": True}, "what came of a letter"),
                         ({"ev": "sent", "id": "w4", "t": True, "body": "b", "to_id": fm.SIDS[0]}, "a letter whose time is no time")):
            self.tpath[fm.SIDS[0]].write_text(self.tpath[fm.SIDS[1]].read_text()); turns = self.letters(r, fm.SIDS[0], [odd])
            if odd["ev"] == "sent":
                log = jd.STATE / "timeline" / "messages.jsonl"; log.write_text("".join(x for x in log.read_text().splitlines(True) if '"id": "w4"' not in x or "true" in x))
            (_, _), (theirs, _) = self.both(fm.SIDS[0], (0, turns))
            self.assertIsNone(theirs); self.assertEqual([k for k in self.sh.reasons if why in k][:1] != [], True, dict(self.sh.reasons))
            (mine, _), (theirs, _) = self.both(fm.SIDS[2], (0, len(km._parse(str(self.tpath[fm.SIDS[2]]), fm.SIDS[2], NOW)["turns"])))
            self.assertEqual(said(mine), said(theirs), "another chat's pages are made"); self.sh.reasons.clear()

    def test_a_page_nobody_waits_for_is_compared_once_a_minute(self):
        page, n = self.asked("serve")
        want = page(warm=False)
        self.assertEqual(n(), {}, "a reader's page is Python's, and not held up")
        self.sh.distrust = True; page(); self.assertEqual(n(), {}, "nor is one compared where the feed has found a difference"); self.sh.distrust = False
        self.assertEqual(json.dumps(page()), json.dumps(want)); self.assertEqual(n(), {"page same": 1}, self.sh.report())
        self.assertIsNone(km._chat_dep_scope.deps, "a build later on this thread notes nothing into the page's")
        page(); self.assertEqual(n(), {"page same": 1})
        self.sh.chatted[1] -= 61
        page(); self.assertEqual(n(), {"page same": 2})
        self.word("on"); self.sh.look(); self.sh.holds = frozenset(fm.SIDS); page()
        self.assertEqual(n(), {"page same": 2}, "only beside what is served")

    def test_with_its_word_it_makes_them_and_one_in_ten_is_compared(self):
        page, n = self.asked("serve timeline chat")
        page(warm=False); self.assertEqual(n(), {}, "none is shown before one was compared")
        first = page()
        self.assertEqual(n(), {"page same": 1}, self.sh.report())
        for i in range(12):
            self.assertEqual(json.dumps(page(), sort_keys=True), json.dumps(first, sort_keys=True))
        self.assertEqual(n(), {"page same": 2, "page made": 11})
        size = next(iter(km._PAGE_CACHE.values()))[1]
        self.assertTrue(.5 < size / len(json.dumps(first)) < 1.5, "its size is known, near enough, without writing it out again")
        for _ in range(15):
            page(warm=False)
        self.assertEqual(n(), {"page same": 2, "page made": 26}, "a reader's is not held up by a comparison")
        self.assertTrue(self.sh.draws and self.sh.chats)
        for w in ("serve chat chat", "on chat", "serve chats"):
            self.word(w); self.sh.look(); self.assertFalse(self.sh.chats, w)

    def test_a_difference_ends_it_and_what_moved_is_none(self):
        page, n = self.asked("serve chat", CHAT_EVERY=0)
        real, want = self.sh.chat_page, page()
        self.assertEqual(n(), {"page same": 1})
        page(warm=False, lo=1); page(warm=False, lo=1); self.assertEqual(n()["page made"], 2)
        kept = dict(km._PAGE_CACHE); self.assertTrue(kept)
        put = lambda: km._PAGE_CACHE.update({("another", *k[1:]): v for k, v in kept.items()})      # noqa: E731
        n_ = n; n = lambda: {k: v for k, v in n_().items() if k != "page made"}      # noqa: E731

        def other(*a, **k):
            rows, size = real(*a, **k); rows[1]["secret words"] = 1; return rows, size
        build, made = km.build_session, []

        def moves(*a, **k):                                  # each page Python makes is another
            m = build(*a, **k)
            if not k.get("drawn"):
                made.append(1); m["events"][0]["moved"] = len(made)
            return m
        with mock.patch.object(self.sh, "chat_page", other):
            with mock.patch.object(km, "build_session", moves):
                page()
            self.assertEqual((n(), self.sh.chats), ({"page same": 1, "page raced": 1}, True))
            made_before, look = km._chat_history_page, km.build_session

            def among(*a, **k):                              # a page made there lies in the cache as the difference is found
                if k.get("drawn") == "only":
                    put()
                return look(*a, **k)
            with mock.patch.object(km, "build_session", among):
                self.assertEqual(json.dumps(page()), json.dumps(want), "Python's is shown")
        self.assertEqual([k for k in km._PAGE_CACHE if k[0] == "another"], [], "what was made there is let go")
        self.assertEqual(km._PAGE_STATS["bytes"], sum(v[1] for v in km._PAGE_CACHE.values()))
        self.assertEqual((n(), self.sh.chats), ({"page same": 1, "page raced": 1, "page diff": 1}, False))
        self.assertIn("a difference was found", self.sh.why)
        self.sh.unpaged("late", late=True); self.sh.chat_rest[0] = self.sh.chatted[1] = -1e9      # an answer another thread gave up on
        before = n(); page(); page(warm=False)
        self.assertEqual(n(), before, "nothing is asked until the setting is written again")
        line = json.loads((jd.STATE / rsh.LOG).read_text().splitlines()[-1])
        self.assertRegex(line["why"], r"^chat page: row 1 of \d+, \w+: secret words there alone$")
        self.word("serve chat"); self.sh.look(); self.assertTrue(self.sh.chats); self.assertFalse(self.sh.chat_right)
        for i in range(rsh.RACED_MOST):
            self.sh.chat_paged("raced"); self.assertEqual(self.sh.chats, i < rsh.RACED_MOST - 1)

    def test_a_page_made_there_while_a_difference_is_found_is_not_kept(self):
        page, n = self.asked("serve chat"); page(); real = self.sh.chat_page

        def found(*a, **k):
            got = real(*a, **k); self.sh.chat_paged("diff"); return got
        with mock.patch.object(self.sh, "chat_page", found):
            page(warm=False)
        self.assertEqual((n()["page made"], km._PAGE_CACHE, km._PAGE_DEPS), (1, {}, {}))

    def test_a_link_pending_on_a_compared_page_stays_pending(self):
        page, n = self.asked("serve"); sid = fm.SIDS[0]
        with open(self.tpath[sid], "a") as f:
            f.write(json.dumps({"type": "user", "uuid": "late1", "parentUuid": None, "timestamp": fm.iso(NOW - 9), "message": {"role": "user", "content": "see src/later.py"}, "promptSource": "typed"}) + "\n")
        page(warm=False); km._PATH_LINK_CACHE.clear(); build = km.build_session

        def appears(*a, **k):
            if k.get("drawn") == "only":
                (self.dir / "src" / "later.py").write_text("x")
            return build(*a, **k)
        sess = {"sid": sid, "path": str(self.tpath[sid]), "name": "web"}; n_turns = len(km._parse(sess["path"], sid, NOW)["turns"])
        with mock.patch.object(km, "build_session", appears):
            ask = lambda **k: km._chat_history_page(sid, 0, n_turns, NOW, sess=sess, live_map=self.live, **k)      # noqa: E731
            km._PAGE_CACHE.clear(); first = ask(warm=True)
        link = lambda evs: [e.get("pathLinks") for e in evs if e.get("uuid") == "late1"]      # noqa: E731
        self.assertEqual(link(first), [{}]); self.assertTrue((self.dir / "src" / "later.py").exists(), "the page was compared")
        self.assertEqual(link(ask(warm=False)), [{"src/later.py": "src/later.py"}], "and is made again once the file is there")

    def test_late_or_refused_or_broken_it_is_pythons(self):
        page, n = self.asked("serve chat")
        waits = self.waits(); want, stamp, once = page(), km._stamp_agents, []

        def breaks(*a, **k):
            once.append(1)
            if len(once) == 1:
                raise KeyError("x")
            return stamp(*a, **k)
        for what, patch in (("late", mock.patch.object(rsh, "DRAW_S", 0.0)), ("dressing: KeyError", mock.patch.object(km, "_stamp_agents", breaks)),
                            ("a tree of another kind", mock.patch.object(self.sh, "tree", lambda *a: "a tree of another kind")), ("unsent: ValueError", mock.patch.object(self.sh, "tree", mock.Mock(side_effect=ValueError)))):
            before = n().get("unpaged", 0)
            with patch:
                self.assertEqual(json.dumps(page(warm=False)), json.dumps(want), what)
            self.assertEqual((n().get("unpaged", 0) - before, self.sh.reasons["chat unpaged: " + what]), (1, 1), self.sh.report())
            self.assertEqual(self.sh.chat_page_due(fm.SIDS[0], False), "" if what == "late" else "draw", what)
            self.sh.chat_rest[0] = -9.0
        for rest in (5, 10, 20, 40, 80, 160, 320, 600, 600):
            self.sh.unpaged("late", late=True); self.assertAlmostEqual(self.sh.chat_rest[0] - time.monotonic(), rest, delta=1)
        self.sh.chat_rest[0] = -9.0
        self.assertTrue(until(lambda: self.sh.q.empty() and not self.sh.busy))
        with mock.patch.object(rsh, "outline", lambda ps: ["of another tree"]):
            km._parse(str(self.tpath[fm.SIDS[0]]), fm.SIDS[0], NOW).pop("_digest")
            self.sh.warm.add(fm.SIDS[0]); rows = self.sh.report()["chatMs"]
            self.assertEqual(json.dumps(page(warm=False)), json.dumps(want)); self.assertEqual(self.sh.reasons["chat unpaged: the tree differs"], 1)
            self.assertEqual((waits[-1].answer["entry"], waits[-1].answer.get("head")), ("refused", None), "no row was made for it")
            self.assertNotIn(fm.SIDS[0], self.sh.warm, "nor is its part of the feed served")
            for rest in (120, 240, 480, 960, 1920, 3600, 3600):
                self.assertAlmostEqual(self.sh.chat_unfit[fm.SIDS[0]][0] - time.monotonic(), rest, delta=1)
                self.assertEqual((self.sh.chat_page_due(fm.SIDS[0], False), self.sh.chat_page_due(fm.SIDS[0], True)), ("", ""), "it alone is left alone")
                self.sh.unpaged("again", sid=fm.SIDS[0])
            self.sh.chat_unfit[fm.SIDS[0]] = (-9.0, 3)
        km._parse(str(self.tpath[fm.SIDS[0]]), fm.SIDS[0], NOW).pop("_digest")
        page(warm=False); self.assertEqual(n()["page made"], 1); self.assertEqual((self.sh.chat_rest[1], self.sh.chat_unfit), (0, {}), "answered in time again")
        self.sh.busy, self.sh.busy_since = True, time.monotonic()
        self.assertEqual(self.sh.chat_page_due(fm.SIDS[0], False), "draw", "something short is under way")
        self.sh.busy_since -= 1; self.assertEqual(self.sh.chat_page_due(fm.SIDS[0], False), "", "something long")
        self.sh.busy = False
        # behind a question that takes long its own never has its turn: it is not waited for, nor asked once nobody waits
        held, real = threading.Event(), self.sh.q
        with mock.patch.object(type(self.sh), "busy", property(lambda s: False, lambda s, v: None), create=True):
            stop = rsh._Wait(); wait = stop.begun.set; stop.begun = mock.Mock(set=lambda: (wait(), held.wait(20)))
            real.put_nowait((0, "", None, "{}", stop)); t = time.monotonic(); asked = self.sh.n["answered"]
            self.assertEqual(json.dumps(page(warm=False)), json.dumps(want)); self.assertLess(time.monotonic() - t, 1.5)
            self.assertEqual(self.sh.reasons["chat unpaged: busy"], 1); held.set()
        self.assertTrue(until(lambda: real.empty() and waits[-1].begun.is_set() and not self.sh.busy)); time.sleep(.1)
        self.assertEqual((waits[-1].gone, waits[-1].done.is_set(), waits[-1].answer), (True, False, None), "the question nobody waits for is not put"); self.assertEqual(self.sh.chat_page_due(fm.SIDS[0], False), "draw", "and no rest for it")
        self.sh.holds = frozenset()
        self.assertEqual(self.sh.chat_page_due(fm.SIDS[0], True), "", "nor of a session it would have to read first")

    def test_a_quiet_kernel_takes_a_page_at_random_and_compares_it(self):
        """The pages made anyway come after a restart and hardly ever later: without this a day of comparing holds one."""
        page, n = self.asked("serve", CHAT_S=60.0); sid = fm.SIDS[0]
        self.tpath[sid].write_text("".join(json.dumps({"type": k, "uuid": "p%d" % i, "parentUuid": "p%d" % (i - 1) if i else None, "timestamp": fm.iso(T0 + 60 * i), "promptSource": "typed", "message": {
            "role": k, "id": "p%d" % i, "model": "m1", "content": [{"type": "text", "text": "words %d" % i}], "stop_reason": "end_turn"}}) + "\n" for i, k in enumerate(("user", "assistant") * 12)))
        turns = km._parse(str(self.tpath[sid]), sid, NOW)["turns"]; spans = []; build = km.build_session
        row = {"sid": sid, "path": str(self.tpath[sid]), "name": "web"}; self.assertGreater(len(turns), 3)

        def noted(*a, **k):
            spans.append((a[0], k["page"], k.get("drawn", ""))); return build(*a, **k)
        for q in (mock.patch.object(km, "_sessions", lambda *a: [row, {"sid": fm.SIDS[1], "path": str(self.tpath[fm.SIDS[1]]), "name": "api"}]), mock.patch.object(km, "build_session", noted),
                  mock.patch.object(km, "PAGE_TURNS", 2), mock.patch.dict(km._RENDER_FLOOR, {sid: len(turns) - 1, fm.SIDS[1]: 3}), mock.patch.dict(km._PAGE_CACHE, clear=True)):
            q.start(); self.addCleanup(q.stop)
        take = lambda: (spans.clear(), setattr(self.sh, "holds", frozenset((sid,))), km._page_sample(NOW, self.live))      # noqa: E731
        seen = set()
        for i in range(12):
            self.sh.chatted[1] = -1e9; take(); self.assertEqual([x[2] for x in spans], ["", "only"]); self.assertEqual(spans[0][:2], spans[1][:2]); seen.add(spans[0][1]); self.assertEqual(spans[0][0], sid, "of a chat that is held")
        self.assertEqual(n(), {"page same": 12, "page sampled": 12}, self.sh.report()); self.assertTrue(all(lo % 2 == 0 and lo < hi <= len(turns) - 1 for lo, hi in seen), seen); self.assertGreater(len(seen), 1)
        self.assertEqual((km._PAGE_CACHE, km._page_dep_scope.rec, km._chat_dep_scope.deps), ({}, None, None), "nothing is kept")
        take(); self.assertEqual(spans, [], "not twice in a minute"); self.sh.chatted[1] = -1e9
        for what, patch in (("a page of too many records", mock.patch.object(km, "PAGE_SAMPLE_ATOMS", 0)), ("enough were the same", mock.patch.object(km, "PAGE_SAMPLES", 12)),
                            ("they are shown already", mock.patch.object(self.sh, "chats", True)), ("nothing lies below the floor", mock.patch.dict(km._RENDER_FLOOR, {sid: 0}))):
            with patch:
                take(); self.assertEqual(spans, [], what)
        take(); self.assertEqual(len(spans), 2)
        self.word("on"); self.sh.look(); self.sh.chatted[1] = -1e9; take(); self.assertEqual(spans, [], "only beside what is served")

    def test_what_a_verdict_settles(self):
        page, n = self.asked("serve chat"); sh, sid = self.sh, fm.SIDS[0]; due = lambda warm=False: sh.chat_page_due(sid, warm)      # noqa: E731
        sh.chat_paged("raced"); self.assertEqual((sh.chat_right, due(), due(True)), (False, "", "check"), "what moved is no proof")
        sh.chat_paged("unheld"); self.assertEqual((sh.chat_right, due()), (False, ""))
        sh.chat_paged("same"); self.assertEqual((sh.chat_right, sh.chat_raced, due(), due(True)), (True, 0, "draw", "draw"))
        for _ in range(rsh.CHAT_EVERY):
            sh.chat_paged("made")
        self.assertEqual((due(), due(True)), ("draw", "check")); sh.chat_paged("raced"); self.assertEqual(due(True), "draw", "the count begins again")
        for _ in range(rsh.RACED_MOST - 2):
            sh.chat_paged("raced")
        sh.chat_paged("same"); sh.chat_paged("raced"); self.assertEqual((sh.chat_raced, sh.chats), (1, True), "in a row, they were not")

    def test_a_comparison_that_breaks_or_takes_long_costs_no_one_the_page(self):
        page, n = self.asked("serve"); want, build = page(warm=False), km.build_session; seen = []

        def breaks(*a, **k):
            if k.get("drawn") == "only":
                seen.append(len(km._PAGE_CACHE)); raise RuntimeError("x")
            return build(*a, **k)
        with mock.patch.object(km, "build_session", breaks):
            self.assertEqual(json.dumps(page()), json.dumps(want))
        self.assertEqual((n(), seen, len(km._PAGE_CACHE), len(km._PAGE_DEPS)), ({"page unheld": 1}, [1], 1, 1), "it is kept before it is compared")
        self.assertIsNone(km._chat_dep_scope.deps); self.assertIsNone(km._page_dep_scope.rec)

    def test_a_difference_where_none_was_made_there_lets_go_of_nothing(self):
        page, n = self.asked("serve"); page(warm=False); kept = dict(km._PAGE_CACHE); self.sh.chat_paged("diff"); self.assertEqual(km._PAGE_CACHE, kept)
        km._WARM_RENDERED[("a", 0, 1)] = km._PAGE_WARMED["b"] = km._PAGE_DEPS["c"] = 1; self.sh.n["chat page made"] += 1
        self.sh.chat_paged("diff"); self.assertEqual((km._PAGE_CACHE, km._PAGE_DEPS, km._PAGE_WARMED, km._WARM_RENDERED, km._PAGE_STATS["pages"], km._PAGE_STATS["bytes"]), ({}, {}, {}, {}, 0, 0))

    def test_no_page_is_kept_that_was_under_way_as_a_difference_was_found_and_the_word_written_again(self):
        page, n = self.asked("serve chat"); page(); real = self.sh.chat_page

        def found(*a, **k):
            got = real(*a, **k); self.sh.chat_paged("diff"); self.word("serve chat"); self.sh.look(); return got
        with mock.patch.object(self.sh, "chat_page", found):
            page(warm=False)
        self.assertEqual((self.sh.chats, self.sh.chat_right, km._PAGE_CACHE), (True, False, {}))

    def test_no_answer_is_a_late_one_and_a_raced_one_is_not(self):
        page, n = self.asked("serve chat"); page(); sh, sid = self.sh, fm.SIDS[0]
        for answer, rests, alone in ((None, True, False), ({"entry": "raced"}, False, False), ({"entry": "refused", "why": "no such thing"}, False, True)):
            def put(item, answer=answer):
                item[4].answer = answer; item[4].begun.set(); item[4].done.set()
            with mock.patch.object(sh.q, "put_nowait", put):
                page(warm=False)
            self.assertEqual((sh.chat_rest[0] > 0, sid in sh.chat_unfit), (rests, alone), answer); sh.chat_afresh(); sh.chat_right = True

    def test_while_a_question_is_under_way_it_is_known_since_when(self):
        self.asked("serve"); sh = self.sh; self.assertTrue(until(lambda: sh.q.empty() and not sh.busy)); held, real = threading.Event(), sh.take_made
        with mock.patch.object(sh, "take_made", lambda *a: held.wait(20)):
            t = time.monotonic(); sh.q.put_nowait((1, "", None, json.dumps({"id": 1}), rsh._Made("rows", "")))
            self.assertTrue(until(lambda: sh.busy)); self.assertTrue(t <= sh.busy_since <= time.monotonic()); held.set()
        self.assertTrue(until(lambda: not sh.busy))

    def test_a_pages_rows_are_not_asked_about_as_well(self):
        page, n = self.asked("serve", ROWS_S=-1.0); asked = []
        with mock.patch.object(self.sh, "rows", lambda *a: asked.append(1)):
            page(); self.assertEqual(asked, []); km.build_session(fm.SIDS[0], NOW, self.live); self.assertEqual(asked, [1], "a tab's are")


if __name__ == "__main__":
    unittest.main()

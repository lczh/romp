#!/usr/bin/env python3
"""A page of older chat turns as the Rust side makes it and the kernel dresses it (build_session's `drawn`) against the page Python makes, every
field: over the random sessions of test_rust_chat_finish.py with agents' files, task outputs, file links, captions and queue ids added."""
import collections
import json
import os
import random
import re
import tempfile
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
        ids = lambda sid, u, texts, t=None: ["q:%s:%d:%d:%s" % (u, i, len(x), t) if len(x) % 3 else None for i, x in enumerate(texts)]      # noqa: E731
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
                self.tails[sid] = self.tail(r, sid, t)
            with mock.patch.object(jd, "load_goals_shared_or_fault", store), mock.patch.object(km, "_thread_reg", lambda s: dict(real(s), **({"forkedFrom": fork} if fork else {}))), \
                    mock.patch.object(km, "_msg_summaries", lambda: {"m%d" % i: "about %d" % i for i in range(0, 27, 2)}), mock.patch.object(km.nar, "narration_marks", lambda *_: marks), \
                    mock.patch.object(km, "_turn_open", lambda *a, **k: bool(len(uuids) % 2)):
                for i, span in enumerate([(0, len(turns))] + [(lo, r.randrange(lo, len(turns)) + 1) for lo in (r.randrange(len(turns)) for _ in range(3))]):
                    if i:
                        self.more_mail(r)
                    (mine, had), (theirs, has) = self.both(sid, span)
                    self.assertIsNotNone(theirs, self.sh.report())
                    self.assertEqual(said(mine), said(theirs), (sid, span, km._page_first_difference(mine["events"], theirs["events"])))
                    self.assertEqual([mine[k] for k in ("type", "id", "lo", "hi", "n")], [theirs[k] for k in ("type", "id", "lo", "hi", "n")])
                    for k in had:                            # what a kept page is looked at again for; the turns past its end are none of it
                        self.assertLessEqual({json.dumps(x, default=str) for x in has[k]}, {json.dumps(x, default=str) for x in had[k]})
                    links = lambda evs: {(km._PATH_LINK_CACHE.get((sid, e["uuid"])) or (0, 0))[1] for e in evs if e["kind"] in ("user", "assistant")}      # noqa: E731
                    self.assertEqual(links(mine["events"]), links(theirs["events"]))
                    seen["pages"] += 1; seen["notes of agents"] += len(has["agents"]); seen["notes of outputs"] += len(has["outs"])
                    for e in theirs["events"]:
                        self.assertNotIn("_texts", e); self.assertNotIn("_past", e)
                        seen["%s %s" % (e["kind"], e.get("direction") or "")] += 1
                        seen.update(k for k in e if e[k])
                        seen["a caption, arrived"] += e.get("direction") == "in" and bool(e.get("summary")); seen["a caption, sent"] += e.get("direction") == "out" and bool(e.get("summary"))
                        seen["a color, arrived"] += e.get("direction") == "in" and bool(e.get("color")); seen["a color, sent"] += e.get("direction") == "out" and bool(e.get("color"))
        self.chats(17, 45, each)
        self.assertEqual({k: v for k, v in self.sh.reasons.items() if "unpaged" in k}, {})
        self.assertGreater(seen["pages"], 500)
        for k in ("pathLinks", "pathPreviewWhy", "spacePaths", "pathPins", "taskOutputs", "qid", "qids", "agentSteps", "agentId", "agentAsync", "narration", "running", "turn", "tlId", "key", "mids", "receipt",
                  "images", "skillMd", "askAnswer", "diffRows", "undelivered", "interruptCause", "interruptSettle", "branch ", "compact ", "teammate ", "notes of agents", "notes of outputs",
                  "a caption, arrived", "a caption, sent", "a color, arrived", "a color, sent"):
            with self.subTest(k):
                self.assertGreater(seen[k], 9)
        self.assertGreater(seen["orphaned"], 4)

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

    def test_a_page_nobody_waits_for_is_compared_once_a_minute(self):
        page, n = self.asked("serve")
        want = page(warm=False)
        self.assertEqual(n(), {}, "a reader's page is Python's, and not held up")
        self.assertEqual(json.dumps(page()), json.dumps(want)); self.assertEqual(n(), {"page same": 1}, self.sh.report())
        page(); self.assertEqual(n(), {"page same": 1})
        self.sh.chatted[1] -= 61
        page(); self.assertEqual(n(), {"page same": 2})
        self.word("on"); self.sh.look(); self.sh.holds = frozenset(fm.SIDS); page()
        self.assertEqual(n(), {"page same": 2}, "only beside what is served")

    def test_with_its_word_it_makes_them_and_one_in_ten_is_compared(self):
        page, n = self.asked("serve timeline chat")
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
            self.assertEqual(json.dumps(page()), json.dumps(want), "Python's is shown")
        self.assertEqual((n(), self.sh.chats), ({"page same": 1, "page raced": 1, "page diff": 1}, False))
        self.assertIn("a difference was found", self.sh.why)
        page(); page(warm=False)
        self.assertEqual(n()["page diff"], 1, "nothing is asked until the setting is written again")
        line = json.loads((jd.STATE / rsh.LOG).read_text().splitlines()[-1])
        self.assertRegex(line["why"], r"^chat page: row 1 of \d+, \w+: secret words there alone$")
        self.word("serve chat"); self.sh.look(); self.assertTrue(self.sh.chats)

    def test_late_or_refused_or_broken_it_is_pythons(self):
        page, n = self.asked("serve chat")
        want, stamp, once = page(), km._stamp_agents, []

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
        self.assertTrue(until(lambda: self.sh.q.empty() and not self.sh.busy))
        with mock.patch.object(rsh, "outline", lambda ps: ["of another tree"]):
            km._parse(str(self.tpath[fm.SIDS[0]]), fm.SIDS[0], NOW).pop("_digest")
            self.assertEqual(json.dumps(page(warm=False)), json.dumps(want)); self.assertEqual(self.sh.reasons["chat unpaged: the tree differs"], 1)
        km._parse(str(self.tpath[fm.SIDS[0]]), fm.SIDS[0], NOW).pop("_digest")
        page(warm=False); self.assertEqual(n()["page made"], 1); self.assertEqual(self.sh.chat_rest[1], 0, "answered in time again")
        self.sh.holds = frozenset()
        self.assertEqual(self.sh.chat_page_due(fm.SIDS[0], True), "", "nor of a session it would have to read first")


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""An open chat's status and the cards under its rows, made by romp-read too (rust/crates/romp-read/src/status.rs) and held against those the chat was
sent with (_live_status_check): over the random sessions of test_rust_row.py, with every word a live row can have, every error the API gives, starts that
failed, and what only the kernel knows, drawn at random. Nothing of the other side's is shown."""
import collections
import copy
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
tr = load_source("rust_row_for_the_status", os.path.join(os.path.dirname(os.path.realpath(__file__)), "test_rust_row.py"))
km, jd, fm, rsh, NOW, REAL, until = tr.km, tr.jd, tr.fm, tr.rsh, tr.NOW, tr.REAL, tr.until
ROUNDS = int(os.environ.get("ROMP_FUZZ_ROUNDS", "90"))
SID, OLD = fm.WEB, "0d0d0d0d-1111-4222-8333-444455556666"      # OLD: the log a session that was resumed was begun under
ERRORS = {"": "API Error: 529 overloaded", "apiTooLong": "Prompt is too long", "apiSpendLimit": "You've hit your spend limit", "apiModelLimit": "Usage limit reached: switch models to go on",
          "apiAuthErr": "Not logged in. Please run /login", "apiRefusal": "The model's safeguards flagged this message"}
STATES = ("working", "ready", "opening", "compacting", "clearing", "interrupting", "blocked", "needsInput", "retrying", "needsLogin", "awaitingBg", "closed")
LAUNCH = {"text": "no such file: claude", "at": NOW - 50}


def error(said, **rec):
    return dict(rec, type="assistant", isApiErrorMessage=True, apiErrorStatus=529, message={"role": "assistant", "model": "<synthetic>", "stop_reason": "stop_sequence", "content": [{"type": "text", "text": said}]})


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class Status(tr.Rows):
    locals().update({name: None for name in dir(tr.Rows) if name.startswith("test_")})     # the parent's own run in its file

    def setUp(self):
        super().setUp()
        self.launch, self.anchor, self.gone, self.given = {}, {}, set(), {}
        there, lanes = os.path.exists, km._sessions
        for q in (*(mock.patch.object(rsh, k, v) for k, v in (("LIVE_S", -1.0), ("BEGIN_S", 30.0), ("DRAW_S", 30.0), ("ROWS_S", 1e9))),
                  mock.patch.object(km, "_launch_error", lambda sid: self.launch.get(sid)), mock.patch.object(km, "_sessions", lambda *a, **k: [dict(s, anchor=self.anchor.get(s["sid"], s["sid"])) for s in lanes(*a, **k)]),
                  mock.patch.object(os.path, "exists", lambda p: str(p) not in self.gone and there(p)),
                  *(mock.patch.object(km, f, (lambda k: lambda *a: self.given.get(k))(k)) for k, f in (("notices", "_chat_notices"), ("retrySuppressed", "_session_retry_suppressed"), ("spendStill", "_spend_still"), ("both", "_auth_both"),
                                                                                                    ("avail", "_auth_avail_status"), ("acct", "_claude_account_label"), ("label", "_claude_login_display")))):
            q.start(); self.addCleanup(q.stop)
        for kept in (km._auto_retry_state, km._model_switch_pending):
            self.addCleanup(kept.clear)
        for cell in (km._feed_needs_input, km._feed_needs_input_count):
            self.addCleanup(cell.__setitem__, 0, cell[0])

    def facts(self, r):
        """What only the kernel or a backend knows, and the live row's words: there, not there, empty, null."""
        self.given = {"notices": r.choice((None, [], [{"itemId": "notice:x", "title": "é"}])), "retrySuppressed": r.random() < .3, "spendStill": r.random() < .3, "both": r.random() < .5,
                      "avail": {"login": True, "key": r.random() < .5, "logins": [{"name": "a"}]}, "acct": r.choice(("", "who")), "label": r.choice(("", "who · org"))}
        km._feed_needs_input[0] = r.choice((None, set(), set(fm.SIDS))); km._feed_needs_input_count[0] = r.choice((None, {}, dict.fromkeys(fm.SIDS, 3)))
        for sid in fm.SIDS:
            km._auto_retry_state.pop(sid, None); km._model_switch_pending.pop(sid, None); self.launch.pop(sid, None); self.anchor.pop(sid, None)
            if r.random() < .4:
                km._auto_retry_state[sid] = {"n": r.randrange(3), "next": r.choice((0, NOW + 30.7))}
            if r.random() < .2:
                km._model_switch_pending[sid] = {"target": "opus", "until": time.time() + 99}
            if r.random() < .5:
                self.launch[sid] = dict(LAUNCH, **r.choice(({}, {}, {"limit": True}, {"dep": True}, {"noRetry": True})))
            log = jd.STATE / "states" / (sid + ".jsonl")
            with open(log, "a") as f:
                f.write("".join(json.dumps(x) + "\n" for x in r.choice(([], [], [{"t": NOW - 3.5, "turnCut": True}], [{"t": NOW - 4, "state": "working"}], [{"t": NOW - 4, "state": "waiting"}, {"t": NOW - 3, "state": "picker"}], [{"state": "working"}, {"turnCut": {"t": 1}}]))))
            if r.random() < .3:
                self.anchor[sid] = OLD
            row = self.live[sid]; words = lambda *more: r.choice(("", None, *more))      # noqa: E731
            for k, v in (("mode", words("plan")), ("fast", words("on", "off")), ("fastReason", words("no credit")), ("subagentSpeed", words("fast")), ("auth", words("login")), ("authLive", words("key")), ("authLoginLive", r.choice((None, False, True))),
                         ("authPickUnavailable", words("no key")), ("authLogin", words("a")), ("authLabel", words("mine")), ("relaunchWaits", words("the turn")), ("modelWait", words("a turn")), ("relaunchCuts", words("one agent")), ("retryCount", r.choice((None, 0, 3))),
                         ("retryInfo", r.choice((None, {}, {"max": 10, "status": 529}))), ("backend", words("sdk", "codex")), *((k, r.choice((None, False, True, 1))) for k in ("modePending", "fastPending", "subagentStandard", "subagentStandardOffered",
                         "subagentStandardRetry", "authOwn", "authPending", "modelPending", "effortPending", "ctxOver", "spawning"))):
                if r.random() < .6:
                    row[k] = v
            if r.random() < .3:
                row["context"] = r.choice((33.25, 100))
        (jd.STATE / "states" / (OLD + ".jsonl")).write_text("".join(json.dumps({"t": NOW - r.choice((2, 2000)), "state": r.choice(("working", "idle"))}) + "\n" for _ in range(r.randrange(3))))

    def look(self, sid, view=None):
        """The chat built as a push builds it, over `view` of the sessions, and looked at: what it was sent, and what came of its status."""
        self.sh.enabled(); self.sh.holds, self.sh.live_at, self.sh.live_seen = frozenset(fm.SIDS), -1e9, {}; before = collections.Counter(self.sh.n)
        m = km.build_session(sid, NOW, self.live if view is None else view); self.assertIsNotNone(self.sh.live_note); km._live_rows_check(NOW, self.live)
        return m, {k[7:]: v - before[k] for k, v in self.sh.n.items() if k.startswith("status ") and v != before[k]}

    def log(self):
        f = jd.STATE / rsh.LOG
        return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []

    def test_random_statuses_and_cards_are_the_kernels(self):
        r, seen, came = random.Random(int(os.environ.get("ROMP_FUZZ_SEED", "7"))), collections.Counter(), collections.Counter()

        def each():
            self.scene(r); self.facts(r); km._task_seg_cache.clear(); km._BG_TOPS_CACHE.clear()      # these transcripts are written anew in place, as none is: no launch is where it was
            for sid in fm.SIDS:
                if r.random() < .3:
                    self.say(sid, 3, **error(r.choice(list(ERRORS.values())), **r.choice(({}, {}, {"rompNoRetry": True}))))
                    self.live[sid].update(r.choice(({}, {"state": "idle", "subagents": None, "bgTasks": []}, {"state": "idle", "subagents": None, "bgTasks": []})))
                elif r.random() < .2:
                    self.live[sid].update(subagents=[{"agentId": "a" + "2" * 16, "type": "Explore", "since": NOW - 70}], bgTasks=[{"toolUseId": "k7", "taskId": "b7", "desc": "serve", "type": "shell", "since": NOW - 60}])
                shut = r.random() < .08
                row = self.live.pop(sid) if shut else None
                self.gone = {str(self.tpath[sid])} if r.random() < .2 else set()
                with mock.patch.object(km, "_colormap", lambda m=r.choice(("viridis", "plasma", "odd")): m):
                    self.sh.reasons.clear(); self.sh.live_over = False; m, got = self.look(sid)        # the rows are test_rust_chat_live.py's
                # a transcript written anew in place, as no session's is, is refused now and then or read otherwise (test_rust_row.py)
                if got == {"unmade": 1} and [w for w in self.sh.reasons if w.endswith(("past what this side parsed", "the tree differs"))]:
                    got = {"refused": 1}; self.sh.status_unfit, self.sh.live_unfit = {}, {}; self.sh.warm.add(sid)
                else:
                    self.assertEqual(got, {"same": 1}, (self.log()[-1:], dict(self.sh.reasons)))
                if shut:
                    self.live[sid] = row
                st = m["status"]; came.update(got); seen["state " + st["state"]] += 1
                seen.update(k for k, v in st.items() if v not in (None, False, "", [])); seen.update("card " + e["kind"] + ("" if "status" in e or e["kind"] != "apiError" else " at the start") for e in m["events"] if e["kind"] in rsh.LIVE_CARDS)
                seen["why " + str(st.get("awaitingWhy")).split()[0]] += 1; seen["kind " + str(st.get("awaitingKind"))] += 1; seen["turnOpen apart"] += st.get("turnOpen") != (st["state"] == "working")
        self.rounds(r.randrange(999), ROUNDS, "serve", each)
        self.assertEqual(came["same"] + came["refused"], 3 * ROUNDS); self.assertLessEqual(came["refused"], ROUNDS // 20)
        if ROUNDS >= 90:
            want = [*("state " + s for s in STATES), *ERRORS, *("card " + k for k in rsh.LIVE_CARDS), "card apiError at the start", "apiLaunch", "apiNoRetry", "turnOpen", "turnOpen apart", "faded", "kind agents", "kind task", "kind peer", "kind mixed", "why delegated",
                    "awaitingPeers", "awaitingTasks", "awaitingTaskIds", "bgServiceIds", "needsYouCount", "retryNextAt", "retryTries", "modelColor", "effortTone", "ctxTone", "ctxColor", "ctx"]
            self.assertEqual([k for k in want if k and not seen[k]], [], dict(seen))

    def chat(self, **row):
        """An open chat whose turn is over, asked about with the word `serve`."""
        if not self.sh.on:
            for q in (mock.patch.object(km, "_live_map", lambda: self.live), mock.patch.dict(os.environ, {"ROMP_READ_BIN": str(REAL)}), mock.patch.object(km._UNOWNED, "live_atoms", lambda sid: self.tail_, create=True),
                      mock.patch.object(km._UNOWNED, "prune_live", lambda *a, **k: None, create=True)):
                q.start(); self.addCleanup(q.stop)
            self.word("serve"); self.assertTrue(self.sh.enabled(), self.sh.why); self.body = self.tpath[SID].read_text()
        self.tail_, self.given = [], {"notices": [], "label": "who"}; km._feed_needs_input[0], km._feed_needs_input_count[0] = {SID}, {SID: 2}; km._auto_retry_state[SID] = {"n": 1, "next": NOW + 9}
        self.sh.chat_afresh(); self.sh.told.clear(); self.tpath[SID].write_text(self.body); self.launch.clear(); km._interrupt_clicked.pop(SID, None)
        self.live[SID] = dict(self._row(), model="opus", effort="high", context=40, mode="plan", authLoginLive=False, state="idle", **row)
        return SID

    def asked_otherwise(self, change):
        """The question about the status with one thing in it changed, and nobody the wiser here."""
        real = self.sh.soon

        def soon(sid, path, ps, ask, unfit=None, what="chat unpaged"):
            def other():
                q = copy.deepcopy(ask()); change(q); return q
            return real(sid, path, ps, other if what == "status unmade" else ask, unfit, what)
        return mock.patch.object(self.sh, "soon", soon)

    def test_each_thing_the_status_is_made_of_is_seen_when_it_is_another(self):
        """One of every group changed, in the question, or on this side alone where it is the files that say it: the fields that hang on it differ, and no other."""
        st = lambda **k: lambda q: q["status"].update(k)      # noqa: E731
        row = lambda **k: lambda q: q["status"]["live"].update(k)      # noqa: E731
        agent = [{"agentId": "a" + "1" * 16, "type": "Explore", "since": NOW - 9}]; wait = "state, awaitingWhy, awaitingKind, awaitingCount, awaitingItems, awaitingTasks"
        shell = {"bgTasks": [{"toolUseId": "k1", "taskId": "b1", "desc": "make", "type": "shell", "since": NOW - 60}]}
        launch = {"launchStop": LAUNCH}
        for name, scene, change, fields in (
                ("a word of the live row", {}, row(mode=""), "mode"), ("null for false", {}, row(authLoginLive=None), "authLoginLive"), ("a key it has not", {}, lambda q: q["status"]["live"].pop("mode"), "mode"),
                ("no credit for fast", {"fast": "on"}, row(fastReason="no credit"), "fast"), ("the model", {}, row(model="haiku"), "model, modelColor, modelTone"), ("the context", {}, row(context=72.5), "ctx, ctxTone, ctxColor"),
                ("the colors", {}, st(cmap="plasma"), "modelColor, effortColor, ctxColor"), ("the clock", {}, st(now=NOW + 7200), "faded"),
                ("a clear", {}, st(clearing=True), "state, the cards, card clearing"), ("a compaction", {}, st(word=True), "state, the cards, card compacting"), ("a click on compact", {}, st(clicked=NOW - 1), "state, the cards, card compacting"),
                ("a stop", {}, lambda q: q["mem"].update(clicked=NOW), "state"), ("a login", {}, st(login=True), "state"), ("an effort to come", {}, row(effortPending=True), "effortPending, the cards, card reconnecting"),
                ("a retry", {}, row(state="retrying"), "state, the cards, card retrying"), ("a prompt", {}, row(state="permission"), "state"), ("no transcript", {"spawning": True}, st(exists=False), "state"),
                ("agents", {"subagents": agent}, row(subagents=[]), wait), ("a watch", {}, lambda q: q["mem"].update(watches=[{"id": "w1", "cmd": "true", "at": 5}]), wait),
                ("a command", shell, lambda q: q["status"]["live"].update(bgTasks=[]), wait + ", awaitingTaskIds"), ("why it did not start", launch, st(launch=dict(LAUNCH, text="another")), "card apiError"),
                ("that it is a limit", launch, st(launch=dict(LAUNCH, limit=True)), "the cards, card apiError"), ("that nothing retries it", launch, st(launch=dict(LAUNCH, noRetry=True)), "apiNoRetry"), ("the chip's own word of it", launch, row(launchStop=None), "state, apiLaunch"),
                ("whose start it was", launch, st(backend="codex"), "backend, card apiError"), ("the gate", {}, st(gate=[3, 0]), "retryNextAt, retryTries"), ("how many cards", {}, st(needs=9), "needsYouCount"), ("the login", {}, st(label="else"), "authLabel"),
                ("what goes along", {}, lambda q: q["status"]["given"].update(notices=None, needsYou=False), "needsYou, needsYouCount, notices"), ("the log it began under", {"state": "working"}, st(anchor=OLD), "turnOpen")):
            with self.subTest(name):
                self.chat(**{k: v for k, v in scene.items() if k != "state"}); self.live[SID].update(scene); self.launch.update({SID: LAUNCH} if scene is launch else {})
                (jd.STATE / "states" / (OLD + ".jsonl")).write_text(json.dumps({"t": NOW, "state": "working"}) + "\n")
                self.assertEqual(self.look(SID)[1], {"same": 1}, (self.log()[-1:], dict(self.sh.reasons)))
                with self.asked_otherwise(change):
                    self.assertEqual(self.look(SID)[1], {"diff": 1}, dict(self.sh.reasons))
                self.assertEqual(self.log()[-1]["why"], "live status: " + fields)
        also = lambda f, x: (f, (lambda real: lambda *a, **k: real(*a, **k) + [x])(getattr(km, f)))      # noqa: E731
        for name, error_, (f, here), fields in (
                ("its last word", ERRORS["apiTooLong"], ("_api_error", lambda p: None), "state, apiTooLong, the note, the cards, card apiError"), ("the kind of error", ERRORS["apiSpendLimit"], ("_api_error", lambda p, real=km._api_error: dict(real(p), spendLimit=False, tooLong=True)), "apiTooLong, apiSpendLimit"),
                ("the log of its states", "", ("_turn_end", lambda k: ("working", NOW, False)), "turnOpen"), ("services", "", also("_bg_service_ids", "k0"), "bgServiceIds")):
            with self.subTest(name):
                self.chat(); self.live[SID].update({"state": "working"} if f == "_turn_end" else {})
                if error_:
                    self.say(SID, 3, **error(error_))
                m, came = self.look(SID); self.assertEqual((came, error_ in [e.get("text") for e in m["events"]] if error_ else None), ({"same": 1}, True if error_ else None)); self.assertNotIn("apiErrorNote", [e["kind"] for e in m["events"]])
                with mock.patch.object(km, f, here):
                    self.assertEqual(self.look(SID)[1], {"diff": 1})
                self.assertEqual(sorted(self.log()[-1]["why"][13:].split(", ")), sorted(fields.split(", ")))
        self.chat(); self.tail_ = [{"uuid": "l1", "session_id": SID, "t": NOW - 5, "fsid": SID, "parentUuid": None, "type": "assistant", "message": {"role": "assistant", "model": "m", "stop_reason": "end_turn", "content": [{"type": "text", "text": "Done."}]}}]
        m, came = self.look(SID); self.assertEqual((came, m["status"]["state"]), ({"same": 1}, "working")); real = self.sh.tree

        def later(*a):                                       # the turn a live message keeps open began a second later
            q = copy.deepcopy(real(*a)); q["shown"][-1]["t"] += 1; return q
        with mock.patch.object(self.sh, "tree", later):
            self.assertEqual(self.look(SID)[1], {"diff": 1})
        self.assertEqual(self.log()[-1]["why"], "live status: sinceEpoch")

    def test_what_chance_seldom_makes(self):
        self.chat(spawning=True); self.live[SID]["since"] = NOW - 4000; self.gone = {str(self.tpath[SID])}
        m, came = self.look(SID); self.assertEqual((came, m["status"]["state"], m["status"]["faded"]), ({"same": 1}, "opening", False), "one that opens has not faded, whatever its age"); self.gone = set()
        self.chat(bgTasks=[{"taskId": "b1", "desc": "make", "type": "shell", "since": NOW - 60}]); m, came = self.look(SID)
        self.assertEqual((came, m["status"]["awaitingTasks"], m["status"]["awaitingTaskIds"]), ({"same": 1}, ["make"], []), "a task no call is known for")
        self.chat(); self.say(SID, 9, type="user", promptSource="typed", message={"role": "user", "content": "go on"}); real = km._merge_live_atoms

        def lost(*a, **k):                                   # a message that was lost stands after the open turn, as a turn of its own
            s = real(*a, **k); a = {"uuid": "echo:1", "t": NOW - 1, "type": "user", "author": "human", "message": {"role": "user", "content": [{"type": "text", "text": "x"}]}}
            return dict(s, _of=s.get("_of") or s, turns=[*s["turns"], {"id": "live-echo:1", "trigger": None, "t": NOW - 1, "end": NOW - 1, "ended": True, "atoms": [a], "echoTurn": True, "placedEchoes": ["echo:1"]}])
        with mock.patch.object(km, "_merge_live_atoms", lost):
            m, came = self.look(SID); self.assertEqual((came, m["status"]["state"], m["status"]["turnOpen"]), ({"same": 1}, "ready", True), "the chip counts it, the turn does not")
        km._compact_clicked[SID] = NOW - 181; self.chat(); self.sh.holds = frozenset(fm.SIDS); km.build_session(SID, NOW, self.live)
        self.assertEqual((SID in km._compact_clicked, self.sh.live_note[2]["status"]["status"]["clicked"]), (False, NOW - 181), "a click the build settled goes along as it was"); self.sh.live_note = None
        page = self.sh.chat_page
        for f, came in ((jd.STATE / "comments" / (SID + ".json"), {"same": 1}), (jd.STATE / "states" / (OLD + ".jsonl"), {"unmade": 1})):      # written while the rows are asked about: what the status is not made of is no matter
            self.chat(); self.anchor[SID] = OLD; f.write_text("")
            with mock.patch.object(self.sh, "chat_page", lambda *a, **k: (page(*a, **k), f.write_text("{}\n"))[0]):
                self.assertEqual(self.look(SID)[1], came, f.name)
        a, b = (rsh.status_parts(s, [], []) for s in ({"x": 1, "y": 2}, {"y": 2, "x": 1})); self.assertEqual([k for k in a if a[k] != b[k]], ["the fields' order"])

    def test_a_difference_ends_the_status_and_not_the_rows(self):
        self.chat(); self.live[SID]["mode"] = "a private word"
        with self.asked_otherwise(lambda q: q["status"]["live"].update(mode="another private word")):
            self.assertEqual(self.look(SID)[1], {"diff": 1}); text = (jd.STATE / rsh.LOG).read_text(); self.assertNotIn("private", text)
            before = self.sh.n["live same"]; self.assertEqual(self.look(SID)[1], {}, "none is asked for any more"); self.assertEqual(self.look(fm.API)[1], {}); self.assertEqual(self.sh.n["live same"] - before, 2, "the rows are")
            self.word("serve "); self.sh.look(); self.assertEqual(self.look(SID)[1], {"diff": 1}, "the setting was written again"); self.assertEqual((jd.STATE / rsh.LOG).read_text(), text, "and is written down once of a chat")
        self.assertEqual({k: v for k, v in self.log()[-1].items() if k != "t"}, {"sid": SID, "status": "diff", "why": "live status: mode"})
        self.assertEqual((self.sh.live_over, self.sh.distrust), (False, False))

    def test_what_differs_once_is_no_difference(self):
        """One build of a chat may read a fact twice, or be handed an older one than it reads: asked about again, over a build of its own, the two agree."""
        self.chat(); asked = []; other = lambda q: q["status"]["live"].update(mode="else")      # noqa: E731
        with self.asked_otherwise(lambda q: (asked.append(1), len(asked) == 1 and other(q))):
            self.assertEqual(self.look(SID)[1], {"raced": 1}); self.assertEqual(len(asked), 2)
        with self.asked_otherwise(lambda q: (asked.append(1), other(q) if len(asked) == 3 else q["status"]["live"].update(effort="low"))):
            self.assertEqual(self.look(SID)[1], {"raced": 1}, "another field the second time")
        with self.asked_otherwise(lambda q: (other(q), self.live.update({SID: dict(self.live[SID], effort="low")}))):
            self.assertEqual(self.look(SID)[1], {"diff": 1}, "the same one both times, whatever else moved")
        self.chat(); says = [True, True, False, True]         # before the build, for the card, for the chip, as it is noted; and no more after
        with mock.patch.object(km, "_clearing_now", lambda sid: bool(says and says.pop(0))):
            m, came = self.look(SID); self.assertEqual((came, m["status"]["state"], says), ({"raced": 1}, "ready", []), "this build read it twice, and not the same")
        agent = [{"agentId": "a" + "1" * 16, "type": "Explore", "since": NOW - 9}]
        for had, has in ((agent, []), ([], agent)):           # a page's own build: its view of the sessions is older than the one its waits are read from
            self.chat(); old = {k: dict(v) for k, v in self.live.items()}; old[SID]["subagents"] = had; self.live[SID]["subagents"] = has
            self.assertEqual(self.look(SID, old)[1], {"raced": 1})
        real = km._merge_live_atoms; self.chat(); self.say(SID, 9, type="user", promptSource="typed", message={"role": "user", "content": "go on"})
        km._interrupt_clicked[SID] = NOW - 2.0; self.live[SID].update(state="working", interrupting=True, snapT=NOW - 1.0); rest = dict(self.live[SID], state="idle", interrupting=False, snapT=NOW)

        def settles(p, s, *a, **k):                           # a stop that another thread, which sees more, settles as the chat is built
            got = real(p, s, *a, **k); km._interrupting(SID, got, NOW, rest); return got
        with mock.patch.object(km, "_merge_live_atoms", settles):
            old = dict(self.live); self.live[SID] = rest; self.assertEqual(self.look(SID, old)[1], {"raced": 1})
        for click in (lambda: km._interrupt_clicked.update({SID: NOW}), lambda: self.word_of.update({SID: True})):      # one that comes as the chat is built: nothing is asked
            self.chat(); self.word_of.clear()
            with mock.patch.object(km, "_merge_live_atoms", lambda p, s, *a, **k: (click(), real(p, s, *a, **k))[1]), mock.patch.object(self.sh, "soon", wraps=self.sh.soon) as soon:
                self.assertEqual(self.look(SID)[1], {"raced": 1}); self.assertEqual(soon.call_count, 1, "for the rows")
        self.assertFalse(self.sh.status_over); self.assertFalse([x for x in self.log() if "raced" in json.dumps(x)], "and it is not written down")

    def test_one_that_is_not_made_rests_its_own_chat_alone(self):
        self.chat(); sh = self.sh
        with mock.patch.object(sh, "chat_page", lambda *a, **k: None):
            self.assertEqual(self.look(SID)[1], {"same": 1}, "it is asked for where the rows were not made")
        with self.asked_otherwise(lambda q: q["status"].update(gate=[])):
            self.assertEqual(self.look(SID)[1], {"unmade": 1}); self.assertEqual(dict(sh.reasons), {"status unmade: no retry gate": 1})
            self.assertEqual((list(sh.status_unfit), sh.live_unfit, sh.chat_unfit, sh.chat_rest), ([SID], {}, {}, [-9.0, 0])); self.assertGreater(sh.status_unfit[SID][0] - time.monotonic(), 100)
            before = sh.n["live same"]; self.assertEqual(self.look(SID)[1], {}, "it rests"); self.assertEqual(sh.n["live same"] - before, 1, "and its rows do not")
        self.assertEqual(self.look(fm.API)[1], {"same": 1}, "nor another chat"); sh.status_unfit[SID] = (-9.0, 1); self.assertEqual(self.look(SID)[1], {"same": 1}); self.assertEqual(sh.status_unfit, {})
        page, late = sh.chat_page, mock.patch.object(rsh, "DRAW_S", 0.0)
        with mock.patch.object(sh, "chat_page", lambda *a, **k: (page(*a, **k), late.start())[0]):
            self.assertEqual(self.look(SID)[1], {"unmade": 1}); self.assertEqual((list(sh.status_unfit), sh.chat_rest), ([SID], [-9.0, 0]), "late: no page rests for it")
        late.stop(); self.assertTrue(until(lambda: sh.q.empty() and not sh.busy)); self.chat()

        def grows(*a, **k):
            got = page(*a, **k); self.say(SID, 2, type="user", message={"role": "user", "content": "more"}); return got
        with mock.patch.object(sh, "chat_page", grows):
            self.assertEqual(self.look(SID)[1], {"unmade": 1}); self.assertEqual((sh.reasons["status unmade: raced"], sh.status_unfit), (1, {}), "written to meanwhile: nothing rests")
        self.chat(); before = sh.n["live same"]
        with mock.patch.object(rsh, "status_parts", mock.Mock(side_effect=ValueError)):
            self.assertEqual(self.look(SID)[1], {"unheld": 1}); self.assertEqual(sh.n["live same"] - before, 1, "the rows are held together all the same")

    def test_a_build_that_is_not_looked_at_asks_nothing_of_the_backends(self):
        self.chat(); sh = self.sh; asked = []; real = sh.row_begin; self.look(SID)
        with mock.patch.object(sh, "row_begin", lambda sid: (asked.append(sid), real(sid))[1]):
            due = lambda: (setattr(sh, "holds", frozenset(fm.SIDS)), setattr(sh, "live_at", -1e9), setattr(sh, "live_note", None), sh.live_seen.clear())      # noqa: E731
            for how in (dict(page=(0, 1)), dict(path_override=str(self.tpath[SID])), dict(path_override=str(self.tpath[SID]), sidechain=True)):
                due(); km.build_session(SID, NOW, self.live, **how); self.assertEqual(asked, [], how)
            due(); km._live_rows_now(SID, NOW, self.live); self.assertEqual(asked, [], "nor one built to look again")
            for name, v in (("mode", "on"), ("live_at", 1e18), ("live_note", ()), ("status_over", True), ("live_over", True), ("holds", frozenset())):
                due()
                with mock.patch.object(sh, name, v):
                    km.build_session(SID, NOW, self.live); self.assertEqual(asked, [], name)
            due(); km.build_session(SID, NOW, self.live); self.assertEqual(asked, [SID]); self.assertIn("status", sh.live_note[2])
            due(); sh.status_over = True; km.build_session(SID, NOW, self.live); self.assertNotIn("status", sh.live_note[2], "the rows alone"); sh.status_over = False; sh.live_note = None


if __name__ == "__main__":
    unittest.main()

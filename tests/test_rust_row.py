#!/usr/bin/env python3
"""A session's row on the timeline, made by romp-read too (rust/crates/romp-read/src/row.rs): its state, what it waits for, its colors and
stretches, over random sessions with messages not yet on disk, cards that wait and were handed on, clicks not yet answered and a host that slept."""
import collections
import json
import os
import random
import sys
import tempfile
import unittest
from unittest import mock
from romp_load import load_source

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
D = os.path.dirname(os.path.realpath(__file__))
ho = load_source("rust_handover_for_the_row", os.path.join(D, "test_rust_handover.py"))
km, jd, fm, rsh, ts, NOW, REAL, until = ho.km, ho.jd, ho.fm, ho.rsh, ho.ts, ho.NOW, ho.REAL, ho.until
ROUNDS = int(os.environ.get("ROMP_FUZZ_ROUNDS", "60"))
FAR = "9f8e7d6c-1111-4222-8333-444455556666"


def slept(*naps):
    """The host's sleeps, in the kernel's memory and in its log."""
    km._downtime.clear(); (jd.STATE / "kernel-downtime.jsonl").write_text("")
    for x in naps:
        km._record_suspend(x)


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class Rows(ts.MessagesNotYetOnDisk):
    locals().update({name: None for name in dir(ts.MessagesNotYetOnDisk) if name.startswith("test_")})     # the parent's own run in its file

    def setUp(self):
        super().setUp()
        self.seen, self.word_of, self.clear_of = collections.Counter(), {}, {}
        for q in (mock.patch.object(rsh, "ROW_S", -1.0), mock.patch.object(rsh, "LANE_S", 1e12), mock.patch.object(km, "_compacting_word", lambda sid: self.word_of.get(sid)),
                  mock.patch.object(km, "_clearing_now", lambda sid: self.clear_of.get(sid, False))):
            q.start(); self.addCleanup(q.stop)
        for p in ("states", "comments", "episodes", "timeline"):
            (jd.STATE / p).mkdir(exist_ok=True)
        self.addCleanup(slept); self.addCleanup(km._compact_clicked.clear)

    def rest(self):
        self.assertTrue(until(lambda: self.sh.q.empty() and not self.sh.busy, 30), self.sh.report())

    def cards(self, r, sid, scene=None):
        """The session's cards with more beside them: waits the judges wrote down, work in others' hands, blocks and what is under them."""
        f = jd.GOALDIR / (sid + ".json"); st = json.loads(f.read_text())
        nodes, status = st["nodes"], st["status"]
        for i in range(r.randrange(7)):
            nid = "%s:x%d" % (sid, i)
            nodes[nid] = {"id": nid, "text": "more %d" % i, "t": NOW - 500 + i, "parentId": r.choice([None, None] + list(nodes)), "log": []}
            if r.random() < 0.4:
                nodes[nid]["handoff"] = {"peer": r.choice([fm.API, FAR, "peer:TESTHOST", "TESTHOST:%s" % FAR]), "msgId": "m%d" % i}
            if r.random() < 0.6:
                status[nid] = r.choice(("working", "blocked", "completed"))
        for nd in nodes.values():
            if r.random() < 0.35:
                nd.update(awaitingWhy=r.choice(("on the build", "")), awaitingAt=r.choice((None, NOW - 90, NOW - 90, NOW - 40.5)), awaitingKind=r.choice((None, "peer", "peer", "task")),
                          awaitingPeers=r.choice(([], [fm.API], [FAR, fm.API])), rolledUp=r.random() < 0.15)
            if r.random() < 0.3:
                nd.update(blocked=True); nd.setdefault("log", []).append({"kind": "block", "ev_t": r.choice((NOW - 900, NOW - 20, None))})
            if r.random() < 0.2:
                nd.update(r.choice(({"nodeComplete": True}, {"cleared": True})))
        for g in [g["id"] for x in km._parse(str(self.tpath[sid]), sid, NOW)["turns"] for g in km._segs_seam(x, {})]:
            if nodes and r.random() < 0.7:                 # whose card a piece of work is on, and so the commands it started
                st.setdefault("placements", {})[g] = r.choice(list(nodes))
        if scene == "handed on":                           # a card the person asked for, every open piece of it in another session's hands
            for nd in nodes.values():
                nd.pop("awaitingWhy", None)
            nodes[sid + ":top"] = {"id": sid + ":top", "text": "asked", "t": NOW - 99, "parentId": None, "userAsk": {"t": 1}, "log": [], "cleared": r.random() < 0.2}
            for i, peer in enumerate(r.sample([fm.API, FAR, "peer:TESTHOST", "TESTHOST:" + FAR, "TESTHOST:plain"], r.randrange(1, 4))):
                nodes["%s:h%d" % (sid, i)] = {"id": "%s:h%d" % (sid, i), "text": "given", "t": NOW - 98, "parentId": sid + ":top", "log": [], "handoff": {"peer": peer, "msgId": "h%d" % i}}
        if scene == "a command of a blocked card":
            top = sid + ":owner"
            nodes[top] = {"id": top, "text": "blocked", "t": NOW - 99, "parentId": None, "blocked": True, "log": [{"kind": "block", "ev_t": NOW - r.choice((900, 60, 59, 20))}]}
            status[top] = r.choice(("blocked", "blocked", "working"))
            for g in st.get("placements", {}):
                st["placements"][g] = top
        f.with_suffix(".tmp").write_text(json.dumps(st)); os.replace(f.with_suffix(".tmp"), f)

    def say(self, sid, ago, **rec):
        """One more record at the transcript's end."""
        last = [json.loads(x) for x in self.tpath[sid].read_text().splitlines() if '"uuid"' in x][-1]["uuid"]
        with open(self.tpath[sid], "a") as f:
            f.write(json.dumps({"uuid": "more%d" % ago, "parentUuid": last, "timestamp": km.iso(NOW - ago), **rec}) + "\n")

    def round(self, r):
        slept(*([(NOW - r.choice((5, 300)), NOW - 1)] if r.random() < 0.15 else []))
        (jd.STATE / "timeline" / "messages.jsonl").write_text("".join(json.dumps({"ev": "sent", "id": "q%d" % i, "from_id": a, "to_id": b, "t": NOW - r.randrange(200), "kind": r.choice(("question", "coordinate", "delegate"))}) + "\n"
                                                                     for i in range(r.choice((0, 3, 25))) for a, b in [r.sample([fm.WEB, fm.API, FAR], 2)]))
        for sid in fm.SIDS:
            scene = r.choice((None, None, None, "handed on", "a command of a blocked card", "a compaction over"))
            if scene == "a command of a blocked card":
                self.say(sid, 61, type="assistant", message={"role": "assistant", "model": "m", "stop_reason": "end_turn", "content": [{"type": "tool_use", "id": "k1", "name": "Bash", "input": {"command": "make", "run_in_background": True}}]})
            if scene == "a compaction over" or r.random() < 0.2:
                self.say(sid, r.choice((7, 5)), type="system", subtype="compact_boundary", content="Conversation compacted")
            self.cards(r, sid, scene)
            if scene is None and r.random() < 0.3:         # the transcript's last word is the API's refusal, and the turn is over
                self.say(sid, 4, type="assistant", isApiErrorMessage=True, message={"role": "assistant", "model": "<synthetic>", "stop_reason": "stop_sequence", "content": [{"type": "text", "text": "API Error: 529 overloaded"}]})
            t = NOW - r.choice((10, 100, 4000))
            tm = self.live[sid] = dict(self.live[sid], model=r.choice(("claude-opus-5-6", "Fable 5.2", "sonnet", "haiku-4", "odd", "")), effort=r.choice(("high", " Ultracode", "max", "", "odd")),
                                       context=r.choice((None, 0, 12, 69.9, 70, 88, 140)), modelFallback=r.choice((None, "opus")), subagents=r.choice((None, [], [{"agentId": "a" + "1" * 16, "type": "Explore", "since": t}])),
                                       state=r.choice(("idle", "idle", "working", "picker", "permission", "retrying", "compacting")), since=r.choice((t, t, None, float(t))))
            quiet = scene is not None or r.random() < 0.2                       # nothing runs and no hook spoke: what the cards say decides
            if quiet:
                tm.update(state="idle", subagents=None, bgTasks=[])
            if scene == "a command of a blocked card":
                tm["bgTasks"] = [{"toolUseId": "k1", "taskId": "b1", "desc": r.choice(("make it", "")), "type": "shell", "since": NOW - 60}]
            if scene == "a compaction over":
                tm.update(state="compacting", since=NOW - r.choice((10, 7, 6, 3)))
            elif r.random() < 0.3:
                tm.update(interrupting=r.random() < 0.5, snapT=r.choice((None, float(NOW))))
            self.word_of[sid], self.clear_of[sid] = r.choice((None, None, None, True, False)), r.random() < 0.08
            km._compact_clicked.pop(sid, None)
            if r.random() < 0.2:
                km._compact_clicked[sid] = NOW - r.choice((5.5, 179, 181))
            times = sorted(r.sample([*range(NOW - km.TL_HORIZON - 900, NOW - km.TL_HORIZON + 900), *range(NOW - 900, NOW)], r.randrange(8)), key=lambda _: r.random() if r.random() < 0.2 else _)
            (jd.STATE / "states" / (sid + ".jsonl")).write_text("".join(json.dumps(r.choice(({"t": x, "state": r.choice(("working", "idle", "permission", "picker", "compacting"))},
                {"t": x + 0.5, "state": "picker"}, {"t": x, "awaiting": r.random() < 0.7, "why": r.choice(("a job", "")), "kind": r.choice(("job", "odd")), "count": r.choice((None, 2, 0))}))) + "\n" for x in times if not quiet))
            if quiet:
                self.word_of[sid], self.clear_of[sid] = None, False; km._compact_clicked.pop(sid, None); km._interrupt_clicked.pop(sid, None)
            (jd.STATE / "comments" / (sid + ".json")).write_text(json.dumps({"threads": [{"tid": "c%d" % i, "status": r.choice((None, "open", "resolved", "promoted")), "anchorT": r.choice((None, t)),
                "createdT": t - 9, "anchorUuid": r.choice((None, "u1"))} for i in range(r.randrange(3))]}))
            (jd.STATE / "episodes" / (sid + ".jsonl")).write_text("".join(json.dumps({"head": r.choice(("h", "h", None)), "fsid": sid, "t": r.choice((t + i, None))}) + "\n" for i in range(r.randrange(4))))
        jd._episode_memo.clear()
        # where a command was last seen is remembered from round to round, and each transcript is another: launches leave them as after a /clear
        for _ in fm.SIDS:                                  # a row a build: the sessions take turns
            with mock.patch.object(km, "_colormap", lambda: r.choice(["viridis", "plasma"])):
                frame = km.build_timeline(NOW + r.choice((0, 7)), self.live)
            self.rest()
        for x in frame["sessions"]:
            self.seen["state " + x["state"]] += 1
            self.seen["waits " + str(x["awaitingKind"])] += 1
            self.seen["why " + str(x["awaitingBg"]).split()[0]] += 1
            for k in ("awaitingItems", "awaitingPeers", "awaitingTasks", "awaiting", "compacting", "clears", "comments", "faded", "modelColor", "ctxTone", "subagents"):
                self.seen[k] += bool(x[k])

    def counts(self):
        return {k: v for k, v in self.sh.n.items() if k.startswith("row ")}, dict(self.sh.reasons)

    def test_random_rows_are_the_kernels_to_the_byte(self):
        r = random.Random(int(os.environ.get("ROMP_FUZZ_SEED", "5")))
        self.rounds(r.randrange(999), ROUNDS, "on", lambda: self.round(r))
        n, why = self.counts()
        # a transcript written anew in place, as no session's is, is refused now and then: no difference, and few
        refused = n.pop("row refused", 0)
        self.assertEqual((n, [w for w in why if not w.startswith("the live messages")]), ({"row same": 3 * ROUNDS - refused}, []), (jd.STATE / rsh.LOG).read_text()[-900:] if (jd.STATE / rsh.LOG).exists() else "")
        self.assertLessEqual(refused, ROUNDS // 20)
        if ROUNDS >= 60:
            missing = {k for k in ("clearing", "compacting", "interrupting", "blocked", "needsInput", "retrying", "working", "awaitingBg", "ready") if not self.seen["state " + k]}
            self.assertEqual(missing, set(), dict(self.seen))
            self.assertEqual([k for k in ("waits peer", "waits task", "waits agents", "waits mixed", "why delegated", "awaitingPeers", "awaitingTasks", "awaiting", "compacting", "clears", "comments") if not self.seen[k]],
                             [], dict(self.seen))

    def asked(self):
        """Whose rows were asked about, in order."""
        got, real = [], rsh.Shadow.row

        def noted(sh, note, sid, *a):
            got.append(sid); real(sh, note, sid, *a)
        p = mock.patch.object(rsh.Shadow, "row", noted); p.start(); self.addCleanup(p.stop)
        return got

    def begin(self, word="on"):
        for p in (mock.patch.object(km, "_live_map", lambda: self.live), mock.patch.dict(os.environ, {"ROMP_READ_BIN": str(REAL)})):
            p.start(); self.addCleanup(p.stop)
        self.word(word)

    def test_every_living_session_has_its_turn_at_the_pace_it_ships_with(self):
        """One dead lane stands first: it takes no turn. While parts are served too, a tenth as often, of the sessions the process holds."""
        got, clock = self.asked(), [1000.0]
        self.begin()
        dead, *alive = fm.SIDS
        self.live.pop(dead, None)
        rows = {s["sid"]: s for s in km._timeline_sessions(NOW, dict(self.live, **{dead: self._row()}))}
        with mock.patch.object(rsh, "ROW_S", 1.0), mock.patch.object(rsh.time, "monotonic", lambda: clock[0]), mock.patch.object(km, "_timeline_sessions", lambda *a, **k: [rows[s] for s in fm.SIDS]):
            for word, step in (("on", 1.05), ("serve", 10.5)):
                self.word(word); self.sh.enabled()
                del got[:]
                for _ in range(6):
                    clock[0] += step
                    self.sh.warm.update(fm.SIDS)               # as the feed's parts leave it: a process just begun holds none
                    km.build_timeline(NOW, self.live); self.rest()
                    km.build_timeline(NOW, self.live); self.rest()      # another within the interval asks nothing
                self.assertEqual(got, (alive * 3 if got[0] == alive[0] else alive[::-1] * 3), word)
        self.assertTrue(until(lambda: self.sh.n["row same"] == 12), self.sh.report())

    def test_a_store_that_is_refused_refuses_the_row(self):
        self.begin()
        sid = fm.WEB
        self._publish_raw(sid, "wire it", blocked=False)
        jd._overrides_dir().mkdir(exist_ok=True)
        (jd._overrides_dir() / (sid + ".jsonl")).write_text(json.dumps({"t": NOW, "op": "restore", "nodes": {sid + ":gone": {"id": sid + ":gone"}}}) + "\n")
        with mock.patch.object(self.sh, "row_due", lambda sids: sid):
            self.sh.enabled(); km.build_timeline(NOW, self.live); self.rest()
        self.assertEqual(self.counts()[0], {"row refused": 1}, self.sh.report())

    def test_a_command_whose_launch_left_the_transcript_stays_on_its_card(self):
        """After a /clear the transcript is another and the command runs on: the row and the feed's card both say so, here and there."""
        self.begin()
        sid = fm.WEB
        body = self.tpath[sid].read_text()
        self.say(sid, 61, type="assistant", message={"role": "assistant", "model": "m", "stop_reason": "end_turn", "content": [{"type": "tool_use", "id": "k9", "name": "Bash", "input": {"command": "serve", "run_in_background": True}}]})
        self.cards(random.Random(1), sid, "a command of a blocked card")
        self.live[sid] = dict(self._row(), state="idle", since=NOW - 50, bgTasks=[{"toolUseId": "k9", "taskId": "b9", "desc": "serve", "type": "shell", "since": NOW - 60}])
        says = []
        with mock.patch.object(self.sh, "row_due", lambda sids: sid):
            for gone in (False, True):
                if gone:
                    self.tpath[sid].write_text(body)
                self.feed(); self.rest()
                frame = km.build_timeline(NOW, self.live); self.rest()
                says.append(next(x["awaitingItems"] for x in frame["sessions"] if x["id"] == sid))
        self.assertEqual(says, [[], []], "placed on its card, it is no wait")
        self.assertEqual({k: v for k, v in self.sh.n.items() if k in ("row same", "row diff", "entry diff")}, {"row same": 2}, self.sh.report())
        km._task_seg_cache.clear(); km._BG_TOPS_CACHE.clear()     # as after a restart of the kernel: nobody remembers, and it is waited for
        frame = km.build_timeline(NOW, self.live)
        self.assertEqual(len(next(x["awaitingItems"] for x in frame["sessions"] if x["id"] == sid)), 1)

    def test_a_click_or_a_compaction_that_comes_meanwhile_is_no_difference(self):
        self.begin()
        sid, real = fm.WEB, km._merge_live_atoms

        def later(set_):
            def merge(p, s, *a, **k):
                if s == sid:
                    set_()
                return real(p, s, *a, **k)
            return merge
        for set_ in (lambda: self.word_of.update({sid: True}), lambda: km._interrupt_clicked.update({sid: NOW}), lambda: km._compact_clicked.update({sid: NOW})):
            self.word_of.clear(); km._interrupt_clicked.pop(sid, None); km._compact_clicked.pop(sid, None)
            with mock.patch.object(self.sh, "row_due", lambda sids: sid), mock.patch.object(km, "_merge_live_atoms", later(set_)):
                self.sh.enabled(); km.build_timeline(NOW, self.live); self.rest()
        km._interrupt_clicked.pop(sid, None)
        self.assertEqual(self.counts()[0], {"row raced": 3})


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""The chat's rows made by the Rust side (rust/crates/romp-read/src/chat/rows.rs) against build_session's own, over random sessions with
everything the loop turns into a row. The kernel hands over what its loop started from (rust_shadow.Shadow.rows); nothing is served."""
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
ts = load_source("rust_shadow_tests_for_rows", os.path.join(os.path.dirname(os.path.realpath(__file__)), "test_rust_shadow.py"))
fm, km, jd, rsh, NOW, T0, REAL, until = ts.fm, ts.km, ts.jd, ts.rsh, ts.NOW, ts.T0, ts.REAL, ts.until

PROMPTS = (
    " ", "fix the parser", "look at `src/my file.py` and src/main.rs", "[Request interrupted by user]", "[Request interrupted by user for tool use]", "[Image #1] what is  this [Image #22]?",
    "<system-reminder>be brief</system-reminder>do it", "<task-notification>\n<task-id>b1</task-id><status>completed</status><summary>Background command \"make all\" completed</summary></task-notification>",
    "> the goal here\n> and more\n\nplease go on <!-- romp-goal-id: g1 -->", "no quote <!-- romp-goal-id: g2 -->", "<!-- romp-canned: continue -->continue",
    "<!-- romp-injected --><!-- romp-auto --> keep going", "<!-- romp-injected --><!-- romp-system --> romp restarted", "/tmp/a picture.png and /tmp/shot.png", "é\u2028\x1c ünï 🙂", "<command-name>/model</command-name>",
    "<local-command-stdout>Set model to x</local-command-stdout>", "<local-command-stdout>Compacted </local-command-stdout>")
ORIGINS = ({"kind": "peer", "name": "api"}, {"kind": "task-notification"}, {"kind": "coordinator"}, {"kind": "channel", "server": "s"}, {"kind": "human"}, {"kind": "some-other"})


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class ChatRows(ts._Shadowed):
    def session(self, r, sid):
        """A transcript, and the states log with the notes that have a time and no place in it."""
        recs, prev, t, n = [], "a1", T0 + 60, 0

        def add(o, **k):
            nonlocal prev
            u = "r%d" % len(recs)
            recs.append(dict(o, uuid=u, parentUuid=prev, timestamp=fm.iso(t), **k)); prev = u

        def reply(*blocks, **k):
            usage = r.choice((None, {}, {"output_tokens_details": {"thinking_tokens": r.choice((0, 7, None))}}))
            add({"type": "assistant", "message": dict({"id": r.choice(("msg%d" % n, "msg%d" % n, None)), "role": "assistant", "model": r.choice(("m1", "m2", "<synthetic>")), "content": list(blocks),
                                                       "stop_reason": r.choice(("end_turn", "tool_use", None))}, **({"usage": usage} if usage is not None else {}))}, **k)
        ids, said = [], []
        for i in range(r.randrange(2, 12)):
            n += 1; text = r.choice(PROMPTS)
            c = r.choice((text, text, [{"type": "text", "text": text}], [{"type": "text", "text": text}, {"type": "text", "text": "and more"}],
                          [{"type": "text", "text": text}, {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUJD"}}]))
            k = {}
            if r.random() < .3:
                k["origin"] = r.choice(ORIGINS)
            if r.random() < .15:
                k["isMeta"] = True
            add({"type": "user", "message": {"role": "user", "content": c}}, **dict({"promptSource": r.choice(("typed", "typed", "typed", "sdk", "system", "queued"))}, **k))
            for _ in range(r.randrange(6)):
                t += r.choice((0, 1, 7, 90)); n += 1; kind = r.random()
                if kind < .3:
                    said.append("Working on it, %d." % n if r.random() < .8 else "No response requested.")
                    b = [{"type": "text", "text": said[-1]}]
                    if r.random() < .5:
                        b[:0] = [{"type": "thinking", "thinking": r.choice(("hmm %d" % n, "", " ")), "signature": r.choice(("", "sig"))} for _ in range(r.choice((1, 1, 2)))]
                    if r.random() < .1:
                        reply(*b, isApiErrorMessage=True, error="overloaded")
                    else:
                        reply(*b)
                elif kind < .6:
                    name = r.choice(("Bash", "Edit", "Write", "MultiEdit", "Agent", "AskUserQuestion", "Skill", "TaskCreate", "mcp__romp-postal-service__send_message", "Read"))
                    inp = {"Bash": {"command": "ls", "description": "list é"}, "Edit": {"file_path": "/a.py", "old_string": "x\ny", "new_string": "z"}, "Write": {"file_path": "/a.py", "content": "q"},
                           "MultiEdit": {"file_path": "/a.py", "edits": [{"old_string": "a", "new_string": "b"}]}, "Skill": {"skill": "verify"},
                           "AskUserQuestion": {"questions": [{"question": "Which?", "header": "DB", "multiSelect": r.random() < .3, "options": [{"label": "one", "description": "d"}, {"label": "two"}]}]}}.get(name, {"path": "/p", "n": 1.5})
                    ids.append((name, "tool%d" % n)); reply({"type": "tool_use", "id": "tool%d" % n, "name": name, "input": inp})
                elif ids and kind < .9:
                    name, tid = ids.pop(r.randrange(len(ids))) if r.random() < .8 else ids[-1]
                    tur = {"Edit": {"filePath": r.choice(("/a.py", "/b.py")), "structuredPatch": [{"oldStart": 1, "newStart": 1, "lines": [" c", "-x", "+z"]}]}, "Agent": {"agentId": "ag%d" % n, "status": r.choice(("async_launched", "completed"))},
                           "AskUserQuestion": {"answers": {"Which?": r.choice(("one", ["one", "two"], ""))}}}.get(name, r.choice((None, "text", {"stdout": "x"})))
                    out = r.choice(("done", "x" * 16001, [{"type": "text", "text": "é list"}], None, "User has answered: \"Which?\"=\"one\""))
                    add({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "content": out, "is_error": r.choice((True, False, None))}]}}, **({"toolUseResult": tur} if tur is not None else {}))
                    if name == "Skill" and r.random() < .8:
                        add({"type": "user", "isMeta": True, "sourceToolUseID": tid, "message": {"role": "user", "content": [{"type": "text", "text": "Base directory for this skill: /s\n\nDo it well."}]}})
                elif kind < .92:                             # a prompt taken in the middle of the turn
                    text = r.choice(PROMPTS[:8])
                    recs.append({"type": "queue-operation", "operation": "enqueue", "timestamp": fm.iso(t), "sessionId": sid, "content": None})
                    add({"type": "attachment", "attachment": {"type": "queued_command", "commandMode": "prompt", "prompt": r.choice((text, [{"type": "text", "text": text}]))}})
                elif kind < .94:
                    add({"type": "system", "subtype": "compact_boundary", "content": "Conversation compacted", "compactMetadata": {"trigger": "manual", "preTokens": 9, "postTokens": 3}})
                elif kind < .97:
                    add({"type": "system", "subtype": "model_refusal_fallback", "content": "fell back", "originalModel": "a", "fallbackModel": "b"})
                else:
                    add({"type": "user", "isMeta": True, "message": {"role": "user", "content": [{"type": "text", "text": "<teammate-message teammate_id=\"w1\" summary=\"s\">hello</teammate-message>"}]}}, origin={"kind": "peer", "name": "w1"})
            t += r.choice((1, 30, 200))
        with open(self.tpath[sid], "a") as f:
            f.write("".join(json.dumps(dict(x, n=r.random())) + "\n" for x in recs))
        rows = []
        for _ in range(r.randrange(9)):
            at = r.randrange(T0 - 5, t + 9) + r.choice((0, .5))
            rows.append(dict({"t": at}, **r.choice(({"state": "idle"}, {"state": "working"}, {"retriesRecovered": 3}, {"retriesGaveUp": 4, "errorKind": "overloaded"}, {"effortApplied": "high"}, {"cmdGesture": "/model m2"},
                                                    {"orphanReply": {"uuid": r.choice(("", "lost%d" % at)), "text": r.choice(("a reply that was lost", *said[-3:]))}}))))
        with open(jd.STATE / "states" / (sid + ".jsonl"), "w") as f:
            f.write("".join(json.dumps(x) + "\n" for x in sorted(rows, key=lambda x: x["t"])))
        return t, [x["uuid"] for x in recs if "uuid" in x]

    def chats(self, seed, n, each):
        r = random.Random(seed); bodies = {sid: self.tpath[sid].read_text() for sid in fm.SIDS}
        (jd.STATE / "states").mkdir(exist_ok=True)
        self.tails = tails = {}
        for q in (mock.patch.object(km._UNOWNED, "live_atoms", lambda sid: tails.get(sid, []), create=True), mock.patch.object(km._UNOWNED, "prune_live", lambda *a, **k: None, create=True),
                  mock.patch.dict(os.environ, {"ROMP_READ_BIN": str(REAL)}), mock.patch.object(rsh, "ROWS_S", -1.0), mock.patch.object(rsh, "ROWS_MOST", 10 ** 6), mock.patch.object(km, "_live_map", lambda: self.live)):
            q.start(); self.addCleanup(q.stop)
        self.word("on")
        for _ in range(n):
            for sid in fm.SIDS:
                self.tpath[sid].write_text(bodies[sid]); tails.pop(sid, None)
                t, uuids = self.session(r, sid)
                each(r, sid, t, uuids)
            self.assertTrue(until(lambda: self.sh.q.empty() and not self.sh.busy), self.sh.report())

    def tail(self, r, sid, t):
        """What the backend holds ahead of the disk: a reply under way, sends not taken or lost, a command's chip the states log names too."""
        a = lambda i, role, text, **k: dict({"uuid": "l%d" % i, "session_id": sid, "t": t + i, "fsid": sid, "parentUuid": None, "type": role,          # noqa: E731
                                             "message": {"role": role, "model": "m1", "content": [{"type": "text", "text": text}], "stop_reason": None}}, **k)
        out = [a(1, "assistant", r.choice(("Reading.", "No response requested."))), a(2, "user", "one more", author="human", _echo_text="one more"),
               a(3, "user", "a lost one", author="human", _echo_text="a lost one", dropped=True), a(4, "user", "/model m2", author="human", command="/model", _echo_text="/model m2")]
        with open(jd.STATE / "states" / (sid + ".jsonl"), "a") as f:
            f.write(json.dumps({"t": t + 4, "cmdGesture": "/model m2"}) + "\n")
        return [x for x in out if r.random() < .8]

    def test_the_rows_are_pythons(self):
        seen = collections.Counter()

        def each(r, sid, t, uuids):
            marks = {u: {0} for u in uuids if r.random() < .3}
            with mock.patch.object(km.nar, "narration_marks", lambda *_: marks):
                km._chat_fold.pop(sid, None)
                if r.random() < .5:                          # a tab that grew: the turns that were closed are kept, and the rows start after them
                    text = self.tpath[sid].read_text(); lines = text.splitlines(True); cut = r.randrange(2, len(lines) + 1)
                    self.tpath[sid].write_text("".join(lines[:cut])); km.build_session(sid, NOW, self.live)
                    self.assertTrue(until(lambda: self.sh.q.empty() and not self.sh.busy))
                    with open(self.tpath[sid], "a") as f:
                        f.write("".join(lines[cut:]))
                if r.random() < .5:
                    self.tails[sid] = self.tail(r, sid, t)
                whole = km.build_session(sid, NOW, self.live)
                seen["from a later turn"] += (km._chat_fold_last_info().get("k") or 0) > 0
                turns = len(km._parse(str(self.tpath[sid]), sid, NOW)["turns"])
                lo = r.randrange(turns); km.build_session(sid, NOW, self.live, page=(lo, r.randrange(lo, turns) + 1))
            for e in whole["events"]:
                seen[e["kind"]] += 1
                seen.update("%s.%s" % (e["kind"], k) for k, v in e.items() if v)
        self.chats(7, 120, each)
        n = self.sh.n
        self.assertEqual({k: v for k, v in n.items() if k.startswith("rows") and k != "rows same"}, {}, self.sh.report())
        self.assertGreater(n["rows same"], 720, self.sh.report())
        self.assertGreater(seen["from a later turn"], 40, seen)
        for k in ("user.source", "user.blocks", "user.images", "user.reminders", "user.interruptMarker", "user.followUp", "user.goal", "user.fuCtx", "user.canned", "user.romp", "user.rompAuto", "user.rompSystem", "assistant.narration",
                  "assistant.interruptSettle", "assistant.command", "assistant.orphaned", "thinking.encrypted", "thinking.thinkTokens", "tool.diff", "tool.diffRows", "tool.agentId", "tool.agentAsync", "tool.askAnswerFilled",
                  "tool.skillMd", "tool.isError", "apiErrorNote", "user.absorbed", "user.undelivered", "compact", "modelFallback", "retried", "retryGaveUp", "effortApplied", "cmdGesture", "teammate"):
            self.assertGreater(seen[k], 4, (k, {k: v for k, v in seen.items() if v > 0}))


if __name__ == "__main__":
    unittest.main()

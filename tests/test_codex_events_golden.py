#!/usr/bin/env python3
"""Contract tests for the Codex notification → transcript-record normalizer (kernel/codex_events.py).

Each scenario feeds SYNTHETIC app-server v2 notifications (invented prompts, placeholder ids — never
real session data, per CLAUDE.md) through ThreadNormalizer and pins the records it emits: the uuid
chain, the held-final-message flush (stop_reason placement), tool_use/tool_result pairing, the
compaction stitch, and the error settle. The integration class then writes a full stream's records
to disk and runs the REAL parse_session over the file — the property the whole design rests on:
a Codex-materialized transcript parses into the same Session→Turn→Atom tree a Claude one does.

Run:    python3 tests/test_codex_events_golden.py
"""
import os
import sys
import tempfile
import json
import unittest
from romp_load import load_source
from pathlib import Path

HERE = os.path.dirname(os.path.realpath(__file__))
ROOT = os.path.dirname(HERE)

# Hermetic state BEFORE the loads (same floor as test_event_model_golden.py).
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()
os.environ.pop("ROMP_STATE_DIR", None)
em = load_source("romp_event_model", os.path.join(ROOT, "bin", "romp-event-model"))
cx = load_source("romp_codex_events", os.path.join(ROOT, "kernel", "codex_events.py"))

NOW = 1781100000                                   # fixed test clock
TID = "01911111-2222-7333-8444-555555555555"       # synthetic Codex thread id (UUIDv7-shaped)
SID = "11111111-2222-3333-4444-555555555555"       # the session's stable romp uuid
MS = NOW * 1000


def norm(**kw):
    kw.setdefault("thread_id", TID)
    kw.setdefault("cwd", "/TESTDIR")
    kw.setdefault("version", "codex-cli 0.0.0-test")
    kw.setdefault("model", "gpt-5-test")
    kw.setdefault("clock", lambda: NOW)
    return cx.ThreadNormalizer(**kw)


# ── synthetic wire builders (camelCase, the shapes v2_all.py pins) ──
def item_started(item, ms=MS, turn="t1"):
    return "item/started", {"threadId": TID, "turnId": turn, "startedAtMs": ms, "item": item}


def item_completed(item, ms=MS, turn="t1"):
    return "item/completed", {"threadId": TID, "turnId": turn, "completedAtMs": ms, "item": item}


def turn_started(turn="t1"):
    return "turn/started", {"threadId": TID, "turn": {"id": turn, "items": []}}


def turn_completed(turn="t1", status="completed", error=None):
    t = {"id": turn, "items": [], "status": status}
    if error:
        t["error"] = error
    return "turn/completed", {"threadId": TID, "turn": t}


def token_usage(inp=1000, out=50, cached=800, reasoning=25, last_total=1050, window=272000,
                cum_total=999999):
    # last != total on purpose: `last` is the context-occupancy proxy, `total` the thread-cumulative
    # cost number — a fixture where they coincide would hide a reader picking the wrong one
    return "thread/tokenUsage/updated", {
        "threadId": TID, "turnId": "t1",
        "tokenUsage": {"last": {"inputTokens": inp, "outputTokens": out,
                                "cachedInputTokens": cached, "reasoningOutputTokens": reasoning,
                                "totalTokens": last_total},
                       "total": {"inputTokens": inp * 10, "outputTokens": out * 10,
                                 "cachedInputTokens": cached * 10,
                                 "reasoningOutputTokens": reasoning * 10, "totalTokens": cum_total},
                       "modelContextWindow": window}}


def assert_chain(tc, recs, seed=None):
    """The linearity invariant every stream must hold: uuids unique, each record parented on the
    one before it (compact boundaries via logicalParentUuid, parentUuid null by design), never a
    self-parent. Collisions orphan prior history in the FileAdapter walk (review finding #1)."""
    seen = set()
    prev = seed
    for r in recs:
        tc.assertNotIn(r["uuid"], seen, "duplicate uuid %s" % r["uuid"])
        tc.assertNotEqual(r["uuid"], r.get("parentUuid"), "self-parent %s" % r["uuid"])
        if r.get("subtype") == "compact_boundary":
            tc.assertIsNone(r["parentUuid"])
            tc.assertEqual(r["logicalParentUuid"], prev)
        else:
            tc.assertEqual(r.get("parentUuid"), prev, "chain break at %s" % r["uuid"])
        seen.add(r["uuid"])
        prev = r["uuid"]


def user_item(text, iid="u1"):
    return {"type": "userMessage", "id": iid, "content": [{"type": "text", "text": text}]}


def agent_item(text, iid="a1"):
    return {"type": "agentMessage", "id": iid, "text": text}


def compaction_item(iid):
    # the wire shape of a contextCompaction item on Codex 0.153.3: id and type, nothing else (the
    # runtime exposes no summary text and no token counts for a compaction)
    return {"type": "contextCompaction", "id": iid}


def feed(n, *events):
    out = []
    for method, params in events:
        out.extend(n.handle(method, params))
    return out


class Chain(unittest.TestCase):
    def test_simple_turn(self):
        n = norm()
        recs = feed(n,
                    turn_started(),
                    item_completed(user_item("fix the flaky test")),
                    item_completed(agent_item("Done — the sleep is now an event wait.")),
                    token_usage(),
                    turn_completed())
        self.assertEqual([r["type"] for r in recs], ["user", "assistant"])
        u, a = recs
        self.assertEqual(u["promptSource"], "sdk")
        self.assertIsNone(u["parentUuid"])
        self.assertEqual(a["parentUuid"], u["uuid"])
        self.assertEqual(a["message"]["stop_reason"], "end_turn")     # held, flushed by turn end
        self.assertEqual(a["message"]["model"], "gpt-5-test")
        # Codex counts the cached part inside its input and the reasoning inside its output (2026-12-28): filed once
        # each, the parts add up to the frame's own total
        self.assertEqual(a["message"]["usage"], {"input_tokens": 200, "output_tokens": 50, "cache_read_input_tokens": 800,
                                                 "cache_creation_input_tokens": 0})
        self.assertEqual(sum(a["message"]["usage"].values()), token_usage()[1]["tokenUsage"]["last"]["totalTokens"])
        self.assertEqual(u["cwd"], "/TESTDIR")
        self.assertTrue(u["timestamp"].endswith("Z"))

    def test_multi_call_turn_sums_usage(self):
        # Codex sends one tokenUsage frame per model call, `last` = THAT call's numbers, and a tool
        # round trip is a further call — so a turn's settle must carry the frames' SUM. Keeping only
        # the newest frame reported about 1/N of an N-call turn (300 / 30 / 900 here, not 500 /
        # 80 / 1700), and the kernel's analytics sum one usage per assistant record, so a session's
        # Codex turns under-counted by their call count with nothing to flag it.
        n = norm()
        recs = feed(n,
                    turn_started(),
                    item_completed(user_item("go")),
                    item_completed(agent_item("Looking first", "a1")),
                    token_usage(inp=1000, out=50, cached=800, reasoning=25),
                    item_started({"type": "commandExecution", "id": "c1", "command": "ls"}),
                    item_completed({"type": "commandExecution", "id": "c1", "command": "ls",
                                    "aggregatedOutput": "x", "exitCode": 0}),
                    item_completed(agent_item("Done", "a2")),
                    token_usage(inp=1200, out=30, cached=900, reasoning=5),
                    turn_completed())
        settle = recs[-1]
        self.assertEqual(settle["message"]["stop_reason"], "end_turn")
        usage = settle["message"]["usage"]
        self.assertEqual(usage["input_tokens"], 500)                # (1000-800) + (1200-900), the cached part apart
        self.assertEqual(usage["output_tokens"], 80)                # 50 + 30, the reasoning inside it
        self.assertEqual(usage["cache_read_input_tokens"], 1700)
        mid = [r for r in recs if r["type"] == "assistant" and
               r["message"]["content"][0].get("type") == "text"][0]
        self.assertIsNone(mid["message"]["stop_reason"])            # flushed mid-turn by the command
        self.assertNotIn("usage", mid["message"], "the turn's numbers land on the settle, once")
        assert_chain(self, recs)
        # the sum is THIS turn's: the settle took it, so the next turn starts from nothing
        recs2 = feed(n,
                     turn_started("t2"),
                     item_completed(user_item("again", "u2")),
                     item_completed(agent_item("Still fine", "a3")),
                     token_usage(inp=500, out=10, cached=100, reasoning=0),
                     turn_completed("t2"))
        self.assertEqual(recs2[-1]["message"]["usage"]["input_tokens"], 400)
        self.assertEqual(recs2[-1]["message"]["usage"]["output_tokens"], 10)

    def test_mid_turn_text_flushes_null(self):
        n = norm()
        recs = feed(n,
                    item_completed(agent_item("Looking at the config first.", "a1")),
                    item_started({"type": "commandExecution", "id": "c1", "command": "cat cfg.toml"}),
                    item_completed({"type": "commandExecution", "id": "c1", "command": "cat cfg.toml",
                                    "aggregatedOutput": "key=1", "exitCode": 0}),
                    item_completed(agent_item("The config is fine.", "a2")),
                    turn_completed())
        stops = [(r["message"]["content"][0].get("type"), r["message"].get("stop_reason"))
                 for r in recs if r["type"] == "assistant"]
        # mid-turn text: stop null (flushed by the command); final text: end_turn (flushed by turn end)
        self.assertEqual(stops, [("text", None), ("tool_use", None), ("text", "end_turn")])

    def test_command_execution_pairs(self):
        n = norm()
        recs = feed(n,
                    item_started({"type": "commandExecution", "id": "c1", "command": "pytest -x"}),
                    item_completed({"type": "commandExecution", "id": "c1", "command": "pytest -x",
                                    "aggregatedOutput": "1 failed", "exitCode": 1,
                                    "durationMs": 1200}))
        use, res = recs
        blk = use["message"]["content"][0]
        self.assertEqual((blk["type"], blk["name"], blk["input"]["command"]),
                         ("tool_use", "Bash", "pytest -x"))
        rblk = res["message"]["content"][0]
        self.assertEqual(rblk["tool_use_id"], blk["id"])
        self.assertEqual(rblk["content"], "1 failed")         # plain string — the shape the readers render
        self.assertTrue(rblk["is_error"])
        self.assertEqual(res["toolUseResult"]["exitCode"], 1)
        self.assertNotIn("promptSource", res)                 # a tool_result is not a prompt

    def test_command_output_capped(self):
        n = norm()
        big = "x" * (cx.TOOL_OUTPUT_CAP + 500)
        recs = feed(n, item_completed({"type": "commandExecution", "id": "c1",
                                       "command": "yes", "aggregatedOutput": big, "exitCode": 0}))
        text = recs[-1]["message"]["content"][0]["content"]
        self.assertLess(len(text), len(big))
        self.assertIn("truncated", text)

    def test_file_change_kinds(self):
        n = norm()
        recs = feed(n, item_completed({"type": "fileChange", "id": "f1", "status": "completed",
                                       "changes": [
                                           {"path": "/TESTDIR/new.py", "kind": "add", "diff": "+print(1)"},
                                           {"path": "/TESTDIR/old.py", "kind": {"type": "update"},
                                            "diff": "-a\n+b"}]}))
        names = [r["message"]["content"][0]["name"] for r in recs if r["type"] == "assistant"]
        self.assertEqual(names, ["Write", "Edit"])
        diffs = [r["message"]["content"][0]["content"] for r in recs if r["type"] == "user"]
        self.assertEqual(diffs, ["+print(1)", "-a\n+b"])
        assert_chain(self, recs)

    def test_mcp_and_reasoning(self):
        n = norm()
        recs = feed(n,
                    item_completed({"type": "reasoning", "id": "r1",
                                    "content": ["The failure is in the fixture."], "summary": []}),
                    item_completed({"type": "mcpToolCall", "id": "m1", "server": "postal",
                                    "tool": "send_message", "arguments": {"to": "web"},
                                    "status": "failed",
                                    "error": {"message": "no such peer"}}))
        think = recs[0]["message"]["content"][0]
        self.assertEqual((think["type"], think["thinking"]),
                         ("thinking", "The failure is in the fixture."))
        use = recs[1]["message"]["content"][0]
        self.assertEqual(use["name"], "mcp__postal__send_message")
        self.assertEqual(use["input"], {"to": "web"})
        self.assertTrue(recs[2]["message"]["content"][0]["is_error"])

    def test_a_dynamic_tool_call_renders_as_the_postal_tool_pair(self):
        # a Codex DYNAMIC tool call (the kernel-serviced postal tools, 2026-09-19) lands as the tool_use/tool_result
        # pair an mcpToolCall does, named mcp__romp-postal-service__<tool>: exact parity with a Claude session's
        # postal send in chat, the timeline and the judges' view. The item has no server or error field (the SDK
        # model: arguments, contentItems, durationMs, id, namespace, status, success, tool); its text is the
        # inputText content items. test_phase2_vocabulary_counted_not_silent stays green: it pins plan and
        # subAgentActivity only, and a dynamic tool call is no longer counted as skipped.
        args = {"to": "web", "body": "the tests are green", "kind": "coordinate"}
        n = norm()
        recs = feed(n,
                    item_started({"type": "dynamicToolCall", "id": "exec-1", "namespace": None,
                                  "tool": "send_message", "arguments": args, "status": "inProgress",
                                  "contentItems": None, "success": None, "durationMs": None}),
                    item_completed({"type": "dynamicToolCall", "id": "exec-1", "namespace": None,
                                    "tool": "send_message", "arguments": args, "status": "completed",
                                    "contentItems": [{"type": "inputText", "text": "Delivered to 'web'."}],
                                    "success": True, "durationMs": 3}))
        self.assertEqual([r["type"] for r in recs], ["assistant", "user"])
        use = recs[0]["message"]["content"][0]
        self.assertEqual((use["type"], use["id"], use["name"], use["input"]),
                         ("tool_use", "exec-1", "mcp__romp-postal-service__send_message", args))
        res = recs[1]["message"]["content"][0]
        self.assertEqual((res["type"], res["tool_use_id"], res["content"]),
                         ("tool_result", "exec-1", "Delivered to 'web'."))
        self.assertNotIn("is_error", res)
        self.assertEqual(n.skipped, {})
        assert_chain(self, recs)

    def test_a_failed_or_namespaced_dynamic_tool_call(self):
        n = norm()
        # attached at completed only (a resume mid-turn): the invocation is written first; a namespace names the
        # server; success False is the error signal
        recs = feed(n, item_completed({"type": "dynamicToolCall", "id": "exec-2", "namespace": "notes",
                                       "tool": "check_inbox", "arguments": {}, "status": "failed",
                                       "contentItems": [{"type": "inputText", "text": "Unknown tool: check_inbox"}],
                                       "success": False, "durationMs": 1}))
        self.assertEqual([r["type"] for r in recs], ["assistant", "user"])
        self.assertEqual(recs[0]["message"]["content"][0]["name"], "mcp__notes__check_inbox")
        res = recs[1]["message"]["content"][0]
        self.assertTrue(res["is_error"])
        self.assertEqual(res["content"], "Unknown tool: check_inbox")
        # status failed with no content and success unknown: still an error, with a placeholder the reader can see
        recs = feed(n, item_completed({"type": "dynamicToolCall", "id": "exec-3", "namespace": None,
                                       "tool": "set_working", "arguments": {"text": "x"}, "status": "failed",
                                       "contentItems": None, "success": None, "durationMs": None}))
        res = recs[1]["message"]["content"][0]
        self.assertTrue(res["is_error"])
        self.assertEqual(res["content"], "[tool call failed]")
        self.assertEqual(n.skipped, {})

    def test_user_message_dedup(self):
        n = norm()
        recs = feed(n,
                    item_started(user_item("hello", "u1")),
                    item_completed(user_item("hello", "u1")))
        self.assertEqual(len(recs), 1)

    def test_several_inputs_land_as_one_text_block_each(self):
        # The backend starts a turn from its WHOLE queue, one input per queued send, and the app-server
        # answers one userMessage item carrying them all. Each input is its own text block: a user record
        # with several text blocks is a shape the kernel already reads per block (_atom_user_texts, behind
        # the echo prune and the pending-bubble pass; romp bundles its own injected messages that way).
        # Joined into one block ("first send\nsecond send") the record matches no send's echo, and the
        # echoes of a turn started from several sends never retire. A placeholder for a non-text input is
        # a block of its own.
        n = norm()
        two = {"type": "userMessage", "id": "u1",
               "content": [{"type": "text", "text": "first send"},
                           {"type": "text", "text": "  second send\n"}]}
        recs = feed(n, turn_started(), item_completed(two))
        self.assertEqual([r["type"] for r in recs], ["user"], "one record for the one item")
        self.assertEqual(recs[0]["message"]["content"],
                         [{"type": "text", "text": "first send"}, {"type": "text", "text": "second send"}],
                         "a block per input, each stripped of outer whitespace")
        mixed = {"type": "userMessage", "id": "u2",
                 "content": [{"type": "text", "text": "   "},
                             {"type": "localImage", "path": "/TESTDIR/shot.png"},
                             {"type": "skill", "name": "review"},
                             {"type": "text", "text": "and the tests"}]}
        recs = feed(n, item_completed(mixed))
        self.assertEqual([b["text"] for b in recs[0]["message"]["content"]],
                         ["[Image: /TESTDIR/shot.png]", "review", "and the tests"],
                         "a blank input is dropped; placeholders keep their own block")
        # one text input writes exactly what it wrote before: one block, outer whitespace stripped
        recs = feed(n, item_completed(user_item("  fix the flaky test\n", "u3")))
        self.assertEqual(recs[0]["message"]["content"], [{"type": "text", "text": "fix the flaky test"}])
        self.assertEqual(feed(n, item_completed(user_item("  ", "u4"))), [], "every input blank: no record")

    def test_compaction_stitch(self):
        """Deprecated-runtime path (2026-09-19): the thread/compacted notification, which Codex
        0.153.3 never sends (it emits the contextCompaction item instead), still writes the boundary
        when no item did."""
        n = norm()
        recs = feed(n,
                    item_completed(user_item("start", "u1")),
                    item_completed(agent_item("ok", "a1")),
                    turn_completed(),
                    ("thread/compacted", {"threadId": TID, "turnId": "t2"}),
                    item_completed(user_item("continue", "u2")))
        cb = recs[2]
        self.assertEqual((cb["type"], cb["subtype"]), ("system", "compact_boundary"))
        self.assertIsNone(cb["parentUuid"])
        self.assertEqual(cb["logicalParentUuid"], recs[1]["uuid"])   # the pre-compaction leaf
        self.assertEqual(recs[3]["parentUuid"], cb["uuid"])          # the chain continues off it

    def test_a_manual_compaction_is_marked_so_and_an_emitted_one_stays_auto(self):
        # the backend feeds this writer itself for a compaction romp asked for (runtime 0.153.3 sends no
        # thread/compacted for a thread/compact/start; CodexBackend keys on the thread's status, 2026-09-19) and
        # marks it manual; a notification off the wire carries no trigger and keeps the automatic reading
        n = norm()
        recs = feed(n,
                    item_completed(user_item("start", "u1")),
                    ("thread/compacted", {"threadId": TID, "turnId": "t1", "trigger": "manual"}),
                    ("thread/compacted", {"threadId": TID, "turnId": "t1"}))
        cbs = [r for r in recs if r.get("subtype") == "compact_boundary"]
        self.assertEqual([c["compactMetadata"]["trigger"] for c in cbs], ["manual", "auto"])
        assert_chain(self, recs)

    def test_a_failure_only_the_user_can_mend_is_not_for_a_retry(self):
        # each came back every time, for ever (2026-12-28); the words are Codex's own (runtime 0.177.1)
        cases = (({"message": "Codex ran out of room in the model's context window.", "codexErrorInfo": "contextWindowExceeded"}, False),
                 ({"message": "Your access token could not be refreshed because your refresh token has expired. Please log out and sign in again.",
                   "codexErrorInfo": "unauthorized"}, True),
                 ({"message": "Quota exceeded. Check your plan and billing details.", "codexErrorInfo": "usageLimitExceeded"}, True),
                 ({"message": "unexpected status 401 Unauthorized: Your token has expired", "codexErrorInfo": "other"}, True),
                 ({"message": "The 'gpt-5-test' model is not supported when using Codex with a ChatGPT account.", "codexErrorInfo": "other"}, True),
                 ({"message": "You've hit your usage limit.", "codexErrorInfo": "usageLimitExceeded"}, False),
                 ({"message": "stream disconnected", "codexErrorInfo": {"httpConnectionFailed": {"httpStatusCode": 502}}}, False),
                 ({"message": None}, False))
        for err, stays in cases:
            for last in ((turn_completed(status="failed", error=err),), (("error", {"threadId": TID, "turnId": "t1", "error": err, "willRetry": False}),)):
                with self.subTest(err=err, by=last[0][0]):
                    rec = feed(norm(), item_completed(user_item("do a thing")), *last)[-1]
                    self.assertEqual((rec["isApiErrorMessage"], rec.get("rompNoRetry", False)), (True, stays))

    def test_turn_failed_is_error_card(self):
        n = norm()
        recs = feed(n,
                    item_completed(user_item("do a thing")),
                    turn_completed(status="failed", error={"message": "quota exhausted"}))
        err = recs[-1]
        self.assertTrue(err["isApiErrorMessage"])
        self.assertEqual(err["message"]["content"][0]["text"], "quota exhausted")
        self.assertEqual(err["message"]["stop_reason"], "end_turn")

    def test_retryable_error_writes_nothing(self):
        n = norm()
        self.assertEqual(feed(n, ("error", {"threadId": TID, "turnId": "t1", "willRetry": True,
                                            "error": {"message": "overloaded"}})), [])

    def test_phase2_vocabulary_counted_not_silent(self):
        n = norm()
        recs = feed(n,
                    item_completed({"type": "plan", "id": "p1", "text": "1. look 2. fix"}),
                    item_completed({"type": "subAgentActivity", "id": "s1", "kind": "spawned",
                                    "agentPath": "x", "agentThreadId": "t9"}))
        self.assertEqual(recs, [])
        self.assertEqual(n.skipped, {"plan": 1, "subAgentActivity": 1})

    def test_interrupt_materializes_settle_record(self):
        n = norm()
        recs = feed(n,
                    item_completed(user_item("run it")),
                    item_started({"type": "commandExecution", "id": "c1", "command": "sleep 99"}),
                    turn_completed(status="interrupted"))
        # the CLI-convention interrupt record ends the turn (is_interrupt_record) — without it the
        # NEXT prompt is absorbed into this turn instead of opening its own (review finding #2)
        self.assertEqual([r["type"] for r in recs], ["user", "assistant", "user"])
        last = recs[-1]
        self.assertTrue(em._text_of(last["message"]["content"]).startswith("[Request interrupted"))
        self.assertNotIn("promptSource", last)
        self.assertFalse(n.turn_open)
        assert_chain(self, recs)

    def test_completed_turn_with_no_final_reply_writes_an_end_record(self):
        """A turn can complete with nothing held (2026-09-23, the post-merge review of the restart-cut
        fix): its last item anything other than a non-empty reply (a command, a tool call, a file
        change, reasoning, a steer, a compaction), its final agentMessage empty, or no item. turn/
        completed flushed nothing then, so the file's turn never ended (segment_turns reads the last
        assistant stop_reason): the chat, the lane and the card read working with nothing running, and
        the next prompt was absorbed into the dead turn. A text-less end record now closes it, carrying
        the turn's usage, which used to be dropped, and stamped no earlier than the turn's newest record
        (the frozen test clock sits behind the wire stamps, so an unfloored stamp would sort mid-turn).
        Red on stock: turn/completed wrote []. The compaction-last shape already read ended on stock (a
        boundary's turn with no assistant work is self-contained); it is here to pin the record, and
        ParseIntegration pins its parse. Every shape here feeds the prompt; "prompt only" feeds nothing
        after it, and a turn with no item at all, not even the prompt, is
        ParseIntegration.test_a_turn_with_no_item_at_all_ends_on_its_end_record_alone."""
        cmd = {"type": "commandExecution", "id": "c1", "command": "make test"}
        mcp = {"type": "mcpToolCall", "id": "m1", "server": "notes", "tool": "lookup",
               "arguments": {"q": "retry policy"}}
        shapes = {
            "command last": [item_started(cmd, MS + 1000),
                             item_completed(dict(cmd, aggregatedOutput="ok", exitCode=0,
                                                 status="completed"), MS + 5000)],
            "tool call last": [item_started(dict(mcp, status="inProgress"), MS + 1000),
                               item_completed(dict(mcp, status="completed",
                                                   result={"content": [{"type": "text", "text": "3 tries"}]}),
                                              MS + 3000)],
            "file change last": [item_completed({"type": "fileChange", "id": "f1", "status": "completed",
                                                 "changes": [{"path": "/TESTDIR/app.py",
                                                              "kind": {"type": "update"},
                                                              "diff": "-a\n+b"}]}, MS + 2000)],
            "reasoning last": [item_completed({"type": "reasoning", "id": "r1",
                                               "content": ["The fixture is stale."], "summary": []}, MS + 2000)],
            "steer last": [item_completed(agent_item("Looking at the tests now.", "a0"), MS + 1000),
                           item_completed(user_item("also check the docs", "u2"), MS + 2000)],
            "empty final reply": [item_started(cmd, MS + 1000),
                                  item_completed(dict(cmd, aggregatedOutput="ok", exitCode=0,
                                                      status="completed"), MS + 5000),
                                  item_completed(agent_item("", "a1"), MS + 6000)],
            "compaction last": [item_completed(compaction_item("cc1"), MS + 9000)],
            "prompt only": [],
        }
        for label, middle in shapes.items():
            with self.subTest(label):
                n = norm()
                recs = feed(n, turn_started("t1"), item_completed(user_item("run the tests"), MS),
                            *middle)
                settle = feed(n, token_usage(), turn_completed("t1"))
                self.assertEqual(len(settle), 1, "one end record: %r" % settle)
                end = settle[0]
                self.assertEqual(end["type"], "assistant")
                self.assertEqual(end["uuid"], "t1-end")
                self.assertEqual(end["message"]["stop_reason"], "end_turn")
                self.assertTrue(cx.ends_turn(end))
                self.assertEqual(end["message"]["content"], [], "renders nothing, counts as no work")
                self.assertEqual(end["message"]["usage"]["input_tokens"], 200,
                                 "the turn's usage lands on the end record")
                self.assertGreaterEqual(cx.record_ms(end["timestamp"]),
                                        max(cx.record_ms(r["timestamp"]) for r in recs),
                                        "the clock stamp is floored at the turn's newest record")
                assert_chain(self, recs + settle)

    def test_completed_turn_with_a_held_reply_writes_no_second_end(self):
        """The end record is for a completion with NOTHING held (2026-09-23, the post-merge review of the
        restart-cut fix): a held final reply is the turn's end, flushed end_turn with the usage, and no
        empty record follows or replaces it. Passes on stock by design; it guards the new branch.
        The flush that ends the turn marks it settled too (2026-09-23, the fold's verify pass of this
        lane): a repeat of the completion then finds nothing held and writes nothing, where an unmarked
        turn would take a second end, 't1-end' after 'a1'. The other repeats of a completed turn
        (ParseIntegration's double delivery, test_token_usage's) are command last, so this is the one
        that reads the mark a held reply's flush leaves. Red when the mark is set only on the
        nothing-held branch."""
        n = norm()
        recs = feed(n, turn_started("t1"), item_completed(user_item("fix it")),
                    item_completed(agent_item("Fixed.")), token_usage(), turn_completed("t1"))
        self.assertEqual([(r["type"], r["uuid"], r["message"].get("stop_reason")) for r in recs],
                         [("user", "u1", None), ("assistant", "a1", "end_turn")])
        self.assertEqual(recs[-1]["message"]["content"], [{"type": "text", "text": "Fixed."}])
        self.assertEqual(recs[-1]["message"]["usage"]["input_tokens"], 200, "the reply carries the turn's usage")
        self.assertFalse([r["uuid"] for r in recs if r["uuid"].endswith("-end")], "no end record")
        self.assertEqual(feed(n, turn_completed("t1")), [],
                         "a repeat after the held reply ended the turn writes no second end")

    def test_a_completion_after_another_settle_writes_no_end(self):
        """The normalizer's memory of the turns it ended covers every settle (2026-09-23, the post-merge
        review of the restart-cut fix): a turn already ended by an interrupt record, a failure card or a
        terminal error's card writes no empty end when a completed turn/completed follows for it. Not on
        the wire (one turn/completed per turn, and the pinned Turn model carries an error only with status
        failed); pinned so a settle that forgets to mark its turn is caught. Passes on stock, which wrote
        nothing for any completion with nothing held; red when a branch drops its mark."""
        faces = {"interrupted": [turn_completed("t1", status="interrupted")],
                 "failed": [turn_completed("t1", status="failed", error={"message": "boom"})],
                 "terminal error": [("error", {"threadId": TID, "turnId": "t1", "willRetry": False,
                                               "error": {"message": "stream broke"}})]}
        for label, settle in faces.items():
            with self.subTest(label):
                n = norm()
                recs = feed(n, turn_started("t1"), item_completed(user_item("run the tests"), MS), *settle)
                self.assertTrue(recs[-1]["uuid"].startswith(("t1-", "err-t1")), "fixture: %r" % recs[-1]["uuid"])
                self.assertEqual(feed(n, turn_completed("t1")), [], "the turn already ended")

    def test_context_tracking_uses_last_not_cumulative(self):
        n = norm()
        feed(n, token_usage(last_total=54000, window=272000, cum_total=500000))
        self.assertEqual(n.context, (54000, 272000))   # `total` would read 184% full by turn ten


class ReviewRegressions(unittest.TestCase):
    """Record-level pins for the 2026-08-13 adversarial-review findings, and (2026-09-19) for the
    in-turn compaction record. The thread/compacted goldens here and in Chain and ParseIntegration
    pin the DEPRECATED-RUNTIME notification path: Codex 0.153.3 never sends that notification (its
    app-server emits a contextCompaction item on the running turn instead, the tests below), but a
    runtime that does still writes the same boundary through it, once per compaction."""

    def test_double_compaction_unique_boundaries(self):
        """Deprecated-runtime path (2026-09-19): the thread/compacted notification, which Codex
        0.153.3 never sends (it emits the contextCompaction item instead), still writes the boundary
        when no item did."""
        n = norm()
        recs = feed(n,
                    turn_started("t1"),
                    item_completed(user_item("start the refactor", "u1")),
                    item_completed(agent_item("chunk one", "a1")),
                    ("thread/compacted", {"threadId": TID, "turnId": "t1"}),
                    item_completed(agent_item("chunk two", "a2")),
                    ("thread/compacted", {"threadId": TID, "turnId": "t1"}),
                    item_completed(agent_item("done", "a3")),
                    turn_completed("t1"))
        cbs = [r["uuid"] for r in recs if r.get("subtype") == "compact_boundary"]
        self.assertEqual(len(cbs), 2)
        self.assertEqual(len(set(cbs)), 2, "boundary uuids must not collide")
        assert_chain(self, recs)

    def test_compaction_flushes_held_reply_first(self):
        """Deprecated-runtime path (2026-09-19): the thread/compacted notification, which Codex
        0.153.3 never sends (it emits the contextCompaction item instead), still writes the boundary
        when no item did."""
        n = norm()
        recs = feed(n,
                    item_completed(user_item("go", "u1")),
                    item_completed(agent_item("all done", "a1")),
                    ("thread/compacted", {"threadId": TID, "turnId": "t1"}))
        # the held reply is pre-compaction content: it lands BEFORE the boundary, and the stitch
        # points at it (review finding #4 — a same-second tie otherwise steals the reply)
        self.assertEqual([r["type"] for r in recs], ["user", "assistant", "system"])
        self.assertEqual(recs[2]["logicalParentUuid"], recs[1]["uuid"])

    def test_terminal_error_then_failed_settle_single_card(self):
        n = norm()
        recs = feed(n,
                    turn_started("t1"),
                    item_completed(user_item("do a thing", "u1")),
                    ("error", {"threadId": TID, "turnId": "t1", "willRetry": False,
                               "error": {"message": "quota exhausted"}}),
                    turn_completed("t1", status="failed", error={"message": "quota exhausted"}))
        cards = [r for r in recs if r.get("isApiErrorMessage")]
        self.assertEqual(len(cards), 1, "one failure, one card (review finding #5)")
        assert_chain(self, recs)

    def test_two_terminal_errors_keep_chain(self):
        n = norm()
        recs = feed(n,
                    turn_started("t1"),
                    item_completed(user_item("try it", "u1")),
                    ("error", {"threadId": TID, "turnId": "t1", "willRetry": False,
                               "error": {"message": "err one"}}),
                    ("error", {"threadId": TID, "turnId": "t1", "willRetry": False,
                               "error": {"message": "err two"}}))
        assert_chain(self, recs)   # the second settle must uniquify, never self-parent

    def test_declined_command_is_error(self):
        n = norm()
        recs = feed(n, item_completed({"type": "commandExecution", "id": "c1",
                                       "command": "rm -rf /", "status": "declined",
                                       "exitCode": None, "aggregatedOutput": ""}))
        blk = recs[-1]["message"]["content"][0]
        self.assertTrue(blk["is_error"], "a sandbox refusal must never read as success")
        self.assertIn("declined", blk["content"])

    def test_failed_patch_is_error(self):
        n = norm()
        recs = feed(n, item_completed({"type": "fileChange", "id": "f1", "status": "failed",
                                       "changes": [{"path": "/TESTDIR/x.py", "kind": "update",
                                                    "diff": "-a\n+b"}]}))
        blk = recs[-1]["message"]["content"][0]
        self.assertTrue(blk["is_error"])
        self.assertIn("failed", blk["content"])

    def test_usage_never_leaks_across_turns(self):
        n = norm()
        recs = feed(n,
                    turn_started("t1"),
                    item_completed(user_item("one", "u1")),
                    token_usage(inp=111),
                    turn_completed("t1", status="failed", error={"message": "boom"}),
                    turn_started("t2"),
                    item_completed(user_item("two", "u2")),
                    item_completed(agent_item("fine now", "a2")),
                    turn_completed("t2"))
        settle = [r for r in recs if r["type"] == "assistant" and
                  r["message"].get("stop_reason") == "end_turn" and
                  not r.get("isApiErrorMessage")][-1]
        self.assertNotIn("usage", settle["message"], "turn 1's usage on turn 2's settle (finding #9)")

    def test_restart_seed_prevents_replay_damage(self):
        # the file already carries u1 + the c1 tool_use; the process restarted between the
        # command's started and completed (review finding #6)
        n = norm(last_uuid="c1", seen_uuids={"u1", "c1"})
        recs = feed(n,
                    item_completed(user_item("run the suite", "u1")),       # replayed → dropped
                    item_completed({"type": "commandExecution", "id": "c1", "command": "pytest",
                                    "aggregatedOutput": "ok", "exitCode": 0}))
        self.assertEqual(len(recs), 1)                    # just the result — no re-minted call
        self.assertEqual(recs[0]["parentUuid"], "c1")
        self.assertNotEqual(recs[0]["uuid"], "c1")
        assert_chain(self, recs, seed="c1")

    def test_drain_flushes_held_message(self):
        n = norm()
        feed(n, item_completed(agent_item("almost forgot this", "a1")))
        recs = n.drain()
        self.assertEqual(len(recs), 1)
        self.assertIsNone(recs[0]["message"]["stop_reason"])   # the turn genuinely didn't settle
        self.assertEqual(n.drain(), [])

    def test_in_turn_auto_compaction_item_writes_one_boundary(self):
        """THE DEFECT (2026-09-19): Codex 0.153.3 compacts inside a running turn by emitting a
        contextCompaction item on that turn and never sends thread/compacted (deprecated), so a
        session that overflowed mid-turn got no compact_boundary record at all: no divider in the
        chat, an unbroken window for every boundary reader. The item's completed is the exact signal
        (it fires only after the runtime replaced the history) and writes the boundary. Red on stock
        at the count: 0 != 1."""
        n = norm()
        recs = feed(n,
                    turn_started("t1"),
                    item_completed(user_item("start the refactor", "u1"), MS),
                    item_completed(agent_item("chunk one", "a1"), MS + 1000),
                    item_started(compaction_item("cc1"), MS + 5000),
                    item_completed(compaction_item("cc1"), MS + 9000),
                    item_completed(agent_item("chunk two", "a2"), MS + 12000),
                    turn_completed("t1"))
        cbs = [r for r in recs if r.get("subtype") == "compact_boundary"]
        self.assertEqual(len(cbs), 1, "one compaction, one boundary")
        cb = cbs[0]
        self.assertEqual(cb["uuid"], "cc1", "keyed by the wire item id")
        self.assertIsNone(cb["parentUuid"])
        self.assertEqual(cb["logicalParentUuid"], recs[1]["uuid"],
                         "the held reply flushed first; the stitch points at it")
        self.assertEqual(recs[3]["parentUuid"], "cc1", "the continuation chains off the boundary")
        self.assertEqual(cb["compactMetadata"], {"trigger": "auto"})
        self.assertEqual(cb["timestamp"], cx._iso(MS + 9000, lambda: NOW),
                         "the wire's completedAtMs, not the clock")
        self.assertEqual([r["type"] for r in recs], ["user", "assistant", "system", "assistant"])
        self.assertEqual(recs[-1]["message"]["stop_reason"], "end_turn")
        self.assertNotIn("contextCompaction", n.skipped, "written, not counted as skipped vocabulary")
        assert_chain(self, recs)

    def test_in_turn_compaction_item_then_notification_one_boundary(self):
        """A runtime that sends BOTH signals for one compaction (the item, then thread/compacted for
        the same turn) gets one boundary, written by whichever arrives first: boundaries per turn =
        max(items seen, notifications seen). Red on stock at the uuid ('cb-t1' != 'cc1'): the
        notification wrote it because the item wrote nothing. The notification-first order is green
        on stock and pins the mirror."""
        n = norm()
        recs = feed(n,
                    turn_started("t1"),
                    item_completed(user_item("start the refactor", "u1"), MS),
                    item_completed(agent_item("chunk one", "a1"), MS + 1000),
                    item_started(compaction_item("cc1"), MS + 5000),
                    item_completed(compaction_item("cc1"), MS + 9000),
                    ("thread/compacted", {"threadId": TID, "turnId": "t1"}),
                    item_completed(agent_item("chunk two", "a2"), MS + 12000),
                    turn_completed("t1"))
        cbs = [r for r in recs if r.get("subtype") == "compact_boundary"]
        self.assertEqual(len(cbs), 1)
        self.assertEqual(cbs[0]["uuid"], "cc1")
        assert_chain(self, recs)
        # the mirror: notification first, then the item; one boundary, the notification's
        n = norm()
        recs = feed(n,
                    turn_started("t1"),
                    item_completed(user_item("start the refactor", "u1"), MS),
                    item_completed(agent_item("chunk one", "a1"), MS + 1000),
                    ("thread/compacted", {"threadId": TID, "turnId": "t1"}),
                    item_started(compaction_item("cc1"), MS + 5000),
                    item_completed(compaction_item("cc1"), MS + 9000),
                    item_completed(agent_item("chunk two", "a2"), MS + 12000),
                    turn_completed("t1"))
        cbs = [r for r in recs if r.get("subtype") == "compact_boundary"]
        self.assertEqual(len(cbs), 1)
        self.assertEqual(cbs[0]["uuid"], "cb-t1")
        assert_chain(self, recs)

    def test_two_in_turn_compactions_two_boundaries(self):
        """Two compactions in one turn, each as an item followed by a notification, write exactly
        two boundaries named by the item ids (distinct, so the chain never collides). Red on stock
        at the uuid set: the notifications wrote 'cb-t1' and 'cb-t1~1'."""
        n = norm()
        recs = feed(n,
                    turn_started("t1"),
                    item_completed(user_item("start the refactor", "u1"), MS),
                    item_completed(agent_item("chunk one", "a1"), MS + 1000),
                    item_started(compaction_item("cc1"), MS + 5000),
                    item_completed(compaction_item("cc1"), MS + 9000),
                    ("thread/compacted", {"threadId": TID, "turnId": "t1"}),
                    item_completed(agent_item("chunk two", "a2"), MS + 12000),
                    item_started(compaction_item("cc2"), MS + 15000),
                    item_completed(compaction_item("cc2"), MS + 19000),
                    ("thread/compacted", {"threadId": TID, "turnId": "t1"}),
                    item_completed(agent_item("done", "a3"), MS + 20000),
                    turn_completed("t1"))
        cbs = [r["uuid"] for r in recs if r.get("subtype") == "compact_boundary"]
        self.assertEqual(len(cbs), 2)
        self.assertEqual(set(cbs), {"cc1", "cc2"})
        assert_chain(self, recs)

    def test_replayed_compaction_item_writes_no_second_boundary(self):
        """A contextCompaction item re-delivered across a reconnect or restart writes nothing more.
        Three faces: the first delivery wrote the boundary (red on stock at the count, 0 != 1, since
        no item writes there); the file already carries it, a normalizer seeded from the file (green
        on stock); a thread/compacted had already paired it, so the first delivery was skipped (green
        on stock, and the guard the skip path needs: counting alone would let the re-delivery
        outnumber the notification and write a second boundary)."""
        n = norm()
        recs = feed(n,
                    turn_started("t1"),
                    item_completed(user_item("start the refactor", "u1"), MS),
                    item_completed(compaction_item("cc1"), MS + 9000),
                    item_completed(compaction_item("cc1"), MS + 9000),
                    item_completed(agent_item("chunk two", "a2"), MS + 12000),
                    turn_completed("t1"))
        cbs = [r for r in recs if r.get("subtype") == "compact_boundary"]
        self.assertEqual(len(cbs), 1)
        assert_chain(self, recs)
        n = norm(seen_uuids={"cc1"}, last_uuid="a0")
        self.assertEqual(feed(n, item_completed(compaction_item("cc1"), MS + 9000)), [])
        n = norm()
        recs = feed(n,
                    turn_started("t1"),
                    item_completed(user_item("start the refactor", "u1"), MS),
                    ("thread/compacted", {"threadId": TID, "turnId": "t1"}),
                    item_completed(compaction_item("cc1"), MS + 9000),
                    item_completed(compaction_item("cc1"), MS + 9000),
                    item_completed(agent_item("chunk two", "a2"), MS + 12000),
                    turn_completed("t1"))
        cbs = [r["uuid"] for r in recs if r.get("subtype") == "compact_boundary"]
        self.assertEqual(cbs, ["cb-t1"])
        assert_chain(self, recs)

    def test_notification_without_turn_id_always_writes(self):
        """A thread/compacted with NO turnId (the shape a standalone compaction's writer would
        synthesize; every wire notification carries one) is never paired against a turn's items, so
        it always writes, with its own trigger: the dedup keys on the notification's own turnId,
        never on the normalizer's last-turn fallback, which would swallow this boundary whenever that
        turn had carried an in-turn compaction. Red on stock at the COUNT (1 != 2): the item wrote
        nothing, so only the notification's boundary exists."""
        n = norm()
        recs = feed(n,
                    turn_started("t1"),
                    item_completed(user_item("start the refactor", "u1"), MS),
                    item_completed(compaction_item("cc1"), MS + 9000),
                    item_completed(agent_item("chunk two", "a2"), MS + 12000),
                    turn_completed("t1"),
                    ("thread/compacted", {"threadId": TID, "trigger": "manual"}))
        cbs = [r for r in recs if r.get("subtype") == "compact_boundary"]
        self.assertEqual(len(cbs), 2)
        self.assertEqual(cbs[0]["uuid"], "cc1")
        self.assertEqual(cbs[1]["compactMetadata"], {"trigger": "manual"})
        assert_chain(self, recs)

    def test_compaction_counters_never_raise_on_an_unseen_turn(self):
        """The per-turn compaction counters count a turn they have never seen instead of raising: a
        raise inside handle aborts the live turn (the backend's worker interrupts it and writes the
        abandoned card). The item arm with no turn/started before it and a notification for another
        unseen turn each write one boundary. Red on stock at the item half's count (0 != 1)."""
        n = norm()
        recs = feed(n, item_completed(compaction_item("cc7"), MS + 9000, turn="t7"))
        self.assertEqual(len([r for r in recs if r.get("subtype") == "compact_boundary"]), 1)
        more = feed(n, ("thread/compacted", {"threadId": TID, "turnId": "t8"}))
        self.assertEqual(len([r for r in more if r.get("subtype") == "compact_boundary"]), 1)
        assert_chain(self, recs + more)


class ParseIntegration(unittest.TestCase):
    """The design's load-bearing property: the materialized file parses like a Claude transcript."""

    def _parse(self, recs):
        d = Path(tempfile.mkdtemp())
        p = d / ("%s.jsonl" % TID)
        p.write_text("".join(json.dumps(r) + "\n" for r in recs))
        return em.parse_session(str(p), rompuuid=SID, name="cx", dir="/TESTDIR",
                                candidate_files=[str(p)], now=NOW, sdk_human=True)

    def test_two_turns_with_tools(self):
        n = norm()
        ms = MS
        recs = feed(n,
                    turn_started("t1"),
                    item_completed(user_item("add a retry to the fetcher", "u1"), ms),
                    item_completed({"type": "reasoning", "id": "r1", "content": ["Find the fetcher."]},
                                   ms + 1000),
                    item_started({"type": "commandExecution", "id": "c1",
                                  "command": "grep -rn fetch src/"}, ms + 2000),
                    item_completed({"type": "commandExecution", "id": "c1",
                                    "command": "grep -rn fetch src/",
                                    "aggregatedOutput": "src/f.py:12", "exitCode": 0}, ms + 3000),
                    item_completed(agent_item("Added the retry with backoff.", "a1"), ms + 4000),
                    turn_completed("t1"),
                    turn_started("t2"),
                    item_completed(user_item("now add a test for it", "u2"), ms + 60000),
                    item_completed(agent_item("Test added and passing.", "a2"), ms + 61000),
                    turn_completed("t2"))
        s = self._parse(recs)
        self.assertEqual(len(s["turns"]), 2)
        t1, t2 = s["turns"]
        self.assertTrue(t1["ended"] and t2["ended"])
        self.assertEqual(t1["atoms"][0]["author"], "human")          # sdk_human: the human bubble
        types = [b for a in t1["atoms"] for b in em._block_types(a["message"]["content"])]
        self.assertIn("thinking", types)
        self.assertIn("tool_use", types)
        self.assertIn("tool_result", types)
        self.assertEqual(t2["atoms"][-1]["message"]["stop_reason"], "end_turn")

    def test_compaction_survives_parse(self):
        """Deprecated-runtime path (2026-09-19): the thread/compacted notification, which Codex
        0.153.3 never sends (it emits the contextCompaction item instead), still writes the boundary
        when no item did."""
        n = norm()
        recs = feed(n,
                    item_completed(user_item("long refactor", "u1"), MS),
                    item_completed(agent_item("chunk one done", "a1"), MS + 1000),
                    turn_completed("t1"),
                    ("thread/compacted", {"threadId": TID, "turnId": "t2"}),
                    item_completed(user_item("keep going", "u2"), MS + 9000),
                    item_completed(agent_item("chunk two done", "a2"), MS + 10000),
                    turn_completed("t2"))
        s = self._parse(recs)
        texts = [em._text_of(a["message"]["content"])
                 for t in s["turns"] for a in t["atoms"] if a.get("message")]
        # the stitch holds: pre-compaction turns are still on the active path
        self.assertTrue(any("long refactor" in x for x in texts))
        self.assertTrue(any("chunk two done" in x for x in texts))

    def test_error_settle_becomes_error_atom(self):
        n = norm()
        recs = feed(n,
                    item_completed(user_item("do a thing", "u1"), MS),
                    turn_completed("t1", status="failed", error={"message": "boom"}))
        s = self._parse(recs)
        flags = [a.get("isApiError") for t in s["turns"] for a in t["atoms"]]
        self.assertIn(True, flags)

    def test_interrupt_then_next_prompt_opens_its_own_turn(self):
        n = norm()
        recs = feed(n,
                    turn_started("t1"),
                    item_completed(user_item("run it", "u1"), MS),
                    item_started({"type": "commandExecution", "id": "c1", "command": "sleep 99"},
                                 MS + 1000),
                    turn_completed("t1", status="interrupted"),
                    turn_started("t2"),
                    item_completed(user_item("never mind, just lint", "u2"), MS + 9000),
                    item_completed(agent_item("Linted.", "a2"), MS + 10000),
                    turn_completed("t2"))
        s = self._parse(recs)
        # without the interrupt record the second prompt was ABSORBED into the interrupted turn
        # (review finding #2) — it must be its own trigger
        self.assertEqual(len(s["turns"]), 2)
        self.assertEqual(s["turns"][1]["trigger"]["uuid"], "u2")
        self.assertTrue(s["turns"][0]["ended"] and s["turns"][1]["ended"])

    def test_a_turn_ending_on_a_command_ends_and_the_next_prompt_opens_its_own(self):
        """The parse face of the end record (2026-09-23, the post-merge review of the restart-cut
        fix): a completed turn with no final reply reads ended, and the next prompt is its own turn's
        trigger. Red on stock in every shape: one turn, u2 absorbed as mid-turn input, and the first
        turn read open (working) until the second one replied."""
        cmd = {"type": "commandExecution", "id": "c1", "command": "make test"}
        shapes = {
            "command last": [item_started(cmd, MS + 1000),
                             item_completed(dict(cmd, aggregatedOutput="ok", exitCode=0,
                                                 status="completed"), MS + 5000)],
            "file change last": [item_completed({"type": "fileChange", "id": "f1", "status": "completed",
                                                 "changes": [{"path": "/TESTDIR/app.py",
                                                              "kind": {"type": "update"},
                                                              "diff": "-a\n+b"}]}, MS + 2000)],
            "empty final reply": [item_completed(agent_item("", "a1"), MS + 6000)],
            "prompt only": [],
        }
        for label, middle in shapes.items():
            with self.subTest(label):
                n = norm()
                first = feed(n, turn_started("t1"), item_completed(user_item("run the tests", "u1"), MS),
                             *middle, turn_completed("t1"))
                s = self._parse(first)
                self.assertTrue(s["turns"][-1]["ended"], "the completed turn is over, not working")
                recs = first + feed(n,
                                    turn_started("t2"),
                                    item_completed(user_item("now lint", "u2"), MS + 300000),
                                    item_completed(agent_item("Lint is clean.", "a2"), MS + 301000),
                                    turn_completed("t2"))
                s = self._parse(recs)
                self.assertEqual([(t["trigger"] or {}).get("uuid") for t in s["turns"]], ["u1", "u2"])
                self.assertTrue(all(t["ended"] for t in s["turns"]))
                texts = [em._text_of(a["message"]["content"]) for t in s["turns"] for a in t["atoms"]
                         if a.get("message") and a["type"] == "assistant"]
                self.assertEqual([x for x in texts if x], ["Lint is clean."],
                                 "the end record adds no text of its own")

    def test_a_turn_ending_on_a_compaction_ends_in_the_boundarys_turn(self):
        """The compaction-last shape as it truly parses (2026-09-23, the post-merge review of the
        restart-cut fix). The held reply flushes stop null ahead of the boundary, the boundary opens
        its own turn, and the end record lands in THAT turn. So the part before the boundary, [u1,
        a1], reads open in history, exactly as it did before the end record existed and as a Claude
        pre-boundary segment does (test_in_turn_compaction_survives_parse). That is fine: working is
        read from the LAST turn, and the readers that scan history for an ended turn find the
        boundary's. Ending the pre-boundary part would mean stamping a reply end_turn that was not
        the turn's end. Red on stock only at the end record's place: the boundary's turn held the
        boundary alone and already read ended (self-contained)."""
        n = norm()
        recs = feed(n,
                    turn_started("t1"),
                    item_completed(user_item("start the refactor", "u1"), MS),
                    item_completed(agent_item("chunk one done", "a1"), MS + 1000),
                    item_completed(compaction_item("cc1"), MS + 9000),
                    token_usage(),
                    turn_completed("t1"),
                    turn_started("t2"),
                    item_completed(user_item("now write the tests", "u2"), MS + 60000, turn="t2"),
                    item_completed(agent_item("tests written", "a2"), MS + 61000, turn="t2"),
                    turn_completed("t2"))
        assert_chain(self, recs)
        s = self._parse(recs)
        shape = [((t["trigger"] or {}).get("uuid"), [a.get("uuid") for a in t["atoms"]], t["ended"])
                 for t in s["turns"]]
        self.assertEqual(shape, [("u1", ["u1", "a1"], False),
                                 (None, ["cc1", "t1-end"], True),
                                 ("u2", ["u2", "a2"], True)])
        end = next(a for a in s["turns"][1]["atoms"] if a.get("uuid") == "t1-end")
        self.assertEqual(end["message"]["usage"]["input_tokens"], 200, "the turn's usage rides the end")

    def test_a_completion_delivered_twice_writes_no_second_end(self):
        """A turn/completed delivered twice (2026-09-23, the post-merge review of the restart-cut
        fix). Not a live path: the pinned client routes a turn's completion to its registered queue,
        the worker stops reading at the first one and unregisters, and the router drops a completion
        for a turn nobody registered. Were it to happen, the normalizer knows the turn is settled (its
        own in-memory record of the turns it ended, never a uuid in the file, which a repeated turn id
        would collide with), so the repeat writes nothing: the file and its parse are what one delivery
        gives, and the turn's usage rides its one end record."""
        cmd = {"type": "commandExecution", "id": "c1", "command": "make test"}

        def stream(deliveries):
            n = norm()
            first = feed(n, turn_started("t1"), item_completed(user_item("run the tests", "u1"), MS),
                         item_started(cmd, MS + 1000),
                         item_completed(dict(cmd, aggregatedOutput="ok", exitCode=0, status="completed"),
                                        MS + 5000),
                         token_usage(), turn_completed("t1"))
            repeats = [feed(n, turn_completed("t1")) for _ in range(deliveries - 1)]
            rest = feed(n, turn_started("t2"),
                        item_completed(user_item("now lint", "u2"), MS + 300000, turn="t2"),
                        item_completed(agent_item("Lint is clean.", "a2"), MS + 301000, turn="t2"),
                        turn_completed("t2"))
            return first + sum(repeats, []) + rest, repeats

        twice, repeats = stream(2)
        self.assertEqual(repeats, [[]], "the repeat writes no second end")
        once, _ = stream(1)
        self.assertEqual([r["uuid"] for r in twice], [r["uuid"] for r in once])
        assert_chain(self, twice)
        s = self._parse(twice)
        self.assertEqual([((t["trigger"] or {}).get("uuid"), t["ended"]) for t in s["turns"]],
                         [("u1", True), ("u2", True)])
        ends = [a for a in s["turns"][0]["atoms"] if a.get("uuid", "").startswith("t1-end")]
        self.assertEqual([a["uuid"] for a in ends], ["t1-end"])
        self.assertEqual(ends[0]["message"]["usage"]["input_tokens"], 200, "the turn's usage, carried once")

    def test_a_late_completion_for_the_previous_turn_ends_nothing(self):
        """A stale turn/completed (2026-09-23, the post-merge review of the restart-cut fix): t1 settles,
        t2 starts and is running a command, and a completion for t1 arrives. Before the guard the
        nothing-held branch wrote '<t1>-end~1', which ended the CURRENT file turn: the chip read ready
        while the backend worked. The normalizer's own state says t1 is settled and t2 is current, so the
        late completion writes nothing, and t2's usage so far stays for t2's own settle. The second face
        is a t1 whose own completion never came: t2 is still the current turn, so a late t1 completion
        still ends nothing (the file already folded t2's prompt into the open t1, and that merged turn
        is what it would have ended). Not a live path (the pinned router drops a completion for a turn
        nobody registered), which is why the guard is this normalizer's memory and not the file. Red
        before the guard: a record, and t2 read ended."""
        cmd = {"type": "commandExecution", "id": "c2", "command": "make lint"}
        first = [turn_started("t1"),
                 item_completed(user_item("run the tests", "u1"), MS),
                 item_completed({"type": "fileChange", "id": "f1", "status": "completed",
                                 "changes": [{"path": "/TESTDIR/app.py", "kind": {"type": "update"},
                                              "diff": "-a\n+b"}]}, MS + 2000)]
        faces = {"after t1 settled": (first + [turn_completed("t1")], [("u1", True), ("u2", True)]),
                 "t1 never settled": (first, [("u1", True)])}
        for label, (t1, final) in faces.items():
            with self.subTest(label):
                n = norm()
                recs = feed(n, *t1, turn_started("t2"),
                            item_completed(user_item("now lint", "u2"), MS + 300000, turn="t2"),
                            item_started(cmd, MS + 301000, turn="t2"))
                m, p = token_usage()
                recs += feed(n, (m, dict(p, turnId="t2")))
                late = feed(n, turn_completed("t1"))
                self.assertEqual(late, [], "a completion for the previous turn writes no record")
                self.assertFalse(self._parse(recs)["turns"][-1]["ended"], "t2 is still working")
                recs += feed(n,
                             item_completed(dict(cmd, aggregatedOutput="ok", exitCode=0, status="completed"),
                                            MS + 302000, turn="t2"),
                             item_completed(agent_item("Lint is clean.", "a2"), MS + 303000, turn="t2"),
                             turn_completed("t2"))
                assert_chain(self, recs)
                s = self._parse(recs)
                self.assertEqual([((t["trigger"] or {}).get("uuid"), t["ended"]) for t in s["turns"]], final)
                reply = recs[-1]
                self.assertEqual((reply["uuid"], reply["message"]["stop_reason"]), ("a2", "end_turn"))
                self.assertEqual(reply["message"]["usage"]["input_tokens"], 200,
                                 "t2's usage, which the late completion did not take")

    def test_a_turn_with_no_item_at_all_ends_on_its_end_record_alone(self):
        """The triggerless shape (2026-09-23, the post-merge review of the restart-cut fix): turn/started,
        a usage frame and turn/completed, with no item at all, not even the userMessage. Whether the
        app-server ever answers romp's turn/start that way is unverified; the record is kept because it
        carries the turn's usage and lets the restart check (codex_backend._turn_ended_after) see the turn
        ended. At a thread's start the record is the whole turn: no trigger, no work, ended. (Its bar has
        no anchor to name, so the view lands by time, and it arms no nudge: test_kernel's
        CodexEndRecordAnchors and test_nudge_injected_turn_arm's EndOnlyTurnArmsNothing.) After an ended
        turn the record joins that turn, which stays ended; no turn of its own opens."""
        n = norm()
        recs = feed(n, turn_started("t1"), token_usage(), turn_completed("t1"))
        self.assertEqual([(r["type"], r["uuid"], r["message"]["content"], r["message"]["stop_reason"])
                          for r in recs], [("assistant", "t1-end", [], "end_turn")])
        self.assertEqual(recs[0]["message"]["usage"]["input_tokens"], 200)
        m, p = token_usage()
        recs += feed(n, turn_started("t2"),
                     item_completed(user_item("now lint", "u2"), MS + 300000, turn="t2"),
                     item_completed(agent_item("Lint is clean.", "a2"), MS + 301000, turn="t2"),
                     (m, dict(p, turnId="t2")), turn_completed("t2"))
        assert_chain(self, recs)
        s = self._parse(recs)
        self.assertEqual([((t["trigger"] or {}).get("uuid"), [a.get("uuid") for a in t["atoms"]], t["ended"])
                          for t in s["turns"]],
                         [(None, ["t1-end"], True), ("u2", ["u2", "a2"], True)])
        after = recs + feed(n, turn_started("t3"), (m, dict(p, turnId="t3")), turn_completed("t3"))
        s = self._parse(after)
        self.assertEqual([((t["trigger"] or {}).get("uuid"), [a.get("uuid") for a in t["atoms"]], t["ended"])
                          for t in s["turns"]],
                         [(None, ["t1-end"], True), ("u2", ["u2", "a2", "t3-end"], True)])

    def test_double_compaction_keeps_early_history(self):
        """Deprecated-runtime path (2026-09-19): the thread/compacted notification, which Codex
        0.153.3 never sends (it emits the contextCompaction item instead), still writes the boundary
        when no item did."""
        n = norm()
        recs = feed(n,
                    turn_started("t1"),
                    item_completed(user_item("start the refactor", "u1"), MS),
                    item_completed(agent_item("chunk one", "a1"), MS + 1000),
                    ("thread/compacted", {"threadId": TID, "turnId": "t1"}),
                    item_completed(agent_item("chunk two", "a2"), MS + 9000),
                    ("thread/compacted", {"threadId": TID, "turnId": "t1"}),
                    item_completed(agent_item("done", "a3"), MS + 20000),
                    turn_completed("t1"))
        s = self._parse(recs)
        texts = [em._text_of(a["message"]["content"])
                 for t in s["turns"] for a in t["atoms"] if a.get("message")]
        # colliding boundary uuids used to orphan everything before the first compaction
        self.assertTrue(any("start the refactor" in x for x in texts))
        self.assertTrue(any("done" in x for x in texts))

    def test_in_turn_compaction_survives_parse(self):
        """An in-turn compaction (the contextCompaction item on the running turn) parses like a
        Claude one: the boundary is an atom, both sides of it stay on the active path, and the
        boundary opens its own turn that carries the continuation and reads ended. Only the
        boundary's turn is asserted ended: the pre-boundary reply flushed with stop null, so its
        turn reads open, as a Claude pre-boundary segment does. Red on stock: no boundary atom."""
        n = norm()
        recs = feed(n,
                    turn_started("t1"),
                    item_completed(user_item("start the refactor", "u1"), MS),
                    item_completed(agent_item("chunk one done", "a1"), MS + 1000),
                    item_started(compaction_item("cc1"), MS + 5000),
                    item_completed(compaction_item("cc1"), MS + 9000),
                    item_completed(agent_item("chunk two done", "a2"), MS + 12000),
                    turn_completed("t1"))
        s = self._parse(recs)
        atoms = [a for t in s["turns"] for a in t["atoms"]]
        self.assertTrue(any(a.get("subtype") == "compact_boundary" for a in atoms),
                        "the boundary is an atom")
        texts = [em._text_of(a["message"]["content"]) for a in atoms if a.get("message")]
        self.assertTrue(any("start the refactor" in x for x in texts))
        self.assertTrue(any("chunk two done" in x for x in texts))
        bt = next(t for t in s["turns"] if t["atoms"][0].get("subtype") == "compact_boundary")
        self.assertTrue(any("chunk two done" in em._text_of(a["message"]["content"])
                            for a in bt["atoms"] if a.get("message")),
                        "the continuation lands in the boundary's own turn")
        self.assertTrue(bt["ended"], "the continuation's end_turn ends that turn")

    def test_pre_turn_compaction_keeps_the_prompt_as_trigger(self):
        """The common Codex shape: a turn that ended over the limit compacts at the START of the
        next one, so the contextCompaction item completes BEFORE that turn's userMessage is recorded.
        The parse yields a boundary-only turn and then the prompt's own turn with the prompt as its
        trigger. The prompt repeats no earlier text, so this golden holds with or without the read
        side's replay-window change; the repeated-prompt case is the next golden's. Red on stock: no
        boundary turn precedes the prompt's."""
        n = norm()
        recs = feed(n,
                    turn_started("t1"),
                    item_completed(user_item("start the refactor", "u1"), MS),
                    item_completed(agent_item("chunk one done", "a1"), MS + 1000),
                    turn_completed("t1"),
                    turn_started("t2"),
                    item_started(compaction_item("cc2"), MS + 5000, turn="t2"),
                    item_completed(compaction_item("cc2"), MS + 9000, turn="t2"),
                    item_completed(user_item("now write the tests", "u2"), MS + 9500, turn="t2"),
                    item_completed(agent_item("tests written", "a2"), MS + 12000, turn="t2"),
                    turn_completed("t2"))
        s = self._parse(recs)
        trig = [(t["trigger"] or {}).get("uuid") for t in s["turns"]]
        self.assertIn("u2", trig, "the prompt after a pre-turn compaction is still a trigger")
        i = trig.index("u2")
        self.assertTrue(i > 0 and s["turns"][i - 1]["atoms"][0].get("subtype") == "compact_boundary",
                        "a boundary-only turn precedes the prompt's")
        self.assertEqual(len(s["turns"]), 3)
        self.assertTrue(all(t["ended"] for t in s["turns"]))

    def test_pre_turn_compaction_repeated_prompt_stays_the_trigger(self):
        """The same pre-turn shape with the second prompt repeating the first VERBATIM (the live
        case: a canned follow-up sent more than once, "continue" twice). The parser's post-compaction
        replay guard once armed at every attached boundary and dropped the next user record whose
        text it had already seen, a guard built for the Claude CLI's boundary, summary, replayed-tail
        shape; a Codex boundary is followed directly by the person's next prompt, with no summary
        record between, so that prompt vanished from the chat and the turns and its reply filed
        triggerless under the boundary's turn. This golden pins the landing order (2026-09-19): it
        is red on a tree that writes the Codex boundary without the event-model change that arms the
        guard on the summary record, and green stacked on it, so a wrong merge order fails here
        instead of dropping prompts. It also cross-pins the boundary shape the normalizer writes
        against the parser, which that change's own test hand-builds."""
        n = norm()
        recs = feed(n,
                    turn_started("t1"),
                    item_completed(user_item("start the refactor", "u1"), MS),
                    item_completed(agent_item("chunk one done", "a1"), MS + 1000),
                    turn_completed("t1"),
                    turn_started("t2"),
                    item_started(compaction_item("cc2"), MS + 5000, turn="t2"),
                    item_completed(compaction_item("cc2"), MS + 9000, turn="t2"),
                    item_completed(user_item("start the refactor", "u2"), MS + 9500, turn="t2"),
                    item_completed(agent_item("chunk two done", "a2"), MS + 12000, turn="t2"),
                    turn_completed("t2"))
        s = self._parse(recs)
        atoms = [a["uuid"] for t in s["turns"] for a in t["atoms"]]
        self.assertIn("u2", atoms, "the repeated prompt is an atom, not a dropped replay")
        trig = [(t["trigger"] or {}).get("uuid") for t in s["turns"]]
        self.assertIn("u2", trig, "the repeated prompt triggers its own turn")
        i = trig.index("u2")
        self.assertTrue(i > 0 and s["turns"][i - 1]["atoms"][0].get("subtype") == "compact_boundary",
                        "a boundary-only turn precedes the prompt's")
        self.assertTrue(any("chunk two done" in em._text_of(a["message"]["content"])
                            for a in s["turns"][i]["atoms"] if a.get("message")),
                        "the reply lands in the repeated prompt's own turn, not the boundary's")
        self.assertEqual(len(s["turns"]), 3)
        self.assertTrue(all(t["ended"] for t in s["turns"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)

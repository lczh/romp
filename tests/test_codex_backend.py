#!/usr/bin/env python3
"""CodexBackend contract tests — a scripted FAKE client (no SDK, no network, no login) drives the
backend through spawn/send/steer/interrupt/kill/resume and pins: the worker's turn loop writes the
materialized transcript, state transitions are event-based, the uuid chain survives a backend
restart (the _tail_state re-anchor), Claude-only knobs refuse loudly, and a missing `codex login`
surfaces as launch_error text instead of a silent non-start. All data synthetic per CLAUDE.md.

Run:    python3 tests/test_codex_backend.py
"""
import contextlib
import errno
import json
import os
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from romp_load import load_source

from tests.conftest import thread_census, wait_for_census
from pathlib import Path
from types import SimpleNamespace

HERE = os.path.dirname(os.path.realpath(__file__))
ROOT = os.path.dirname(HERE)

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()
os.environ.pop("ROMP_STATE_DIR", None)
cb = load_source("romp_codex_backend", os.path.join(ROOT, "kernel", "codex_backend.py"))
sb = load_source("romp_session_backend", os.path.join(ROOT, "kernel", "session_backend.py"))
em = load_source("romp_event_model", os.path.join(ROOT, "bin", "romp-event-model"))


MODEL_CHOICES = [{"value": "gpt-5-test", "model": "gpt-5-test", "label": "GPT-5 Test", "isDefault": True,
                  "efforts": [{"value": v, "label": v, "sub": ""} for v in ("low", "medium", "high", "xhigh")]}]

@contextlib.contextmanager
def _disk_full(nf):
    """ENOSPC beneath the REAL names writer: the publish (os.replace onto names/<sid>) fails, and an
    in-place write to that file does what ENOSPC does to one — truncates, then fails. Every other path
    proceeds, so only the writer under test, and any restore aimed at its file, feel the full disk."""
    want = os.path.realpath(str(nf))
    real_replace, real_wb = os.replace, Path.write_bytes

    def replace(src, dst, *a, **k):
        if os.path.realpath(str(dst)) == want:
            raise OSError(28, "No space left on device")
        return real_replace(src, dst, *a, **k)

    def write_bytes(self, data, *a, **k):
        if os.path.realpath(str(self)) == want:
            open(self, "w").close()
            raise OSError(28, "No space left on device")
        return real_wb(self, data, *a, **k)
    with mock.patch.object(os, "replace", replace), mock.patch.object(Path, "write_bytes", write_bytes):
        yield


def until(fn, timeout=5.0, step=0.01):
    dl = time.time() + timeout
    while time.time() < dl:
        if fn():
            return True
        time.sleep(step)
    return False


def registry_queue_entries(rows, sid):
    """Canonical durable entries; tests that seed the legacy schema may still contain strings."""
    return [entry if isinstance(entry, dict) else {"id": None, "text": entry}
            for entry in rows[sid].get("queue", [])]


def registry_queue_texts(rows, sid):
    return [entry["text"] for entry in registry_queue_entries(rows, sid)]


class _Payload:
    def __init__(self, d):
        self._d = d

    def model_dump(self, by_alias=True, mode=None):
        return self._d


def note(method, params):
    return SimpleNamespace(method=method, payload=_Payload(params))


_CLIENTS = []                    # every FakeClient made by this module
_BACKENDS = []                   # every CodexBackend made by this module
_CENSUS0 = []
_ORIG_INIT = []


def setUpModule():
    # Residue hygiene (T282): each backend this module builds starts a global pump per client and a worker per
    # session, daemon threads that parked on the fake client forever and outlived the module (64 of them under
    # the full suite). Every backend and client is recorded here and ended in tearDownModule, which then pins
    # the thread census back to what it was when the module started.
    _CENSUS0[:] = [thread_census()]
    orig = cb.CodexBackend.__init__

    def recording_init(self, *a, **k):
        orig(self, *a, **k)
        _BACKENDS.append(self)
    _ORIG_INIT[:] = [orig]
    cb.CodexBackend.__init__ = recording_init


def tearDownModule():
    cb.CodexBackend.__init__ = _ORIG_INIT[0]
    for be in _BACKENDS:
        for _, sess in be._session_items():          # a worker returns when it wakes to a dead session
            with sess.lock:
                sess.dead = True
            sess.kick.set()
    for c in _CLIENTS:
        c.close()                                    # a pump returns when its client reads as closed
    _BACKENDS.clear(); _CLIENTS.clear()
    left = wait_for_census(_CENSUS0[0], timeout=10)
    assert left == [], "threads outlived this module: %r" % left


class _InternalRpcError(RuntimeError):
    """The pinned SDK's InternalRpcError shape (code -32603): what the app-server's refusal of a turn/start during a
    compaction turn arrives as (live probe of runtime 0.153.3, 2026-09-19)."""
    def __init__(self, message):
        super().__init__("JSON-RPC error -32603: %s" % message)
        self.code = -32603
        self.message = message
_InternalRpcError.__name__ = "InternalRpcError"

COMPACT_REFUSAL = "failed to submit turn input: ActiveTurnNotSteerable { turn_kind: Compact }"   # verbatim from the wire


class FakeClient:
    """Scripted app-server: turn_start opens a queue and streams either the injected script or a
    default echo turn (userMessage + agentMessage + tokenUsage + completed). `compacting` makes turn_start
    answer the app-server's Compact refusal instead (2026-09-19), after running `refusal_hook` when a test sets
    one (the reorder case pushes the compaction's statuses onto the global queue there); thread_compact records
    and answers the empty ack; push_global feeds the GLOBAL queue, the one the pinned client's router hands
    _global_pump, never a registered turn."""

    def __init__(self):
        self.calls = []
        self.turn_queues = {}
        self.scripts = []           # each turn_start pops one, [] → default echo turn
        self.hold_open = False      # script the turn to stay open (steer/interrupt tests)
        self.compacting = False     # turn_start answers the Compact refusal while set (2026-09-19)
        self.refusal_hook = None    # run before that refusal is raised
        self.steer_ids = []         # the id each steer carried, which the item that lands it carries back as clientId
        self._n = 0
        self._global = queue.Queue()
        self._closed = False
        _CLIENTS.append(self)       # every client ever made is closed when the module ends (T282)

    # bookkeeping helpers ------------------------------------------------------------------
    def _rec(self, name, *a):
        self.calls.append((name,) + a)

    def called(self, name):
        return [c for c in self.calls if c[0] == name]

    # client surface the backend uses ------------------------------------------------------
    def account_read(self, *a, **k):
        self._rec("account_read")
        return SimpleNamespace(requires_openai_auth=False, account={"ok": True})

    def initialize(self):
        self._rec("initialize")

    def close(self):
        self._rec("close")
        self._closed = True
        self._global.put(None)      # wakes the backend's global pump, which reads the close and stops (T282)

    def thread_start(self, params=None):
        self._rec("thread_start", params)
        return SimpleNamespace(thread=SimpleNamespace(id="T-%d" % len(self.called("thread_start"))),
                               model="gpt-5-test")

    def thread_resume(self, tid, params=None):
        self._rec("thread_resume", tid, params)
        return SimpleNamespace(thread=SimpleNamespace(id=tid))

    def thread_set_name(self, tid, name):
        self._rec("thread_set_name", tid, name)

    def thread_compact(self, tid):
        self._rec("thread_compact", tid)
        return SimpleNamespace()    # the ack is {} on the wire: queued, nothing more (2026-09-19)

    def push_global(self, method, params):
        self._global.put(note(method, params))

    def model_page(self):
        """model/list's page in wire names: the catalog reads it raw through _request_raw (2026-11-17). Tests swap
        this method for another page or a raise."""
        return {"data": [
            {"id": "gpt-5-test", "displayName": "GPT-5 Test", "hidden": False, "isDefault": True,
             "supportedReasoningEfforts": [{"reasoningEffort": v, "description": ""}
                                           for v in ("low", "medium", "high", "xhigh")]},
            {"id": "gpt-5-hidden", "displayName": "Hidden", "hidden": True}]}

    def _request_raw(self, method, params=None):
        if method == "turn/steer":
            # raw for the id the pinned turn_steer has no place for (CodexBackend._steer, 2026-12-28)
            self.steer_ids.append(params["clientUserMessageId"])
            return self.turn_steer(params["threadId"], params["expectedTurnId"], params["input"])
        if method != "model/list":
            raise AssertionError("the backend made an unscripted raw request: %s" % method)
        self._rec("model_list", params)
        return self.model_page()

    def turn_start(self, tid, input_items, params=None):
        if self.compacting:
            self._rec("turn_start", tid, input_items, params, None)
            if self.refusal_hook:
                self.refusal_hook()
            raise _InternalRpcError(COMPACT_REFUSAL)
        self._n += 1
        turn_id = "t-%d" % self._n
        self._rec("turn_start", tid, input_items, params, turn_id)
        q = queue.Queue()
        self.turn_queues[turn_id] = q
        script = self.scripts.pop(0) if self.scripts else None
        ms = 1781100000000 + self._n * 100000
        text = " ".join(i.get("text", "") for i in input_items)
        if script is None:
            # the app-server's shape: ONE userMessage item carrying the turn's input list, an entry per
            # input (the worker sends one input per queued send), never the inputs joined into one text
            script = [
                ("item/completed", {"threadId": tid, "turnId": turn_id, "completedAtMs": ms,
                                    "item": {"type": "userMessage", "id": "u-%d" % self._n,
                                             "content": list(input_items)}}),
                ("item/completed", {"threadId": tid, "turnId": turn_id, "completedAtMs": ms + 1000,
                                    "item": {"type": "agentMessage", "id": "a-%d" % self._n,
                                             "text": "ack: " + text}}),
                ("thread/tokenUsage/updated",
                 {"threadId": tid, "turnId": turn_id,
                  "tokenUsage": {"last": {"inputTokens": 900, "outputTokens": 40,
                                          "cachedInputTokens": 500, "reasoningOutputTokens": 10,
                                          "totalTokens": 54400},
                                 "total": {"inputTokens": 9000, "outputTokens": 400,
                                           "cachedInputTokens": 5000,
                                           "reasoningOutputTokens": 100, "totalTokens": 500000},
                                 "modelContextWindow": 272000}}),
                ("turn/completed", {"threadId": tid,
                                    "turn": {"id": turn_id, "items": [], "status": "completed"}}),
            ]
        opener = next((p["item"] for _, p in script if (p.get("item") or {}).get("type") == "userMessage"), None)
        if opener is not None:           # the runtime's: the opening texts' item carries the request's id (2026-12-28)
            opener.setdefault("clientId", (params or {}).get("clientUserMessageId"))
        for m, p in script:
            q.put(note(m, p))
        if not self.hold_open and not any(m == "turn/completed" for m, _ in script):
            q.put(note("turn/completed", {"threadId": tid,
                                          "turn": {"id": turn_id, "items": [],
                                                   "status": "completed"}}))
        return SimpleNamespace(turn=SimpleNamespace(id=turn_id))

    def next_turn_notification(self, turn_id):
        return self.turn_queues[turn_id].get(timeout=10)

    def unregister_turn_notifications(self, turn_id):
        self._rec("unregister", turn_id)

    def turn_steer(self, tid, expected_turn_id, input_items):
        self._rec("turn_steer", tid, expected_turn_id, input_items)

    def turn_interrupt(self, tid, turn_id):
        self._rec("turn_interrupt", tid, turn_id)
        self.turn_queues[turn_id].put(note("turn/completed",
                                           {"threadId": tid,
                                            "turn": {"id": turn_id, "items": [],
                                                     "status": "interrupted"}}))

    def next_notification(self):
        n = self._global.get()      # parks the backend's global pump until a notification or the close
        if n is None or self._closed:
            raise RuntimeError("client closed")   # the pump logs "global pump stopped" and returns
        return n


def build(tmp=None, factory=None, **kw):
    tmp = tmp or tempfile.mkdtemp()
    fake = FakeClient()
    be = cb.CodexBackend(tmp, client_factory=(factory or (lambda: fake)), **kw)   # kw: postal=, log= (2026-09-19)
    return be, fake, tmp


class Conformance(unittest.TestCase):
    def test_every_abstract_method_exists(self):
        missing = [m for m in sb.SessionBackend.__abstractmethods__
                   if not callable(getattr(cb.CodexBackend, m, None))]
        self.assertEqual(missing, [], "CodexBackend must duck-type the full ABC")

    def test_only_deterministic_rpc_rejections_park(self):
        def error_type(name, code, message):
            cls = type(name, (RuntimeError,), {})
            err = cls(message)
            err.code, err.message = code, message
            return err

        self.assertTrue(cb._is_permanent_request_rejection(
            error_type("InvalidParamsError", -32602, "invalid model")))
        self.assertTrue(cb._is_permanent_request_rejection(
            error_type("CodexRpcError", -32000, "model gpt-x is not supported for this account")))
        self.assertFalse(cb._is_permanent_request_rejection(
            error_type("InternalRpcError", -32603, "internal error")))
        self.assertFalse(cb._is_permanent_request_rejection(
            error_type("CodexRpcError", -32001, "temporary backend failure")))

    def test_only_an_unreadable_success_reply_is_a_response_model_mismatch(self):
        # The pinned SDK validates a success reply against its generated models after the app-server
        # has acted on the request, and raises pydantic's ValidationError when the models predate what
        # the reply carries. The predicate must match exactly that class and nothing else the RPC layer
        # can raise: a transient RuntimeError keeps its retry, a JsonRpcError keeps its park, a class
        # named ValidationError without errors() is not the SDK's, a class carrying errors() under
        # another name is not either, and the match itself is never a permanent request rejection.
        def error_type(name, text, **attrs):
            return type(name, (RuntimeError,), attrs)(text)

        mismatch = error_type("ValidationError", "2 validation errors for ThreadResumeResponse",
                              errors=lambda self: [{"loc": ("thread",), "type": "missing"}] * 2)
        self.assertTrue(cb._is_response_model_mismatch(mismatch))
        self.assertFalse(cb._is_permanent_request_rejection(mismatch))
        self.assertFalse(cb._is_response_model_mismatch(RuntimeError("synthetic transient resume failure")))
        self.assertFalse(cb._is_response_model_mismatch(
            error_type("JsonRpcError", "thread not found", code=-32600, message="thread not found")))
        self.assertFalse(cb._is_response_model_mismatch(
            error_type("ValidationError", "a lookalike without errors()")))
        self.assertFalse(cb._is_response_model_mismatch(
            error_type("LooksLikeValidation", "the class name is the SDK's contract",
                       errors=lambda self: [])))

    def test_the_mismatch_line_names_the_sdk_in_use_and_the_failing_items_by_position(self):
        # The one line the resume tolerance logs must name the SDK that raised (the installed
        # distribution's version, since an already-importable copy wins over codexvenv and need not be
        # the pin; the pin, worded as the pin, only when no version reads) and the thread items that
        # failed, by position and each once. Never the first error's location: the item union is plain,
        # pydantic reports members in declaration order, so every unknown item fails first on the first
        # member's own field, and never an input, which for a 'missing' error is the whole item.
        with mock.patch.object(cb, "_installed_sdk_version", lambda: "0.147.0"):
            self.assertEqual(cb._sdk_for_mismatch_log(), "the installed SDK (openai-codex 0.147.0)")
        with mock.patch.object(cb, "_installed_sdk_version", lambda: None):
            self.assertEqual(cb._sdk_for_mismatch_log(), "the pinned SDK (%s)" % cb.SDK_PIN)

        def mismatch(errs):
            return type("ValidationError", (ValueError,),
                        {"errors": lambda self: errs, "error_count": lambda self: len(errs)})()

        def under(turn, item, member, field, kind="missing"):
            return {"type": kind, "input": {"text": "SYNTHETIC-ITEM-INPUT-NEVER-LOGGED"},
                    "loc": ("thread", "turns", turn, "items", item, member, field), "msg": "synthetic"}

        one_item = mismatch([under(0, 26, "UserMessageThreadItem", "content"),
                             under(0, 26, "SubAgentActivityThreadItem", "kind", "enum")])
        self.assertEqual(cb._response_model_mismatch_summary(one_item),
                         "2 validation errors over 1 item (thread.turns.0.items.26)")
        two_items = mismatch([under(0, 3, "UserMessageThreadItem", "content"),
                              under(0, 3, "SubAgentActivityThreadItem", "kind", "enum"),
                              under(2, 0, "UserMessageThreadItem", "content"),
                              {"type": "missing", "input": {}, "loc": ("thread", "sessionId"), "msg": "synthetic"}])
        self.assertEqual(cb._response_model_mismatch_summary(two_items),
                         "4 validation errors over 2 items (thread.turns.0.items.3, thread.turns.2.items.0) "
                         "and 1 outside the items")
        top_level = mismatch([{"type": "missing", "input": {}, "loc": ("thread",), "msg": "synthetic"}])
        self.assertEqual(cb._response_model_mismatch_summary(top_level),
                         "1 validation error, none under a thread item")
        many = mismatch([under(t, 0, "UserMessageThreadItem", "content") for t in range(15)])
        summary = cb._response_model_mismatch_summary(many)
        self.assertTrue(summary.startswith("15 validation errors over 15 items (thread.turns.0.items.0, "), summary)
        self.assertTrue(summary.endswith("thread.turns.11.items.0, and 3 more)"), summary)
        for text in (cb._response_model_mismatch_summary(one_item), summary):
            self.assertNotIn("SYNTHETIC-ITEM-INPUT-NEVER-LOGGED", text)
            self.assertNotIn("UserMessageThreadItem", text)


    def test_an_unreadable_account_reply_is_logged_by_count_never_by_its_contents(self):
        # Runtime 0.166.0+ can answer account/read with a plan type or account kind SDK 0.144.4 has no member for
        # (2026-11-17). pydantic's text quotes the failing input, here the account record itself, so the login
        # check names the failure by count and skips; any other failure keeps its own text.
        logged = []
        be, _, _ = build(log=logged.append)
        errs = [{"type": "enum", "loc": ("account", "chatgpt", "planType"), "msg": "synthetic",
                 "input": {"email": "SYNTHETIC-ACCOUNT-NEVER-LOGGED", "planType": "future-plan"}}]
        unreadable = type("ValidationError", (ValueError,), {
            "errors": lambda self: errs, "error_count": lambda self: 1,
            "__str__": lambda self: "1 validation error for GetAccountResponse SYNTHETIC-ACCOUNT-NEVER-LOGGED"})()

        def raise_(e):
            raise e
        be._check_auth(SimpleNamespace(account_read=lambda: raise_(unreadable)))
        self.assertEqual(len(logged), 1)
        self.assertNotIn("SYNTHETIC-ACCOUNT-NEVER-LOGGED", logged[0])
        self.assertTrue(logged[0].startswith("account_read: ") and "login check is skipped" in logged[0], logged[0])
        be._check_auth(SimpleNamespace(account_read=lambda: raise_(RuntimeError("synthetic pipe closed"))))
        self.assertEqual(logged[1], "account_read failed: synthetic pipe closed")


class ApprovalModes(unittest.TestCase):
    def test_auto_mode_persists_and_is_sent_on_resume_and_every_turn(self):
        be, fake, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        self.assertEqual(be.live_sessions()[sid]["mode"], "sandboxed")
        self.assertTrue(be.set_mode(sid, "auto"))
        restored = cb.CodexBackend(tmp, client_factory=lambda: fake)
        self.assertEqual(restored.live_sessions()[sid]["mode"], "auto")
        for text in ("first synthetic turn", "second synthetic turn"):
            self.assertTrue(restored.send(sid, text))
            self.assertTrue(until(lambda: not restored.busy(sid)))
        requests = [c[2] for c in fake.called("thread_resume")]
        requests += [c[3] for c in fake.called("turn_start")]
        self.assertEqual(len(requests), 3)
        for params in requests:
            self.assertEqual(params["approvalPolicy"], "on-request")
            self.assertEqual(params["approvalsReviewer"], "auto_review")
            self.assertEqual(params["permissions"], cb.WORKSPACE_PERMISSION)
            self.assertEqual(params["runtimeWorkspaceRoots"], ["/TESTDIR"])
            self.assertNotIn("sandboxPolicy", params)
        restored.kill(sid)

    def test_switch_back_resets_reviewer_and_legacy_rows_stay_sandboxed(self):
        be, fake, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.set_mode(sid, "auto"))
        self.assertTrue(be.set_mode(sid, "sandboxed"))
        self.assertTrue(be.send(sid, "synthetic turn"))
        self.assertTrue(until(lambda: not be.busy(sid)))
        params = fake.called("turn_start")[-1][3]
        self.assertEqual(params["approvalPolicy"], "never")
        self.assertEqual(params["approvalsReviewer"], "user")
        be.kill(sid)
        rows = json.loads(be._reg_path().read_text())
        rows[sid].pop("mode")
        be._reg_path().write_text(json.dumps(rows))
        restored = cb.CodexBackend(tmp, client_factory=lambda: fake)
        self.assertEqual(restored._sessions[sid].mode, "sandboxed")

    def test_pending_session_recovery_uses_selected_mode(self):
        def unavailable():
            raise RuntimeError("synthetic unavailable client")
        be, _, tmp = build(factory=unavailable)
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.set_mode(sid, "auto"))
        fake = FakeClient()
        restored = cb.CodexBackend(tmp, client_factory=lambda: fake)
        self.assertTrue(restored.send(sid, "synthetic recovery"))
        self.assertTrue(until(lambda: not restored.busy(sid)))
        params = fake.called("thread_start")[-1][1]
        self.assertEqual(params["approvalPolicy"], "on-request")
        self.assertEqual(params["approvalsReviewer"], "auto_review")
        restored.kill(sid)

    def test_pending_session_recovery_keeps_the_picked_model(self):
        # a model picked while the row was still a placeholder vanished at the first send:
        # thread/start went out without it, and the server's reply (its default, never empty)
        # overwrote the pick in memory and in the registry, so the turn ran on the default and
        # the picker showed it, with no word to the user
        def unavailable():
            raise RuntimeError("synthetic unavailable client")
        be, _, tmp = build(factory=unavailable)
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.set_model(sid, "gpt-5-picked"))
        fake = FakeClient()
        restored = cb.CodexBackend(tmp, client_factory=lambda: fake)
        try:
            self.assertTrue(restored.send(sid, "synthetic recovery"))
            self.assertTrue(until(lambda: not restored.busy(sid)))
            self.assertEqual(fake.called("turn_start")[-1][3].get("model"), "gpt-5-picked",
                             "the turn runs on the pick, not the server's default")
            self.assertEqual(restored.live_sessions()[sid]["model"], "gpt-5-picked")
            rows = json.loads(restored._reg_path().read_text())
            self.assertEqual(rows[sid]["model"], "gpt-5-picked", "the registry keeps the pick")
            self.assertEqual(fake.called("thread_start")[-1][1].get("model"), "gpt-5-picked",
                             "the thread is created on the pick")
        finally:
            restored.kill(sid)

    def test_failed_placeholder_recovery_keeps_the_picked_model(self):
        # the same loss without a restart: thread/start raised at spawn (a failed- row on a live
        # client), the user picked a model on the idle row, then sent
        class BoomOnce(FakeClient):
            def __init__(self):
                super().__init__()
                self.boom = True

            def thread_start(self, params=None):
                if self.boom:
                    self.boom = False
                    raise RuntimeError("synthetic thread/start failure")
                return super().thread_start(params)
        fake = BoomOnce()
        be, _, _ = build(factory=lambda: fake)
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be._sessions[sid].tid.startswith("failed-"))
        self.assertTrue(be.set_model(sid, "gpt-5-picked"))
        try:
            self.assertTrue(be.send(sid, "synthetic recovery"))
            self.assertTrue(until(lambda: not be.busy(sid)))
            self.assertEqual(fake.called("turn_start")[-1][3].get("model"), "gpt-5-picked")
            self.assertEqual(be.live_sessions()[sid]["model"], "gpt-5-picked")
            self.assertEqual(fake.called("thread_start")[-1][1].get("model"), "gpt-5-picked")
        finally:
            be.kill(sid)

    def test_model_picked_while_the_thread_is_being_created_stays_picked(self):
        # the create RPC runs under mode_lock alone and set_model takes the session lock alone, so
        # a pick can land while thread/start is in flight; the reply must read the live model, not
        # the snapshot the params were built from, or the server's default overwrites that pick
        class Holding(FakeClient):
            def __init__(self):
                super().__init__()
                self.entered = threading.Event()
                self.release = threading.Event()

            def thread_start(self, params=None):
                self.entered.set()
                assert self.release.wait(timeout=10), "the create was never released"
                return super().thread_start(params)
        def unavailable():
            raise RuntimeError("synthetic unavailable client")
        be, _, tmp = build(factory=unavailable)
        sid = be.spawn("web", "/TESTDIR")
        fake = Holding()
        restored = cb.CodexBackend(tmp, client_factory=lambda: fake)
        try:
            self.assertEqual(restored._sessions[sid].model, "", "no pick before the send")
            self.assertTrue(restored.send(sid, "synthetic recovery"))
            self.assertTrue(fake.entered.wait(timeout=5), "thread/start never went out")
            self.assertTrue(restored.set_model(sid, "gpt-5-picked"))
            fake.release.set()
            self.assertTrue(until(lambda: not restored.busy(sid)))
            self.assertNotIn("model", fake.called("thread_start")[-1][1],
                             "the pick landed after the create went out")
            self.assertEqual(fake.called("turn_start")[-1][3].get("model"), "gpt-5-picked",
                             "the turn runs on the pick that landed during the create")
            self.assertEqual(restored.live_sessions()[sid]["model"], "gpt-5-picked")
            rows = json.loads(restored._reg_path().read_text())
            self.assertEqual(rows[sid]["model"], "gpt-5-picked", "the registry keeps the pick")
        finally:
            fake.release.set()             # a failure above must not leave the worker parked
            restored.kill(sid)

    def test_mode_change_refuses_inflight_turn_and_rolls_back_failed_save(self):
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        s = be._sessions[sid]
        with s.mode_lock:
            self.assertFalse(be.set_mode(sid, "auto"))
        self.assertFalse(be.set_mode(sid, "bypassPermissions"))
        with mock.patch.object(be, "_save_registry", side_effect=OSError("synthetic save failure")):
            with self.assertRaises(OSError):
                be.set_mode(sid, "auto")
        self.assertEqual(s.mode, "sandboxed")
        be.kill(sid)
        self.assertFalse(be.set_mode(sid, "auto"))

    def test_inflight_turn_keeps_its_mode_and_interrupt_still_works(self):
        be, fake, _ = build()
        fake.hold_open = True
        fake.scripts = [[]]
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.set_mode(sid, "auto"))
        self.assertTrue(be.send(sid, "synthetic held turn"))
        try:
            self.assertTrue(until(lambda: be._sessions[sid].turn_id is not None))
            self.assertFalse(be.set_mode(sid, "sandboxed"))
            self.assertEqual(be.live_sessions()[sid]["mode"], "auto")
            self.assertTrue(be.interrupt(sid))
            self.assertTrue(until(lambda: not be.busy(sid)))
            self.assertTrue(be.set_mode(sid, "sandboxed"))
        finally:
            be.kill(sid)

    def test_invalid_saved_mode_defaults_to_sandboxed(self):
        be, _, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        rows = json.loads(be._reg_path().read_text())
        rows[sid]["mode"] = "bypassPermissions"
        be._reg_path().write_text(json.dumps(rows))
        logs = []
        restored = cb.CodexBackend(tmp, client_factory=FakeClient, log=logs.append)
        self.assertEqual(restored.live_sessions()[sid]["mode"], "sandboxed")
        self.assertTrue(logs)
        restored.kill(sid)

    def test_manual_approval_fallback_never_accepts_or_blocks_the_reader(self):
        be, _, _ = build()
        notices = []
        be.notify = lambda app, msg: notices.append(msg)
        for method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            self.assertEqual(be._handle_approval(method, {}), {"decision": "decline"})
        self.assertEqual(be._handle_approval("item/permissions/requestApproval", {}),
                         {"permissions": {}, "scope": "turn"})
        # an UNKNOWN request answers the SDK's own default, `{}` — never a raise: the handler runs inline on
        # the SDK's single reader thread, and a raise there ends the reader and fails every Codex session's
        # in-flight turn at once (review find on #930, 2026-09-07); the app-server reads an empty approval
        # answer as a denial, scoped to that one request
        self.assertEqual(be._handle_approval("unknown/requestApproval", {}), {})
        self.assertTrue(notices)
        self.assertTrue(all(msg["type"] == "warn" for msg in notices))

    def test_a_dead_stderr_never_raises_out_of_the_approval_handler(self):
        # the handler's FIRST line is a log write, before any answer is returned, and it runs inline on the
        # SDK's single reader thread (the case above). With a stderr that raises on write (a log disk at
        # ENOSPC, the pipe a supervisor's end closed) that write raised out of the handler: the reader ended
        # with no reply written and every in-flight request of every Codex session failed at once. The log
        # callback is wrapped ONCE at construction, so the raising logger goes in through the constructor: a
        # post-construction `be.log = ...` replaces the wrap and would prove nothing
        def dead_stderr(m):
            raise OSError(28, "No space left on device")
        be = cb.CodexBackend(tempfile.mkdtemp(), client_factory=FakeClient, log=dead_stderr)
        notices = []
        be.notify = lambda app, msg: notices.append(msg)
        answers = (("item/commandExecution/requestApproval", {"decision": "decline"}),
                   ("item/fileChange/requestApproval", {"decision": "decline"}),
                   ("item/permissions/requestApproval", {"permissions": {}, "scope": "turn"}),
                   ("item/tool/requestUserInput", {"answers": {}}),
                   ("unknown/requestApproval", {}))
        for method, want in answers:
            self.assertEqual(be._handle_approval(method, {}), want, method)
        self.assertEqual(len(notices), len(answers), "the session still hears every denial")
        self.assertTrue(all(msg["type"] == "warn" for msg in notices))
        # the DEFAULT logger (no log= handed in: the bare `codex-backend:` stderr line) is wrapped the same way
        be2 = cb.CodexBackend(tempfile.mkdtemp(), client_factory=FakeClient)
        with mock.patch.object(sys, "stderr", SimpleNamespace(write=dead_stderr, flush=lambda: None)):
            self.assertEqual(be2._handle_approval("item/commandExecution/requestApproval", {}),
                             {"decision": "decline"})

    def test_a_dead_stderr_does_not_end_the_pump_before_it_records_the_failure(self):
        # the same shape on the pump thread: its except branch logs FIRST, then uninstalls the client
        # (_record_client_failure_locked) and wakes queued workers. Under a raising stderr the pump died at
        # that log line, so the dead client stayed installed: the next send's _get_client handed it back
        # and turn_start parked forever in the SDK's untimed wait, every Codex session wedged until a
        # restart, with nothing on the log to say so
        def dead_stderr(m):
            raise OSError(28, "No space left on device")
        fake = FakeClient()
        be = cb.CodexBackend(tempfile.mkdtemp(), client_factory=lambda: fake, log=dead_stderr)
        self.assertIs(be._get_client(), fake)
        fake.close()                                  # next_notification raises: the pump's except branch runs
        self.assertTrue(until(lambda: be._client is None), "the dead client is uninstalled")
        self.assertIn("client closed", be._client_err or "", "the failure is recorded, not lost with the line")

    def test_a_dead_stderr_does_not_end_the_worker_before_it_files_the_failure(self):
        # the third site with this shape, on each session's worker thread: _work's except branch logs the
        # traceback FIRST, then files launch_error and sets the session "waiting". Under a raising stderr the
        # worker died at that log line, and _work's finally only clears s.worker: nothing was filed, the
        # queued batch parked with no visible reason, and the session read busy forever. A plain RuntimeError
        # from turn_start (not a permanent rejection) reaches that branch; the second attempt holds at its
        # entry, so the filed error is read before the ack that clears it
        def dead_stderr(m):
            raise OSError(28, "No space left on device")

        class FailOnceClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.attempts = 0
                self.retry_entered = threading.Event()
                self.allow_retry = threading.Event()

            def turn_start(self, tid, input_items, params=None):
                self.attempts += 1
                if self.attempts == 1:
                    raise RuntimeError("synthetic pre-ack failure")
                self.retry_entered.set()
                self.allow_retry.wait(5)
                return super().turn_start(tid, input_items, params)

        fake = FailOnceClient()
        be = cb.CodexBackend(tempfile.mkdtemp(), client_factory=lambda: fake, log=dead_stderr)
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, "first"))
        self.assertTrue(fake.retry_entered.wait(5), "the worker never came back for the retry: it died at the log line")
        err = be.launch_error(sid)
        self.assertIsNotNone(err, "the failure is filed, not lost with the line")
        self.assertEqual(err["text"], "codex turn failed: synthetic pre-ack failure")
        self.assertEqual(be.live_sessions()[sid]["state"], "waiting")
        fake.allow_retry.set()
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))
        self.assertEqual(fake.attempts, 2)
        # the contract itself, in one line: the wrap is at construction, so the callback the backend holds never
        # raises, whichever site on whichever thread calls it. A guard at each of the three sites above would
        # pass the three cases and fail here
        be.log("probe")

    def test_real_client_is_constructed_with_fail_closed_handler(self):
        be, _, _ = build()
        be._client_factory = None
        be.codex_bin = "/TESTBIN/codex"
        fake = FakeClient()
        fake.start = lambda: None
        module = SimpleNamespace(CodexClient=mock.Mock(return_value=fake),
                                 CodexConfig=lambda **kwargs: kwargs)
        with mock.patch.object(cb, "ensure_codex_sdk", return_value=True), \
             mock.patch.dict(sys.modules, {"openai_codex.client": module}):
            self.assertIs(be._get_client(), fake)
        self.assertEqual(module.CodexClient.call_args.kwargs["approval_handler"], be._handle_approval)


class ExplicitBinFailures(unittest.TestCase):
    """A codex that cannot be started from an EXPLICIT ROMP_CODEX_BIN is reported in the operator's words.
    The kernel hands ROMP_CODEX_BIN through unchecked, and _get_client kept whatever the SDK's start() raised
    as _client_err verbatim: for a missing file the pinned SDK's "Codex binary not found at X. Set
    CodexConfig.codex_bin to a valid binary path." (a Python field the operator has never seen); for a file
    that exists but cannot run (no exec bit, a directory) Popen's bare "[Errno 13] Permission denied: X", with
    no remedy at all. Every surface that shows the record (the chat's red card, the creation refusals, the
    resume detail, the /models note) repeated it, and nothing named the knob to fix (2026-09-11). The record
    now names ROMP_CODEX_BIN and the managed-runtime alternative (_explicit_bin_failure). Same harness as
    test_real_client_is_constructed_with_fail_closed_handler: the SDK module is the seam, its client's start()
    raising exactly what the real one raises; the managed runtime's location is stubbed only so the
    codex_bin=None case reaches start() on a state root with no runtime installed."""

    def _probe(self, codex_bin, exc):
        be, _, _ = build()
        be._client_factory = None
        be.codex_bin = codex_bin
        fake = FakeClient()

        def start():
            raise exc
        fake.start = start
        module = SimpleNamespace(CodexClient=mock.Mock(return_value=fake),
                                 CodexConfig=lambda **kwargs: kwargs)
        with mock.patch.object(cb, "ensure_codex_sdk", return_value=True), \
             mock.patch.dict(sys.modules, {"openai_codex.client": module}), \
             mock.patch.object(cb._runtime, "runtime_path", return_value=Path("/TESTBIN/managed/bin/codex")):
            self.assertIsNone(be._get_client())
        return be._client_err or ""

    def test_a_missing_file_names_the_knob_not_the_sdk_field(self):
        text = self._probe("/TESTBIN/codex", FileNotFoundError(
            "Codex binary not found at /TESTBIN/codex. Set CodexConfig.codex_bin to a valid binary path."))
        self.assertIn("ROMP_CODEX_BIN=/TESTBIN/codex", text)
        self.assertIn("unset ROMP_CODEX_BIN", text)
        self.assertIn("restart the ROMP kernel", text,
                      "the knob was read once, at construction: unset alone changes nothing: %r" % text)
        self.assertIn("No such file or directory", text)
        self.assertNotIn("CodexConfig", text, "the SDK's dataclass field means nothing to an operator: %r" % text)

    def test_a_file_that_cannot_run_names_the_knob_and_a_remedy(self):
        # exists() passes a non-executable file or a directory; Popen then raises the errno with no remedy
        text = self._probe("/TESTBIN/codex", PermissionError(13, "Permission denied", "/TESTBIN/codex"))
        self.assertIn("ROMP_CODEX_BIN=/TESTBIN/codex", text)
        self.assertIn("unset ROMP_CODEX_BIN", text)
        self.assertIn("restart the ROMP kernel", text)
        self.assertIn("Permission denied", text, "the OS's reason is kept: %r" % text)

    def test_a_file_that_is_not_a_binary_names_the_knob(self):
        # exists() passes a text file or a wrong-arch binary; execve then answers ENOEXEC, the third path error
        # the gate names
        text = self._probe("/TESTBIN/codex", OSError(errno.ENOEXEC, "Exec format error", "/TESTBIN/codex"))
        self.assertIn("ROMP_CODEX_BIN=/TESTBIN/codex", text)
        self.assertIn("Exec format error", text, "the OS's reason is kept: %r" % text)

    def test_a_host_fault_with_an_explicit_bin_stays_raw(self):
        # the knob is set, but running out of descriptors is the host's fault, not the path's: the gate is the
        # three path errors, not every OSError, so a fault Popen raised is recorded as it came, and a non-OSError
        # from start() passes through untouched
        err = OSError(errno.EMFILE, "Too many open files")
        self.assertEqual(self._probe("/TESTBIN/codex", err), str(err))
        err = RuntimeError("synthetic start failure")
        self.assertEqual(self._probe("/TESTBIN/codex", err), str(err))

    def test_a_directory_the_kernel_cannot_read_names_the_knob_not_a_sibling_path(self):
        # ROMP_CODEX_BIN under a directory the kernel's user cannot traverse: _codex_config's look at the helpers
        # beside the executable raises before start() is reached (pathlib passes EACCES through from is_dir()),
        # and the record named <package>/codex-path, a path the operator never typed. The filesystem's answer
        # for that one path is the seam; _codex_config itself runs for real, and start() is never reached.
        real_is_dir = Path.is_dir

        def is_dir(path, *a, **k):
            if str(path) == "/TESTBIN/codex-path":
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return real_is_dir(path, *a, **k)
        with mock.patch.object(Path, "is_dir", is_dir):
            text = self._probe("/TESTBIN/codex", AssertionError("start() must not be reached: the config step raised"))
        self.assertIn("ROMP_CODEX_BIN=/TESTBIN/codex", text)
        self.assertIn("unset ROMP_CODEX_BIN", text)
        self.assertIn("Permission denied", text, "the OS's reason is kept: %r" % text)
        self.assertNotIn("codex-path", text, "the path the operator set is named, not one beside it: %r" % text)

    def test_the_managed_runtime_keeps_its_raw_errno_line(self):
        # codex_bin None: there is no knob to name, and tests/test_codex_launch_error_card.py pins the raw
        # errno line as the shape _client_failure_text frames — the managed path is left exactly alone
        err = OSError(2, "No such file or directory", "codex")
        self.assertEqual(self._probe(None, err), str(err))


class PostalTools(unittest.TestCase):
    """The six postal tools ride every Codex thread as Codex DYNAMIC TOOLS, and the kernel services the calls
    (2026-09-19). thread/start and thread/resume carry `dynamicTools` (the bus's six specs, a KEEP-IN-SYNC copy in the
    backend) and the bus's instructions as the thread's `developerInstructions`; the app-server's `item/tool/call`
    server request reaches _handle_approval FIRST (before the declined-request warn), is bound to the session by its
    threadId ONLY, forwards only the arguments the tool's schema declares, runs the kernel's callable with NO backend
    lock held, and never raises out of the SDK's single reader thread. The FakeClient mints thread ids T-1, T-2, ...
    in spawn order. Synthetic fixtures only (web/api, /TESTDIR, placeholder uuids); the fake postal takes no token."""
    TOOLS = ["check_inbox", "check_sent", "list_agents", "recall_message", "send_message", "set_working"]

    @staticmethod
    def _call(tid, tool, args, turn="t-1", call="exec-1"):
        # the request's params, as the probe recorded them on the wire (namespace null for a plain function spec)
        return {"threadId": tid, "turnId": turn, "callId": call, "namespace": None, "tool": tool, "arguments": args}

    def test_thread_start_and_resume_register_the_postal_tools_as_dynamic_tools(self):
        be, fake, _ = build(postal=lambda *a: (True, ""))
        sid = be.spawn("web", "/TESTDIR")
        params = fake.called("thread_start")[0][1]
        tools = params["dynamicTools"]
        self.assertEqual(sorted(t["name"] for t in tools), self.TOOLS)
        for t in tools:
            self.assertEqual(t["type"], "function")
            self.assertIsInstance(t["inputSchema"], dict)
            self.assertTrue(t["description"],
                            "a spec without a description refuses the whole thread/start (probed 2026-09-19)")
        send = next(t for t in tools if t["name"] == "send_message")
        self.assertIn("kind", send["inputSchema"]["required"])
        self.assertEqual(params["developerInstructions"], cb.POSTAL_INSTRUCTIONS)
        # the same on thread/resume: the registration persists server-side and passing it again is harmless
        # (probed 2026-09-19). It ADDS nothing: ThreadResumeParams has no dynamic_tools at rust-v0.153.3, so a
        # thread started without the tools stays without them for its life (the review of 2026-09-19)
        self.assertTrue(be.kill(sid))
        self.assertTrue(be.resume("web", sid))
        self.assertTrue(be.send(sid, "again"))
        self.assertTrue(until(lambda: len(fake.called("thread_resume")) == 1))
        resume_params = fake.called("thread_resume")[0][2]
        self.assertEqual(resume_params["dynamicTools"], tools)
        self.assertEqual(resume_params["developerInstructions"], cb.POSTAL_INSTRUCTIONS)
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))

    def test_a_pending_row_turned_real_by_prepare_thread_registers_the_tools_too(self):
        # the create branch of _prepare_thread (a pending- or failed- row: a spawn whose thread/start failed,
        # turned real on its first turn) is the third site that merges _postal_params into thread params; the
        # registration test above drives spawn's and the resume's, and this one stayed unpinned until the review
        # (2026-09-19). A failed- row takes the same branch, so one pending- case covers both.
        be, fake, _ = build(postal=lambda *a: (True, ""))
        sid = be.spawn("web", "/TESTDIR")
        spawned = fake.called("thread_start")[0][1]["dynamicTools"]
        s = be._session(sid)
        s.tid = "pending-%s" % sid[:8]         # force the create path
        s.loaded = False
        self.assertTrue(be._prepare_thread(s, fake))
        params = fake.called("thread_start")[-1][1]
        self.assertEqual(params.get("dynamicTools"), spawned, "the spawn's own list, not a literal")
        self.assertEqual(params.get("developerInstructions"), cb.POSTAL_INSTRUCTIONS)
        self.assertFalse(s.tid.startswith("pending-"))

    def test_a_clear_mints_the_new_thread_with_the_tools_too(self):
        # clear() is the fourth thread/start site: the thread it mints replaces the session's thread for the rest
        # of its life, and a resume can never add a registration (the pin above), so a clear that dropped the
        # tools would leave the session unable to mail until the next clear. Found when the native clear met the
        # postal tools on main (2026-09-20)
        be, fake, _ = build(postal=lambda *a: (True, ""))
        sid = be.spawn("web", "/TESTDIR")
        spawned = fake.called("thread_start")[0][1]["dynamicTools"]
        self.assertTrue(be.send(sid, "first synthetic turn"))
        self.assertTrue(_lock_free(be, sid))
        self.assertEqual(be.clear(sid), "")
        starts = fake.called("thread_start")
        self.assertEqual(len(starts), 2, "one thread at spawn, one at the clear")
        params = starts[-1][1]
        self.assertEqual(params.get("sessionStartSource"), "clear")
        self.assertEqual(params.get("dynamicTools"), spawned, "the spawn's own list, not a literal")
        self.assertEqual(params.get("developerInstructions"), cb.POSTAL_INSTRUCTIONS)

    def test_a_postal_tool_call_mails_as_the_calling_thread_and_only_that_thread(self):
        # the callable is ASSIGNED after construction in the four handler tests (a plain attribute write, which the
        # stock backend accepts), so each goes red on its own assertion rather than on the constructor refusing the
        # keyword; only the registration test above needs the keyword
        seen = []

        def postal(tool, sid, name, args):
            seen.append((tool, sid, name, args))
            return True, "Delivered to 'web'."
        logs = []
        be, fake, _ = build(log=logs.append)
        be.postal = postal
        be.spawn("web", "/TESTDIR")                      # T-1
        api = be.spawn("api", "/TESTDIR")                # T-2
        notices = []
        be.notify = lambda app, msg: notices.append(msg)
        out = be._handle_approval("item/tool/call", self._call("T-2", "send_message", {
            "to": "web", "body": "the tests are green", "kind": "coordinate",
            "from_id": "11111111-2222-3333-4444-555555555555",   # a forged sender: dropped, never forwarded
            "id": "m-forged"}))                                    # not in send_message's schema: dropped too
        self.assertEqual(seen, [("send_message", api, "api",
                                 {"to": "web", "body": "the tests are green", "kind": "coordinate"})])
        self.assertEqual(out, {"success": True, "contentItems": [{"type": "inputText", "text": "Delivered to 'web'."}]})
        # a tool call is not a request for a human: no warn toast and no "declined" line (every send would
        # otherwise toast a warning, the refuter's amendment 4)
        self.assertEqual(notices, [])
        self.assertFalse(any("declined" in line for line in logs), logs)

    def test_the_postal_callable_runs_with_no_backend_lock_held(self):
        # the bus's /send resolves its recipient through the kernel's GET /sessions, which calls live_sessions()
        # here and takes _sessions_lock and every s.lock: a lock held across the call would make every send
        # wait out the bus's kernel timeout and this side's bus timeout, silently (2026-09-19). Probed from
        # ANOTHER thread on purpose: both locks are re-entrant, so a same-thread call passes under a held lock.
        holder = {}
        probe = {}

        def postal(tool, sid, name, args):
            be = holder["be"]

            def other_thread():
                probe["rows"] = be.live_sessions()
                probe["sessions_lock"] = be._sessions_lock.acquire(timeout=2)
                if probe["sessions_lock"]:
                    be._sessions_lock.release()
            t = threading.Thread(target=other_thread, daemon=True)
            t.start()
            t.join(3)
            probe["finished"] = not t.is_alive()
            return True, "ok"
        be, fake, _ = build()
        be.postal = postal
        holder["be"] = be
        sid = be.spawn("web", "/TESTDIR")
        out = be._handle_approval("item/tool/call", self._call("T-1", "list_agents", {}))
        self.assertIn("success", out, "the tool call is answered in the tool-result shape, not the SDK's {}")
        self.assertTrue(out["success"])
        self.assertTrue(probe.get("finished"), "live_sessions() from another thread blocked during the call")
        self.assertTrue(probe.get("sessions_lock"), "_sessions_lock was held during the call")
        self.assertIn(sid, probe["rows"])

    def test_a_postal_fault_never_raises_out_of_the_reader_thread(self):
        # the sibling of test_a_dead_stderr_never_raises_out_of_the_approval_handler: the handler runs inline on the
        # SDK's single reader thread, and a raise there ends the transport for every Codex session; the raising
        # logger goes in through the constructor (the wrap happens once, there)
        def postal(tool, sid, name, args):
            raise RuntimeError("bus down")

        def dead_stderr(m):
            raise OSError(28, "No space left on device")
        be = cb.CodexBackend(tempfile.mkdtemp(), client_factory=FakeClient, log=dead_stderr)
        be.postal = postal
        be.spawn("web", "/TESTDIR")
        out = be._handle_approval("item/tool/call", self._call("T-1", "check_inbox", {}))
        self.assertIn("success", out, "answered in the tool-result shape, the fault inside it")
        self.assertFalse(out["success"])
        self.assertIn("bus down", out["contentItems"][0]["text"])
        # a request with no params at all, or arguments that are not an object, is answered too
        self.assertFalse(be._handle_approval("item/tool/call", None)["success"])
        self.assertFalse(be._handle_approval("item/tool/call", self._call("T-1", "check_inbox", "nope"))["success"])
        # a callable answering the wrong shape is a failed result, not a raise
        be.postal = lambda *a: None
        self.assertFalse(be._handle_approval("item/tool/call", self._call("T-1", "check_inbox", {}))["success"])

    def test_without_a_postal_hook_no_tools_are_registered_and_a_call_is_refused(self):
        logs = []
        be, fake, _ = build(log=logs.append)
        be.spawn("web", "/TESTDIR")
        be.spawn("api", "/TESTDIR")
        for call in fake.called("thread_start"):
            self.assertNotIn("dynamicTools", call[1])
            self.assertNotIn("developerInstructions", call[1])
        self.assertEqual(sum("not registered" in line for line in logs), 1, "said once, not per spawn: %r" % logs)
        # a registration persisted in an older rollout can still produce a call: refused, never a fake tool
        out = be._handle_approval("item/tool/call", self._call("T-1", "send_message",
                                                                 {"to": "api", "body": "hi", "kind": "coordinate"}))
        self.assertFalse(out["success"])

    def test_an_unknown_tool_or_an_unmatched_thread_is_refused_without_a_call(self):
        seen = []
        be, fake, _ = build()
        be.postal = lambda *a: seen.append(a) or (True, "ok")
        sid = be.spawn("web", "/TESTDIR")
        out = be._handle_approval("item/tool/call", self._call("T-1", "read_secrets", {"path": "/etc/passwd"}))
        self.assertEqual(set(out), {"success", "contentItems"}, "a refusal is a failed tool result, never the SDK's {}")
        self.assertFalse(out["success"])
        self.assertIn("read_secrets", out["contentItems"][0]["text"])
        # a threadId no live session holds: refused with a retry sentence, even though exactly one session is
        # live (never resolved by name or by the only live session, the refuter's amendment 2)
        out = be._handle_approval("item/tool/call", self._call("T-9", "check_inbox", {}))
        self.assertFalse(out["success"])
        self.assertIn("again", out["contentItems"][0]["text"])
        # a dead session's thread is no sender either
        self.assertTrue(be.kill(sid))
        out = be._handle_approval("item/tool/call", self._call("T-1", "check_inbox", {}))
        self.assertFalse(out["success"])
        self.assertEqual(seen, [])

    def _record(self, home, tid, parent, day=0):
        """Codex's own record of a thread, in the folder of the day it was made."""
        made = int(tid.replace("-", "")[:12], 16) / 1000 + day * 86400
        d = Path(home) / "sessions" / time.strftime("%Y/%m/%d", time.localtime(made)); d.mkdir(parents=True, exist_ok=True)
        payload = {"id": tid, **({"parent_thread_id": parent, "source": {"subagent": {"other": "x"}}} if parent else {"source": "vscode"})}
        (d / ("rollout-2026-12-11T00-00-00-%s.jsonl" % tid)).write_text(json.dumps({"type": "session_meta", "payload": payload}) + "\n{not json\n")

    def test_a_helper_looks_as_the_session_that_started_it_and_is_refused_the_rest_for_good(self):
        """A Codex agent's helper carries the session's tools under a thread of its own (2026-12-28): a hundred calls of theirs were told to
        try again in a moment, and did."""
        seen = []
        logs = []
        be, fake, _ = build(); be.log = logs.append
        be.codex_home = tempfile.mkdtemp()
        be.postal = lambda *a: seen.append(a) or (True, "ok")
        sid = be.spawn("web", "/TESTDIR"); be.spawn("api", "/TESTDIR")
        a, b, c = ("01a26885-%04x-7ff1-928d-19e12fca19c2" % n for n in (1, 2, 3))
        self._record(be.codex_home, a, "T-1"); self._record(be.codex_home, b, a, day=1); self._record(be.codex_home, c, None)
        for tid in (a, b):                                 # and a helper's helper
            del seen[:]
            for tool in ("list_agents", "check_sent"):
                self.assertTrue(be._handle_approval("item/tool/call", self._call(tid, tool, {}))["success"], tool)
            self.assertEqual([x[:3] for x in seen], [("list_agents", sid, "web"), ("check_sent", sid, "web")])
            for tool in ("check_inbox", "set_working", "send_message", "recall_message"):
                for _ in range(2):
                    out = be._handle_approval("item/tool/call", self._call(tid, tool, {"to": "api", "body": "x"}))
                    self.assertFalse(out["success"])
                    self.assertIn("do not call it again", out["contentItems"][0]["text"])
            self.assertEqual(len(seen), 2, "none of it reached the bus")
        self.assertEqual(sum("from a helper of web" in x for x in logs), 8, "each said once")
        # a thread nobody started, one without a record, an id of another shape: as before, it may be matched in a moment
        for tid in (c, "01a26885-0009-7ff1-928d-19e12fca19c2", "T-9", "../../x", "", None, 7):
            out = be._handle_approval("item/tool/call", self._call(tid, "list_agents", {}))
            self.assertFalse(out["success"]); self.assertIn("in a moment", out["contentItems"][0]["text"], tid)
        # the session ended: its helper speaks for nobody
        self.assertTrue(be.kill(sid))
        out = be._handle_approval("item/tool/call", self._call(a, "list_agents", {}))
        self.assertFalse(out["success"]); self.assertIn("has ended or was cleared", out["contentItems"][0]["text"])
        out = be._handle_approval("item/tool/call", self._call(a, "check_inbox", {}))
        self.assertIn("not for a helper", out["contentItems"][0]["text"])
        self.assertEqual(len(seen), 2)

    def test_helpers_that_name_each_other_end(self):
        be, fake, _ = build(); be.codex_home = tempfile.mkdtemp()
        be.postal = lambda *a: (True, "ok")
        a, b = ("01a26885-%04x-7ff1-928d-19e12fca19c2" % n for n in (1, 2))
        self._record(be.codex_home, a, b); self._record(be.codex_home, b, a)
        self.assertFalse(be._handle_approval("item/tool/call", self._call(a, "list_agents", {}))["success"])


class RestartWork(unittest.TestCase):
    """would_cut and busy_breakdown (2026-09-22, the review that found the kernel's /busy and its converge gate blind
    to Codex: both read the SDK backend alone, so the manager's quiet window applied a refresh over an open Codex
    turn). What a kernel restart cuts here: the app-server is the kernel's child and ends with it, and a turn's
    prompt leaves the durable queue at the turn/start ACK, so an open turn, or a compaction running as its own turn,
    is cut and lost. A queued send is not: it stays on disk until the ACK and the next kernel sends it. Synthetic."""

    def test_an_open_turn_counts_until_it_ends(self):
        be, fake, _ = build()
        fake.hold_open = True
        fake.scripts = [[]]
        sid = be.spawn("web", "/TESTDIR")
        self.assertEqual(be.busy_breakdown(), (0, 0), "an idle session is nothing to wait on")
        self.assertEqual(be.would_cut(), [])
        self.assertTrue(be.send(sid, "synthetic held turn"))
        try:
            self.assertTrue(until(lambda: be._sessions[sid].turn_id is not None))
            self.assertEqual(be.busy_breakdown(), (1, 0), "an open turn is a turn in flight, cut by a restart")
            self.assertEqual(be.would_cut(), [{"sid": sid, "name": "web"}])
            self.assertTrue(be.interrupt(sid))
            self.assertTrue(until(lambda: not be.busy(sid)))
            self.assertEqual(be.busy_breakdown(), (0, 0), "the turn's end is the count's end")
        finally:
            be.kill(sid)

    def test_a_compaction_counts_and_a_queued_send_does_not(self):
        be, _, _ = build()
        sids = ["11111111-2222-3333-4444-5555555555%02d" % i for i in (1, 2, 3)]
        turn = cb._Session(sids[0], "T-1", "web", "/TESTDIR")
        compaction = cb._Session(sids[1], "T-2", "api", "/TESTDIR")
        queued = cb._Session(sids[2], "T-3", "tests", "/TESTDIR")
        turn.turn_id, turn.state = "t-1", "working"               # a turn the app-server ACKed
        compaction.compacting, compaction.compact_active_seen, compaction.state = True, True, "compacting"   # its own
        #                                                           turn on the app-server, seen active
        queued.queue, queued.queue_ids = ["synthetic queued send"], ["q-1"]   # still on the durable queue
        for s in (turn, compaction, queued):
            be._put_session(s)                                    # no worker: nothing runs the queue meanwhile
        self.assertTrue(be.busy(sids[2]), "busy() counts the queue, for the gates that must not race it...")
        self.assertEqual(be.would_cut(), [{"sid": sids[0], "name": "web"}, {"sid": sids[1], "name": "api"}],
                         "...but the queue survives a restart on disk, so it is nothing a restart cuts")
        self.assertEqual(be.busy_breakdown(), (2, 0), "Codex has no background work romp tracks")
        with turn.lock:
            turn.dead = True
        self.assertEqual(be.would_cut(), [{"sid": sids[1], "name": "api"}], "an ended session is nobody's turn")
        self.assertEqual(be.busy_breakdown(), (1, 0))

    def test_the_gates_read_the_cut_rows_predicate_minus_the_ended_sessions(self):
        # 2026-09-23, the promise in #2055's body: the restart's cut row (inflight_turns) and the gates (would_cut)
        # counted differently, the row open turns alone, the gates a compaction once seen active and no ended
        # session. One predicate now: the row counts an open turn, dead or live, and a running compaction; the gates
        # read that list minus the ended sessions, whose open turn the next load settles but nothing waits on
        be, _, _ = build()
        sids = ["11111111-2222-3333-4444-5555555556%02d" % i for i in (1, 2, 3, 4, 5)]
        live_turn = cb._Session(sids[0], "T-1", "web", "/TESTDIR")
        dead_turn = cb._Session(sids[1], "T-2", "api", "/TESTDIR")
        running = cb._Session(sids[2], "T-3", "tests", "/TESTDIR")
        latched = cb._Session(sids[3], "T-4", "docs", "/TESTDIR")
        idle = cb._Session(sids[4], "T-5", "webby", "/TESTDIR")
        live_turn.turn_id, live_turn.state = "t-1", "working"                  # a turn the app-server ACKed
        dead_turn.turn_id, dead_turn.dead = "t-2", True                        # a kill whose interrupt never landed
        running.compacting, running.compact_active_seen, running.state = True, True, "compacting"   # seen active
        latched.compacting, latched.state = True, "compacting"                 # latched at the ACK, never seen running
        for s in (live_turn, dead_turn, running, latched, idle):
            be._put_session(s)                                                 # no worker: nothing moves meanwhile
        cut = be.inflight_turns()
        self.assertEqual(cut, [{"sid": sids[0], "name": "web", "backend": "codex"},
                               {"sid": sids[1], "name": "api", "backend": "codex"},
                               {"sid": sids[2], "name": "tests", "backend": "codex"}],
                         "the cut row: both open turns and the running compaction; the latched bracket and the idle "
                         "session are no cut")
        dead = {sid for sid, s in be._session_items() if s.dead}
        self.assertEqual(be.would_cut(), [{"sid": r["sid"], "name": r["name"]} for r in cut if r["sid"] not in dead],
                         "the gates: the cut row's list minus the ended sessions, in SdkBackend.would_cut's shape")
        self.assertEqual(be.would_cut(), [{"sid": sids[0], "name": "web"}, {"sid": sids[2], "name": "tests"}])
        self.assertEqual(be.busy_breakdown(), (2, 0), "/busy counts what the gates read")

    def test_a_compaction_counts_only_once_its_active_status_is_seen(self):
        # 2026-09-23, the review of this lane: a bracket compact() latched with no active status yet may be a
        # compaction Codex acknowledged and never ran (docs/codex.md), and counting it would hold a quiet refresh taken
        # as that limit's way out to the 15-minute backstop. The worker's own test (_work) is compacting AND active.
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, "first synthetic turn"))
        self.assertTrue(_lock_free(be, sid))
        try:
            self.assertEqual(be.compact(sid), "")
            self.assertIs(be.compacting(sid), True, "the bracket is latched at the ACK")
            self.assertEqual(be.would_cut(), [], "latched, no active status seen: maybe never run, nothing to wait on")
            self.assertEqual(be.inflight_turns(), [], "and no cut for the restart's row either (one predicate, #2055)")
            self.assertEqual(be.busy_breakdown(), (0, 0))
            _status(fake, "T-1", "active")
            self.assertTrue(until(lambda: be.would_cut() == [{"sid": sid, "name": "web"}]),
                            "the active status says the compaction runs: a restart would cut it")
            self.assertEqual(be.inflight_turns(), [{"sid": sid, "name": "web", "backend": "codex"}],
                             "the restart's cut row names the compaction the gates wait on (2026-09-23)")
            self.assertEqual(be.busy_breakdown(), (1, 0))
            _status(fake, "T-1", "idle")
            self.assertTrue(until(lambda: be.compacting(sid) is False))
            self.assertEqual(be.would_cut(), [], "the idle after the active ends it")
            self.assertEqual(be.inflight_turns(), [])
        finally:
            be.kill(sid)


class Lifecycle(unittest.TestCase):
    def test_spawn_send_turn_materializes_transcript(self):
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.owns(sid))
        self.assertEqual(be.live_sessions()[sid]["state"], "waiting")
        self.assertTrue(be.send(sid, "hello codex"))
        self.assertTrue(until(lambda: be.live_sessions()[sid]["state"] == "waiting"
                              and not be.busy(sid)))
        path = be.transcript_path(sid)
        recs = [json.loads(l) for l in Path(path).read_text().splitlines()]
        self.assertEqual([r["type"] for r in recs], ["user", "assistant"])
        self.assertEqual(recs[0]["promptSource"], "sdk")
        self.assertEqual(recs[1]["message"]["stop_reason"], "end_turn")
        self.assertEqual(recs[1]["parentUuid"], recs[0]["uuid"])
        # the optimistic echo was pruned when its record landed
        self.assertTrue(until(lambda: be.live_atoms(sid) == []))
        # context % from tokenUsage: 54400/272000 = 20
        self.assertEqual(be.live_sessions()[sid]["context"], 20)
        # Both thread creation and each turn carry the pinned runtime's named workspace profile.
        # The stale legacy workspaceWrite shape has unrestricted reads and must never reappear.
        thread_params = fake.called("thread_start")[0][1]
        self.assertEqual(thread_params["permissions"], "romp_workspace")
        self.assertEqual(thread_params["runtimeWorkspaceRoots"], ["/TESTDIR"])
        self.assertNotIn("sandbox", thread_params)
        _, tid, items, params, _ = fake.called("turn_start")[0]
        self.assertEqual(params["approvalPolicy"], "never")
        self.assertEqual(params["permissions"], "romp_workspace")
        self.assertEqual(params["runtimeWorkspaceRoots"], ["/TESTDIR"])
        self.assertNotIn("sandboxPolicy", params)

    def test_two_sends_queued_before_the_turn_land_as_two_blocks_and_retire_both_echoes(self):
        # Two sends queued before the worker starts a turn (an idle session sent twice quickly, sends
        # while the client is down or backing off, a resume after a kernel restart) go out as ONE
        # turn_start with an input per send; the app-server answers one userMessage item carrying both,
        # and the normalizer lands it as one record with a text block per input. Joined into one block
        # the record matches neither echo, and both echoes stay live for good, painted beside the record
        # in every later build.
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        be._ensure_worker = lambda s: None             # hold the worker so both sends queue
        self.assertTrue(be.send(sid, "first send"))
        self.assertTrue(be.send(sid, "second send"))
        del be._ensure_worker                          # the class method is back in place
        self.assertEqual([a["_echo_text"] for a in be.live_atoms(sid)], ["first send", "second send"])
        self.assertTrue(be.wake(sid))
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))
        starts = fake.called("turn_start")
        self.assertEqual(len(starts), 1, "one turn for the whole queue")
        self.assertEqual([i["text"] for i in starts[0][2]], ["first send", "second send"])
        recs = [json.loads(l) for l in Path(be.transcript_path(sid)).read_text().splitlines()]
        users = [r for r in recs if r["type"] == "user"]
        self.assertEqual(len(users), 1, "one user record for the one item")
        self.assertEqual(users[0]["message"]["content"],
                         [{"type": "text", "text": "first send"}, {"type": "text", "text": "second send"}],
                         "a text block per send, never the sends joined")
        self.assertTrue(until(lambda: be.live_atoms(sid) == []), "both echoes retired, one per block")
        s = be._session(sid)
        with s.lock:
            self.assertEqual(s.echoes, [])

    LETTER = "look at this\n<!-- romp-msg-id: m1 -->"
    NOTICE = "are you stuck?\n<!-- romp-injected -->"

    def _after(self, be, sid, *texts):
        """turn_end once the turn these texts open, queued together, is over."""
        was = be.turn_end(sid)
        be._ensure_worker = lambda s: None
        for t in texts:
            be.send(sid, t)
        del be._ensure_worker
        be.wake(sid)
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))
        return was, be.turn_end(sid)

    def test_a_turns_end_says_when_and_whose_it_was(self):
        # nothing of a Codex turn's end was on record, and no phone was ever told of one (2027-01-01)
        be, fake, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        self.assertEqual((be.turn_end(sid), be.turn_end("no-such")), ({}, {}))
        with mock.patch.object(cb.time, "time", lambda: 5000.7):
            _, end = self._after(be, sid, "do it")
        self.assertEqual(end, {"lastStopAt": 5000, "lastTurnOpener": "human", "lastHumanStopAt": 5000})
        for t, texts, opener, human in ((5010, [self.LETTER], "injected", 5000), (5020, [self.NOTICE], "injected", 5000), (5030, ["mine", "twice"], "human", 5030)):
            with mock.patch.object(cb.time, "time", lambda t=t: float(t)):
                _, end = self._after(be, sid, *texts)
            self.assertEqual(end, {"lastStopAt": t, "lastTurnOpener": opener, "lastHumanStopAt": human}, texts)
        again = cb.CodexBackend(tmp, client_factory=lambda: fake)
        self.assertEqual(again.turn_end(sid), end, "and after a restart: an end told of is not told again")

    def test_a_turn_that_was_stopped_or_failed_is_no_finished_one(self):
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        said = ("item/completed", {"threadId": "T-1", "turnId": "t-1", "completedAtMs": 1781100000000,
                                   "item": {"type": "userMessage", "id": "u-1", "content": [{"type": "text", "text": "go"}]}})
        for status in ("interrupted", "failed"):
            fake.scripts = [[said, ("turn/completed", {"threadId": "T-1", "turn": {"id": "t", "items": [], "status": status,
                                                                                   "error": {"message": "x"} if status == "failed" else None}})]]
            self.assertEqual(self._after(be, sid, "go"), ({}, {}), status)
            be._session(sid).launch_error = None

    def test_what_the_user_says_during_a_letters_turn_makes_it_theirs(self):
        for text, opener in (("wait, do this too", "human"), (self.NOTICE, "injected")):
            with self.subTest(opener):
                be, fake, _ = build()
                fake.hold_open = True
                fake.scripts = [[("item/completed", {"threadId": "T-1", "turnId": "t-1", "completedAtMs": 1781100000000,
                                                     "item": {"type": "userMessage", "id": "u-1", "content": [{"type": "text", "text": self.LETTER}]}})]]
                sid = be.spawn("web", "/TESTDIR")
                be.send(sid, self.LETTER)
                self.assertTrue(until(lambda: be._session(sid).turn_id))
                be.send(sid, text)
                self.assertTrue(until(lambda: fake.called("turn_steer")))
                fake.turn_queues["t-1"].put(note("item/completed", {"threadId": "T-1", "turnId": "t-1", "completedAtMs": 1781100001000,
                                                                    "item": {"type": "userMessage", "id": "u-2", "clientId": fake.steer_ids[0],
                                                                             "content": [{"type": "text", "text": text}]}}))
                fake.turn_queues["t-1"].put(note("turn/completed", {"threadId": "T-1", "turn": {"id": "t-1", "items": [], "status": "completed"}}))
                self.assertTrue(until(lambda: be.turn_end(sid)))
                self.assertEqual(be.turn_end(sid)["lastTurnOpener"], opener)

    def test_what_codex_never_read_of_the_user_is_the_next_turns(self):
        be, fake, _ = build()
        fake.hold_open = True
        fake.scripts = [[("item/completed", {"threadId": "T-1", "turnId": "t-1", "completedAtMs": 1781100000000,
                                             "item": {"type": "userMessage", "id": "u-1", "content": [{"type": "text", "text": self.LETTER}]}})]]
        sid = be.spawn("web", "/TESTDIR")
        be.send(sid, self.LETTER)
        self.assertTrue(until(lambda: be._session(sid).turn_id))
        be.send(sid, "too late")
        self.assertTrue(until(lambda: fake.called("turn_steer")))
        seen = []
        real = be._save_registry
        be._save_registry = lambda s, **k: (seen.append(dict(s.turn_end or {})) if "turnEnd" in k.get("fields", ()) else None, real(s, **k))[1]
        fake.hold_open = False
        fake.turn_queues["t-1"].put(note("turn/completed", {"threadId": "T-1", "turn": {"id": "t-1", "items": [], "status": "completed"}}))
        self.assertTrue(until(lambda: len(seen) == 2))
        self.assertEqual([e["opener"] for e in seen], ["injected", "human"], "the letter's turn, then the one the text opened")

    def test_send_during_open_turn_steers(self):
        be, fake, _ = build()
        fake.hold_open = True
        fake.scripts = [[("item/completed",
                          {"threadId": "T-1", "turnId": "t-1", "completedAtMs": 1781100000000,
                           "item": {"type": "userMessage", "id": "u-1",
                                    "content": [{"type": "text", "text": "long job"}]}})]]
        sid = be.spawn("web", "/TESTDIR")
        be.send(sid, "long job")
        # wait for the TURN to open (busy() is already true while merely queued — a steer needs
        # the active turn id)
        self.assertTrue(until(lambda: be.live_sessions()[sid]["state"] == "working"))
        self.assertTrue(be.send(sid, "also check the docs"))
        self.assertEqual(len(fake.called("turn_steer")), 1)
        _, tid, expected_turn_id, input_items = fake.called("turn_steer")[0]
        self.assertEqual(expected_turn_id, "t-1")
        self.assertEqual(input_items, [{"type": "text", "text": "also check the docs"}])
        fake.turn_queues["t-1"].put(note("turn/completed",
                                         {"threadId": tid,
                                          "turn": {"id": "t-1", "items": [],
                                                   "status": "completed"}}))
        self.assertTrue(until(lambda: not be.busy(sid)))

    def test_interrupt_targets_active_turn_and_settles(self):
        be, fake, _ = build()
        fake.hold_open = True
        fake.scripts = [[("item/completed",
                          {"threadId": "T-1", "turnId": "t-1", "completedAtMs": 1781100000000,
                           "item": {"type": "userMessage", "id": "u-1",
                                    "content": [{"type": "text", "text": "run forever"}]}})]]
        sid = be.spawn("web", "/TESTDIR")
        be.send(sid, "run forever")
        self.assertTrue(until(lambda: be.live_sessions()[sid]["state"] == "working"))
        self.assertTrue(be.interrupt(sid))
        self.assertEqual(fake.called("turn_interrupt")[0][2], "t-1")
        self.assertTrue(until(lambda: not be.busy(sid)))
        recs = [json.loads(l) for l in Path(be.transcript_path(sid)).read_text().splitlines()]
        self.assertTrue(any("[Request interrupted" in json.dumps(r) for r in recs))

    def test_a_turn_ending_on_a_command_ends_and_the_next_prompt_opens_its_own(self):
        """A turn that completes with a command as its last item and no final reply (2026-09-23, the post-merge
        review of the restart-cut fix). The backend went idle (busy False), but turn/completed wrote nothing, so
        the file's turn never ended. The kernel reads working from the transcript, so the chat and the lane read
        Working with nothing running, and the next prompt was absorbed into the dead turn as mid-turn input: one
        turn holding both prompts. Red on stock: the first turn parsed open, then as one turn with one trigger."""
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        path = Path(be.transcript_path(sid))

        def recs():
            return [json.loads(l) for l in path.read_text().splitlines() if l.strip()] if path.exists() else []

        def turns():
            parsed = em.parse_session(str(path), rompuuid=sid, name="web", dir="/TESTDIR",
                                      candidate_files=[str(path)], sdk_human=True)
            return [((t["trigger"] or {}).get("uuid"), t["ended"]) for t in parsed["turns"]]

        def item(turn, ms, it, done=True):
            key = "completedAtMs" if done else "startedAtMs"
            return ("item/completed" if done else "item/started",
                    {"threadId": "T-1", "turnId": turn, key: ms, "item": it})

        # wire stamps track the wall clock, as the app-server's do: the end record takes the clock (floored at the
        # turn's newest record), and a fixed-past stamp on the next turn would sort it ahead of that record
        ms = int(time.time() * 1000)
        cmd = {"type": "commandExecution", "id": "c-1", "command": "make synthetic", "cwd": "/TESTDIR"}
        fake.scripts = [[
            item("t-1", ms, {"type": "userMessage", "id": "u-1",
                             "content": [{"type": "text", "text": "run the synthetic build"}]}),
            item("t-1", ms + 10, dict(cmd, status="inProgress"), done=False),
            item("t-1", ms + 20, dict(cmd, status="completed", exitCode=0, aggregatedOutput="ok")),
            ("thread/tokenUsage/updated",
             {"threadId": "T-1", "turnId": "t-1",
              "tokenUsage": {"last": {"inputTokens": 900, "outputTokens": 40, "cachedInputTokens": 500,
                                      "reasoningOutputTokens": 10, "totalTokens": 940},
                             "modelContextWindow": 272000}})]]         # turn/completed(completed) follows
        self.assertTrue(be.send(sid, "run the synthetic build"))
        self.assertTrue(until(lambda: len(fake.called("turn_start")) == 1))
        self.assertTrue(_lock_free(be, sid))
        self.assertEqual(turns(), [("u-1", True)], "the backend is idle, so the file's turn must read ended")
        end = recs()[-1]
        self.assertEqual((end["type"], end["message"]["content"], end["message"]["stop_reason"]),
                         ("assistant", [], "end_turn"))
        self.assertEqual(end["message"]["usage"]["input_tokens"], 400, "the turn's usage lands on the end record")
        ms2 = max(int(time.time() * 1000), ms + 1000)
        fake.scripts = [[
            item("t-2", ms2, {"type": "userMessage", "id": "u-2", "content": [{"type": "text", "text": "now lint"}]}),
            item("t-2", ms2 + 10, {"type": "agentMessage", "id": "a-2", "text": "Lint is clean."})]]
        self.assertTrue(be.send(sid, "now lint"))
        self.assertTrue(until(lambda: len(fake.called("turn_start")) == 2))
        self.assertTrue(_lock_free(be, sid))
        self.assertEqual(turns(), [("u-1", True), ("u-2", True)], "the next prompt opens its own turn")
        be.kill(sid)

    def test_turn_abandoned_by_a_dead_transport_settles_on_disk(self):
        """A turn whose stream ends WITHOUT turn/completed (the app-server died mid-turn: the SDK puts the
        transport failure into the turn's queue and next_turn_notification raises it) used to leave the
        file turn open for good: nothing wrote the held final reply or ended the turn, so the session read
        as working on every surface while nothing ran, and the next prompt was absorbed into the dead turn
        as mid-turn input. The settle lands the held reply mid-turn-shaped, then an end_turn record
        carrying the failure, and the next prompt opens its own turn. No interrupt goes out on the dead
        transport: the SDK's request path waits on a reply with no timeout and its reader is gone, so a
        worker that sent one would sit there for good (busy True, mode locked, kill's join timing out);
        the pump's teardown of that client is what stops the turn."""
        class DyingClient(FakeClient):
            def next_turn_notification(self, turn_id):
                n = super().next_turn_notification(turn_id)
                if isinstance(n, BaseException):    # the SDK router's shape: fail_all → queue → raise
                    raise n
                return n

            def turn_interrupt(self, tid, turn_id):
                self._rec("turn_interrupt", tid, turn_id)
                self.reply.wait()                   # the SDK's shape with its reader gone: no reply, ever

        def item(turn, ms, it):
            return ("item/completed", {"threadId": "T-1", "turnId": turn, "completedAtMs": ms, "item": it})

        fake = DyingClient()
        fake.reply = threading.Event()
        self.addCleanup(fake.reply.set)             # a worker wedged on the interrupt is freed at the end
        fake.hold_open = True
        # wire stamps track the wall clock, as the app-server's do: the settle is clock-stamped, and a
        # fixed-past fixture stamp would sort the SECOND turn's items ahead of it in the parse
        ms = int(time.time() * 1000)
        fake.scripts = [
            [item("t-1", ms, {"type": "userMessage", "id": "u-1",
                              "content": [{"type": "text", "text": "run the build"}]}),
             item("t-1", ms + 1000, {"type": "agentMessage", "id": "a-1", "text": "partial reply"})],
            [item("t-2", ms + 5000, {"type": "userMessage", "id": "u-2",
                                     "content": [{"type": "text", "text": "try again"}]}),
             item("t-2", ms + 6000, {"type": "agentMessage", "id": "a-2", "text": "ack: try again"}),
             ("turn/completed", {"threadId": "T-1",
                                 "turn": {"id": "t-2", "items": [], "status": "completed"}})]]
        be, _, _ = build(factory=lambda: fake)
        sid = be.spawn("web", "/TESTDIR")
        path = Path(be.transcript_path(sid))

        def recs():
            return [json.loads(l) for l in path.read_text().splitlines()] if path.exists() else []
        self.assertTrue(be.send(sid, "run the build"))
        self.assertTrue(until(lambda: any(r["type"] == "user" for r in recs())))
        fake.turn_queues["t-1"].put(RuntimeError("synthetic: app-server connection lost"))
        self.assertTrue(until(lambda: not be.busy(sid) and be.launch_error(sid) is not None),
                        "worker never settled; interrupt calls: %r" % fake.called("turn_interrupt"))
        self.assertIn("connection lost", be.launch_error(sid)["text"])
        rows = recs()
        self.assertEqual([r["type"] for r in rows], ["user", "assistant", "assistant"])
        held, settle = rows[1], rows[2]
        self.assertEqual(held["message"]["content"][0]["text"], "partial reply")
        self.assertIsNone(held["message"]["stop_reason"])       # the turn genuinely didn't settle
        self.assertEqual(settle["message"]["stop_reason"], "end_turn")
        self.assertTrue(settle.get("isApiErrorMessage"))
        self.assertIn("connection lost", settle["message"]["content"][0]["text"])
        self.assertEqual(settle["parentUuid"], held["uuid"])
        self.assertEqual(fake.called("turn_interrupt"), [])
        # the next prompt opens its OWN turn: the event model reads the abandoned one as ended
        self.assertTrue(be.send(sid, "try again"))
        self.assertTrue(until(lambda: not be.busy(sid) and len(recs()) == 5))
        parsed = em.parse_session(str(path), rompuuid=sid, name="web", dir="/TESTDIR",
                                  candidate_files=[str(path)], sdk_human=True)
        self.assertEqual([t["ended"] for t in parsed["turns"]], [True, True])
        be.kill(sid)

    def test_turn_abandoned_by_a_failed_write_is_interrupted(self):
        """The other way a turn is abandoned after its ACK: the transcript append raises (a full disk)
        with the app-server alive and still running the instruction. The turn is told to stop (the
        transport is up, so the reply comes), the settle's own failed write is logged, and launch_error
        names the original fault, not the settle's."""
        logs = []
        fake = FakeClient()
        be = cb.CodexBackend(tempfile.mkdtemp(), client_factory=lambda: fake, log=logs.append)
        sid = be.spawn("web", "/TESTDIR")

        writes = []
        def failing_append(s, recs):
            # the loop's write fails first; the settle's own write fails with a DIFFERENT error, so the
            # test can tell which of the two launch_error and the log each carry
            writes.append(recs)
            raise (OSError(28, "No space left on device") if len(writes) == 1
                   else OSError(5, "Input/output error"))
        be._append = failing_append
        self.assertTrue(be.send(sid, "write fails"))
        self.assertTrue(until(lambda: not be.busy(sid) and be.launch_error(sid) is not None))
        self.assertIn("No space left", be.launch_error(sid)["text"])
        self.assertNotIn("Input/output", be.launch_error(sid)["text"])
        self.assertEqual([c[2] for c in fake.called("turn_interrupt")], ["t-1"])
        settle_logs = [m for m in logs if m.startswith("abandoned turn settle")]
        self.assertEqual(len(settle_logs), 1, logs)
        self.assertIn("Input/output error", settle_logs[0])
        self.assertEqual(len(writes), 2)             # the loop's, then the settle's; nothing else wrote
        be.kill(sid)

    def test_kill_resume_roundtrip(self):
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        be.send(sid, "one")
        self.assertTrue(until(lambda: not be.busy(sid)))
        self.assertTrue(be.kill(sid))
        self.assertFalse(be.owns(sid))
        self.assertNotIn(sid, be.live_sessions())
        self.assertTrue(be.resume("web", sid))
        self.assertTrue(be.owns(sid))
        be.send(sid, "two")
        self.assertTrue(until(lambda: len(fake.called("thread_resume")) == 1))
        resume_params = fake.called("thread_resume")[0][2]
        self.assertEqual(resume_params["permissions"], "romp_workspace")
        self.assertEqual(resume_params["runtimeWorkspaceRoots"], ["/TESTDIR"])
        self.assertNotIn("sandbox", resume_params)
        # the reply is discarded, so the resume asks for the thread's metadata only, never its history
        # (2026-11-25)
        self.assertIs(resume_params.get("excludeTurns"), True)
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))

    def test_turn_start_failure_keeps_the_unacknowledged_batch_for_retry(self):
        class FailOnceClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.attempts = []
                self.failed = threading.Event()
                self.retry_entered = threading.Event()
                self.allow_retry = threading.Event()

            def turn_start(self, tid, input_items, params=None):
                self.attempts.append([i["text"] for i in input_items])
                if len(self.attempts) == 1:
                    self.failed.set()
                    raise RuntimeError("synthetic pre-ack failure")
                self.retry_entered.set()
                self.allow_retry.wait(5)
                return super().turn_start(tid, input_items, params)

        fake = FailOnceClient()
        be, _, tmp = build(factory=lambda: fake)
        sid = be.spawn("web", "/TESTDIR")
        # Build one deterministic two-message batch before allowing the worker to start.
        ensure = be._ensure_worker
        be._ensure_worker = lambda s: None
        self.assertTrue(be.send(sid, "first"))
        self.assertTrue(be.send(sid, "second"))
        be._ensure_worker = ensure
        self.assertTrue(be.wake(sid))
        self.assertTrue(fake.failed.wait(2))
        self.assertEqual(be.pending_queued(sid), ["first", "second"])
        rows = json.loads((Path(tmp) / "codex" / "registry.json").read_text())
        self.assertEqual(registry_queue_texts(rows, sid), ["first", "second"])
        self.assertTrue(fake.retry_entered.wait(2))
        fake.allow_retry.set()
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))
        self.assertEqual(fake.attempts, [["first", "second"], ["first", "second"]])

    def test_turn_ack_persistence_failure_cleans_up_and_retries_the_durable_batch(self):
        class BlockingRetryClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.start_attempts = 0
                self.retry_entered = threading.Event()
                self.allow_retry = threading.Event()

            def turn_start(self, tid, input_items, params=None):
                self.start_attempts += 1
                if self.start_attempts == 2:
                    self.retry_entered.set()
                    self.allow_retry.wait(5)
                return super().turn_start(tid, input_items, params)

        fake = BlockingRetryClient()
        be, _, tmp = build(factory=lambda: fake)
        sid = be.spawn("web", "/TESTDIR")
        save = be._save_registry
        failed = threading.Event()

        def fail_first_ack(s, **kwargs):
            if kwargs.get("queue_ack") is not None and not failed.is_set():
                failed.set()
                raise OSError("synthetic registry ACK failure")
            return save(s, **kwargs)

        be._save_registry = fail_first_ack
        self.assertTrue(be.send(sid, "survive ACK failure"))
        self.assertTrue(failed.wait(2))
        self.assertTrue(fake.retry_entered.wait(2))
        self.assertEqual(fake.called("unregister"), [("unregister", "t-1")])
        self.assertEqual(fake.called("turn_interrupt")[0][2], "t-1")
        self.assertEqual(be.pending_queued(sid), ["survive ACK failure"])
        rows = json.loads((Path(tmp) / "codex" / "registry.json").read_text())
        self.assertEqual(registry_queue_texts(rows, sid), ["survive ACK failure"])

        fake.allow_retry.set()
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))
        self.assertEqual(fake.start_attempts, 2)
        self.assertEqual([call[1] for call in fake.called("unregister")], ["t-1", "t-2"])
        rows = json.loads((Path(tmp) / "codex" / "registry.json").read_text())
        self.assertEqual(registry_queue_texts(rows, sid), [])

    def test_permanent_turn_rejection_parks_without_spin_until_explicit_change(self):
        class InvalidParamsError(RuntimeError):
            def __init__(self, message):
                super().__init__(message)
                self.code = -32602

        class RejectingClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.attempts = []

            def turn_start(self, tid, input_items, params=None):
                self.attempts.append((list(input_items), dict(params or {})))
                raise InvalidParamsError("model is not available")

        fake = RejectingClient()
        be, _, _ = build(factory=lambda: fake)
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, "keep this durable"))
        self.assertTrue(until(lambda: len(fake.attempts) == 1))
        time.sleep(0.65)  # exceeds the old 0.25s retry; a permanent rejection has no timer
        self.assertEqual(len(fake.attempts), 1)
        self.assertEqual(be.pending_queued(sid), ["keep this durable"])
        self.assertIn("model is not available", be.launch_error(sid)["text"])
        self.assertTrue(be.wake(sid))
        time.sleep(0.35)
        self.assertEqual(len(fake.attempts), 1, "an ordinary wake must not repeat a rejected RPC")
        self.assertTrue(be.set_model(sid, "gpt-5-fixed"))
        self.assertTrue(until(lambda: len(fake.attempts) == 2))
        self.assertEqual(fake.attempts[1][1]["model"], "gpt-5-fixed")
        time.sleep(0.65)
        self.assertEqual(len(fake.attempts), 2, "the replacement request parks if it is rejected too")
        self.assertTrue(be.kill(sid))

    def test_a_queue_parked_on_a_permanent_rejection_reads_not_busy_until_a_change_re_arms_it(self):
        # The kernel takes busy() as its authoritative "turn open" word: a model or effort pick parks behind
        # it (a Codex pick applies at the next turn_start), and its drain skips the session for as long as
        # busy() holds. A queue the worker parked on a permanent rejection read busy — non-empty, yet nothing
        # in flight and no timer — so the very pick that would have unparked it was parked in turn, with no
        # way out: this backend has no unqueue, and kill + resume re-arm the same queue with the same model
        # (review, 2026-09-11). Parked reads not busy; an explicit change re-arms the retry and reads busy
        # again from that event on, so a pick pressed after it parks behind the retry in press order.
        class InvalidParamsError(RuntimeError):
            def __init__(self, message):
                super().__init__(message)
                self.code = -32602

        class RejectingClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.attempts = []
                self.retry_started = threading.Event()   # the accepted retry is held INSIDE turn_start
                self.release_retry = threading.Event()

            def turn_start(self, tid, input_items, params=None):
                self.attempts.append((list(input_items), dict(params or {})))
                if (params or {}).get("model") != "gpt-5-fixed":
                    raise InvalidParamsError("model is not available")
                self.retry_started.set()
                self.release_retry.wait(5)
                return super().turn_start(tid, input_items, params)

        fake = RejectingClient()
        be, _, _ = build(factory=lambda: fake)
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, "keep this durable"))
        self.assertTrue(until(lambda: be.launch_error(sid) is not None))   # written with the park, under the lock
        self.assertEqual(len(fake.attempts), 1)
        self.assertEqual(be.pending_queued(sid), ["keep this durable"], "the send stays visible as queued")
        self.assertFalse(be.busy(sid), "a queue parked on a permanent rejection is neither in flight nor about to run")
        # The event is the explicit change, not the worker's wake: with the worker still asleep in kick.wait(),
        # a setter's generation bump alone re-arms the retry, and busy() says so before the worker clears the
        # rejection — so a send handed over right then never arms a hold waiting for a turn to open.
        s = be._session(sid)
        with s.lock:
            s.change_generation += 1
        self.assertTrue(be.busy(sid), "a moved generation is a retry about to run")
        with s.lock:
            s.change_generation -= 1
        self.assertFalse(be.busy(sid))
        self.assertTrue(be.set_model(sid, "gpt-5-fixed"))
        self.assertTrue(fake.retry_started.wait(5))
        self.assertTrue(be.busy(sid), "the retry the pick armed is in flight: busy, so a later pick parks behind it")
        fake.release_retry.set()
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))
        self.assertEqual(fake.attempts[1][1]["model"], "gpt-5-fixed")
        self.assertTrue(be.kill(sid))

    def test_permanent_placeholder_prepare_parks_until_cwd_change(self):
        class InvalidParamsError(RuntimeError):
            code = -32602

        class CwdRejectingClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.prepare_attempts = []

            def thread_start(self, params=None):
                self.prepare_attempts.append(dict(params or {}))
                if (params or {}).get("cwd") != "/FIXED":
                    raise InvalidParamsError("unknown permission profile for cwd")
                return super().thread_start(params)

        fake = CwdRejectingClient()
        be, _, tmp = build(factory=lambda: fake)
        sid = be.spawn("web", "/TESTDIR")       # visible failed-* placeholder
        self.assertTrue(be.send(sid, "keep this durable"))
        self.assertTrue(until(lambda: len(fake.prepare_attempts) == 2))
        time.sleep(0.65)                          # exceeds the old automatic retry
        self.assertEqual(len(fake.prepare_attempts), 2)
        self.assertEqual(be.pending_queued(sid), ["keep this durable"])
        rows = json.loads((Path(tmp) / "codex" / "registry.json").read_text())
        self.assertEqual(registry_queue_texts(rows, sid), ["keep this durable"])
        self.assertIn("thread preparation rejected", be.launch_error(sid)["text"])
        self.assertTrue(be.wake(sid))
        time.sleep(0.35)
        self.assertEqual(len(fake.prepare_attempts), 2,
                         "an ordinary wake must not repeat rejected thread preparation")
        self.assertTrue(be.resume("web", sid, cwd="/FIXED"))
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))
        self.assertEqual(len(fake.prepare_attempts), 3)
        self.assertEqual(fake.prepare_attempts[-1]["cwd"], "/FIXED")

    def test_permanent_resume_prepare_retries_on_new_client_generation(self):
        class InvalidRequestError(RuntimeError):
            code = -32600

        class ResumeRejectingClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.resume_attempts = 0

            def thread_resume(self, tid, params=None):
                self.resume_attempts += 1
                raise InvalidRequestError("stored thread is unavailable on this server")

        old, replacement = ResumeRejectingClient(), FakeClient()
        clients = [old, replacement]
        be, _, tmp = build(factory=lambda: clients.pop(0))
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.resume("web", sid))
        self.assertTrue(be.send(sid, "retry after replacement"))
        self.assertTrue(until(lambda: old.resume_attempts == 1))
        time.sleep(0.65)
        self.assertEqual(old.resume_attempts, 1)
        rows = json.loads((Path(tmp) / "codex" / "registry.json").read_text())
        self.assertEqual(registry_queue_texts(rows, sid), ["retry after replacement"])
        with be._client_lock:
            be._record_client_failure_locked(RuntimeError("replace generation"), old)
            be._client_retry_at = 0.0
        self.assertTrue(be.available())
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))
        self.assertEqual(len(replacement.called("thread_resume")), 1)
        self.assertEqual(len(replacement.called("turn_start")), 1)

    def test_transient_thread_prepare_still_retries(self):
        class ResumeFailsOnceClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.resume_attempts = 0

            def thread_resume(self, tid, params=None):
                self.resume_attempts += 1
                if self.resume_attempts == 1:
                    raise RuntimeError("synthetic transient resume failure")
                return super().thread_resume(tid, params)

        fake = ResumeFailsOnceClient()
        be, _, _ = build(factory=lambda: fake)
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.resume("web", sid))
        self.assertTrue(be.send(sid, "retry transient prepare"))
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid), timeout=3))
        self.assertEqual(fake.resume_attempts, 2)

    def test_resume_reply_the_sdk_cannot_parse_still_runs_the_turn(self):
        # A kernel restart resumes every durable thread before its next turn. The pinned SDK validates
        # thread/resume's success reply against its generated models AFTER the app-server has resumed
        # the thread, and that reply carries the whole thread history: one item kind the runtime writes
        # that the models predate (a subAgentActivity whose kind the SDK's enum lacks) fails the item
        # union for every member, so a thread holding a few dozen of them raised over a thousand
        # validation errors from a resume that had succeeded. The backend reads nothing from that reply,
        # yet it treated the raise as a failed turn: a launchError the size of the error text, no
        # turn/start, the queue parked on the backoff forever, and only ending the session (losing the
        # thread) recovered it (2026-09-19). The fake reaches the server (super records the call) and
        # then fails exactly as the client does; the resume must count as done and the turn must run.
        class ValidationError(ValueError):
            """The SDK's reply validation failure, by shape: pydantic's class name, errors() and
            error_count(), a str() that opens with the count and the response model, and inputs
            that carry the values which failed (for a 'missing' error, the whole item)."""
            def __init__(self):
                super().__init__("3 validation errors for ThreadResumeResponse")

            def errors(self):
                # in pydantic's order: the item union is plain, so the FIRST member (UserMessageThreadItem)
                # fails first, a 'missing' whose input is the whole item, and the member that names the
                # drift (SubAgentActivityThreadItem.kind, an enum failure) comes later; a second item in
                # a later turn fails the same way, so the line must name two positions, each once
                item = {"type": "subAgentActivity", "kind": "completed",
                        "text": "SYNTHETIC-ITEM-INPUT-NEVER-LOGGED"}
                return [{"type": "missing", "input": item,
                         "loc": ("thread", "turns", 0, "items", 3, "UserMessageThreadItem", "content"),
                         "msg": "Field required"},
                        {"type": "enum", "input": "completed",
                         "loc": ("thread", "turns", 0, "items", 3, "SubAgentActivityThreadItem", "kind"),
                         "msg": "Input should be 'started', 'interacted' or 'interrupted'"},
                        {"type": "missing", "input": item,
                         "loc": ("thread", "turns", 2, "items", 0, "UserMessageThreadItem", "content"),
                         "msg": "Field required"}]

            def error_count(self):
                return 3

        class UnreadableResumeReplyClient(FakeClient):
            def thread_resume(self, tid, params=None):
                super().thread_resume(tid, params)    # recorded: the server was reached and resumed it
                raise ValidationError()

        fake = UnreadableResumeReplyClient()
        lines = []
        be, _, tmp = build(factory=lambda: fake, log=lines.append)
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.resume("web", sid))       # loaded is off again: the next turn resumes first
        # the line names the SDK that raised, read from the installed distribution (an already-importable
        # copy wins over codexvenv and need not be the pin); stubbed, so the wording is pinned, not the box
        with mock.patch.object(cb, "_installed_sdk_version", lambda: "0.999.0", create=True):
            self.assertTrue(be.send(sid, "hello after the restart"))
            self.assertTrue(until(lambda: be.launch_error(sid) is not None
                                  or (not be.busy(sid) and not be.pending_queued(sid))))
            self.assertIsNone(be.launch_error(sid), "an unreadable resume reply was filed as a failed turn")
            self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))
        self.assertEqual(len(fake.called("thread_resume")), 1)
        self.assertEqual(len(fake.called("turn_start")), 1)
        self.assertIsNone(be.launch_error(sid))
        rows = json.loads((Path(tmp) / "codex" / "registry.json").read_text())
        self.assertIsNone(rows[sid].get("launchError"))
        # one line says what happened, in identifiers only: the session, the installed SDK, the count and
        # the failing items by position, each once
        mention = [l for l in lines if "thread/resume" in l]
        self.assertEqual(len(mention), 1, lines)
        self.assertIn(sid, mention[0])
        self.assertIn("the installed SDK (openai-codex 0.999.0)", mention[0])
        self.assertIn("3 validation errors over 2 items (thread.turns.0.items.3, thread.turns.2.items.0)",
                      mention[0])
        # not the first error's location: its member is whichever the union declares first, unrelated to
        # the drift, and would send a reader after user messages that are fine
        self.assertNotIn("UserMessageThreadItem", mention[0])
        # and no line carries a value from the reply: not an input (transcript content for a
        # text-bearing item kind), not the exception's own text (which lists every input)
        joined = "\n".join(lines)
        self.assertNotIn("SYNTHETIC-ITEM-INPUT-NEVER-LOGGED", joined)
        self.assertNotIn("3 validation errors for ThreadResumeResponse", joined)

    def test_resume_asks_for_no_history_so_the_reply_parses(self):
        # The case above is the safety net; this is the reason it should not fire. The backend never reads
        # the resume reply, yet thread/resume answered with the thread's whole history by default (megabytes
        # on a long thread), which the pinned SDK validated on every kernel restart and, when an item kind
        # its models predate was in there, logged as an unreadable reply. The runtime takes a stable
        # excludeTurns flag that leaves the turns out (2026-11-25). The fake plays a server that sends the
        # history only when not told otherwise: without the flag its reply fails the SDK's models as
        # the client would, with the flag it parses.
        class ValidationError(ValueError):
            """The SDK's reply validation failure, by shape (the case above has the full annotation)."""
            def __init__(self):
                super().__init__("1 validation error for ThreadResumeResponse")

            def errors(self):
                return [{"type": "enum", "input": "completed",
                         "loc": ("thread", "turns", 0, "items", 0, "SubAgentActivityThreadItem", "kind"),
                         "msg": "Input should be 'started', 'interacted' or 'interrupted'"}]

            def error_count(self):
                return 1

        class HistoryOnRequestClient(FakeClient):
            def thread_resume(self, tid, params=None):
                reply = super().thread_resume(tid, params)   # recorded: the server was reached
                if (params or {}).get("excludeTurns") is not True:
                    raise ValidationError()                  # the history came back and failed the models
                return reply

        fake = HistoryOnRequestClient()
        lines = []
        be, _, _ = build(factory=lambda: fake, log=lines.append)
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.resume("web", sid))       # loaded is off again: the next turn resumes first
        self.assertTrue(be.send(sid, "hello after the restart"))
        self.assertTrue(until(lambda: len(fake.called("turn_start")) == 1))
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))
        self.assertEqual(len(fake.called("turn_start")), 1)
        self.assertIsNone(be.launch_error(sid))
        self.assertEqual([l for l in lines if "thread/resume" in l], [], lines)
        self.assertEqual(len(fake.called("thread_resume")), 1)
        self.assertIs(fake.called("thread_resume")[0][2]["excludeTurns"], True)
        be.kill(sid)

    def test_a_resume_failure_under_another_name_still_fails_the_turn(self):
        # The tolerance is for the SDK's reply validation class alone. A failure that merely carries an
        # errors() method under another name is not it, and keeps today's path: the turn fails, the
        # launchError names it, turn/start is never sent, and the send stays queued for the retry.
        class LooksLikeValidation(RuntimeError):
            def errors(self):
                return [{"loc": ("thread",), "type": "missing"}]

        class ResumeFailingClient(FakeClient):
            def thread_resume(self, tid, params=None):
                super().thread_resume(tid, params)
                raise LooksLikeValidation("synthetic resume failure that is not a model mismatch")

        fake = ResumeFailingClient()
        be, _, _ = build(factory=lambda: fake)
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.resume("web", sid))
        self.assertTrue(be.send(sid, "hello after the restart"))
        self.assertTrue(until(lambda: be.launch_error(sid) is not None))
        self.assertTrue(be.launch_error(sid)["text"].startswith(
            "codex turn failed: synthetic resume failure that is not a model mismatch"))
        self.assertEqual(fake.called("turn_start"), [])
        self.assertEqual(be.pending_queued(sid), ["hello after the restart"])

    def test_a_turn_streaming_an_unknown_item_kind_completes(self):
        # The resume tolerance would only move the failure one step later if the same item kind broke
        # the turn's own stream. It does not: the pinned SDK's reader hands a notification its models
        # cannot parse to the router as an unknown notification carrying the raw wire params (no
        # model_dump), the backend's _dump passes that dict through, and the normalizer counts the kind
        # as vocabulary it does not render. Delivered here exactly as the reader would: raw params on
        # item/started, item/completed and the turn/completed whose items list it (2026-09-19).
        item = {"type": "subAgentActivity", "id": "s-1", "kind": "completed", "agentPath": "helper",
                "agentThreadId": "11111111-2222-4333-8444-666666666666"}

        def raw(method, params):
            return SimpleNamespace(method=method, payload=SimpleNamespace(params=params))

        class RawItemClient(FakeClient):
            def turn_start(self, tid, input_items, params=None):
                self.hold_open = True          # super queues nothing: the stream is scripted below
                self.scripts = [[]]
                started = super().turn_start(tid, input_items, params)
                turn_id = started.turn.id
                q = self.turn_queues[turn_id]
                ms = 1781100000000 + self._n * 100000
                q.put(note("item/completed", {"threadId": tid, "turnId": turn_id, "completedAtMs": ms,
                                              "item": {"type": "userMessage", "id": "u-1",
                                                       "content": list(input_items)}}))
                q.put(raw("item/started", {"threadId": tid, "turnId": turn_id, "item": item}))
                q.put(raw("item/completed", {"threadId": tid, "turnId": turn_id,
                                             "completedAtMs": ms + 500, "item": item}))
                q.put(note("item/completed", {"threadId": tid, "turnId": turn_id, "completedAtMs": ms + 1000,
                                              "item": {"type": "agentMessage", "id": "a-1",
                                                       "text": "ack after the helper finished"}}))
                q.put(raw("turn/completed", {"threadId": tid,
                                             "turn": {"id": turn_id, "items": [item],
                                                      "status": "completed"}}))
                return started

        fake = RawItemClient()
        be, _, _ = build(factory=lambda: fake)
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, "run the helper"))
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))
        self.assertIsNone(be.launch_error(sid))
        recs = [json.loads(l) for l in Path(be.transcript_path(sid)).read_text().splitlines()]
        self.assertEqual([r["type"] for r in recs], ["user", "assistant"])
        self.assertIn("ack after the helper finished", json.dumps(recs[-1]))
        self.assertEqual(be._session(sid).norm.skipped, {"subAgentActivity": 1})

    def test_new_client_generation_retries_a_parked_permanent_rejection(self):
        class InvalidRequestError(RuntimeError):
            code = -32600

        class RejectOnceClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.rejected = threading.Event()

            def turn_start(self, tid, input_items, params=None):
                self.rejected.set()
                raise InvalidRequestError("old server rejected request")

        old, replacement = RejectOnceClient(), FakeClient()
        clients = [old, replacement]
        be, _, _ = build(factory=lambda: clients.pop(0))
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, "retry on replacement"))
        self.assertTrue(old.rejected.wait(2))
        with be._client_lock:
            be._record_client_failure_locked(RuntimeError("replace generation"), old)
            be._client_retry_at = 0.0
        self.assertTrue(be.available())
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))
        self.assertEqual(len(replacement.called("turn_start")), 1)

    def test_replacement_server_resumes_a_thread_the_dead_server_had_loaded(self):
        # `loaded` meant "thread/resume done in this process", but the process that has to know the
        # thread is the app-server, and the backend replaces that one on the fly when the pump sees
        # it die. The thread stayed "loaded" on a server that had never seen it, turn/start went out
        # with no thread/resume before it, and the app-server refuses that with "thread not found":
        # a permanent rejection, so every resend met the same refusal until a kernel restart. The fake
        # answers the way the pinned app-server does, so the turn completing proves the resume came
        # first; the old server started the thread itself and must not be resumed on the way there.
        class InvalidRequestError(RuntimeError):
            code = -32600

        class ThreadAwareClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.known = set()

            def thread_start(self, params=None):
                resp = super().thread_start(params)
                self.known.add(resp.thread.id)
                return resp

            def thread_resume(self, tid, params=None):
                self.known.add(tid)
                return super().thread_resume(tid, params)

            def turn_start(self, tid, input_items, params=None):
                if tid not in self.known:
                    raise InvalidRequestError("thread not found: %s" % tid)
                return super().turn_start(tid, input_items, params)

        old, replacement = ThreadAwareClient(), ThreadAwareClient()
        clients = [old, replacement]
        be, _, _ = build(factory=lambda: clients.pop(0))
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, "first"))
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))
        self.assertEqual(len(old.called("turn_start")), 1)
        with be._client_lock:                  # the old app-server died: the pump's invalidation
            be._record_client_failure_locked(RuntimeError("server died"), old)
            be._client_retry_at = 0.0
        self.assertTrue(be.send(sid, "second"))
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)),
                        "the second turn never ran on the replacement server")
        resumes = replacement.called("thread_resume")
        self.assertEqual([r[1] for r in resumes], [be._session(sid).tid])
        self.assertEqual(len(replacement.called("turn_start")), 1)
        self.assertLess(replacement.calls.index(resumes[0]),
                        replacement.calls.index(replacement.called("turn_start")[0]))
        self.assertEqual(old.called("thread_resume"), [])

    def test_client_factory_failure_backs_off_then_recovers_queued_session(self):
        fake = FakeClient()
        attempts = []

        def flaky_factory():
            attempts.append(time.monotonic())
            if len(attempts) == 1:
                raise RuntimeError("synthetic unavailable client")
            return fake

        # a HUGE backoff floor makes the no-hot-spin phase DETERMINISTIC (the r48 release
        # gate, twice on the same runner): the real 0.25s floor raced the main thread — a
        # descheduled runner let the LEGITIMATE 250ms retry fire before the assertion ran,
        # and the test read its own backoff expiring as a hot spin. With the floor pinned
        # high, a second attempt before the worker parks can only be a real hot spin.
        saved_floor = cb.CLIENT_RETRY_MIN
        cb.CLIENT_RETRY_MIN = 30.0
        self.addCleanup(setattr, cb, "CLIENT_RETRY_MIN", saved_floor)
        be, _, _ = build(factory=flaky_factory)
        sid = be.spawn("web", "/TESTDIR")
        s = dict(be._session_items())[sid]
        self.assertTrue(be.send(sid, "retry me"))
        self.assertTrue(until(lambda: len(attempts) == 1), "the first attempt fires")
        # Release the backoff only once the worker is PARKED in it (s.parked, set right before its
        # wait). The worker clears stale kicks just before parking, so a release kicked earlier —
        # after a fixed sleep, as this test did — was discarded whenever the runner descheduled the
        # worker between the failed attempt and that clear (its registry save and push sit there),
        # and the worker slept the whole floor while the assertion below timed out (pulls 1026 and
        # 991, 2026-09-08; reproduced by slowing that stretch). Waiting on the park makes the release
        # an event the worker cannot miss, whatever the runner's speed.
        self.assertTrue(until(lambda: s.parked.is_set(), timeout=20), "the worker parks in its backoff")
        self.assertEqual(len(attempts), 1, "unavailable client must not hot-spin before parking")
        with be._client_lock:
            be._client_retry_at = 0.0                  # the explicit release, not a timer race
        s.kick.set()
        # a GENEROUS bound: the recovery is event-shaped (the explicit release above is
        # the event), so only "eventually" matters — the 3s bound starved the worker
        # thread on a runner at load 20+ (the r63 release gate: a 55-minute full suite)
        self.assertTrue(until(lambda: len(attempts) >= 2 and not be.busy(sid), timeout=20))
        self.assertEqual(len(fake.called("thread_start")), 1,
                         "the pending placeholder must become a real Codex thread")
        self.assertFalse(be.pending_queued(sid))
        # A thread the server itself just created is loaded on that server: the next turn goes
        # straight to turn/start, with no thread/resume ahead of it. `loaded` counts only while its
        # recorded app-server generation matches the current one, so the create path has to record
        # the generation it created on; left unrecorded (None), every later turn would re-resume
        # the same live server first, an extra RPC per turn that one turn never shows.
        self.assertTrue(be.send(sid, "and again"))
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid), timeout=20))
        self.assertEqual(fake.called("thread_resume"), [],
                         "a thread the server itself created is never resumed on that server")
        self.assertEqual(len(fake.called("turn_start")), 2)

    def test_turn_end_pokes_after_busy_clears(self):
        # the kernel's parked-op drain wakes on the poke (2026-09-03): every in-loop poke fires while the
        # turn is still open (turn_id set → busy() True), so the finally must poke once more AFTER it clears,
        # or a parked op on a Codex session waits out the pusher's backstop instead of firing on the event
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        seen = []
        real = be.poke
        be.poke = lambda: (seen.append(be.busy(sid)), real())
        self.assertTrue(be.send(sid, "one"))
        self.assertTrue(until(lambda: not be.busy(sid)))
        self.assertTrue(until(lambda: False in seen), "a poke observed the settled turn (busy() False)")

    def test_kill_interrupts_an_active_turn_and_worker_exits(self):
        be, fake, _ = build()
        fake.hold_open = True
        fake.scripts = [[("item/completed",
                          {"threadId": "T-1", "turnId": "t-1", "completedAtMs": 1781100000000,
                           "item": {"type": "userMessage", "id": "u-1",
                                    "content": [{"type": "text", "text": "keep running"}]}})]]
        sid = be.spawn("web", "/TESTDIR")
        be.send(sid, "keep running")
        self.assertTrue(until(lambda: be.live_sessions()[sid]["state"] == "working"))
        worker = be._sessions[sid].worker
        self.assertTrue(be.kill(sid))
        self.assertEqual(fake.called("turn_interrupt")[0][2], "t-1")
        self.assertTrue(until(lambda: not worker.is_alive()))
        self.assertFalse(be.owns(sid))

    def test_kill_cleans_up_an_active_turn_when_dead_registry_write_fails(self):
        be, fake, tmp = build()
        fake.hold_open = True
        fake.scripts = [[("item/completed",
                          {"threadId": "T-1", "turnId": "t-1", "completedAtMs": 1781100000000,
                           "item": {"type": "userMessage", "id": "u-1",
                                    "content": [{"type": "text", "text": "keep running"}]}})]]
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, "keep running"))
        self.assertTrue(until(lambda: be.live_sessions()[sid]["state"] == "working"))
        worker = be._session(sid).worker
        save = be._save_registry

        def fail_dead_save(s, **kwargs):
            if "dead" in kwargs.get("fields", ()):
                raise OSError("synthetic dead-state persistence failure")
            return save(s, **kwargs)

        be._save_registry = fail_dead_save
        with self.assertRaisesRegex(OSError, "synthetic dead-state persistence failure"):
            be.kill(sid)
        self.assertEqual(fake.called("turn_interrupt")[0][2], "t-1")
        self.assertTrue(until(lambda: not worker.is_alive()))
        self.assertFalse(be.owns(sid))
        rows = json.loads((Path(tmp) / "codex" / "registry.json").read_text())
        self.assertFalse(rows[sid]["dead"], "the failed durable mutation must not pretend it landed")

    def test_kill_can_mark_dead_while_turn_start_is_in_flight_then_interrupts_the_ack(self):
        class BlockingStartClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.start_entered = threading.Event()
                self.release_start = threading.Event()

            def turn_start(self, tid, input_items, params=None):
                self.start_entered.set()
                self.release_start.wait(2)
                return super().turn_start(tid, input_items, params)

        fake = BlockingStartClient()
        be, _, _ = build(factory=lambda: fake)
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, "start slowly"))
        self.assertTrue(fake.start_entered.wait(1))
        result = []
        killer = threading.Thread(target=lambda: result.append(be.kill(sid)))
        killer.start()
        self.assertTrue(until(lambda: not be.owns(sid), timeout=0.5),
                        "turn/start must not hold the session lock needed by kill")
        fake.release_start.set()
        killer.join(2)
        self.assertFalse(killer.is_alive())
        self.assertEqual(result, [True])
        self.assertEqual(fake.called("turn_interrupt")[0][2], "t-1",
                         "an ACK that races kill must be interrupted as soon as its id exists")

    def test_concurrent_worker_ensure_starts_exactly_one_thread(self):
        be, _, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        s = be._sessions[sid]
        started = []
        release = threading.Event()

        def parked_worker(session):
            started.append(threading.get_ident())
            release.wait(5)

        be._work = parked_worker
        callers = [threading.Thread(target=be._ensure_worker, args=(s,)) for _ in range(20)]
        for t in callers:
            t.start()
        for t in callers:
            t.join(2)
        self.assertEqual(len(started), 1)
        release.set()
        self.assertTrue(until(lambda: not s.worker.is_alive()))

    def test_registry_and_chain_survive_backend_restart(self):
        be, fake, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        be.send(sid, "first")
        self.assertTrue(until(lambda: not be.busy(sid)))
        # a NEW backend over the same state dir (kernel restart): same session, resumed lazily,
        # and the file's uuid chain continues off the pre-restart tail (_tail_state re-anchor)
        be2 = cb.CodexBackend(tmp, client_factory=lambda: fake)
        self.assertTrue(be2.owns(sid))
        be2.send(sid, "second")
        self.assertTrue(until(lambda: not be2.busy(sid) and not be2.pending_queued(sid)))
        recs = [json.loads(l) for l in Path(be2.transcript_path(sid)).read_text().splitlines()]
        for prev, r in zip(recs, recs[1:]):
            self.assertEqual(r["parentUuid"], prev["uuid"],
                             "chain broke across the restart at %s" % r["uuid"])
        self.assertEqual(len({r["uuid"] for r in recs}), len(recs))

    def test_a_torn_trailing_line_does_not_swallow_the_next_record(self):
        # A torn write (write(2) short under ENOSPC, a kill between pages) leaves the transcript ending
        # mid-record with no newline. The next batch's first record was written straight after the
        # fragment: one unparseable line every reader skips, so the record vanished — after a restart
        # that is the user's next prompt — while _append still retired its echo by text, leaving the
        # prompt nowhere in the UI. The fix closes the fragment's line before writing.
        be, fake, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, "first"))
        self.assertTrue(until(lambda: not be.busy(sid)))
        p = Path(be.transcript_path(sid))
        whole = p.read_text()
        before = [json.loads(l) for l in whole.splitlines()]
        self.assertEqual([r["type"] for r in before], ["user", "assistant"])
        fragment = json.dumps({"type": "user", "uuid": "11111111-2222-4333-8444-555555555555",
                               "parentUuid": before[-1]["uuid"], "timestamp": "2026-06-01T00:00:00.000Z",
                               "message": {"role": "user", "content": "a record the tear cut short"}})[:60]
        p.write_text(whole + fragment)          # the tear: a partial record, no line end
        be2 = cb.CodexBackend(tmp, client_factory=lambda: fake)   # the restart after the kill
        self.assertTrue(be2.send(sid, "now add a test"))
        self.assertTrue(until(lambda: not be2.busy(sid) and not be2.pending_queued(sid)))
        lines = p.read_text().split("\n")
        parsed = []
        for l in lines:
            try:
                parsed.append(json.loads(l))
            except ValueError:
                pass                             # the fragment: skipped, as every reader skips it
        landed = [r for r in parsed if r["type"] == "user" and "now add a test" in json.dumps(r)]
        self.assertEqual(len(landed), 1, "the prompt sent after the torn line is not in the transcript")
        self.assertIn(fragment, lines, "the fragment must stay its own line, not carry the next record")
        # the chain continues off the last WHOLE record; the fragment is not a link
        self.assertEqual(landed[0]["parentUuid"], before[-1]["uuid"])
        # and the echo retire that ran for the landed prompt is now a retire for a record readers can see
        self.assertTrue(until(lambda: be2.live_atoms(sid) == []))

    def test_load_registry_logs_malformed_json_and_falls_back_empty(self):
        tmp = tempfile.mkdtemp()
        root = Path(tmp) / "codex"
        root.mkdir(parents=True)
        (root / "registry.json").write_text("{synthetic malformed json")
        logs = []

        be = cb.CodexBackend(tmp, client_factory=lambda: None, log=logs.append)

        self.assertEqual(be._session_items(), [])
        self.assertEqual(len(logs), 1)
        self.assertIn("codex registry unreadable at load", logs[0])
        self.assertIn("existing sessions will be missing until it is repaired", logs[0])

    def test_load_registry_logs_valid_non_object_roots_and_falls_back_empty(self):
        for value in ([], None, True, 7, "synthetic-root"):
            with self.subTest(value=value):
                tmp = tempfile.mkdtemp()
                root = Path(tmp) / "codex"
                root.mkdir(parents=True)
                (root / "registry.json").write_text(json.dumps(value))
                logs = []

                be = cb.CodexBackend(tmp, client_factory=lambda: None, log=logs.append)

                self.assertEqual(be._session_items(), [])
                self.assertEqual(len(logs), 1)
                self.assertIn("codex registry unreadable at load", logs[0])
                self.assertIn("registry root is not an object", logs[0])

    def test_stale_backend_metadata_save_cannot_erase_newer_durable_queue(self):
        be, fake, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        stale = cb.CodexBackend(tmp, client_factory=lambda: fake)
        ensure = be._ensure_worker
        be._ensure_worker = lambda s: None
        self.assertTrue(be.send(sid, "must survive stale save"))
        be._ensure_worker = ensure
        self.assertEqual(be.pending_queued(sid), ["must survive stale save"])
        self.assertTrue(stale.rename(sid, "web-renamed"))
        rows = json.loads((Path(tmp) / "codex" / "registry.json").read_text())
        self.assertEqual(registry_queue_texts(rows, sid), ["must survive stale save"])
        self.assertEqual(rows[sid]["name"], "web-renamed")

    def test_same_process_metadata_mutations_commit_in_session_order(self):
        be, _, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        snapshotted, release = threading.Event(), threading.Event()
        snapshot = be._registry_snapshot

        def gated_snapshot(s):
            row = snapshot(s)
            if row["model"] == "gpt-a" and not snapshotted.is_set():
                snapshotted.set()
                release.wait(5)
            return row

        be._registry_snapshot = gated_snapshot
        first = threading.Thread(target=be.set_model, args=(sid, "gpt-a"))
        second = threading.Thread(target=be.set_model, args=(sid, "gpt-b"))
        first.start()
        self.assertTrue(snapshotted.wait(2))
        second.start()
        time.sleep(0.05)
        self.assertTrue(second.is_alive(), "the later mutation must wait through the first save")
        release.set()
        first.join(2)
        second.join(2)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        rows = json.loads((Path(tmp) / "codex" / "registry.json").read_text())
        self.assertEqual(be._session(sid).model, "gpt-b")
        self.assertEqual(rows[sid]["model"], "gpt-b")

    def test_delayed_ack_cannot_delete_a_new_identical_text_send(self):
        be, fake, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        be._ensure_worker = lambda s: None
        self.assertTrue(be.send(sid, "same text"))
        self.assertTrue(be.kill(sid))          # let the stale backend load without consuming the queue
        stale = cb.CodexBackend(tmp, client_factory=lambda: fake)

        current = be._session(sid)
        with current.lock:
            old_id = current.queue_ids[0]
            del current.queue[:1]
            del current.queue_ids[:1]
            self.assertFalse(be._save_registry(current, queue_ack=[old_id]))
        self.assertTrue(be.resume("web", sid))
        self.assertTrue(be.send(sid, "same text"))
        with current.lock:
            new_id = current.queue_ids[0]
        self.assertNotEqual(new_id, old_id)

        old = stale._session(sid)
        with old.lock:
            self.assertEqual(old.queue_ids, [old_id])
            del old.queue[:1]
            del old.queue_ids[:1]
            mismatch = stale._save_registry(old, queue_ack=[old_id])
        self.assertTrue(mismatch, "the delayed ACK must reject the newer entry id")
        rows = json.loads((Path(tmp) / "codex" / "registry.json").read_text())
        self.assertEqual(registry_queue_texts(rows, sid), ["same text"])
        self.assertEqual([entry["id"] for entry in registry_queue_entries(rows, sid)], [new_id])

        self.assertTrue(be.kill(sid))          # a dead restart leaves the surviving queue observable
        restarted = cb.CodexBackend(tmp, client_factory=lambda: fake)
        self.assertEqual(restarted.pending_queued(sid), ["same text"])
        self.assertEqual(restarted._session(sid).queue_ids, [new_id])

    def test_legacy_string_queue_migrates_with_stable_ids_across_restart(self):
        tmp = tempfile.mkdtemp()
        root = Path(tmp) / "codex"
        root.mkdir(parents=True)
        sid = "legacy-session"
        (root / "registry.json").write_text(json.dumps({sid: {
            "tid": "legacy-thread", "name": "old", "cwd": "/TESTDIR", "dead": True,
            "queue": ["repeat", "repeat"],
        }}))
        first = cb.CodexBackend(tmp, client_factory=lambda: None)
        overlap = cb.CodexBackend(tmp, client_factory=lambda: None)
        self.assertEqual(first.pending_queued(sid), ["repeat", "repeat"])
        ids = list(first._session(sid).queue_ids)
        self.assertEqual(overlap._session(sid).queue_ids, ids)
        self.assertEqual(len(set(ids)), 2)

        self.assertTrue(first.rename(sid, "migrated"))  # any transaction lazily upgrades the row
        rows = json.loads((root / "registry.json").read_text())
        entries = registry_queue_entries(rows, sid)
        self.assertTrue(all(entry["id"] and entry["text"] for entry in entries))
        self.assertEqual([entry["id"] for entry in entries], ids)
        restarted = cb.CodexBackend(tmp, client_factory=lambda: None)
        self.assertEqual(restarted.pending_queued(sid), ["repeat", "repeat"])
        self.assertEqual(restarted._session(sid).queue_ids, ids)

    def test_other_backend_append_survives_exact_prefix_ack(self):
        be, fake, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        other = cb.CodexBackend(tmp, client_factory=lambda: fake)  # stale before the queue changes
        ensure = be._ensure_worker
        be._ensure_worker = lambda s: None
        self.assertTrue(be.send(sid, "accepted prefix"))
        be._ensure_worker = ensure
        other._save_registry(other._session(sid),
                             queue_append={"id": "other-suffix", "text": "concurrent suffix"})
        s = be._session(sid)
        with s.lock:
            self.assertEqual(s.queue, ["accepted prefix"])
            prefix_id = s.queue_ids[0]
            del s.queue[:1]                 # the same mutation made after turn/start ACK
            del s.queue_ids[:1]
            be._save_registry(s, fields=("launchError",), queue_ack=[prefix_id])
        rows = json.loads((Path(tmp) / "codex" / "registry.json").read_text())
        self.assertEqual(registry_queue_texts(rows, sid), ["concurrent suffix"])

    def test_concurrent_local_sends_keep_memory_and_registry_order(self):
        be, _, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        be._ensure_worker = lambda s: None
        entered, release = threading.Event(), threading.Event()
        save = be._save_registry

        def gated_save(s, **kwargs):
            if (kwargs.get("queue_append") or {}).get("text") == "first":
                entered.set()
                release.wait(5)
            return save(s, **kwargs)

        be._save_registry = gated_save
        first = threading.Thread(target=be.send, args=(sid, "first"))
        second = threading.Thread(target=be.send, args=(sid, "second"))
        first.start()
        self.assertTrue(entered.wait(2))
        second.start()
        time.sleep(0.05)
        self.assertTrue(second.is_alive(), "the second append must wait behind the first transaction")
        release.set()
        first.join(2)
        second.join(2)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        rows = json.loads((Path(tmp) / "codex" / "registry.json").read_text())
        self.assertEqual(be.pending_queued(sid), ["first", "second"])
        self.assertEqual(registry_queue_texts(rows, sid), ["first", "second"])

    def test_registry_queue_appends_are_atomic_across_processes(self):
        be, _, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.kill(sid))       # child backends load it without starting queue workers
        code = r'''
import sys
sys.path.insert(0, sys.argv[5])          # the tests dir, where romp_load lives
from romp_load import load_source
cb = load_source("codex_child", sys.argv[1])
be = cb.CodexBackend(sys.argv[2], client_factory=lambda: None, log=lambda message: None)
s = be._session(sys.argv[3])
for i in range(20):
    text = "%s:%d" % (sys.argv[4], i)
    be._save_registry(s, queue_append={"id": "child-" + text, "text": text})
'''
        backend_path = str(Path(ROOT) / "kernel" / "codex_backend.py")
        procs = [subprocess.Popen([sys.executable, "-c", code, backend_path, tmp, sid, str(n), HERE])
                 for n in range(4)]
        for p in procs:
            self.assertEqual(p.wait(timeout=15), 0)
        rows = json.loads((Path(tmp) / "codex" / "registry.json").read_text())
        entries = registry_queue_entries(rows, sid)
        self.assertEqual(len(entries), 80)
        self.assertEqual(len({entry["id"] for entry in entries}), 80)
        self.assertEqual(len({entry["text"] for entry in entries}), 80)

    def test_backend_restart_rearms_a_persisted_queue_without_another_send(self):
        be, fake, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        ensure = be._ensure_worker
        be._ensure_worker = lambda s: None
        self.assertTrue(be.send(sid, "survive restart"))
        be._ensure_worker = ensure
        self.assertEqual(be.pending_queued(sid), ["survive restart"])
        be2 = cb.CodexBackend(tmp, client_factory=lambda: fake)
        self.assertTrue(until(lambda: not be2.busy(sid) and not be2.pending_queued(sid)))
        self.assertIn("survive restart", Path(be2.transcript_path(sid)).read_text())

    def test_launch_error_survives_backend_restart(self):
        def bad_factory():
            raise RuntimeError(cb.LOGIN_HINT)
        be, _, tmp = build(factory=bad_factory)
        sid = be.spawn("web", "/TESTDIR")
        be2 = cb.CodexBackend(tmp, client_factory=bad_factory)
        self.assertIn("codex login", be2.launch_error(sid)["text"])

    def test_missing_login_is_loud_not_silent(self):
        def bad_factory():
            raise RuntimeError(cb.LOGIN_HINT)
        be, _, _ = build(factory=bad_factory)
        sid = be.spawn("web", "/TESTDIR")
        self.assertIsNotNone(sid)                       # the session EXISTS, visibly broken
        err = be.launch_error(sid)
        self.assertIn("codex login", err["text"])
        self.assertFalse(err["limit"])
        self.assertFalse(be.available())

    def test_a_handshake_that_never_answers_is_ended_and_named(self):
        # A codex that starts, holds stdout open and never writes its first frame (a start-up stalled on a hung
        # mount, a stub that sleeps) left _get_client in the SDK's untimed wait with _client_lock HELD: every
        # Codex creation, resume, send and /models read queued behind it, the tab whose receive loop made the
        # call read no more ops, and nothing was logged or recorded (2026-09-11). The handshake now runs under
        # a clock whose expiry ends the child, the one event the SDK's wait answers to, and names the reason.
        # The reason then stands for at least the clock: a re-probe costs the whole clock again, lock held, so
        # the ordinary backoff (cap 5s) would have re-run it almost continuously while the fault lasted.
        class SilentClient(FakeClient):
            """Every account_read parks until the next close(): the shape of a live child that never answers,
            however often it is probed. (The injected path has no start/initialize; account_read is the
            handshake call both paths share.)"""

            def __init__(self):
                super().__init__()
                self.gate = threading.Event()

            def account_read(self, *a, **k):
                self._rec("account_read")
                self.gate = gate = threading.Event()
                gate.wait()
                raise RuntimeError("Codex process closed stdout.")   # what the SDK's wait raises after close()

            def close(self):
                super().close()
                self.gate.set()
        saved = getattr(cb, "HANDSHAKE_TIMEOUT_S", None)
        cb.HANDSHAKE_TIMEOUT_S = 0.3                     # the clock under test
        self.addCleanup(setattr, cb, "HANDSHAKE_TIMEOUT_S", saved)
        fake = SilentClient()
        self.addCleanup(lambda: fake.gate.set())         # without the clock the probe parks forever; let it out
        logs = []
        be = cb.CodexBackend(tempfile.mkdtemp(), client_factory=lambda: fake, log=logs.append)
        out = []
        probe = threading.Thread(target=lambda: out.append(be.available()), name="probe", daemon=True)
        probe.start()
        probe.join(5)
        self.assertFalse(probe.is_alive(), "available() must return once the handshake clock runs out")
        self.assertEqual(out, [False])
        self.assertTrue(fake.called("close"), "the clock ends the child; that is what unblocks the SDK's wait")
        self.assertIn("did not answer", be._client_err or "")
        recorded = [m for m in logs if "did not answer" in m]
        self.assertTrue(recorded, logs)
        delay = float(re.search(r"retry in ([\d.]+)s", recorded[0]).group(1))
        self.assertGreaterEqual(delay, cb.HANDSHAKE_TIMEOUT_S,
                                "a probe that costs the whole clock is not re-run before the clock: %s" % recorded[0])
        sid = be.spawn("web", "/TESTDIR")                 # the session exists, visibly broken, with the reason
        self.assertIn("did not answer", be.launch_error(sid)["text"])

    def test_a_handshake_ended_by_its_clock_names_the_reason_not_the_transport(self):
        # On a real client the parked call is initialize() inside bring_up: the clock's close() ends the child,
        # the SDK's reader fails its waiter with the transport's text ("Codex process closed stdout. stderr_tail=
        # ...") and that RAISES out of the handshake, the branch the injected path above never reaches (its
        # account_read error is swallowed by the login check). The user reads the plain reason, not the
        # transport's text and a stderr tail; the transport error stays attached as the cause.
        class EndedClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.ended = threading.Event()

            def close(self):
                super().close()
                self.ended.set()
        fake = EndedClient()
        transport = RuntimeError("Codex process closed stdout. stderr_tail=")   # the SDK's TransportClosedError shape

        def bring_up():                                   # start + initialize on a real client: parks until the close
            fake.ended.wait()
            raise transport
        saved = getattr(cb, "HANDSHAKE_TIMEOUT_S", None)
        cb.HANDSHAKE_TIMEOUT_S = 0.3
        self.addCleanup(setattr, cb, "HANDSHAKE_TIMEOUT_S", saved)
        self.addCleanup(fake.ended.set)
        be, _, _ = build(factory=lambda: fake)
        with self.assertRaises(RuntimeError) as cm:
            be._handshake(fake, bring_up)
        self.assertIsInstance(cm.exception, cb._HandshakeTimeout)   # the class the record floors the retry on
        self.assertIn("did not answer", str(cm.exception))
        self.assertNotIn("stderr_tail", str(cm.exception))
        self.assertIs(cm.exception.__cause__, transport)
        self.assertTrue(fake.called("close"), "the clock ended the child")
        self.assertEqual(fake.called("account_read"), [], "the login check never ran: the raise came first")

    def test_a_handshake_that_settles_first_dismisses_its_clock(self):
        # The other side of the gate: a good handshake cancels its clock, so no clock fires after it settled to
        # close the installed client. The clock's thread ending is the event; a live one could still fire.
        saved = getattr(cb, "HANDSHAKE_TIMEOUT_S", None)
        cb.HANDSHAKE_TIMEOUT_S = 0.2
        self.addCleanup(setattr, cb, "HANDSHAKE_TIMEOUT_S", saved)
        be, fake, _ = build()
        self.assertTrue(be.available())
        self.assertTrue(until(lambda: not any(t.name == "codex-handshake-clock" for t in threading.enumerate())),
                        "a settled handshake dismisses its clock")
        self.assertEqual(fake.called("close"), [], "a clock dismissed by the handshake never ends the client")
        self.assertIs(be._client, fake)

    def test_claude_only_knobs_refuse(self):
        be, _, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.set_effort(sid, "xhigh"))    # Codex takes xhigh natively
        self.assertFalse(be.set_effort(sid, "max"))     # not advertised by this synthetic model
        self.assertFalse(be.set_fast(sid, "on"))
        self.assertFalse(be.set_mode(sid, "plan"))
        self.assertFalse(be.set_auth(sid, "key"))
        self.assertFalse(be.rewind_files(sid, "u1"))
        self.assertTrue(be.set_model(sid, "gpt-5-codex"))
        self.assertEqual(be.live_sessions()[sid]["model"], "gpt-5-codex")
        # a Claude alias would 400 the next turn — refused here so the kernel warns instead
        self.assertFalse(be.set_model(sid, "sonnet"))
        self.assertEqual(be.live_sessions()[sid]["model"], "gpt-5-codex")

    def test_client_launch_defines_the_fail_closed_workspace_profile(self):
        captured = []

        class CaptureConfig:
            def __init__(self, **kwargs):
                captured.append(kwargs)

        cb._codex_config(CaptureConfig, "/opt/codex")
        self.assertEqual(captured[0]["codex_bin"], "/opt/codex")
        self.assertEqual(captured[0]["client_name"], "romp")
        overrides = captured[0]["config_overrides"]
        profile = overrides[0]
        self.assertIn('"/opt/codex" = "read"', profile)
        self.assertNotIn('"/opt" = "read"', profile)
        self.assertIn('":minimal" = "read"', profile)
        self.assertIn('"." = "write"', profile)
        for metadata in (".git", ".agents", ".codex"):
            self.assertNotIn('"%s"' % metadata, profile)
        self.assertIn("network = { enabled = true }", profile)
        self.assertEqual(overrides[1], 'default_permissions="romp_workspace"')
        # Codex opens turns of its own while a goal is active, and romp follows only its own (2026-12-28)
        self.assertEqual(overrides[2:], ("features.goals=false",))
        # commands run in the login shell: one from Homebrew has to be in the profile, the system's own is (2026-12-28)
        for shell, reads in (("/opt/brew/bin/bash", True), ("/bin/zsh", False)):
            with mock.patch.object(cb.pwd, "getpwuid", return_value=SimpleNamespace(pw_shell=shell)):
                cb._codex_config(CaptureConfig, "/opt/codex")
            self.assertEqual('"%s" = "read"' % os.path.dirname(shell) in captured[-1]["config_overrides"][0], reads, shell)
        # the postal tools never widen the profile (2026-09-19): the serve token and the Codex registry stay
        # unmounted; a Codex session mails through kernel-serviced tool calls, not through a credential inside
        for secret in ("serve-token", "registry.json"):
            self.assertNotIn(secret, profile)
        # dynamic tools ride the app-server's experimental API, which the pinned SDK's CodexConfig enables by
        # default (experimental_api True, sent as capabilities.experimentalApi): the config must keep not
        # overriding it, or every thread/start would be refused rather than fail here
        self.assertNotIn("experimental_api", captured[0])

    def test_a_picture_from_the_composer_goes_to_codex_as_a_picture(self):
        # a paste is kept in romp's drops folder, which the sandbox does not open: the path alone showed the session nothing
        be, fake, _ = build()
        drops = be.state / "drops"
        drops.mkdir()
        shot, note_ = drops / "1798-shot.png", drops / "1798-notes.pdf"
        shot.write_bytes(b"png"), note_.write_bytes(b"pdf")
        text = "what is wrong here?\n%s\n%s\n%s" % (shot, note_, drops / "gone.png")
        self.assertEqual(cb._inputs(text, drops), [{"type": "text", "text": text}, {"type": "localImage", "path": str(shot)}])
        self.assertEqual(cb._inputs("see /tmp/drops/1798-shot.png", drops), [{"type": "text", "text": "see /tmp/drops/1798-shot.png"}])
        sid = be.spawn("web", "/TESTDIR")
        be.send(sid, text)
        self.assertTrue(until(lambda: fake.called("turn_start") and be._session(sid).turn_id is None and be._session(sid).state == "waiting"))
        self.assertEqual(fake.called("turn_start")[0][2], cb._inputs(text, drops))
        said = [r["message"]["content"] for r in map(json.loads, open(be.transcript_path(sid))) if r["type"] == "user"]
        self.assertEqual(said, [[{"type": "text", "text": text}]], "the chat has the path once, no second line for the picture")

    def test_model_catalog_from_app_server(self):
        be, fake, _ = build()
        cat = be.model_catalog()
        self.assertEqual(cat, MODEL_CHOICES)
        be.model_catalog()
        self.assertEqual(len(fake.called("model_list")), 1, "catalog is fetched once, then cached")
        self.assertIsNone(be.model_catalog_error(), "a held catalog carries no error")

    def test_model_catalog_survives_values_the_pinned_sdk_cannot_model(self):
        # Runtime 0.166.0/0.169.0 (2026-11-17): one model advertised inputModalities 'audio', the pinned SDK's
        # ModelListResponse admits only text and image, and the typed parse failed the whole page, so /models was
        # empty and set_effort refused every level while turns ran fine. The catalog reads the page raw and only
        # the fields it shows: unknown values and fields elsewhere in a model cannot take the list down.
        be, fake, _ = build()
        fake.model_page = lambda: {"nextCursor": None, "data": [
            {"id": "gpt-test-astra", "model": "gpt-test-astra", "displayName": "Astra", "hidden": False,
             "isDefault": True, "inputModalities": ["text", "image", "audio"], "serviceTiers": [{"id": "future"}],
             "upgradeInfo": {"model": "gpt-next"}, "defaultReasoningEffort": "ultra",
             "supportedReasoningEfforts": [{"reasoningEffort": "low", "description": "Quick"},
                                           {"reasoningEffort": "ultra", "description": "Delegating"}]},
            {"id": "gpt-test-luna", "displayName": "Luna", "hidden": False, "isDefault": False,
             "inputModalities": ["text"], "supportedReasoningEfforts": []}]}
        rows = be.model_catalog()
        self.assertEqual([r["value"] for r in rows], ["gpt-test-astra", "gpt-test-luna"])
        self.assertEqual(rows[0]["efforts"], [{"value": "low", "label": "low", "sub": "Quick"},
                                              {"value": "ultra", "label": "ultra", "sub": "Delegating"}])
        self.assertEqual((rows[1]["model"], rows[1]["isDefault"], rows[1]["efforts"]), ("gpt-test-luna", False, []))
        self.assertIsNone(be.model_catalog_error())
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.set_model(sid, "gpt-test-astra"))
        self.assertTrue(be.set_effort(sid, "ultra"), "the effort a 6.2 session asks for validates against the list")
        self.assertEqual(fake.called("model_list"), [("model_list", {"includeHidden": False})])

    def test_model_catalog_names_a_page_that_is_not_an_object(self):
        be, fake, _ = build()
        fake.model_page = lambda: ["not", "a", "page"]
        self.assertEqual(be.model_catalog(), [])
        self.assertEqual(be.model_catalog_error(), "model_list failed: model/list answered list, not an object")

    def test_efforts_come_from_each_models_catalog_including_future_values(self):
        be, fake, _ = build()
        fake.model_page = lambda: {"data": [
            {"id": "gpt-test-web", "model": "gpt-test-web", "displayName": "Web", "hidden": False, "isDefault": True,
             "supportedReasoningEfforts": [{"reasoningEffort": "ultra", "description": "Detailed reasoning"},
                                           {"reasoningEffort": "future-level", "description": "New level"}]},
            {"id": "gpt-test-api", "model": "gpt-test-api", "displayName": "API", "hidden": False, "isDefault": False,
             "supportedReasoningEfforts": [{"reasoningEffort": "low", "description": "Quick"}]}]}
        rows = be.model_catalog()
        self.assertEqual(rows[0]["efforts"], [
            {"value": "ultra", "label": "ultra", "sub": "Detailed reasoning"},
            {"value": "future-level", "label": "future-level", "sub": "New level"}])
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.set_model(sid, "gpt-test-web"))
        self.assertTrue(be.set_effort(sid, "ultra"))
        self.assertTrue(be.set_effort(sid, "future-level"))
        self.assertFalse(be.set_effort(sid, "low"))
        self.assertEqual(be.live_sessions()[sid]["effort"], "future-level")
        self.assertTrue(be.set_model(sid, "gpt-test-api"))
        self.assertFalse(be.set_effort(sid, "ultra"))
        self.assertTrue(be.set_effort(sid, "low"))

    def test_effort_refuses_unknown_model_or_unavailable_catalog(self):
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.set_model(sid, "gpt-not-listed"))
        self.assertFalse(be.set_effort(sid, "high"))
        self.assertEqual(be.live_sessions()[sid]["effort"], "")
        fake.model_page = lambda: {"data": []}
        be._catalog = None
        self.assertTrue(be.set_model(sid, "gpt-5-test"))
        self.assertFalse(be.set_effort(sid, "high"))
        self.assertEqual(be.live_sessions()[sid]["effort"], "")

    def test_effort_uses_catalog_default_alias_and_model_after_catalog_read(self):
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        rows = [{"value": "gpt-test-choice", "model": "gpt-test-alias", "isDefault": True,
                 "efforts": [{"value": "ultra"}]}]
        with be._session(sid).lock:
            be._session(sid).model = ""
        with mock.patch.object(be, "model_catalog", return_value=rows):
            self.assertTrue(be.set_effort(sid, "ultra"), "unset model uses the advertised default")
            self.assertTrue(be.set_model(sid, "gpt-test-alias"))
            self.assertTrue(be.set_effort(sid, "ultra"), "the app-server model alias also matches")
        def changed():
            be.set_model(sid, "gpt-not-listed")
            return rows
        with mock.patch.object(be, "model_catalog", side_effect=changed):
            self.assertFalse(be.set_effort(sid, "ultra"), "validate after the possibly blocking catalog read")

    def test_model_catalog_empty_answer_is_not_cached_and_is_named(self):
        # The picker opened on a blank menu and stayed blank for the life of the kernel: the app-server's
        # first answer was an empty page, and `[] is not None`, so the empty list was cached as the catalog.
        # Only a non-empty list is held; an empty answer is named and the next read asks again.
        be, fake, _ = build()
        logged = []
        be.log = logged.append
        real = fake.model_page
        pages, asked = [{"data": []}], []

        def paged():
            asked.append(1)
            return pages.pop() if pages else real()
        fake.model_page = paged
        self.assertEqual(be.model_catalog(), [])
        self.assertEqual(be.model_catalog(), MODEL_CHOICES,
                         "an empty answer is not the catalog: the next read asks the app-server again")
        self.assertEqual(len(asked), 2)
        self.assertEqual(logged.count("the Codex app-server listed no models"), 1, "the empty answer is named, once")
        self.assertIsNone(be.model_catalog_error(), "the held list clears the reason")
        be.model_catalog()
        self.assertEqual(len(asked), 2, "the non-empty list is the one that is cached")

    def test_model_catalog_failure_is_named_and_logged_once_per_reason(self):
        # model_list raised: the backend answered [] and logged a line per call, and the caller had no way to
        # read why. The reason is readable (model_catalog_error) and logged once per DISTINCT reason: the
        # kernel re-reads the catalog on every picker open, so a per-call line repeats for as long as the
        # fault lasts. A later good answer clears the reason.
        be, fake, _ = build()
        logged = []
        be.log = logged.append
        real = fake.model_page
        faults = [RuntimeError("app-server not ready"), RuntimeError("app-server not ready"), RuntimeError("pump died")]

        def flaky():
            if faults:
                raise faults.pop(0)
            return real()
        fake.model_page = flaky
        named = lambda: [l for l in logged if l.startswith("model_list failed")]
        self.assertEqual(be.model_catalog(), [])
        self.assertEqual(be.model_catalog_error(), "model_list failed: app-server not ready")
        self.assertEqual(be.model_catalog(), [], "the same fault again")
        self.assertEqual(named(), ["model_list failed: app-server not ready"], "one line for one reason, however many reads")
        self.assertEqual(be.model_catalog(), [])
        self.assertEqual(be.model_catalog_error(), "model_list failed: pump died")
        self.assertEqual(named(), ["model_list failed: app-server not ready", "model_list failed: pump died"],
                         "a different reason is a new line")
        self.assertEqual(be.model_catalog(), MODEL_CHOICES,
                         "the next read retries instead of serving the failed answer")
        self.assertIsNone(be.model_catalog_error())

    def test_model_catalog_without_a_client_names_the_client_failure(self):
        # _get_client() None (the factory failed; the client sits in its retry backoff) answered [] with
        # nothing logged and nothing for the caller to show. The reason carries the client's own failure text.
        be, _, _ = build(factory=lambda: (_ for _ in ()).throw(RuntimeError("codex login missing")))
        logged = []
        be.log = logged.append
        self.assertEqual(be.model_catalog(), [])
        want = "the Codex app-server client is unavailable: codex login missing"
        self.assertEqual(logged.count(want), 1, logged)
        self.assertEqual(be.model_catalog_error(), want)
        self.assertEqual(be.model_catalog(), [])
        self.assertEqual(logged.count(want), 1, "the same reason is logged once, not once per read")

    def test_deliver_and_wake_reach_the_agent(self):
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.deliver(sid, "you have mail from web"))
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))
        texts = Path(be.transcript_path(sid)).read_text().splitlines()
        self.assertTrue(any("you have mail" in t for t in texts))

    def test_push_session_may_reenter_live_sessions(self):
        # The kernel's push_session synchronously re-enters Sessions.live() → live_sessions(),
        # which takes every session's norm_lock. A notify issued while holding norm_lock
        # self-deadlocked the worker on its first appended record and wedged the whole liveness
        # merge behind it (2026-08-14 review, reproduced live). Wiring the reentrant push here is
        # the regression: with the notify under the lock, this test hangs and times out.
        tmp = tempfile.mkdtemp()
        fake = FakeClient()
        be = cb.CodexBackend(tmp, client_factory=lambda: fake,
                             push_session=lambda sid: be.live_sessions())
        sid = be.spawn("web", "/TESTDIR")
        be.send(sid, "hello reentrant push")
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid), timeout=10),
                        "worker wedged — a notify ran under a lock live_sessions() needs")
        recs = [json.loads(l) for l in Path(be.transcript_path(sid)).read_text().splitlines()]
        self.assertTrue(any(r["type"] == "assistant" for r in recs))
        self.assertTrue(be.kill(sid))   # kill's held-final drain notifies too — same reentry


class _Clock:
    """A clock the backend module reads through its `time` global: time() answers `now`, everything
    else (monotonic, sleep) is the real module's. Patched onto the backend MODULE for one send() call,
    never onto the time module, so nothing outside the backend sees it."""

    def __init__(self, now):
        self.now = now

    def time(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


class PruneLive(unittest.TestCase):
    """The kernel's _merge_live_atoms calls be.prune_live(sid, tx_uuids, tx_text_t, human_floor), four
    positional arguments, and CodexBackend.prune_live took three: every live merge of a Codex session
    holding an echo raised TypeError (the chat build and the feed's merge failed outright; the timeline
    bars logged a live-merge failure). The call shape is pinned across every backend in
    tests/test_backend_call_parity.py; this class covers the behaviour in the kernel's REAL shapes:
    record times are parse_z's whole seconds (the mapping's values are floats of them), and the echo's
    own stamp is int(time.time()), as the SDK echo stamps its own (and the removed tmux echo did)."""

    def _with_echo(self, text="ship it", t=1000):
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        s = be._session(sid)
        with s.lock:
            s.echoes.append({"text": text, "t": t, "uuid": "echo-11111111"})
        return be, sid

    def _sent(self, be, sid, text, now):
        """An echo through send() itself, on the steer path (an open turn: nothing queues, no worker
        thread runs), with the backend's clock reading `now`."""
        s = be._session(sid)
        with s.lock:
            s.turn_id = "t-live"
        with mock.patch.object(cb, "time", _Clock(now)):
            self.assertTrue(be.send(sid, text))

    def test_accepts_the_kernels_four_positional_arguments_and_no_floor_retires_a_plain_echo(self):
        be, sid = self._with_echo()
        be.prune_live(sid, frozenset(), {}, 2000)          # the exact caller shape: a set, a mapping, a floor
        self.assertEqual(len(be.live_atoms(sid)), 1,
                         "no floor retires a plain echo: a send the app-server never records must stay visible")

    def test_text_lands_only_through_a_record_at_or_after_the_send(self):
        # "ok" sent twice: the first record predates the second echo, so it must not retire it; a record
        # stamped at or after the send does. Whole-second record times, as the kernel derives them.
        be, sid = self._with_echo("ok", t=1000)
        be.prune_live(sid, frozenset(), {"ok": 999.0}, 0)
        self.assertEqual(len(be.live_atoms(sid)), 1, "an older record with the same text is not this send")
        be.prune_live(sid, frozenset(), {"ok": 1000.0}, 0)
        self.assertEqual(be.live_atoms(sid), [], "a record at the send's second lands it")

    def test_a_record_later_in_the_sends_own_second_lands_the_echo(self):
        # The echo is stamped in WHOLE seconds like the SDK's (and the removed tmux echo's). A float stamp (1000.3)
        # would keep an echo whose record was written at 1000.7: parse_z reads that record as 1000, and
        # 1000 >= 1000.3 is false, the same-second case the SDK retires.
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        self._sent(be, sid, "ok", 1000.3)
        atom, = be.live_atoms(sid)
        self.assertIsInstance(atom["t"], int)
        self.assertEqual(atom["t"], 1000)
        be.prune_live(sid, frozenset(), {"ok": 999.0}, 0)
        self.assertEqual(len(be.live_atoms(sid)), 1, "the second before the send is not this send")
        be.prune_live(sid, frozenset(), {"ok": 1000.0}, 0)
        self.assertEqual(be.live_atoms(sid), [], "a record later in the send's own second lands it")

    def test_text_compares_under_the_shared_key_rule_on_both_sides(self):
        # The ECHO side: an echo whose stored text carries outer whitespace (injected directly, past
        # send()'s own keying) still lands against the kernel's stripped key.
        be, sid = self._with_echo("  ship it\n", t=1000)
        be.prune_live(sid, frozenset(), {"ship it": 1001.0}, 0)
        self.assertEqual(be.live_atoms(sid), [], "the echo's text is keyed before the comparison")
        # The SET side: an older caller's plain set, unstripped, keyed the same way and unfloored.
        be2, sid2 = self._with_echo("ship it", t=1000)
        be2.prune_live(sid2, frozenset(), {"  ship it\n"}, 0)
        self.assertEqual(be2.live_atoms(sid2), [], "a plain set keeps the unfloored match, keyed the same way")

    def test_uuid_retires(self):
        be, sid = self._with_echo("ship it", t=1000)
        s = be._session(sid)
        with s.lock:
            s.echoes.append({"text": "and the tests", "t": 1000, "uuid": "echo-22222222"})
        be.prune_live(sid, frozenset({"echo-11111111"}), {}, 0)
        self.assertEqual([a["uuid"] for a in be.live_atoms(sid)], ["echo-22222222"], "by uuid, that echo only")

    def test_unknown_sid_is_a_no_op(self):
        be, _, _ = build()
        be.prune_live("7c1d2e3f-4a5b-4c6d-8e7f-9a0b1c2d3e4f", frozenset(), {}, 0)


class EchoAtoms(unittest.TestCase):
    """What the kernel reads off a Codex echo, and how the backend's own retire takes echoes back.
    `_echo_text` is the marker every kernel reader of an input echo keys on (SdkBackend's echo atoms carry
    it): _merge_live_atoms hides the echo behind its queued bubble and never counts it as live work, and
    build_session's queued-bubble pass enlists it while the session is busy. Without it a Codex echo would
    paint as a solid user atom beside its own queued bubble and force the last turn open (the merge itself
    is pinned in tests/test_codex_echo_merge.py). Each echo is ONE send: _append takes one echo per landed
    text BLOCK (a turn started from several queued sends lands as one record with a block per send), the
    oldest carrying the text, and send()'s dead path takes back only the echo it minted."""

    def test_the_echo_atom_is_marked_as_an_input_echo(self):
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        s = be._session(sid)
        with s.lock:
            s.turn_id = "t-live"                           # an open turn: send() steers, nothing queues
        self.assertTrue(be.send(sid, "  ship it\n"))
        atom, = be.live_atoms(sid)
        self.assertEqual(atom["_echo_text"], "ship it", "the sent text, under the shared key rule")
        self.assertEqual(atom["message"]["content"][0]["text"], "ship it")
        self.assertEqual(atom["author"], "human")
        self.assertNotIn("command", atom, "a plain echo carries no command flag")

    @staticmethod
    def _rec(kind, uid, text):
        return {"type": kind, "uuid": uid, "message": {"role": kind, "content": [{"type": "text", "text": text}]}}

    def test_a_landed_record_retires_one_echo_the_oldest_carrying_its_text(self):
        # One block is one send (each record here has one). Dropping EVERY echo carrying the landed text
        # loses the second echo of a text sent twice when the first record lands, and a second send dropped
        # after that (the client dying mid-queue) leaves nothing visible. The kernel's prune_live, floored
        # by record time, is the other retire; this one sees only the records it just wrote.
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        s = be._session(sid)
        with s.lock:
            s.echoes.extend([{"text": "ok", "t": 1000, "uuid": "echo-11111111"},
                             {"text": "ok", "t": 1001, "uuid": "echo-22222222"},
                             {"text": "ship it", "t": 1002, "uuid": "echo-33333333"}])
        with s.norm_lock:                                  # _append's contract: the caller holds it
            be._append(s, [self._rec("user", "u-1", "  ok \n")])   # the record side is keyed the same way
        self.assertEqual([a["uuid"] for a in be.live_atoms(sid)], ["echo-22222222", "echo-33333333"],
                         "one record, one echo: the oldest carrying its text")
        with s.norm_lock:
            be._append(s, [self._rec("user", "u-2", "ok"), self._rec("assistant", "a-1", "ship it")])
        self.assertEqual([a["uuid"] for a in be.live_atoms(sid)], ["echo-33333333"],
                         "the second record takes the second echo; an assistant record takes none")
        with s.norm_lock:
            be._append(s, [self._rec("user", "u-3", "ok")])
        self.assertEqual([a["uuid"] for a in be.live_atoms(sid)], ["echo-33333333"],
                         "a record with no echo left to take retires nothing else")

    @staticmethod
    def _two_block_record(uid="u-1"):
        """Shaped like the record the normalizer writes for a turn started from two queued sends (the
        app-server's one userMessage item, a block per input; codex_events._user_input_texts), with one
        block left padded so the key rule on the record side is exercised."""
        return {"type": "user", "uuid": uid,
                "message": {"role": "user", "content": [{"type": "text", "text": "first send"},
                                                         {"type": "text", "text": "  second send\n"}]}}

    def test_a_two_block_record_retires_one_echo_per_block(self):
        # A turn started from two queued sends lands one record with a block per send. One echo per block,
        # the oldest carrying the text: a joined reading of the record ("first send second send") matches
        # neither echo and both stay live for good, and taking every echo carrying a landed text would take
        # a later repeat of the first send with it.
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        s = be._session(sid)
        with s.lock:
            s.echoes.extend([{"text": "first send", "t": 1000, "uuid": "echo-11111111"},
                             {"text": "second send", "t": 1000, "uuid": "echo-22222222"},
                             {"text": "third send", "t": 1001, "uuid": "echo-33333333"},
                             {"text": "first send", "t": 1002, "uuid": "echo-44444444"}])   # sent again, later
        with s.norm_lock:
            be._append(s, [self._two_block_record()])
        self.assertEqual([a["uuid"] for a in be.live_atoms(sid)], ["echo-33333333", "echo-44444444"],
                         "one record with two blocks retires two echoes, one per block, the oldest of each")

    def test_a_joined_text_echo_does_not_match_a_two_block_record(self):
        # Per block, never the blocks joined: an echo spelling both texts in ONE message is a third send
        # the app-server has not recorded, and a joined key (space- or newline-joined) would retire it
        # against the two-send record. (The kernel's prune_live does match the joined text, floored by
        # record time; this pins the backend's own retire.) The record is spelled unpadded so a space-join
        # of its blocks is exactly the first echo's text: a padded block would join to three spaces, match
        # nothing, and pass for the wrong reason.
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        s = be._session(sid)
        with s.lock:
            s.echoes.extend([{"text": "first send second send", "t": 1000, "uuid": "echo-11111111"},
                             {"text": "first send\nsecond send", "t": 1000, "uuid": "echo-22222222"}])
        rec = {"type": "user", "uuid": "u-1",
               "message": {"role": "user", "content": [{"type": "text", "text": "first send"},
                                                        {"type": "text", "text": "second send"}]}}
        with s.norm_lock:
            be._append(s, [rec])
        self.assertEqual([a["uuid"] for a in be.live_atoms(sid)], ["echo-11111111", "echo-22222222"],
                         "neither joined spelling is a block of the record")
        self.assertEqual(be._rec_texts(self._two_block_record()), ["first send", "second send"],
                         "one key per block, stripped")
        self.assertEqual(be._rec_texts({"type": "user", "message": {"role": "user", "content": "  plain \n"}}),
                         ["plain"], "a string content is one entry")
        self.assertEqual(be._rec_texts({"type": "user", "message": {"role": "user", "content": [
            {"type": "text", "text": "   "}, {"type": "image", "source": {}}]}}), [],
            "blank and non-text blocks key nothing")

    def test_a_send_that_finds_the_session_dead_takes_back_only_its_own_echo(self):
        # send() minted an echo, steered, and found the session dead under its second lock (it died during
        # the steer RPC). It takes back the echo it minted, by uuid, and no other: an earlier same-text
        # send the app-server never recorded must stay visible, the rule prune_live states.
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        s = be._session(sid)
        with s.lock:
            s.turn_id = "t-live"                           # an open turn: send() steers
            s.echoes.append({"text": "ok", "t": 1000, "uuid": "echo-11111111"})   # an earlier, unrecorded send

        def dies_mid_steer(tid, expected_turn_id, input_items):
            with s.lock:
                s.dead = True
            raise RuntimeError("synthetic: the app-server went away during the steer")

        fake.turn_steer = dies_mid_steer
        self.assertFalse(be.send(sid, "ok"))
        self.assertEqual([a["uuid"] for a in be.live_atoms(sid)], ["echo-11111111"],
                         "the earlier echo survives; only the failed send's own echo is taken back")


class LaunchErrorNames(unittest.TestCase):
    """A LIVE launch-error row without a shared name let a retry mint a duplicate live session
    under the same name (the v1.3.12 audit's P2) — both failure branches now write names/. Both
    also keep the identity colour the caller picked: a placeholder that dropped it wrote an empty
    colour into names/ and the registry row, and every later writer (the thread create once the
    app-server was back, the load-time republish) copied that empty colour forward, so the
    session ran colourless on every identity surface for its whole life while the kernel's
    picker, which counts held colours from names/, handed its colour to the next session."""

    def test_a_clientless_spawn_writes_its_shared_name(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            be = cb.CodexBackend(td, client_factory=lambda: None)
            sid = be.spawn("webby", "/tmp")
            name_file = os.path.join(td, "names", sid)
            self.assertTrue(os.path.exists(name_file),
                            "the launch-error session claims its name slot")
            self.assertIn("webby", open(name_file).read())

    def test_a_thread_start_failure_writes_its_shared_name(self):
        import tempfile

        class BoomClient(FakeClient):
            def thread_start(self, params):
                raise RuntimeError("no threads today")
        with tempfile.TemporaryDirectory() as td:
            fake = BoomClient()
            be = cb.CodexBackend(td, client_factory=lambda: fake)
            sid = be.spawn("webby", "/tmp")
            name_file = os.path.join(td, "names", sid)
            self.assertTrue(os.path.exists(name_file))
            self.assertIn("webby", open(name_file).read())

    def _assert_wears_the_picked_colour(self, td, be, sid):
        parts = (Path(td) / "names" / sid).read_text().rstrip("\n").split("\t")
        self.assertEqual(parts, ["web", "/TESTDIR", "#336699", "#ffffff"],
                         "the shared identity file carries the picked colour, both fields")
        self.assertEqual(be.live_sessions()[sid]["color"], "#336699",
                         "so does the row: it is what the later thread create republishes from")
        be2 = cb.CodexBackend(td, client_factory=lambda: None)
        self.assertEqual(be2.live_sessions()[sid]["color"], "#336699",
                         "and durably: the row rebuilt at the next load still carries it")

    def test_a_clientless_spawn_keeps_the_picked_identity_colour(self):
        with tempfile.TemporaryDirectory() as td:
            be = cb.CodexBackend(td, client_factory=lambda: None)
            sid = be.spawn("web", "/TESTDIR", "#336699", "#ffffff")
            self.assertTrue(be._session(sid).tid.startswith("pending-"), "the client-missing branch")
            self._assert_wears_the_picked_colour(td, be, sid)

    def test_a_thread_start_failure_keeps_the_picked_identity_colour(self):
        class BoomClient(FakeClient):
            def thread_start(self, params):
                raise RuntimeError("no threads today")
        with tempfile.TemporaryDirectory() as td:
            fake = BoomClient()
            be = cb.CodexBackend(td, client_factory=lambda: fake)
            sid = be.spawn("web", "/TESTDIR", "#336699", "#ffffff")
            self.assertTrue(be._session(sid).tid.startswith("failed-"), "the thread/start-failure branch")
            self._assert_wears_the_picked_colour(td, be, sid)

    def test_the_placeholder_colour_outlives_the_thread_it_later_gets(self):
        # the loss was for LIFE, not just while the row was red: once the app-server was back, the
        # create path turned the placeholder into a real thread and republished names/ from the
        # row, whose colour was the same empty string. With the colour on the row, that republish
        # carries it forward.
        with tempfile.TemporaryDirectory() as td:
            be = cb.CodexBackend(td, client_factory=lambda: None)
            sid = be.spawn("web", "/TESTDIR", "#336699", "#ffffff")
            s = be._session(sid)
            self.assertTrue(be._prepare_thread(s, FakeClient()), "the placeholder became a real thread")
            self.assertFalse(s.tid.startswith("pending-"))
            parts = (Path(td) / "names" / sid).read_text().rstrip("\n").split("\t")
            self.assertEqual(parts[2:], ["#336699", "#ffffff"],
                             "the republish after thread start keeps the colour")
            self.assertEqual(be.live_sessions()[sid]["color"], "#336699")


class RegistryNamesHeal(unittest.TestCase):
    """spawn writes the durable registry row, then names/<sid>. A kernel death between the two left a
    LIVE row with no shared identity file: the next boot rebuilt the session from the registry but
    republished nothing, so every names/-derived surface (sender name and colour, cwd, the duplicate-
    name claim) was blind to it, and the one heal a user could reach, a rename, wrote an empty colour
    although the registry knew it (2026-09-11). All data synthetic per CLAUDE.md."""

    def _crash_between_row_and_publish(self):
        be, fake, tmp = build()
        sid = be.spawn("web", "/TESTDIR", "#336699", "#ffffff")
        nf = Path(tmp) / "names" / sid
        nf.unlink()                            # the crash window: the row landed, the publish never ran
        return be, fake, tmp, sid, nf

    def test_a_live_row_missing_its_names_entry_is_republished_at_load(self):
        be, fake, tmp, sid, nf = self._crash_between_row_and_publish()
        logs = []
        be2 = cb.CodexBackend(tmp, client_factory=lambda: fake, log=logs.append)
        self.assertTrue(be2.owns(sid), "the row is live in the registry")
        self.assertTrue(nf.is_file(), "the next boot republishes the identity file from the registry")
        parts = nf.read_text().rstrip("\n").split("\t")
        self.assertEqual(parts[:3], ["web", "/TESTDIR", "#336699"],
                         "name, cwd and colour come from the registry, the durable source")
        self.assertEqual(sorted(p.name for p in nf.parent.iterdir()), [sid], "no staging file left behind")
        self.assertTrue(any(sid in m and "missing at load" in m for m in logs),
                        "the heal is loud: the log names the sid and the state it repaired")

    def test_a_failed_republish_at_load_leaves_the_boot_alive_and_names_the_unnamed_state(self):
        # the heal's failure branch: the boot must not die over an identity file, and the log must
        # NAME the state it leaves — a live row with no published name is the duplicate-name hole.
        # The REAL writer runs under _disk_full, so the publish (os.replace onto names/<sid>) fails
        # with ENOSPC exactly as it would on a full disk
        be, fake, tmp, sid, nf = self._crash_between_row_and_publish()
        logs = []
        with _disk_full(nf):
            be2 = cb.CodexBackend(tmp, client_factory=lambda: fake, log=logs.append)
        self.assertTrue(be2.owns(sid), "the boot survived the failed write and the row is still live")
        self.assertFalse(nf.exists(), "a failed publish creates nothing")
        self.assertEqual(sorted(p.name for p in nf.parent.iterdir()), [], "no staging file left behind")
        said = [m for m in logs if sid in m and "could not be republished at load" in m]
        self.assertEqual(len(said), 1, logs)
        self.assertIn("[Errno 28]", said[0], "the log names the errno")
        self.assertIn("UNNAMED", said[0], "the log names the state the session is left in")

    def test_a_row_whose_names_entry_exists_is_left_untouched_at_load(self):
        # green on origin/main as well (it wrote nothing at load): the pin that the heal is for the
        # MISSING file only — the names producers watch the mtime, and a kernel-side recolour lives
        # in the file alone, so a rewrite from the registry would both flap and revert it
        be, fake, tmp = build()
        sid = be.spawn("web", "/TESTDIR", "#336699", "#ffffff")
        nf = Path(tmp) / "names" / sid
        nf.write_text("web\t/TESTDIR\t#abcdef\t#000000\n")   # a kernel-side recolour: names/ only
        before = (nf.read_bytes(), nf.stat().st_mtime_ns)
        logs = []
        cb.CodexBackend(tmp, client_factory=lambda: fake, log=logs.append)
        self.assertEqual((nf.read_bytes(), nf.stat().st_mtime_ns), before,
                         "byte-identical and no mtime bump: nothing was missing, so nothing was written")
        self.assertEqual([m for m in logs if "names/" in m], [])

    def test_a_dead_row_missing_its_names_entry_is_not_republished(self):
        # green on origin/main as well: a dead row claims no name slot — republishing it would
        # hold the name against the create it no longer owns
        be, fake, tmp, sid, nf = self._crash_between_row_and_publish()
        self.assertTrue(be.kill(sid))
        cb.CodexBackend(tmp, client_factory=lambda: fake)
        self.assertFalse(nf.exists(), "a dead row claims no name slot")

    def test_the_rename_heal_carries_the_registry_colour(self):
        be, fake, tmp, sid, nf = self._crash_between_row_and_publish()
        self.assertTrue(be.rename(sid, "api"))
        parts = nf.read_text().rstrip("\n").split("\t")
        self.assertEqual(parts[:3], ["api", "/TESTDIR", "#336699"],
                         "the healed file carries the colour the registry knows, not an empty one")

    def test_a_recolour_in_the_names_file_outranks_the_registry_colour(self):
        # green on origin/main as well: the pin for the ORDER of the fallback (the file first) — a
        # kernel-side recolour (_set_session_color) writes names/ only and never updates the
        # registry's colour, so a rename must keep the file's, not revert to spawn's
        be, fake, tmp = build()
        sid = be.spawn("web", "/TESTDIR", "#336699", "#ffffff")
        nf = Path(tmp) / "names" / sid
        nf.write_text("web\t/TESTDIR\t#abcdef\t#000000\n")
        self.assertTrue(be.rename(sid, "api"))
        self.assertEqual(nf.read_text(), "api\t/TESTDIR\t#abcdef\t#000000\n")


class RaisingRegistryTransactions(unittest.TestCase):
    """The r28 verification, executed on the real backend: every durable-write failure must
    publish NOTHING — no moved names file, no in-memory lifecycle flip, no phantom row."""

    def _corrupt(self, td):
        os.makedirs(os.path.join(td, "codex"), exist_ok=True)
        with open(os.path.join(td, "codex", "registry.json"), "w") as f:
            f.write("{ not json")

    def test_a_raising_registry_rename_moves_no_store(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            be = cb.CodexBackend(td, client_factory=lambda: None)
            sid = be.spawn("webby", "/tmp")
            self._corrupt(td)
            with self.assertRaises(RuntimeError):
                be.rename(sid, "newname")
            s = be._session(sid)
            self.assertEqual(s.name, "webby", "the in-memory name never moved")
            self.assertIn("webby", open(os.path.join(td, "names", sid)).read(),
                          "the shared names file never moved — three stores stay agreed")

    def test_a_raising_registry_resume_rolls_the_flip_back(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            be = cb.CodexBackend(td, client_factory=lambda: None)
            sid = be.spawn("webby", "/tmp")
            s = be._session(sid)
            s.dead = True
            prior_state = s.state
            self._corrupt(td)
            with self.assertRaises(RuntimeError):
                be.resume("webby", sid)
            self.assertTrue(s.dead,
                            "a FAILED revive must not come up as a live lane beside its own "
                            "failure message")
            self.assertEqual(s.state, prior_state)

    def test_a_raising_registry_spawn_leaves_no_phantom(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            self._corrupt(td)
            be = cb.CodexBackend(td, client_factory=lambda: None)
            with self.assertRaises(RuntimeError):
                be.spawn("webby", "/tmp")
            self.assertEqual(len(be._sessions), 0,
                             "no durable row means no in-memory row — a phantom live lane with "
                             "no names file re-opened the duplicate-name hole")
            self.assertFalse(os.path.exists(os.path.join(td, "names")) and
                             os.listdir(os.path.join(td, "names")))

    def test_a_raising_registry_success_path_spawn_leaves_no_phantom(self):
        # the r29 verification: only the two ERROR branches were pinned — a wrong-key mutant in
        # the success branch's rollback survived every test
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            self._corrupt(td)
            fake = FakeClient()
            be = cb.CodexBackend(td, client_factory=lambda: fake)
            with self.assertRaises(RuntimeError):
                be.spawn("webby", "/tmp")
            self.assertEqual(len(be._sessions), 0,
                             "the success branch rolls back like its two siblings")

    def test_a_names_write_failure_retires_the_spawned_row(self):
        # the r29 verification: the durable row landed, then the UNGUARDED names write raised —
        # a live row holding no name is the duplicate-name hole (the v1.3.12 audit) re-opened
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            with open(os.path.join(td, "names"), "w") as f:
                f.write("not a dir")               # names/ is uncreatable: mkdir raises
            be = cb.CodexBackend(td, client_factory=lambda: None)
            with self.assertRaises(Exception):
                be.spawn("webby", "/tmp")
            self.assertEqual(len(be._sessions), 0,
                             "no live row without a shared name — the row is retired, loudly")
            import json as _json
            rows = _json.loads(open(os.path.join(td, "codex", "registry.json")).read())
            self.assertTrue(all(r.get("dead") for r in rows.values()),
                            "the durable row is retired too: %r" % rows)

    def test_a_names_write_failure_in_rename_keeps_all_three_stores_agreed(self):
        # the r29 verification: the compensation branch was unpinned — deleting it entirely
        # stayed green while the registry alone moved to the new name under a false
        # "keeps its old name" message
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            be = cb.CodexBackend(td, client_factory=lambda: None)
            sid = be.spawn("webby", "/tmp")
            nf = os.path.join(td, "names", sid)
            os.chmod(os.path.dirname(nf), 0o555)   # the ATOMIC write's tmp create raises; the
            try:                                    # file survives untouched (r32 made the write
                with self.assertRaises(Exception):  # tmp+replace, so a read-only FILE no longer
                    be.rename(sid, "newname")       # fails it — only the dir does)
            finally:
                os.chmod(os.path.dirname(nf), 0o755)
            self.assertEqual(be._session(sid).name, "webby", "memory kept the old name")
            self.assertIn("webby", open(nf).read(), "the names file kept the old name")
            import json as _json
            rows = _json.loads(open(os.path.join(td, "codex", "registry.json")).read())
            self.assertEqual(rows[sid]["name"], "webby",
                             "the COMPENSATION re-ran the registry write with the old name — "
                             "without it the registry alone holds the new name and applies the "
                             "'failed' rename at the next restart")

    def test_a_failed_publish_in_rename_leaves_the_names_file_untouched(self):
        # rewritten to the truth (review, 2026-09-08): the old form mocked _write_name with a fake that
        # truncated the file IN PLACE — something the real tmp+os.replace writer cannot do — and pinned
        # an in-place RESTORE that, under the very ENOSPC it existed for, truncated a good file to
        # nothing and then blamed "a failed write". _disk_full drives the REAL writer with the fault
        # beneath it and models ENOSPC for any in-place write aimed at the file; on origin/main the
        # restore itself empties the file
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            be = cb.CodexBackend(td, client_factory=lambda: None)
            sid = be.spawn("webby", "/tmp")
            nf = Path(td) / "names" / sid
            old_line = nf.read_text()
            with _disk_full(nf):
                with self.assertRaises(OSError):
                    be.rename(sid, "newname")
            self.assertEqual(nf.read_text(), old_line,
                             "byte-identical: the atomic writer left it, and nothing rewrote it in place")
            self.assertEqual(sorted(p.name for p in nf.parent.iterdir()), [sid], "no staging file left behind")
            self.assertEqual(be._session(sid).name, "webby", "memory kept the old name")
            rows = json.loads((Path(td) / "codex" / "registry.json").read_text())
            self.assertEqual(rows[sid]["name"], "webby", "the registry write was re-run with the old name")

    def test_a_failed_first_publish_in_rename_creates_nothing(self):
        # rewritten to the truth (review, 2026-09-08): the old fake CREATED a partial file, which the
        # real writer never can (it publishes whole or not at all). Green on origin/main as well — its
        # unlink branch was a no-op there — kept as the pin for the absent-entry shape
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            be = cb.CodexBackend(td, client_factory=lambda: None)
            sid = be.spawn("webby", "/tmp")
            nf = Path(td) / "names" / sid
            os.unlink(nf)                          # a legacy row predating the names write
            with _disk_full(nf):
                with self.assertRaises(OSError):
                    be.rename(sid, "newname")
            self.assertEqual(sorted(p.name for p in nf.parent.iterdir()), [],
                             "neither the file nor its temp exists: a failed rename publishes nothing")
            self.assertEqual(be._session(sid).name, "webby")

    def test_a_failed_names_write_after_thread_start_leaves_the_file_untouched(self):
        # the r30 verification, rewritten to the truth (2026-09-09, the twin of #1138's rename
        # rewrite): the old form mocked _write_name with a fake that truncated the file IN PLACE —
        # something the real tmp+os.replace writer cannot do — and pinned an in-place RESTORE that,
        # under the very ENOSPC it existed for, truncated a good file to nothing and then blamed "a
        # failed write". _disk_full drives the REAL writer with the fault beneath it and models
        # ENOSPC for any in-place write aimed at the file; on origin/main the restore itself
        # empties the file. No later path rewrites it (resume skips the create branch)
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            fake = FakeClient()
            logs = []
            be = cb.CodexBackend(td, client_factory=lambda: fake, log=logs.append)
            sid = be.spawn("webby", "/tmp")
            s = be._session(sid)
            nf = Path(td) / "names" / sid
            old_line = nf.read_bytes()
            old_mtime = nf.stat().st_mtime_ns
            s.tid = "pending-%s" % sid[:8]         # force the create path
            s.loaded = False
            with _disk_full(nf):
                ok = be._prepare_thread(s, fake)
            self.assertTrue(ok, "the thread is healthy — the turn proceeds")
            self.assertTrue(s.loaded)
            self.assertEqual(nf.read_bytes(), old_line,
                             "byte-identical: the atomic writer left it, and nothing rewrote it in place")
            self.assertEqual(nf.stat().st_mtime_ns, old_mtime,
                             "no rewrite for no content change — the names producers watch the mtime")
            self.assertEqual(sorted(p.name for p in nf.parent.iterdir()), [sid], "no staging file left behind")
            said = [m for m in logs if "after thread start" in m]
            self.assertEqual(len(said), 1, logs)
            self.assertIn("[Errno 28]", said[0], "the log names the errno")
            self.assertNotIn("restored", said[0], "nothing was restored, so the log does not say so")

    def test_a_corrupt_names_file_is_healed_by_the_next_write(self):
        # the r31 verification: non-UTF-8 names bytes sailed through _write_name's OSError-only
        # read catch, failed the turn with a wrong-subsystem error, and no path ever healed the
        # file — the session's identity vanished from every kernel surface
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            fake = FakeClient()
            be = cb.CodexBackend(td, client_factory=lambda: fake)
            sid = be.spawn("webby", "/tmp")
            s = be._session(sid)
            nf = os.path.join(td, "names", sid)
            with open(nf, "wb") as f:
                # tab-shaped residue: a mutant that decodes the corrupt parts leniently would
                # CARRY the bad bg forward (the r33 mutant hunt) — exact-equality catches it
                f.write(b"webby\t/tmp\t\xff\xfe\t\x80fg")
            s.tid = "pending-%s" % sid[:8]         # force the create path
            s.loaded = False
            ok = be._prepare_thread(s, fake)
            self.assertTrue(ok)
            healed = open(nf, "rb").read()
            self.assertEqual(healed, b"webby\t/tmp\t\t\n",
                             "healed means CLEAN and WHOLE — a heal that decoded the corrupt "
                             "parts leniently carried the bad colours forward, re-arming the "
                             "landmine (the r32/r33 mutant hunts)")

    def test_the_names_write_is_atomic(self):
        # the r31 verification: the in-place write_text was torn-readable mid-write and its
        # crash residue armed the decode landmine — tmp+os.replace, like sdk_backend.write_name
        import inspect
        src = inspect.getsource(cb.CodexBackend._write_name)
        self.assertIn("tmp.write_text", src, "the payload lands on a TMP file first")
        self.assertIn("os.replace", src, "and moves into place atomically")

    def test_the_names_staging_file_never_leaks(self):
        # the r32 verification: a failing replace left names/<sid>.tmp behind, and NAMES
        # consumers read the stray as a phantom session forever
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            be = cb.CodexBackend(td, client_factory=lambda: None)
            sid = be.spawn("webby", "/tmp")
            s = be._session(sid)
            names_dir = os.path.join(td, "names")
            os.unlink(os.path.join(names_dir, sid))
            os.mkdir(os.path.join(names_dir, sid))   # os.replace onto a non-empty dir raises
            os.mkdir(os.path.join(names_dir, sid, "x"))
            try:
                with self.assertRaises(OSError):
                    be._write_name(s)
            finally:
                os.rmdir(os.path.join(names_dir, sid, "x"))
                os.rmdir(os.path.join(names_dir, sid))
            self.assertEqual([n for n in os.listdir(names_dir) if n.endswith(".tmp")], [],
                             "the staging file is unlinked on every path")

    def test_an_unpublishable_name_after_thread_start_says_so(self):
        # the r31 verification: the no-prior-file leg logged "was restored" when the partial
        # file was actually unlinked — and the state it leaves (live row, no published name) is
        # the duplicate-name hole, which the log must NAME. Since 2026-09-09 the REAL writer runs
        # under _disk_full (green on origin/main as well — its unlink branch was a no-op there);
        # kept as the pin for the absent-entry shape: a failed first publish creates nothing
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            fake = FakeClient()
            logs = []
            be = cb.CodexBackend(td, client_factory=lambda: fake, log=logs.append)
            sid = be.spawn("webby", "/tmp")
            s = be._session(sid)
            nf = Path(td) / "names" / sid
            os.unlink(nf)                          # a legacy row predating the names write
            s.tid = "pending-%s" % sid[:8]
            s.loaded = False
            with _disk_full(nf):
                ok = be._prepare_thread(s, fake)
            self.assertTrue(ok, "the healthy turn still proceeds")
            self.assertEqual(sorted(p.name for p in nf.parent.iterdir()), [],
                             "neither the file nor its temp exists: a failed publish leaves nothing")
            self.assertTrue(any("could not be published" in m and "[Errno 28]" in m for m in logs), logs)
            self.assertFalse(any("restored" in m for m in logs),
                             "the log must not claim a restore that never happened")

    def test_resume_never_overwrites_a_fresher_registry_name(self):
        # the r37 verification: a rename landing during an in-flight revive was silently
        # reverted in the durable registry by resume's adoption of the caller's stale echo
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            be = cb.CodexBackend(td, client_factory=lambda: None)
            sid = be.spawn("web", "/tmp")
            s = be._session(sid)
            s.dead = True
            be.rename(sid, "api")                      # the rename that landed mid-revive
            self.assertTrue(be.resume("web", sid),
                            "the revive resolved its name BEFORE the rename")
            self.assertEqual(be._session(sid).name, "api",
                             "the registry's fresher name survives the stale echo")

    def test_resume_adopts_the_echo_only_for_a_nameless_row(self):
        # the r38 mutant hunt: only the negative leg was pinned — deleting the adoption
        # entirely stayed green (the SDK twin pins both directions)
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            be = cb.CodexBackend(td, client_factory=lambda: None)
            sid = be.spawn("web", "/tmp")
            s = be._session(sid)
            s.dead = True
            s.name = ""                                # a nameless registry row (legacy load)
            self.assertTrue(be.resume("adopted", sid))
            self.assertEqual(be._session(sid).name, "adopted",
                             "a nameless row ADOPTS the caller's echo — that half must hold too")

    def test_a_raising_tid_save_rolls_the_thread_flip_back(self):
        # the r29 verification: with the real tid only in memory, every retry took the resume
        # path and never re-saved it — the next restart loaded 'pending-…' and silently started
        # a FRESH Codex thread (server-side context lost, nothing looking wrong)
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            fake = FakeClient()
            be = cb.CodexBackend(td, client_factory=lambda: fake)
            sid = be.spawn("webby", "/tmp")
            s = be._session(sid)
            s.tid = "pending-%s" % sid[:8]         # force the create path
            s.loaded = False
            s.model = ""                           # no pick on the placeholder: the server's answer
            prior_model = s.model                  # fills the field, so the flip is observable

            class OtherModel(type(fake)):
                def thread_start(self2, params):
                    resp = super().thread_start(params)
                    resp.model = "gpt-other"       # a DIFFERENT answer, so the model half of
                    return resp                    # the rollback is observable (the r30 hunt)
            fake2 = OtherModel()
            self._corrupt(td)
            with self.assertRaises(RuntimeError):
                be._prepare_thread(s, fake2)
            self.assertTrue(s.tid.startswith("pending-"),
                            "the real tid is never published to memory alone")
            self.assertFalse(s.loaded)
            self.assertEqual(s.model, prior_model, "all THREE rolled-back fields, not two")

    def test_a_raising_registry_thread_start_failure_spawn_leaves_no_phantom(self):
        import tempfile

        class BoomClient(FakeClient):
            def thread_start(self, params):
                raise RuntimeError("no threads today")
        with tempfile.TemporaryDirectory() as td:
            self._corrupt(td)
            fake = BoomClient()
            be = cb.CodexBackend(td, client_factory=lambda: fake)
            with self.assertRaises(RuntimeError):
                be.spawn("webby", "/tmp")
            self.assertEqual(len(be._sessions), 0)

    def test_a_raising_registry_send_keeps_nothing_in_memory(self):
        # send() was the one durable mutator without a rollback: the text stayed in the queue, its
        # echo in the live atoms and busy() read True — a queued bubble on a busy session for a send
        # whose caller was told it failed — with no worker kicked, so nothing ever drained it. The
        # fault is the REAL one beneath the real writer (an unreadable registry.json), not a mock
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            fake = FakeClient()
            be = cb.CodexBackend(td, client_factory=lambda: fake)
            sid = be.spawn("web", "/TESTDIR")
            self._corrupt(td)
            with self.assertRaises(RuntimeError):
                be.send(sid, "lost to an unreadable registry")
            self.assertEqual(be.pending_queued(sid), [],
                             "the entry never reached disk, so it leaves memory too")
            self.assertEqual(be._session(sid).queue_ids, [], "and its id with it")
            self.assertEqual(be.live_atoms(sid), [], "this send's echo goes with it")
            self.assertFalse(be.busy(sid), "nothing is queued, so nothing reads as work to drive")

    def test_a_raising_registry_send_takes_back_only_its_own_entry_and_echo(self):
        # The take-back is scoped by the failed send's entry id and echo uuid, never by text or by a
        # clear. An earlier SAME-text send is still queued (parked behind a backing-off worker) with
        # its echo still awaiting the app-server's record: a clear would leave that earlier copy on
        # disk but not in memory (the ACK-mismatch face this fix removes, reintroduced); a by-text
        # take-back would remove the EARLIER copy's slot and echo and keep the failed send's own — the
        # phantom back, and a real message gone from the chat. Same shape as the dead-path steer test
        # (test_a_send_that_finds_the_session_dead_takes_back_only_its_own_echo): the earlier state is
        # planted under the lock and expected to survive alone.
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            fake = FakeClient()
            be = cb.CodexBackend(td, client_factory=lambda: fake)
            sid = be.spawn("web", "/TESTDIR")
            s = be._session(sid)
            with s.lock:                           # an earlier same-text send, queued and echoed
                s.queue.append("deploy the change")
                s.queue_ids.append("q-11111111")
                s.echoes.append({"text": "deploy the change", "t": 1000, "uuid": "echo-11111111"})
            self._corrupt(td)
            with self.assertRaises(RuntimeError):
                be.send(sid, "deploy the change")
            self.assertEqual(be.pending_queued(sid), ["deploy the change"],
                             "the earlier copy stays queued: the take-back is no clear")
            self.assertEqual(s.queue_ids, ["q-11111111"],
                             "and under its own id: a by-text take-back would have removed this slot "
                             "and kept the failed send's fresh id")
            self.assertEqual([a["uuid"] for a in be.live_atoms(sid)], ["echo-11111111"],
                             "the earlier send's echo survives; only the failed send's own is taken back")
            self.assertTrue(be.busy(sid), "the earlier send still reads as work to drive")

    def test_a_raising_registry_send_does_not_ride_the_next_turn(self):
        # the second face of the same hole: the copy kept in memory rode the NEXT send's kick into
        # that turn, so a user who retyped after freeing the disk had the agent read the instruction
        # twice in one turn (and the ACK of both ids against a disk row holding one preserved the
        # durable entry for a third delivery at the next restart)
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            fake = FakeClient()
            be = cb.CodexBackend(td, client_factory=lambda: fake)
            sid = be.spawn("web", "/TESTDIR")
            reg = Path(td) / "codex" / "registry.json"
            good = reg.read_bytes()
            self._corrupt(td)
            with self.assertRaises(RuntimeError):
                be.send(sid, "deploy the change")
            reg.write_bytes(good)                  # the registry is readable again: the user retypes
            self.assertTrue(be.send(sid, "deploy the change"))
            self.assertTrue(until(lambda: not be.busy(sid) and fake.called("turn_start")))
            starts = fake.called("turn_start")
            self.assertEqual(len(starts), 1)
            self.assertEqual([i["text"] for i in starts[0][2]], ["deploy the change"],
                             "the failed send is not delivered beside the retype")
            rows = json.loads(reg.read_text())
            self.assertEqual(registry_queue_entries(rows, sid), [],
                             "one id appended, one id acked: the durable queue drains")


class EnsureCodexSdk(unittest.TestCase):
    """ensure_codex_sdk adds the codexvenv's site-packages only when they were built for the interpreter
    this process runs (the twin of the SDK venv's rule, tests/test_sdk_venv_abi.py). Every
    codexvenv/lib/python3.* used to join sys.path[0] whatever the interpreter, so a codexvenv built with a
    newer python failed deep inside the import under the kernel's python and shadowed shared
    dependencies for every later import. find_spec is stubbed so the outcome does not depend on
    whether this machine has openai_codex installed."""

    # The tag venv names this interpreter's lib directory with, from sys itself (not the code under test).
    TAG = "%d.%d%s" % (sys.version_info[0], sys.version_info[1], "t" if "t" in getattr(sys, "abiflags", "") else "")

    def setUp(self):
        import io
        self.state = tempfile.mkdtemp()
        self.venv = Path(self.state) / "codexvenv"
        self.path_before = list(sys.path)
        self.err = io.StringIO()
        cb._CODEX_VENV_BUILT_FOR = []

    def tearDown(self):
        import shutil
        sys.path[:] = self.path_before
        shutil.rmtree(self.state, ignore_errors=True)

    def _site(self, pyname):
        sp = self.venv / "lib" / pyname / "site-packages"
        sp.mkdir(parents=True)
        return str(sp)

    def _run(self, importable_from=None):
        import importlib.util
        real_find_spec = importlib.util.find_spec

        def fake_find_spec(name, *a, **k):
            if name != "openai_codex":
                return real_find_spec(name, *a, **k)
            if importable_from and any(p.startswith(importable_from) for p in sys.path):
                return SimpleNamespace(name=name)
            return None
        with mock.patch.object(importlib.util, "find_spec", fake_find_spec), \
             mock.patch.object(sys, "stderr", self.err):
            return cb.ensure_codex_sdk(self.state)

    def test_a_venv_for_another_python_is_not_added_and_is_named(self):
        sp = self._site("python3.99")
        self.assertFalse(self._run(importable_from=sp))
        self.assertNotIn(sp, sys.path, "a 3.99 venv must never join a python%s process" % self.TAG)
        line = self.err.getvalue()
        self.assertIn("built for python 3.99", line)
        self.assertIn("runs " + self.TAG, line)
        self.assertIn("romp-codex-setup", line, "the remedy, named")
        self.assertEqual(cb._CODEX_VENV_BUILT_FOR, ["3.99"])
        self.assertFalse(self._run(importable_from=sp))
        self.assertEqual(self.err.getvalue(), line, "one line per verdict, not one per launch")

    def test_a_matching_venv_is_added_and_the_sdk_imports(self):
        self.assertEqual(cb._running_python_tag(), self.TAG)
        sp = self._site("python" + self.TAG)
        self.assertTrue(self._run(importable_from=sp))
        self.assertIn(sp, sys.path)
        self.assertEqual(self.err.getvalue(), "", "nothing to say when the venv matches")

    def test_only_the_matching_directory_joins_when_both_exist(self):
        old = self._site("python3.99")
        new = self._site("python" + self.TAG)
        self.assertTrue(self._run(importable_from=new))
        self.assertIn(new, sys.path)
        self.assertNotIn(old, sys.path)

    def test_a_free_threaded_build_is_its_own_tag(self):
        # venv names a 3.99t build's lib directory python3.99t: that venv is the 3.99t process's own, and a
        # python3.99 venv in a 3.99t process is a mismatch, whatever the shared minor says
        own = self._site("python3.99t")
        with mock.patch.multiple(sys, abiflags="t", version_info=(3, 99, 0, "final", 0), create=True):
            self.assertEqual(cb._running_python_tag(), "3.99t")
            self.assertTrue(self._run(importable_from=own))
            self.assertIn(own, sys.path)
            sys.path[:] = self.path_before
            import shutil
            shutil.rmtree(self.venv)
            other = self._site("python3.99")
            self.assertFalse(self._run(importable_from=other))
            self.assertNotIn(other, sys.path)
        self.assertIn("built for python 3.99 but the kernel runs 3.99t", self.err.getvalue())

    def test_no_venv_is_the_plain_not_importable_path(self):
        self.assertFalse(self._run())
        self.assertEqual(self.err.getvalue(), "", "no venv: nothing about versions to say")
        self.assertEqual(sys.path, self.path_before)


def _hold_turn_open(fake, tid="T-1", turn="t-1", text="long"):
    """Script the NEXT turn to stay open. hold_open alone changes nothing about the default echo turn, which
    carries its own turn/completed; an injected script WITHOUT one is what keeps the turn open (the steer and
    interrupt tests' idiom), and hold_open then stops the fake from appending the completion itself."""
    fake.hold_open = True
    fake.scripts = [[("item/completed", {"threadId": tid, "turnId": turn, "completedAtMs": 1781100000000,
                                        "item": {"type": "userMessage", "id": "u-1",
                                                 "content": [{"type": "text", "text": text}]}})]]


def _lock_free(be, sid, timeout=5.0):
    """The turn is over AND the worker has released the turn lock. Between the finally that clears turn_id
    (busy() False from there) and the `with s.mode_lock` exit there is a real sliver in which
    CodexBackend.clear answers "busy" (the worker still holds the lock a clear must take); a test that
    wants the idle verdict waits for the lock itself, not for busy()."""
    s = be._session(sid)

    def free():
        if be.busy(sid):
            return False
        if s.mode_lock.acquire(blocking=False):
            s.mode_lock.release()
            return True
        return False
    return until(free, timeout=timeout)


class NativeClear(unittest.TestCase):
    """CodexBackend.clear (2026-09-19): a fresh conversation for the SAME session. A typed /clear on a Codex
    session used to reach the model as a prompt (the app-server has no slash parser): the thread, the
    transcript file and the parent chain were unchanged, so no romp surface saw a boundary. clear() mints a
    new app-server thread under the same sid — thread/start with sessionStartSource "clear" and the row's
    cwd, mode and model — swaps the registry row's tid to it under the turn lock, resets the normalizer on
    the new empty file (its first record is a ROOT, the episode boundary's cue), leaves an acknowledging
    "/clear" chip, and keeps name, mode, model, effort, note, color and the durable queue. The bracket
    clearing() holds from before thread/start until the new tid is durable, or the attempt raises."""

    def _turned(self, mode="auto", model="gpt-5-picked"):
        be, fake, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        if mode:
            self.assertTrue(be.set_mode(sid, mode))
        if model:
            self.assertTrue(be.set_model(sid, model))
        self.assertTrue(be.send(sid, "first synthetic turn"))
        self.assertTrue(_lock_free(be, sid))
        return be, fake, tmp, sid

    def _row(self, be, sid):
        return json.loads(be._reg_path().read_text())[sid]

    def test_clear_mints_a_new_thread_under_the_same_sid(self):
        be, fake, tmp, sid = self._turned()
        old = self._row(be, sid)
        enc = cb._enc_cwd("/TESTDIR")
        old_file = Path(tmp) / "codex" / "projects" / enc / "T-1.jsonl"
        self.assertTrue(old_file.read_text().strip(), "the first turn materialized")
        self.assertIsNotNone(be.live_sessions()[sid]["context"], "the first turn's tokenUsage set the fill")
        self.assertEqual(be.clear(sid), "")
        starts = fake.called("thread_start")
        self.assertEqual(len(starts), 2, "one thread at spawn, one at the clear")
        self.assertEqual(starts[-1][1], {"cwd": "/TESTDIR", "approvalPolicy": "on-request",
                                         "approvalsReviewer": "auto_review",
                                         "permissions": cb.WORKSPACE_PERMISSION,
                                         "runtimeWorkspaceRoots": ["/TESTDIR"],
                                         "model": "gpt-5-picked", "sessionStartSource": "clear"},
                         "the row's cwd, mode and picked model ride the create, tagged as Codex's own /clear")
        row = self._row(be, sid)
        self.assertEqual(row["tid"], "T-2")
        for key in ("name", "cwd", "model", "effort", "mode", "dead", "queue", "note", "color"):
            self.assertEqual(row[key], old[key], key)
        self.assertIsNone(row["launchError"])
        new_file = Path(tmp) / "codex" / "projects" / enc / "T-2.jsonl"
        self.assertTrue(new_file.exists(), "the fresh transcript exists before the row names it")
        self.assertEqual(new_file.read_text(), "", "an empty file parses as an empty conversation")
        self.assertTrue(old_file.exists() and old_file.read_text().strip(), "the cleared conversation stays on disk")
        self.assertEqual(fake.called("thread_set_name")[-1], ("thread_set_name", "T-2", "web"))
        live = be.live_sessions()[sid]
        self.assertIsNone(live["context"], "the normalizer reset: no fill until the fresh thread's first turn")
        self.assertEqual(live["model"], "gpt-5-picked")
        self.assertIs(be.clearing(sid), False)
        self.assertTrue(be.send(sid, "second synthetic turn"))
        self.assertTrue(until(lambda: not be.busy(sid)))
        self.assertEqual(fake.called("turn_start")[-1][1], "T-2", "the next turn runs on the fresh thread")
        self.assertEqual(fake.called("thread_resume"), [], "loaded stands: same client generation, no resume")
        first = json.loads(new_file.read_text().splitlines()[0])
        self.assertIsNone(first.get("parentUuid"), "a ROOT head: the episode boundary's cue")
        self.assertEqual(first["sessionId"], "T-2")

    def test_clear_brackets_clearing_until_the_tid_is_saved(self):
        class Blocking(FakeClient):
            def __init__(self):
                super().__init__()
                self.block = threading.Event()
                self.entered = threading.Event()

            def thread_start(self, params=None):
                if self.called("thread_start"):          # spawn's first create returns at once
                    self.entered.set()
                    self.block.wait(5)
                return super().thread_start(params)

        fake = Blocking()
        be, _, _ = build(factory=lambda: fake)
        sid = be.spawn("web", "/TESTDIR")
        self.assertIs(be.clearing(sid), False, "no bracket before a clear")
        out = []
        th = threading.Thread(target=lambda: out.append(be.clear(sid)), daemon=True)
        th.start()
        self.assertTrue(fake.entered.wait(5))
        self.assertIs(be.clearing(sid), True, "latched before thread/start returns")
        self.assertEqual(self._row(be, sid)["tid"], "T-1", "the row still names the old thread")
        fake.block.set()
        th.join(5)
        self.assertEqual(out, [""])
        self.assertIs(be.clearing(sid), False, "dropped the instant the new tid is durable")
        self.assertEqual(self._row(be, sid)["tid"], "T-2")

    def test_a_model_pick_landing_inside_the_bracket_survives_the_swap(self):
        # Nothing reads busy through the bracket and the model setter never takes the turn lock the bracket holds,
        # so a /model pick can land while thread/start is in flight: accepted and saved — and the swap then wrote
        # the model read BEFORE the request back onto the row (review find, 2026-09-19): memory, the registry, the
        # live listing and the next turn's params all back on the pre-clear model. The swap takes the row's current
        # value, as _create_thread does; the pre-request model rides the start params only.
        class Blocking(FakeClient):
            def __init__(self):
                super().__init__()
                self.block = threading.Event()
                self.entered = threading.Event()

            def thread_start(self, params=None):
                if self.called("thread_start"):          # spawn's first create returns at once
                    self.entered.set()
                    self.block.wait(5)
                return super().thread_start(params)

        fake = Blocking()
        be, _, _ = build(factory=lambda: fake)
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.set_model(sid, "gpt-5-picked"))
        out = []
        th = threading.Thread(target=lambda: out.append(be.clear(sid)), daemon=True)
        th.start()
        self.assertTrue(fake.entered.wait(5), "thread/start is in flight")
        self.assertIs(be.clearing(sid), True)
        self.assertTrue(be.set_model(sid, "gpt-5-later"), "the pick lands inside the bracket")
        self.assertEqual(self._row(be, sid)["model"], "gpt-5-later", "and is saved")
        fake.block.set()
        th.join(5)
        self.assertEqual(out, [""])
        self.assertEqual(fake.called("thread_start")[-1][1]["model"], "gpt-5-picked",
                         "the start carried the model read before the request")
        s = be._session(sid)
        with s.lock:
            self.assertEqual(s.model, "gpt-5-later", "memory keeps the pick")
        self.assertEqual(self._row(be, sid)["model"], "gpt-5-later", "the registry keeps the pick")
        self.assertEqual(be.live_sessions()[sid]["model"], "gpt-5-later", "the live listing keeps the pick")
        self.assertTrue(be.send(sid, "next synthetic turn"))
        self.assertTrue(until(lambda: not be.busy(sid)))
        last = fake.called("turn_start")[-1]
        self.assertEqual((last[1], last[3]["model"]), ("T-2", "gpt-5-later"),
                         "the next turn runs the pick on the fresh thread")

    def test_the_chip_carries_the_command_as_typed(self):
        # The composer retires its optimistic bubble only by the exact text it sent (or a copy id, which a clear
        # does not carry), so a typed /new or "/clear now" acknowledged by a literal "/clear" chip left the sending
        # bubble standing (review find, 2026-09-19): the words as typed ride the verb onto the echo, its uuid and the
        # durable twin; the contract's default is "/clear".
        be, fake, tmp, sid = self._turned()
        self.assertEqual(be.clear(sid, "/new"), "")
        a = be.live_atoms(sid)[-1]
        self.assertEqual((a["_echo_text"], a["command"], a["uuid"]), ("/new", "/new", "cmd:%d:new" % a["t"]))
        self.assertEqual(be.clear(sid, "/clear now"), "")
        a = be.live_atoms(sid)[-1]
        self.assertEqual((a["_echo_text"], a["command"]), ("/clear now", "/clear now"))
        rows = [json.loads(l) for l in (Path(tmp) / "states" / (sid + ".jsonl")).read_text().splitlines()]
        self.assertEqual([r["cmdGesture"] for r in rows if "cmdGesture" in r], ["/new", "/clear now"],
                         "the twins carry the same words")
        self.assertEqual(self._row(be, sid)["tid"], "T-3")

    def test_create_thread_touches_the_file_before_the_save_that_names_its_tid(self):
        # The order the clear keeps, in the create branch too (review find, 2026-09-19): discovery skips a row whose
        # file does not stat, so a registry write naming a tid whose file did not exist yet opened a gap in which a
        # discovery (the restart fallback's included) listed the board without the session until the next save.
        # Pinned at the save itself: every save naming tid finds the file; a rollback removes it, on both branches.
        be, fake, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        s = be._session(sid)
        enc = cb._enc_cwd("/TESTDIR")
        real_save = be._save_registry
        at_save = []

        def save(sess, *, fields=(), **k):
            if "tid" in fields:
                at_save.append(be._path_for(sess.cwd, sess.tid).exists())
            return real_save(sess, fields=fields, **k)
        be._save_registry = save
        self.assertTrue(be._create_thread(s, fake, "/TESTDIR", ""))
        self.assertEqual(at_save, [True], "the file exists at the save that names the tid")
        self.assertEqual(self._row(be, sid)["tid"], "T-2")
        self.assertEqual((Path(tmp) / "codex" / "projects" / enc / "T-2.jsonl").read_text(), "")
        # a raising save: the swap rolls back and the touched file leaves with it
        be._save_registry = mock.Mock(side_effect=OSError(28, "no space"))
        with self.assertRaises(OSError):
            be._create_thread(s, fake, "/TESTDIR", "")
        with s.lock:
            self.assertEqual(s.tid, "T-2", "rolled back")
        self.assertFalse((Path(tmp) / "codex" / "projects" / enc / "T-3.jsonl").exists(),
                         "the touched file left with the rollback")
        self.assertEqual(self._row(be, sid)["tid"], "T-2", "nothing published")
        # a session killed while the create was in flight: nothing published, no file left behind
        be._save_registry = real_save

        class Killing(FakeClient):
            def thread_start(self, params=None):
                self._rec("thread_start", params)
                with s.lock:
                    s.dead = True
                return SimpleNamespace(thread=SimpleNamespace(id="K-1"), model="gpt-5-test")
        self.assertFalse(be._create_thread(s, Killing(), "/TESTDIR", ""))
        self.assertFalse((Path(tmp) / "codex" / "projects" / enc / "K-1.jsonl").exists(),
                         "the dead branch leaves no file behind")
        self.assertEqual(self._row(be, sid)["tid"], "T-2")

    def test_clear_rolls_back_when_the_registry_write_raises(self):
        be, fake, tmp, sid = self._turned()
        s = be._session(sid)
        new_file = Path(tmp) / "codex" / "projects" / cb._enc_cwd("/TESTDIR") / "T-2.jsonl"
        at_save = []

        def save(*a, **k):
            # the file the write would have named exists ALREADY (review find, 2026-09-19): the verb catches
            # Exception, so an assert here would surface only as the refusal's text; recorded, asserted after
            at_save.append(new_file.exists())
            raise OSError(28, "no space")
        with mock.patch.object(be, "_save_registry", side_effect=save):
            why = be.clear(sid)
        self.assertEqual(at_save, [True], "the fresh file existed at the registry write that would have named it")
        self.assertTrue(why.startswith("Couldn't start a fresh conversation"), why)
        self.assertIn("no space", why)
        self.assertIs(be.clearing(sid), False)
        with s.lock:
            self.assertEqual(s.tid, "T-1", "the swap rolled back")
            self.assertEqual(s.model, "gpt-5-picked")
        self.assertFalse(new_file.exists(), "the touched file leaves with the rollback")
        self.assertEqual(self._row(be, sid)["tid"], "T-1")
        self.assertTrue(be.send(sid, "after the failed clear"))
        self.assertTrue(until(lambda: not be.busy(sid)))
        self.assertEqual(fake.called("turn_start")[-1][1], "T-1", "the conversation continues where it was")

    def test_clear_refuses_busy_while_a_turn_is_open(self):
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        _hold_turn_open(fake)
        self.assertTrue(be.send(sid, "long"))
        self.assertTrue(until(lambda: be.live_sessions()[sid]["state"] == "working"), "the turn is open")
        self.assertEqual(be.clear(sid), "busy")
        self.assertEqual(len(fake.called("thread_start")), 1, "no thread minted under an open turn")
        self.assertIs(be.clearing(sid), False)
        self.assertTrue(be.interrupt(sid))
        self.assertTrue(until(lambda: not be.busy(sid)))

    def test_clear_refuses_busy_for_a_queued_send_the_worker_has_not_taken(self):
        # The belt behind the turn lock: a send that is queued but whose worker has not yet taken the lock
        # reads busy() True to the kernel, and a clear that took the lock first would land that message on
        # the fresh thread — a message typed BEFORE the /clear, answered without its context.
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        s = be._session(sid)
        stop = threading.Event()
        stand_in = threading.Thread(target=stop.wait, daemon=True)   # alive, so no real worker starts
        stand_in.start()
        with s.lock:
            s.worker = stand_in
        try:
            self.assertTrue(be.send(sid, "typed before the clear"))
            self.assertTrue(be.busy(sid))
            self.assertEqual(be.clear(sid), "busy")
            self.assertEqual(len(fake.called("thread_start")), 1)
        finally:
            stop.set()
            stand_in.join(5)
            with s.lock:
                s.worker = None
        self.assertTrue(be.wake(sid))
        self.assertTrue(until(lambda: not be.busy(sid)))
        self.assertEqual(fake.called("turn_start")[-1][1], "T-1", "the queued send ran on the thread it was typed into")

    def test_a_prompt_typed_during_the_bracket_starts_the_fresh_conversation_at_a_root(self):
        # The normalizer reset belongs UNDER the turn lock (review find, 2026-09-19). A prompt typed while
        # thread/start is in flight is handed over (busy() reads False through the bracket) and queues a worker
        # on mode_lock; the instant the clear releases it, the worker takes _ensure_norm as a local for its whole
        # turn. With the reset AFTER the release, a scheduler switch let that read return the OLD normalizer (the
        # old thread id, the old leaf as parent) while transcript_path already followed the NEW tid: the fresh
        # file's first record chained to the old conversation, stamped with the old thread — no root head, so no
        # boundary, ever, for that file. The stand-in lock makes the switch certain rather than rare: the clear's
        # release returns only after the worker has read its normalizer, so the ORDER of reset and release is the
        # whole outcome.
        class Blocking(FakeClient):
            def __init__(self):
                super().__init__()
                self.block = threading.Event()
                self.entered = threading.Event()

            def thread_start(self, params=None):
                if self.called("thread_start"):          # spawn's first create returns at once
                    self.entered.set()
                    self.block.wait(5)
                return super().thread_start(params)

        fake = Blocking()
        be, _, tmp = build(factory=lambda: fake)
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, "first synthetic turn"))
        self.assertTrue(_lock_free(be, sid))
        s = be._session(sid)
        worker_read = threading.Event()
        real_ensure = be._ensure_norm

        def ensure(sess):
            out = real_ensure(sess)
            if sess is s and threading.current_thread() is getattr(sess, "worker", None):
                worker_read.set()                        # the worker holds its normalizer for the turn from here
            return out
        be._ensure_norm = ensure
        clearer = []

        class Handover:
            """s.mode_lock's stand-in: every take and release passes through; the CLEAR's release returns only
            once the worker queued behind it has read its normalizer."""
            def __init__(self, real):
                self._real = real

            def acquire(self, blocking=True, timeout=-1):
                return self._real.acquire(blocking, timeout)

            def release(self):
                self._real.release()
                if clearer and threading.current_thread() is clearer[0]:
                    worker_read.wait(5)

            def __enter__(self):
                self._real.acquire()
                return self

            def __exit__(self, *exc):
                self._real.release()
                return False
        with s.lock:
            s.mode_lock = Handover(s.mode_lock)
        out = []
        th = threading.Thread(target=lambda: out.append(be.clear(sid)), daemon=True)
        clearer.append(th)
        th.start()
        self.assertTrue(fake.entered.wait(5), "thread/start is in flight")
        self.assertIs(be.clearing(sid), True)
        self.assertFalse(be.busy(sid), "the kernel's gate reads not busy through the bracket: the send is handed over")
        self.assertTrue(be.send(sid, "typed during the bracket"))
        fake.block.set()
        th.join(10)
        self.assertEqual(out, [""])
        self.assertTrue(worker_read.is_set(), "the worker read its normalizer on the release")
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)), "the typed prompt ran")
        self.assertEqual(fake.called("turn_start")[-1][1], "T-2", "on the fresh thread")
        new_file = Path(tmp) / "codex" / "projects" / cb._enc_cwd("/TESTDIR") / "T-2.jsonl"
        first = json.loads(new_file.read_text().splitlines()[0])
        self.assertIsNone(first.get("parentUuid"),
                          "the fresh conversation's first record is a ROOT, not a child of the old leaf: %r" % first)
        self.assertEqual(first["sessionId"], "T-2", "and it carries the fresh thread's id, not the old one")

    def test_a_raise_after_the_swap_leaves_the_clear_done_and_kicks_the_queue(self):
        # Everything after the swap is bookkeeping on a clear that HAPPENED (review find, 2026-09-19): the live
        # chip, its durable twin on disk, the Codex-side name. Unguarded, the twin's write raising at ENOSPC
        # escaped a verb whose contract promises a string — the route logged it and said nothing, the drain's
        # per-sid except dropped the sid's whole queue, and the kick a queue parked on the old thread's
        # rejection waits for never came: it sat un-run on a thread that no longer existed.
        class InvalidParamsError(RuntimeError):
            def __init__(self, message):
                super().__init__(message)
                self.code = -32602

        class Rejecting(FakeClient):
            def turn_start(self, tid, input_items, params=None):
                if tid == "T-1":
                    self._rec("turn_start", tid, input_items, params, None)
                    raise InvalidParamsError("model is not available")
                return super().turn_start(tid, input_items, params)

        fake = Rejecting()
        logs = []
        tmp = tempfile.mkdtemp()
        be = cb.CodexBackend(tmp, client_factory=lambda: fake, log=logs.append)
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, "keep this durable"))
        self.assertTrue(until(lambda: be.launch_error(sid) is not None))
        self.assertTrue(_lock_free(be, sid))
        with mock.patch.object(cb, "_append_cmd_gesture", side_effect=OSError(28, "No space left on device")):
            self.assertEqual(be.clear(sid), "", "the clear happened: the answer says so whatever the tail did")
        self.assertEqual(self._row(be, sid)["tid"], "T-2", "the swap is durable")
        self.assertIs(be.clearing(sid), False)
        self.assertIn("/clear", [a.get("command") for a in be.live_atoms(sid)],
                      "the live chip was appended before the twin's write failed (beside the queued send's echo)")
        rows = (Path(tmp) / "states" / (sid + ".jsonl"))
        self.assertFalse(rows.exists() and "cmdGesture" in rows.read_text(), "the twin did not land")
        self.assertTrue(any("No space left" in m for m in logs), "the raise is logged, not swallowed: %r" % logs)
        self.assertTrue(until(lambda: not be.pending_queued(sid) and not be.busy(sid)),
                        "the queue parked on the old thread's rejection was kicked into the fresh one")
        last = fake.called("turn_start")[-1]
        self.assertEqual(last[1], "T-2")
        self.assertEqual([i["text"] for i in last[2]], ["keep this durable"])

    def test_clear_leaves_a_command_chip_that_the_next_human_record_retires(self):
        be, fake, tmp, sid = self._turned()
        self.assertEqual(be.clear(sid), "")
        atoms = be.live_atoms(sid)
        self.assertEqual(len(atoms), 1)
        a = atoms[0]
        self.assertEqual((a["_echo_text"], a["command"]), ("/clear", "/clear"))
        self.assertTrue(a["uuid"].startswith("cmd:"), "the SDK's acknowledging-chip id form, not a kernel echo id")
        self.assertEqual(a["fsid"], "T-2", "the chip belongs to the fresh conversation")
        rows = [json.loads(l) for l in (Path(tmp) / "states" / (sid + ".jsonl")).read_text().splitlines()]
        self.assertIn({"t": a["t"], "cmdGesture": "/clear"}, rows,
                      "the durable twin: it renders in the fresh conversation until the boundary tick, then closes the "
                      "cleared conversation's episode")
        be.prune_live(sid, set(), {}, human_floor=a["t"])
        self.assertEqual(len(be.live_atoms(sid)), 1, "a human record in the chip's own second keeps it")
        be.prune_live(sid, set(), {}, human_floor=a["t"] + 1)
        self.assertEqual(be.live_atoms(sid), [], "the next human record retires the chip")
        s = be._session(sid)
        with s.lock:
            s.echoes.append({"text": "plain", "t": a["t"], "uuid": "echo-22222222"})
        be.prune_live(sid, set(), {}, human_floor=a["t"] + 100)
        self.assertEqual(len(be.live_atoms(sid)), 1, "no floor retires a PLAIN echo (the existing rule)")

    def test_a_queue_parked_on_a_rejection_rides_into_the_fresh_thread(self):
        class InvalidParamsError(RuntimeError):
            def __init__(self, message):
                super().__init__(message)
                self.code = -32602

        class Rejecting(FakeClient):
            def turn_start(self, tid, input_items, params=None):
                if tid == "T-1":
                    self._rec("turn_start", tid, input_items, params, None)
                    raise InvalidParamsError("model is not available")
                return super().turn_start(tid, input_items, params)

        fake = Rejecting()
        be, _, _ = build(factory=lambda: fake)
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, "keep this durable"))
        self.assertTrue(until(lambda: be.launch_error(sid) is not None))
        self.assertFalse(be.busy(sid), "parked on the rejection: not busy")
        self.assertTrue(_lock_free(be, sid))
        self.assertEqual(be.clear(sid), "")
        self.assertTrue(until(lambda: not be.pending_queued(sid) and not be.busy(sid)))
        last = fake.called("turn_start")[-1]
        self.assertEqual(last[1], "T-2")
        self.assertEqual([i["text"] for i in last[2]], ["keep this durable"], "the durable queue rode the swap")
        self.assertIsNone(be.launch_error(sid), "the fresh thread starts clean")

    def test_a_clear_on_the_turn_end_poke_finds_the_lock_free(self):
        # The turn-end poke is the kernel's cue to drain parked ops (the drain then calls clear). It used to
        # fire from inside the worker's turn lock, so a clear parked mid-turn met "busy" on the very poke
        # that announced the turn's end and waited for the pusher's clock instead. The poke now follows the
        # lock's release: the event and the retry are the same moment.
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        _hold_turn_open(fake)
        answers = []
        real = be.poke

        def poke():
            if not be.busy(sid) and not answers:
                answers.append(be.clear(sid))
            real()
        be.poke = poke
        self.assertTrue(be.send(sid, "long"))
        self.assertTrue(until(lambda: be.live_sessions()[sid]["state"] == "working"), "the turn is open")
        self.assertTrue(be.interrupt(sid))
        self.assertTrue(until(lambda: answers))
        self.assertEqual(answers, [""], "the clear pressed on the turn-end poke runs, never 'busy'")
        self.assertEqual(fake.called("thread_start")[-1][1]["sessionStartSource"], "clear")
        self.assertEqual(self._row(be, sid)["tid"], "T-2")

    def test_clear_on_a_dead_or_unknown_session_refuses_in_words(self):
        be, fake, _, sid = self._turned()
        self.assertTrue(be.kill(sid))
        why = be.clear(sid)
        self.assertIn("ended", why)
        self.assertNotIn("backend", why)
        self.assertEqual(len(fake.called("thread_start")), 1)
        why = be.clear("11111111-2222-4333-8444-000000000000")
        self.assertTrue(why and why != "busy", "an unknown sid gets the contract's refusal, never a raise")

    # ── the fresh thread across a kernel restart ─────────────────────────────────────────────────

    def _restarted(self, tmp, client):
        be2 = cb.CodexBackend(tmp, client_factory=lambda: client)
        return be2

    class _NoRolloutError(RuntimeError):
        """The pinned SDK's InvalidRequestError shape for `-32600 no rollout found for thread id …`, which the
        app-server answers a thread/resume of a thread with no turn yet (live probe, 2026-09-19)."""
        def __init__(self, message):
            super().__init__(message)
            self.code = -32600
    _NoRolloutError.__name__ = "InvalidRequestError"

    def test_a_restart_before_the_first_turn_recreates_the_fresh_thread_instead_of_parking_the_resume(self):
        outer = self

        class Fresh(FakeClient):
            """A new app-server after a kernel restart: it has never seen T-2 and no rollout exists for a
            thread that ran no turn, so its resume fails; its own thread ids must not collide with the
            files the first server's threads left."""
            def thread_resume(self, tid, params=None):
                self._rec("thread_resume", tid, params)
                raise outer._NoRolloutError("JSON-RPC error -32600: Invalid request: no rollout found for thread id %s" % tid)

            def thread_start(self, params=None):
                self._rec("thread_start", params)
                return SimpleNamespace(thread=SimpleNamespace(id="R-%d" % len(self.called("thread_start"))),
                                       model="gpt-5-test")

        be, fake, tmp, sid = self._turned()
        self.assertEqual(be.clear(sid), "")
        self.assertEqual(self._row(be, sid)["tid"], "T-2")
        for _, sess in be._session_items():                  # the old kernel's worker goes
            with sess.lock:
                sess.dead = True
            sess.kick.set()
        fake.close()
        logs = []
        fresh = Fresh()
        be2 = cb.CodexBackend(tmp, client_factory=lambda: fresh, log=logs.append)
        self.assertEqual(be2._session(sid).tid, "T-2", "the restart reads the fresh tid")
        self.assertTrue(be2.send(sid, "first prompt after the restart"))
        self.assertTrue(until(lambda: not be2.busy(sid) and not be2.pending_queued(sid)))
        self.assertEqual([c[1] for c in fresh.called("thread_resume")], ["T-2"], "one resume, refused by the server")
        starts = fresh.called("thread_start")
        self.assertEqual(len(starts), 1, "ONE re-create, no loop")
        self.assertEqual(starts[0][1]["cwd"], "/TESTDIR")
        self.assertEqual(starts[0][1]["model"], "gpt-5-picked", "the pick outlives the re-create")
        self.assertEqual(starts[0][1]["approvalPolicy"], "on-request", "the row's mode rides")
        row = self._row(be2, sid)
        self.assertEqual(row["tid"], "R-1", "the row names the re-created thread")
        self.assertIsNone(row["launchError"])
        self.assertEqual(fresh.called("turn_start")[-1][1], "R-1", "the prompt ran on it")
        enc = cb._enc_cwd("/TESTDIR")
        self.assertFalse((Path(tmp) / "codex" / "projects" / enc / "T-2.jsonl").exists(),
                         "the empty file of the thread that never ran leaves with it")
        new_file = Path(tmp) / "codex" / "projects" / enc / "R-1.jsonl"
        first = json.loads(new_file.read_text().splitlines()[0])
        self.assertIsNone(first.get("parentUuid"), "still a ROOT head: the boundary lands on this prompt")
        self.assertTrue(any("no rollout" in m and "T-2" in m for m in logs), "loudly logged: %r" % logs)

    def test_a_no_rollout_answer_for_a_thread_that_did_run_stays_a_parked_rejection(self):
        # The re-create is keyed on BOTH facts: the server's exact refusal AND romp's own record that no turn
        # ever ran on the thread (its materialized file is empty). A refusal for a thread whose file holds
        # records is a real inconsistency (the rollout went missing server-side) and parks loudly as before,
        # never re-creates over a conversation romp has records of.
        outer = self

        class Fresh(FakeClient):
            def thread_resume(self, tid, params=None):
                self._rec("thread_resume", tid, params)
                raise outer._NoRolloutError("JSON-RPC error -32600: Invalid request: no rollout found for thread id %s" % tid)

        be, fake, tmp, sid = self._turned()      # T-1 ran a turn: its file has records
        for _, sess in be._session_items():
            with sess.lock:
                sess.dead = True
            sess.kick.set()
        fake.close()
        fresh = Fresh()
        be2 = cb.CodexBackend(tmp, client_factory=lambda: fresh)
        self.assertTrue(be2.send(sid, "after the restart"))
        self.assertTrue(until(lambda: be2.launch_error(sid) is not None))
        self.assertIn("no rollout found", be2.launch_error(sid)["text"])
        self.assertEqual(fresh.called("thread_start"), [], "no re-create over a conversation with records")
        self.assertEqual(self._row(be2, sid)["tid"], "T-1")
        self.assertEqual(be2.pending_queued(sid), ["after the restart"], "the send stays, parked")


def _status(fake, tid, kind):
    """One thread/status/changed onto the GLOBAL queue, in the shape the pinned client dumps it (live probe 2026-09-19:
    {"status": {"type": "active", "activeFlags": []}}, then {"type": "idle"})."""
    status = {"type": kind}
    if kind == "active":
        status["activeFlags"] = []
    fake.push_global("thread/status/changed", {"threadId": tid, "status": status})


def _records(tmp, cwd="/TESTDIR", tid="T-1"):
    path = Path(tmp) / "codex" / "projects" / cb._enc_cwd(cwd) / ("%s.jsonl" % tid)
    return [json.loads(l) for l in path.read_text().splitlines() if l.strip()]


def _boundaries(recs):
    return [r for r in recs if r.get("type") == "system" and r.get("subtype") == "compact_boundary"]


class NativeCompact(unittest.TestCase):
    """CodexBackend.compact (2026-09-19): Codex's own compaction of the conversation in place. What the live probe of
    runtime 0.153.3 through the pinned client showed, and these tests replay: thread/compact/start is acked at once
    ({}: queued, nothing more), the compaction then runs as ITS OWN server turn whose notifications the pinned router
    parks under an unregistered turn id and discards, thread/compacted never arrives, a turn/start meanwhile is refused
    with "ActiveTurnNotSteerable { turn_kind: Compact }" (which landed BEFORE the compaction's own active status), and
    the only evidence on the global queue is the thread's status: active, then idle. So the bracket is latched before
    the request and ended by the first idle AFTER an active, which is also when the backend writes the compact_boundary
    record itself through the normalizer's thread/compacted writer; the worker reads the Compact refusal as the
    bracket standing (no launch_error, no backoff), latching only while the bracket-end counter is unchanged since its
    request went out; busy() reads True under the bracket, so the kernel parks behind it as behind an open turn."""

    def _turned(self, **kw):
        be, fake, tmp = build(**kw)                      # kw: log= (the death test's recorder, 2026-09-21)
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, "first synthetic turn"))
        self.assertTrue(_lock_free(be, sid))
        return be, fake, tmp, sid

    def _active_seen(self, be, sid):
        s = be._session(sid)
        with s.lock:
            return s.compacting and s.compact_active_seen

    def test_compact_latches_a_bracket_that_the_threads_idle_status_ends(self):
        be, fake, tmp, sid = self._turned()
        leaf = _records(tmp)[-1]["uuid"]
        self.assertEqual(be.compact(sid), "")
        self.assertEqual(fake.called("thread_compact"), [("thread_compact", "T-1")])
        self.assertIs(be.compacting(sid), True, "latched before the request returns, published at once")
        self.assertIs(be.busy(sid), True, "a compaction is a turn in flight on the server")
        self.assertEqual(be.live_sessions()[sid]["state"], "compacting")
        _status(fake, "T-1", "idle")            # STALE: the previous turn's tail, drained late from the global queue
        self.assertFalse(until(lambda: not be.compacting(sid), timeout=0.3),
                         "an idle with no active seen is the previous turn's tail: ignored")
        self.assertEqual(_boundaries(_records(tmp)), [])
        _status(fake, "T-1", "active")
        self.assertTrue(until(lambda: self._active_seen(be, sid)))
        self.assertIs(be.compacting(sid), True, "active: the compaction turn is running")
        _status(fake, "T-1", "idle")
        self.assertTrue(until(lambda: be.compacting(sid) is False), "the idle AFTER the active is the deciding event")
        self.assertIs(be.busy(sid), False)
        self.assertEqual(be.live_sessions()[sid]["state"], "waiting")
        recs = _records(tmp)
        cbs = _boundaries(recs)
        self.assertEqual(len(cbs), 1, "exactly one boundary")
        last = recs[-1]
        self.assertEqual((last["type"], last["subtype"]), ("system", "compact_boundary"))
        self.assertIsNone(last["parentUuid"])
        self.assertEqual(last["logicalParentUuid"], leaf, "the stitch points at the pre-compaction leaf")
        self.assertEqual(last["compactMetadata"], {"trigger": "manual"}, "a compaction romp asked for")
        self.assertEqual(last["sessionId"], "T-1")
        self.assertIsNone(be.launch_error(sid))

    def test_sends_park_on_the_bracket_and_run_when_it_ends(self):
        be, fake, tmp, sid = self._turned()
        n0 = len(fake.called("turn_start"))
        self.assertEqual(be.compact(sid), "")
        _status(fake, "T-1", "active")
        self.assertTrue(until(lambda: self._active_seen(be, sid)))
        self.assertTrue(be.send(sid, "typed while compacting"))
        self.assertEqual(be.pending_queued(sid), ["typed while compacting"])
        time.sleep(0.6)                          # past the old 0.25 s retry: a worker that backed off would have tried by now
        self.assertEqual(len(fake.called("turn_start")), n0,
                         "no turn/start into the compaction: the worker waits for the bracket's end, untimed")
        self.assertIsNone(be.launch_error(sid), "waiting is not a failure")
        self.assertIs(be.compacting(sid), True)
        _status(fake, "T-1", "idle")
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)), "the bracket's end kicks the worker")
        last = fake.called("turn_start")[-1]
        self.assertEqual((last[1], [i["text"] for i in last[2]]), ("T-1", ["typed while compacting"]))
        recs = _records(tmp)
        cbs = _boundaries(recs)
        self.assertEqual(len(cbs), 1)
        after = recs[recs.index(cbs[0]) + 1:]
        self.assertTrue(any(r.get("type") == "user" for r in after), "the parked send ran AFTER the boundary")
        self.assertIs(be.compacting(sid), False)

    def test_the_compact_refusal_reads_as_a_standing_compaction_not_a_failure(self):
        # a compaction romp did not start (Codex's own, or one whose bracket a kernel restart lost): the server's
        # refusal of turn/start is the evidence, and it is a STATE, never a launch_error and never a backoff into it
        be, fake, tmp, sid = self._turned()
        fake.compacting = True
        self.assertTrue(be.send(sid, "into a foreign compaction"))
        self.assertTrue(until(lambda: len(fake.called("turn_start")) == 2), "one attempt: the server answers")
        self.assertTrue(until(lambda: be.compacting(sid) is True), "the refusal latches the bracket")
        self.assertIsNone(be.launch_error(sid), "a state, not a failure")
        self.assertEqual(be.pending_queued(sid), ["into a foreign compaction"], "the prefix is untouched: no ACK happened")
        self.assertEqual(be.live_sessions()[sid]["state"], "compacting")
        self.assertIs(be.busy(sid), True)
        time.sleep(0.6)
        self.assertEqual(len(fake.called("turn_start")), 2, "no second attempt: no backoff churn into the compaction")
        fake.compacting = False
        _status(fake, "T-1", "idle")            # the refusal itself counted as the active: this idle ends it
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))
        self.assertEqual(fake.called("turn_start")[-1][1], "T-1")
        self.assertEqual(len(_boundaries(_records(tmp))), 1, "the compaction the server named gets its divider")
        self.assertIsNone(be.launch_error(sid))

    def test_a_stale_refusal_does_not_relatch_a_bracket_that_already_ended(self):
        # the reorder the live probe showed, made deterministic and inverted: the refusal reaches the worker AFTER the
        # compaction's statuses reached the pump and ended the bracket. The bracket-end counter says the compaction the
        # server named has been seen to end, so the worker retries at once instead of re-latching a bracket nothing
        # would ever end.
        be, fake, tmp, sid = self._turned()
        self.assertEqual(be.compact(sid), "")
        fake.compacting = True

        def hook():
            _status(fake, "T-1", "active")
            _status(fake, "T-1", "idle")
            until(lambda: be.compacting(sid) is False)
            fake.compacting = False              # over on the server too: the retry lands
        fake.refusal_hook = hook
        self.assertTrue(be.send(sid, "after the reorder"))
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))
        starts = fake.called("turn_start")
        self.assertEqual([c[4] for c in starts[1:]], [None, "t-2"], "one refused attempt, then the retry, at once")
        self.assertIs(be.compacting(sid), False, "the stale refusal re-latched nothing")
        self.assertIsNone(be.launch_error(sid))
        self.assertEqual(len(_boundaries(_records(tmp))), 1)

    def test_a_raising_compact_request_unlatches_and_answers_in_words(self):
        class Raising(FakeClient):
            def thread_compact(self, tid):
                self._rec("thread_compact", tid)
                raise RuntimeError("synthetic compact failure")
        fake = Raising()
        be, _, tmp = build(factory=lambda: fake)
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, "first synthetic turn"))
        self.assertTrue(_lock_free(be, sid))
        why = be.compact(sid)
        self.assertTrue(why.startswith("Couldn't compact this conversation"), why)
        self.assertIn("synthetic compact failure", why)
        self.assertIs(be.compacting(sid), False)
        self.assertIs(be.busy(sid), False)
        self.assertEqual(be.live_sessions()[sid]["state"], "waiting")
        self.assertEqual(_boundaries(_records(tmp)), [])
        self.assertTrue(be.send(sid, "after it"))
        self.assertTrue(until(lambda: not be.busy(sid)), "the worker is not stuck behind a bracket")

    def test_compact_answers_busy_under_an_open_turn_a_queued_send_or_a_standing_compaction(self):
        be, fake, _ = build()
        sid = be.spawn("web", "/TESTDIR")
        _hold_turn_open(fake)
        self.assertTrue(be.send(sid, "long"))
        self.assertTrue(until(lambda: be.live_sessions()[sid]["state"] == "working"), "the turn is open")
        self.assertEqual(be.compact(sid), "busy")
        self.assertEqual(fake.called("thread_compact"), [], "no request under an open turn")
        self.assertIs(be.compacting(sid), False)
        self.assertTrue(be.interrupt(sid))
        self.assertTrue(_lock_free(be, sid))
        # the belt clear() has: a send queued but whose worker has not yet taken the lock — on a session with no
        # live worker yet (a fresh spawn), so the stand-in is the only worker the kick could reach
        sid2 = be.spawn("api", "/TESTDIR-queued")
        s = be._session(sid2)
        stop = threading.Event()
        stand_in = threading.Thread(target=stop.wait, daemon=True)
        stand_in.start()
        with s.lock:
            s.worker = stand_in
        try:
            self.assertTrue(be.send(sid2, "typed before the compact"))
            self.assertTrue(be.busy(sid2))
            self.assertEqual(be.compact(sid2), "busy")
            self.assertEqual(fake.called("thread_compact"), [])
        finally:
            stop.set()
            stand_in.join(5)
            with s.lock:
                s.worker = None
        self.assertTrue(be.wake(sid2))
        self.assertTrue(_lock_free(be, sid2))
        self.assertEqual(fake.called("turn_start")[-1][1], "T-2", "the queued send ran on its own thread")
        self.assertEqual(be.compact(sid2), "")
        self.assertEqual(be.compact(sid2), "busy", "one compaction at a time: the kernel parks a second press")
        self.assertEqual(fake.called("thread_compact"), [("thread_compact", "T-2")])

    def test_the_clients_death_ends_the_bracket_loudly(self):
        logs = []
        be, fake, tmp, sid = self._turned(log=logs.append)
        self.assertEqual(be.compact(sid), "")
        _status(fake, "T-1", "active")
        self.assertTrue(until(lambda: self._active_seen(be, sid)))
        n = len(logs)
        fake.close()                              # the pump's read raises: the app-server is gone
        self.assertTrue(until(lambda: be.compacting(sid) is False))
        err = be.launch_error(sid)
        self.assertIsNotNone(err)
        self.assertIn("app-server", err["text"])
        self.assertIn("compacting", err["text"])
        self.assertIs(err.get("noRetry"), True, "a bracket's end notice: nothing retries a compaction (the card drops its Retry)")
        self.assertEqual(_boundaries(_records(tmp)), [], "no divider for a compaction whose end was never seen")
        self.assertEqual(be.live_sessions()[sid]["state"], "waiting")
        self.assertIs(be.busy(sid), False)
        # the log names the session, in the systemError end's shape: after the app-server died mid-compaction the
        # backend logged only "global pump stopped" and "client unavailable" (review find, 2026-09-21)
        self.assertTrue(until(lambda: any(l.startswith("compaction of web ended") for l in logs[n:])), logs[n:])
        ended = [l for l in logs[n:] if l.startswith("compaction of web ended")]
        self.assertEqual(len(ended), 1, ended)
        self.assertEqual(ended[0], "compaction of web ended: %s" % err["text"])

    def test_a_failed_compaction_ends_the_bracket_loudly_with_no_divider(self):
        # The failed compaction's shape as the live leg of 2026-09-19 recorded it (a model the account cannot use,
        # set on the thread at thread/resume): the ack, the active status, then "systemError" for the thread and NO
        # idle — the compaction turn's error notification and its failed turn/completed carry the turn id and never
        # leave the pinned router, so the status is the whole signal. The bracket ends loudly, worded as Codex not
        # having compacted, with no divider (the idle-after-active writer never runs); the thread stays usable.
        be, fake, tmp, sid = self._turned()
        self.assertEqual(be.compact(sid), "")
        _status(fake, "T-1", "active")
        self.assertTrue(until(lambda: self._active_seen(be, sid)))
        _status(fake, "T-1", "systemError")
        self.assertTrue(until(lambda: be.compacting(sid) is False))
        err = be.launch_error(sid)
        self.assertIn("systemError", err["text"])
        self.assertIn("could not compact", err["text"])
        self.assertNotIn("backend", err["text"])
        self.assertIs(err.get("noRetry"), True, "a bracket's end notice: nothing retries a compaction (the card drops its Retry)")
        self.assertEqual(_boundaries(_records(tmp)), [], "no divider for a compaction that failed")
        self.assertIs(be.busy(sid), False)
        self.assertEqual(be.live_sessions()[sid]["state"], "waiting")
        rows = json.loads(be._reg_path().read_text())
        self.assertIn("systemError", rows[sid]["launchError"]["text"], "the red card survives a restart, as every launch error does")
        time.sleep(0.2)
        self.assertEqual(_boundaries(_records(tmp)), [], "no idle follows a failed compaction; none is needed")
        self.assertTrue(be.send(sid, "after it"))
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)), "the thread stays usable")
        self.assertIsNone(be.launch_error(sid), "the next accepted turn clears it")
        self.assertEqual(_boundaries(_records(tmp)), [])

    def test_a_not_loaded_status_ends_the_bracket_as_the_thread_stopping(self):
        # notLoaded also follows romp's own thread/archive (live probe): the end is loud, worded as the thread
        # having stopped being available, with no divider
        be, fake, tmp, sid = self._turned()
        self.assertEqual(be.compact(sid), "")
        _status(fake, "T-1", "active")
        _status(fake, "T-1", "notLoaded")
        self.assertTrue(until(lambda: be.compacting(sid) is False))
        err = be.launch_error(sid)
        self.assertIn("notLoaded", err["text"])
        self.assertIn("stopped being available", err["text"])
        self.assertNotIn("backend", err["text"])
        self.assertIs(err.get("noRetry"), True, "a bracket's end notice: nothing retries a compaction (the card drops its Retry)")
        self.assertEqual(_boundaries(_records(tmp)), [], "no divider: the outcome is unknown")
        self.assertIs(be.busy(sid), False)

    def test_compact_on_a_restored_row_resumes_the_thread_first_and_seeds_the_leaf_from_the_file(self):
        # a kernel restart: the row is read from the registry, the thread is not loaded on the new app-server and no
        # normalizer exists yet (the worker builds it on first need). compact() takes the worker's own precondition
        # (thread/resume first) and builds the normalizer BEFORE latching, so the boundary writer never meets None
        # and the boundary chains to the true leaf the file holds.
        be, fake, tmp, sid = self._turned()
        leaf = _records(tmp)[-1]["uuid"]
        for _, sess in be._session_items():
            with sess.lock:
                sess.dead = True
            sess.kick.set()
        fake.close()
        fresh = FakeClient()
        be2 = cb.CodexBackend(tmp, client_factory=lambda: fresh)
        s2 = be2._session(sid)
        self.assertIsNone(s2.norm, "no normalizer before a turn in this process")
        self.assertFalse(s2.loaded, "not loaded on the new app-server")
        self.assertEqual(be2.compact(sid), "")
        names = [c[0] for c in fresh.calls]
        self.assertIn("thread_resume", names)
        self.assertIn("thread_compact", names)
        self.assertLess(names.index("thread_resume"), names.index("thread_compact"),
                        "the thread is loaded on this app-server before it is compacted")
        self.assertEqual(fresh.called("thread_resume")[0][1], "T-1")
        self.assertEqual(fresh.called("thread_compact"), [("thread_compact", "T-1")])
        self.assertIsNotNone(s2.norm, "built before the latch, outside norm_lock")
        _status(fresh, "T-1", "active")
        _status(fresh, "T-1", "idle")
        self.assertTrue(until(lambda: be2.compacting(sid) is False))
        cbs = _boundaries(_records(tmp))
        self.assertEqual(len(cbs), 1)
        self.assertEqual(cbs[0]["logicalParentUuid"], leaf, "the leaf the file holds, seeded by the normalizer built before the latch")
        self.assertTrue(be2.send(sid, "after the restart"))
        self.assertTrue(until(lambda: not be2.busy(sid) and not be2.pending_queued(sid)))
        self.assertEqual(len(fresh.called("thread_resume")), 1, "loaded stands: no second resume")

    def test_compact_refuses_in_words_where_there_is_nothing_to_compact(self):
        # no client, a pending- placeholder (no thread yet), a thread with no records (a fresh spawn or a fresh
        # /clear), an ended session, an unknown sid: words, never "" or "busy", and never a request
        def unavailable():
            raise RuntimeError("synthetic unavailable client")
        be, _, tmp = build(factory=unavailable)
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be._session(sid).tid.startswith("pending-"))
        why = be.compact(sid)
        self.assertIn("synthetic unavailable client", why, "no client: its recorded failure, framed as the app-server's")
        fake = FakeClient()
        restored = cb.CodexBackend(tmp, client_factory=lambda: fake)
        why = restored.compact(sid)
        self.assertIn("no conversation to compact yet", why)
        self.assertEqual((fake.called("thread_start"), fake.called("thread_resume"), fake.called("thread_compact")), ([], [], []),
                         "a placeholder: no thread minted, nothing resumed or compacted")
        self.assertIs(restored.compacting(sid), False)
        be3, fake3, _ = build()
        sid3 = be3.spawn("api", "/TESTDIR-empty")
        why = be3.compact(sid3)
        self.assertIn("nothing to compact yet", why)
        self.assertEqual(fake3.called("thread_compact"), [], "a conversation with no records: no request")
        self.assertIs(be3.compacting(sid3), False)
        self.assertTrue(be3.kill(sid3))
        self.assertIn("ended", be3.compact(sid3))
        why = be3.compact("11111111-2222-4333-8444-000000000000")
        self.assertTrue(why and why != "busy", "an unknown sid gets the contract's refusal, never a raise")
        self.assertNotIn("backend", why)

    def test_kill_under_the_bracket_ends_it(self):
        be, fake, tmp, sid = self._turned()
        self.assertEqual(be.compact(sid), "")
        self.assertTrue(be.kill(sid))
        s = be._session(sid)
        with s.lock:
            self.assertFalse(s.compacting)
            self.assertEqual(s.compact_ends, 1, "kill is an end of the bracket: the counter advances")
        self.assertIsNone(be.compacting(sid), "ended: no signal")
        self.assertIsNone(be.compact_end(sid), "a dead row publishes no record, as it publishes no bracket")
        self.assertTrue(be.resume("web", sid))
        rec = be.compact_end(sid)
        self.assertEqual((rec["ends"], rec["kind"]), (1, "loud"), "revived, the row carries the kill as a loud end")
        self.assertIn("ended while it was compacting", rec["text"])
        self.assertIn("no outcome", rec["text"])
        n0 = s.compact_idles
        _status(fake, "T-1", "active")
        _status(fake, "T-1", "idle")
        self.assertTrue(until(lambda: s.compact_idles > n0), "the pump has read the idle (a wait on the event, not a sleep)")
        self.assertEqual(_boundaries(_records(tmp)), [], "the compaction finishes server-side; romp writes nothing for a session it ended")

    def test_an_accepted_turn_ends_a_bracket_the_server_never_took_up(self):
        # compact() latched and the server acked, but no active status ever came (a compaction the server dropped, or
        # one that found nothing to do): a queued send's turn/start is ATTEMPTED (the server is the authority from the
        # ack on) and ACCEPTED, which is the exact event that no compaction is active. No divider, one log line; a late
        # active/idle with no bracket standing writes nothing.
        logs = []
        tmp = tempfile.mkdtemp()
        fake = FakeClient()
        be = cb.CodexBackend(tmp, client_factory=lambda: fake, log=logs.append)
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, "first synthetic turn"))
        self.assertTrue(_lock_free(be, sid))
        self.assertEqual(be.compact(sid), "")
        self.assertTrue(be.send(sid, "probe"))
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))
        self.assertIs(be.compacting(sid), False, "the accepted turn ended the bracket")
        self.assertEqual(fake.called("turn_start")[-1][1], "T-1")
        self.assertEqual(_boundaries(_records(tmp)), [])
        self.assertTrue(any("started nothing" in m for m in logs), logs)
        s = be._session(sid)
        n0 = s.compact_idles
        _status(fake, "T-1", "active")
        _status(fake, "T-1", "idle")
        self.assertTrue(until(lambda: s.compact_idles > n0), "the pump has read the idle (a wait on the event, not a sleep)")
        self.assertEqual(_boundaries(_records(tmp)), [], "a late active/idle with no bracket standing writes nothing")
        self.assertIs(be.compacting(sid), False)

    def test_a_thread_compacted_notification_ends_the_bracket_and_the_boundary_is_written_once(self):
        # a future runtime AND client that deliver thread/compacted globally for a standalone compaction (runtime
        # 0.153.3 never sends it, and the pinned client's router parks a turn-stamped one under its unregistered turn
        # and discards it, so push_global here takes a path the pinned router does not; review find, 2026-09-19): the
        # pump's arm writes the record (marked manual while romp's bracket stands) and the bracket ends there; the
        # idle that follows finds no bracket and writes nothing
        be, fake, tmp, sid = self._turned()
        self.assertEqual(be.compact(sid), "")
        _status(fake, "T-1", "active")
        fake.push_global("thread/compacted", {"threadId": "T-1", "turnId": "t-9"})
        self.assertTrue(until(lambda: be.compacting(sid) is False))
        self.assertEqual(len(_boundaries(_records(tmp))), 1)
        s = be._session(sid)
        n0 = s.compact_idles
        _status(fake, "T-1", "idle")
        self.assertTrue(until(lambda: s.compact_idles > n0), "the pump has read the idle (a wait on the event, not a sleep)")
        cbs = _boundaries(_records(tmp))
        self.assertEqual(len(cbs), 1, "written once")
        self.assertEqual(cbs[0]["compactMetadata"], {"trigger": "manual"}, "the compaction romp asked for")
        self.assertIs(be.busy(sid), False)

    def test_clear_answers_busy_under_a_standing_compaction(self):
        # clear()'s own idle test must read the bracket too (review find, 2026-09-19): a clear that slips past the
        # kernel's gate (two handlers, one gate read each, no atomicity with the handover by design) would otherwise
        # mint a fresh thread and swap the tid while the compaction runs, and the pump matches the compaction's
        # active and idle to a session by tid — after the swap they match nothing, so the bracket would stand until
        # a kill. "busy" is the kernel's word to park on: the drain runs the clear after the bracket ends.
        be, fake, tmp, sid = self._turned()
        self.assertEqual(be.compact(sid), "")
        self.assertEqual(be.clear(sid), "busy")
        self.assertEqual(len(fake.called("thread_start")), 1, "no fresh thread: the spawn's is the only thread/start")
        self.assertEqual(be._session(sid).tid, "T-1", "the tid did not swap under the bracket")
        self.assertIs(be.clearing(sid), False)
        _status(fake, "T-1", "active")
        _status(fake, "T-1", "idle")
        self.assertTrue(until(lambda: be.compacting(sid) is False), "the idle after the active still ends the bracket")
        self.assertEqual(len(_boundaries(_records(tmp))), 1, "and the boundary is written")
        self.assertEqual(be.clear(sid), "", "the clear runs once the bracket is down")
        self.assertEqual(len(fake.called("thread_start")), 2)

    def test_a_refusal_whose_compaction_already_ended_with_no_bracket_standing_stands_down(self):
        # The refusal path for a compaction romp did NOT start (another client's request, or Codex's own between
        # turns): no bracket stands, so the compaction's active and idle meet no bracket and the bracket-end counter
        # never advances. If the pump processes that idle BEFORE the worker handles the refusal (the probe's 4 ms
        # ordering, inverted), a latch keyed on the end counter alone re-latches a compaction that is already over,
        # with no further status to end it (review find, 2026-09-19). The staleness key is therefore also the count
        # of idle statuses seen for the thread, bumped whether or not a bracket stands: the idle already seen says
        # the compaction the server named has ended, so the worker retries at once.
        be, fake, tmp, sid = self._turned()
        s = be._session(sid)
        n0 = getattr(s, "compact_idles", 0)
        fake.compacting = True

        def hook():
            _status(fake, "T-1", "active")
            _status(fake, "T-1", "idle")
            until(lambda: getattr(s, "compact_idles", 0) > n0)   # the pump has seen the idle before the refusal lands
            fake.compacting = False                               # over on the server too: the retry lands
        fake.refusal_hook = hook
        n_starts = len(fake.called("turn_start"))
        self.assertTrue(be.send(sid, "into a compaction already over"))
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)),
                        "the send landed: no bracket re-latched on a compaction the pump had already seen end")
        starts = fake.called("turn_start")[n_starts:]
        self.assertEqual([c[4] for c in starts], [None, "t-2"], "one refused attempt, then the retry at once")
        self.assertIs(be.compacting(sid), False)
        self.assertIsNone(be.launch_error(sid))
        self.assertEqual(_boundaries(_records(tmp)), [], "no bracket stood: nothing romp asked for, no divider")

    def test_a_kill_landing_before_the_refusal_is_handled_never_latches_a_dead_row(self):
        # A kill between the refused turn/start request and its handler finds compacting False, ends nothing, and
        # leaves the counters unchanged; the handler must not then latch compacting on the dead row, which resume()
        # would otherwise revive as compacting, busy, refusing compact() and parking every send untimed (review find,
        # 2026-09-19). The kill runs on the worker's own thread here, between the request and the raise.
        be, fake, tmp, sid = self._turned()
        s = be._session(sid)
        fake.compacting = True

        def hook():
            be.kill(sid)
            fake.compacting = False
        fake.refusal_hook = hook
        self.assertTrue(be.send(sid, "typed before the kill"))
        self.assertTrue(until(lambda: len(fake.called("turn_start")) == 2), "the refused attempt went out")
        self.assertTrue(until(lambda: s.worker is None or not s.worker.is_alive()), "the worker exits on the dead row")
        with s.lock:
            self.assertFalse(s.compacting, "no latch on a dead row")
            self.assertFalse(s.compact_active_seen)
        self.assertTrue(be.resume("web", sid))
        self.assertIs(be.compacting(sid), False, "the revived row is not compacting")
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)), "the queued send runs on the revived row")
        self.assertEqual(fake.called("turn_start")[-1][1], "T-1")
        self.assertIsNone(be.launch_error(sid))

    def test_resume_resets_the_compaction_bracket_a_kill_left_on_the_row(self):
        # resume() resets dead, loaded, state and since; the bracket fields must follow (review find, 2026-09-19),
        # since kill ends only a bracket it finds standing and a late latch on the dead row has no other reset.
        be, fake, tmp, sid = self._turned()
        self.assertTrue(be.kill(sid))
        s = be._session(sid)
        with s.lock:
            s.compacting = True
            s.compact_active_seen = True
        self.assertTrue(be.resume("web", sid))
        with s.lock:
            self.assertFalse(s.compacting)
            self.assertFalse(s.compact_active_seen)
        self.assertIs(be.compacting(sid), False)
        self.assertIs(be.busy(sid), False)
        self.assertEqual(be.compact(sid), "", "the revived row compacts: no stale bracket refuses it")
        self.assertEqual(fake.called("thread_compact"), [("thread_compact", "T-1")],
                         "and the empty answer is a compaction the app-server was asked for, not a stale bracket read as one")

    def test_a_refusal_read_after_a_loud_end_stands_down_on_the_end_counter(self):
        # The bracket-end counter half of the refusal's staleness check (review find, 2026-09-21): a bracket compact()
        # latched ends LOUDLY (systemError) while the worker's refused turn/start is in flight, and the pump reads that
        # end before the refusal handler runs. A failed compaction sends no idle, so the idle count alone would call
        # the refusal fresh and re-latch a bracket nothing would ever end, parking every send; the end counter, which
        # the loud end advanced, is what says the compaction the server named is over. Every other stale-refusal case
        # here also pushes an idle, so this one is what keeps that key honest.
        be, fake, tmp, sid = self._turned()
        s = be._session(sid)
        self.assertEqual(be.compact(sid), "")
        fake.compacting = True

        def hook():
            _status(fake, "T-1", "active")
            _status(fake, "T-1", "systemError")
            until(lambda: be.compacting(sid) is False)   # the loud end is read before the refusal lands
            fake.compacting = False                        # over on the server too: the retry lands
        fake.refusal_hook = hook
        n_starts = len(fake.called("turn_start"))
        self.assertTrue(be.send(sid, "into a compaction that failed"))
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)),
                        "the send landed: the refusal re-latched nothing on a compaction the pump had seen end")
        starts = fake.called("turn_start")[n_starts:]
        self.assertEqual([c[4] for c in starts], [None, "t-2"], "one refused attempt, then the retry at once")
        self.assertIs(be.compacting(sid), False)
        self.assertEqual(_boundaries(_records(tmp)), [], "a failed compaction gets no divider")
        with s.lock:
            self.assertEqual((s.compact_ends, s.compact_idles), (1, 0),
                             "the loud end advanced the end counter; no idle was ever seen for the thread")
        self.assertIsNone(be.launch_error(sid), "the accepted turn cleared the failed compaction's notice")

    def test_the_end_record_outlives_the_accepted_turn_that_erases_the_notice(self):
        # The race the post-merge review of `romp compact --wait` named (2026-09-21): a message is parked on the bracket,
        # the compaction fails (systemError), and the loud end's poke drains the parked message, whose accepted turn/start
        # sets launch_error None within milliseconds, before the wait's next poll. The row then reads quiet with no
        # notice, a clean end's shape, and the wait printed done over an uncompacted thread. The bracket-end record
        # (compact_end: the counter every end advances, with the last end's kind, words and stamp) is what the accepted
        # turn does not erase, so the wait judges it instead. Red at the base: the backend has no record.
        be, fake, tmp, sid = self._turned()
        self.assertEqual(be.compact_end(sid), {"ends": 0, "kind": "", "text": "", "at": None},
                         "before any end the record stands empty, never absent: a Codex row always carries one")
        self.assertEqual(be.compact(sid), "")
        _status(fake, "T-1", "active")
        self.assertTrue(until(lambda: self._active_seen(be, sid)))
        self.assertTrue(be.send(sid, "parked behind the compaction"))
        self.assertEqual(be.pending_queued(sid), ["parked behind the compaction"])
        self.assertEqual(be.compact_end(sid)["ends"], 0, "no end yet: the bracket stands")
        _status(fake, "T-1", "systemError")
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)),
                        "the loud end drained the parked message: its turn was accepted")
        self.assertIsNone(be.launch_error(sid), "the accepted turn erased the notice: the row's launchError says nothing")
        self.assertIs(be.compacting(sid), False)
        rec = be.compact_end(sid)
        self.assertEqual((rec["ends"], rec["kind"]), (1, "loud"), "the record says one end, loud")
        self.assertIn("could not compact", rec["text"])
        self.assertIn("systemError", rec["text"])
        self.assertIsInstance(rec["at"], float)
        self.assertEqual(_boundaries(_records(tmp)), [], "no divider: the thread was not compacted")
        self.assertEqual(be.live_sessions()[sid]["state"], "waiting")

    def test_a_clean_end_is_recorded_clean_and_the_record_stands_through_the_parked_turn(self):
        # the same shape with the compaction completing: the record says clean with no words, the parked message's
        # accepted turn leaves it standing, and a later loud end replaces the last end while the count advances
        be, fake, tmp, sid = self._turned()
        self.assertEqual(be.compact(sid), "")
        _status(fake, "T-1", "active")
        self.assertTrue(until(lambda: self._active_seen(be, sid)))
        self.assertTrue(be.send(sid, "parked behind the compaction"))
        _status(fake, "T-1", "idle")
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))
        rec = be.compact_end(sid)
        self.assertEqual((rec["ends"], rec["kind"], rec["text"]), (1, "clean", ""), "a compaction Codex completed")
        self.assertIsInstance(rec["at"], float)
        self.assertEqual(len(_boundaries(_records(tmp))), 1)
        self.assertEqual(be.compact(sid), "")
        _status(fake, "T-1", "active")
        self.assertTrue(until(lambda: self._active_seen(be, sid)))
        _status(fake, "T-1", "notLoaded")
        self.assertTrue(until(lambda: be.compact_end(sid)["ends"] == 2))
        rec2 = be.compact_end(sid)
        self.assertEqual(rec2["kind"], "loud", "the LAST end's kind")
        self.assertIn("notLoaded", rec2["text"])
        self.assertGreaterEqual(rec2["at"], rec["at"])
        self.assertEqual(len(_boundaries(_records(tmp))), 1, "no divider for the loud end")

    def test_every_other_end_is_recorded_with_a_kind_and_the_accepted_turn_end_names_its_face(self):
        # a kind for EVERY end (the post-merge review, 2026-09-21): an end with none would read as neither done nor
        # failed to the wait. The accepted-turn end, on both its faces, the raising request, the client's death and the
        # clean end with no normalizer to write its divider, each asserted on the record.
        # (a) the accepted turn with no active seen (the log says "started nothing"; the record says the end was never
        #     seen, since the compaction may have run with its statuses unread: the two queues have no order)
        be, fake, tmp, sid = self._turned()
        self.assertEqual(be.compact(sid), "")
        self.assertTrue(be.send(sid, "probe"))
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))
        rec = be.compact_end(sid)
        self.assertEqual((rec["ends"], rec["kind"]), (1, "loud"), "no divider was written: the wait must not print done")
        self.assertIn("end was never seen", rec["text"])
        self.assertIn("no divider was written", rec["text"])
        self.assertNotIn("before the compaction started", rec["text"], "an order romp cannot know is not claimed")
        self.assertIsNone(be.launch_error(sid), "no card for this end, as before: the record is not a notice")
        # (b) the accepted turn while the active status landed during the request: "finished server-side", its end unseen
        class ActiveDuringStart(FakeClient):
            def __init__(self):
                super().__init__()
                self.arm = None                       # (be, sid): push the active status inside turn_start and wait for the pump
            def turn_start(self, tid, input_items, params=None):
                if self.arm:
                    be2, sid2 = self.arm
                    _status(self, tid, "active")
                    until(lambda: be2._session(sid2).compact_active_seen)
                return super().turn_start(tid, input_items, params)
        fake2 = ActiveDuringStart()
        be2, _, tmp2 = build(factory=lambda: fake2)
        sid2 = be2.spawn("api", "/TESTDIR-active")
        self.assertTrue(be2.send(sid2, "first synthetic turn"))
        self.assertTrue(_lock_free(be2, sid2))
        self.assertEqual(be2.compact(sid2), "")
        fake2.arm = (be2, sid2)
        self.assertTrue(be2.send(sid2, "into the request window"))
        self.assertTrue(until(lambda: not be2.busy(sid2) and not be2.pending_queued(sid2)))
        rec = be2.compact_end(sid2)
        self.assertEqual((rec["ends"], rec["kind"]), (1, "loud"))
        self.assertIn("end was never seen", rec["text"])
        self.assertIn("no divider", rec["text"])
        self.assertEqual(_boundaries(_records(tmp2, cwd="/TESTDIR-active", tid="T-1")), [])
        # (c) a raising thread/compact/start: the words the caller shows are the record's
        class Raising(FakeClient):
            def thread_compact(self, tid):
                self._rec("thread_compact", tid)
                raise RuntimeError("synthetic compact failure")
        fake3 = Raising()
        be3, _, tmp3 = build(factory=lambda: fake3)
        sid3 = be3.spawn("web", "/TESTDIR")
        self.assertTrue(be3.send(sid3, "first synthetic turn"))
        self.assertTrue(_lock_free(be3, sid3))
        why = be3.compact(sid3)
        self.assertIn("synthetic compact failure", why)
        rec = be3.compact_end(sid3)
        self.assertEqual((rec["ends"], rec["kind"], rec["text"]), (1, "loud", why))
        # (d) the client's death: the notice's words are the record's
        be4, fake4, tmp4, sid4 = self._turned()
        self.assertEqual(be4.compact(sid4), "")
        _status(fake4, "T-1", "active")
        self.assertTrue(until(lambda: self._active_seen(be4, sid4)))
        fake4.close()
        self.assertTrue(until(lambda: be4.compacting(sid4) is False))
        rec = be4.compact_end(sid4)
        self.assertEqual((rec["ends"], rec["kind"]), (1, "loud"))
        self.assertEqual(rec["text"], be4.launch_error(sid4)["text"])
        self.assertIn("app-server ended", rec["text"])
        # (e) the clean end with no normalizer to write its divider: the thread was compacted, so clean
        be5, fake5, tmp5, sid5 = self._turned()
        self.assertEqual(be5.compact(sid5), "")
        s5 = be5._session(sid5)
        with s5.norm_lock:
            s5.norm = None                            # a normalizer the process lost after the latch: the writer meets None
        _status(fake5, "T-1", "active")
        self.assertTrue(until(lambda: self._active_seen(be5, sid5)))
        _status(fake5, "T-1", "idle")
        self.assertTrue(until(lambda: be5.compacting(sid5) is False))
        rec = be5.compact_end(sid5)
        self.assertEqual((rec["ends"], rec["kind"], rec["text"]), (1, "clean", ""))
        self.assertEqual(_boundaries(_records(tmp5)), [], "no divider was written, and the end is still the compaction's")
        self.assertIsNone(be5.launch_error(sid5))
        # an unknown sid: the contract's None
        self.assertIsNone(be.compact_end("11111111-2222-4333-8444-000000000000"))

    def test_the_accepted_turn_waits_on_the_divider_write_and_the_end_is_recorded_clean_once(self):
        """The crossing of the pump's clean end with the worker's accepted-turn end (review find, 2026-09-22). The
        worker attempts turn/start under a bracket with no active seen (_work), and the compaction's active and idle
        statuses are read while that request is out, so the pump reaches the divider write as the worker's ACK is
        about to land. Before the fix the write ran under norm_lock alone and the end in a later s.lock block: an ACK
        landing between them found the bracket standing with the active seen and ended it LOUD, worded as no divider
        having been written, over a divider already on disk, and the pump then found no bracket and recorded nothing,
        so compact_end() read loud and `romp compact --wait` exited saying the session did not compact. The fix makes
        the write and the end one section under norm_lock and then s.lock, so the ACK can no longer land inside the
        write, and this test drives the ordering the fix makes safe: the pump is held INSIDE the divider write (a
        wrapped _append parks on an Event) while the scripted turn_start answers and the worker's ACK is attempted,
        and the ACK is asserted to wait (no turn id, no end) until the pump is released; after that the one end on
        record is clean, the divider is on disk once, and the turn runs. Red at the base: the ACK lands inside the
        write, and the record reads loud over a compacted thread. Every wait is bounded; the fake and the wrapper
        record a wait that ran out as a flag the test asserts on, since the pump and the worker swallow raises."""
        class CompactionEndsDuringStart(FakeClient):
            def __init__(self):
                super().__init__()
                self.arm = None                       # (s, reached, returned, stalled): armed after the first turn
            def turn_start(self, tid, input_items, params=None):
                if self.arm:
                    s, reached, returned, stalled = self.arm
                    _status(self, tid, "active")      # the compaction runs and ends while the request is out
                    if not until(lambda: s.compact_active_seen):
                        stalled.append("active")
                    _status(self, tid, "idle")
                    if not reached.wait(5):           # answered only once the pump is inside the divider write
                        stalled.append("reached")
                    res = super().turn_start(tid, input_items, params)
                    returned.set()                    # the worker holds an accepted turn and goes for its ACK
                    return res
                return super().turn_start(tid, input_items, params)
        fake = CompactionEndsDuringStart()
        be, _, tmp = build(factory=lambda: fake)
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, "first synthetic turn"))
        self.assertTrue(_lock_free(be, sid))
        s = be._session(sid)
        reached, release, returned = threading.Event(), threading.Event(), threading.Event()
        stalled = []                                  # bounded waits that ran out, by name
        ends = []                                     # every end of the bracket, with its kind and words
        real_append, real_end = be._append, be._end_compact_locked

        def append(sess, recs):
            if any(r.get("subtype") == "compact_boundary" for r in recs):
                reached.set()
                if not release.wait(5):
                    stalled.append("append")
            return real_append(sess, recs)

        def end(sess, kind, text=""):
            ends.append((kind, text))
            return real_end(sess, kind, text)
        be._append, be._end_compact_locked = append, end
        self.assertEqual(be.compact(sid), "")
        fake.arm = (s, reached, returned, stalled)
        self.assertTrue(be.send(sid, "into the request window"))   # no active seen yet: the worker attempts (_work)
        self.assertTrue(returned.wait(5), "turn_start answered: the worker holds an accepted turn to ACK")
        self.assertEqual(stalled, [])
        # The ACK waits on the pump's section: no turn id and no end while the divider write stands. The fields are
        # read without s.lock, which the pump holds; the window is the bounded one the stale-idle test gives its
        # ignored idle, and the deciding assertions are the record and the divider count below.
        self.assertFalse(until(lambda: s.turn_id is not None or s.compact_ends, timeout=0.3),
                         "the accepted turn's ACK landed inside the divider write: the crossing the fix closes")
        self.assertEqual(ends, [], "no end yet: the pump ends the bracket after the write, before releasing s.lock")
        release.set()
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)), "the parked message's turn ran")
        self.assertEqual(stalled, [])
        self.assertEqual(ends, [("clean", "")], "one end, the pump's, clean: the ACK found the bracket gone")
        rec = be.compact_end(sid)
        self.assertEqual((rec["ends"], rec["kind"], rec["text"]), (1, "clean", ""),
                         "the record the wait judges says the compaction completed")
        self.assertEqual(len(_boundaries(_records(tmp))), 1, "the divider is on disk once")
        self.assertIsNone(be.launch_error(sid), "no notice: the accepted turn ended no bracket")
        self.assertEqual(be.live_sessions()[sid]["state"], "waiting")

    def test_the_divider_lands_before_the_end_is_published(self):
        # The order the docstrings promise, pinned (review find, 2026-09-21): a reader that sees the session no longer
        # compacting also finds the divider, so the boundary record is appended while the bracket still stands and the
        # end is published after. The polling tests pass in either order; these spies read the sequence. They read the
        # flag only and push nothing: _append runs under norm_lock, and a push from there self-deadlocks the pump.
        be, fake, tmp, sid = self._turned()
        seq = []
        real_append, real_end = be._append, be._end_compact_locked

        def append(sess, recs):
            if any(r.get("subtype") == "compact_boundary" for r in recs):
                seq.append(("boundary", sess.compacting))
            return real_append(sess, recs)

        def end(sess, *how):                      # the end's kind and words (2026-09-21): passed through, not read here
            seq.append(("end",))
            return real_end(sess, *how)
        be._append, be._end_compact_locked = append, end
        self.assertEqual(be.compact(sid), "")
        _status(fake, "T-1", "active")
        _status(fake, "T-1", "idle")
        self.assertTrue(until(lambda: be.compacting(sid) is False))
        self.assertEqual(seq, [("boundary", True), ("end",)],
                         "the record is written while the bracket stands, then the end is published")

    def test_every_end_of_the_bracket_pokes_the_kernel(self):
        # A message parked on the bracket runs at the kernel's next cycle; the clean end poked through its boundary
        # write, but the loud ends (systemError, notLoaded, the client's death) only pushed and kicked, so the parked
        # message waited for the pusher's half-second backstop instead of the end event (review find, 2026-09-21).
        # Every end pokes now. The recorder reads the bracket at poke time, and only the pokes after the latch count
        # (the first turn's own pokes ran with no bracket): one that finds the bracket down is the end's.
        def fresh(tag):
            pokes = []
            tmp = tempfile.mkdtemp()
            fake = FakeClient()
            be = cb.CodexBackend(tmp, client_factory=lambda: fake, poke=lambda: pokes.append(be.compacting(sid)))
            sid = be.spawn("web", "/TESTDIR-%s" % tag)
            self.assertTrue(be.send(sid, "first synthetic turn"))
            self.assertTrue(_lock_free(be, sid))
            self.assertEqual(be.compact(sid), "")
            n0 = len(pokes)
            _status(fake, "T-1", "active")
            self.assertTrue(until(lambda: self._active_seen(be, sid)))
            return be, fake, sid, lambda: pokes[n0:]
        for kind in ("systemError", "notLoaded"):
            with self.subTest(kind=kind):
                be, fake, sid, since_latch = fresh(kind)
                self.assertNotIn(False, since_latch(), "no poke found the bracket down before its end")
                _status(fake, "T-1", kind)
                self.assertTrue(until(lambda: be.compacting(sid) is False))
                self.assertTrue(until(lambda: False in since_latch()), "the loud end woke the kernel")
        with self.subTest(kind="death"):
            be, fake, sid, since_latch = fresh("death")
            self.assertNotIn(False, since_latch())
            fake.close()                              # the pump's read raises: the app-server is gone
            self.assertTrue(until(lambda: be.compacting(sid) is False))
            self.assertTrue(until(lambda: False in since_latch()), "the client's death woke the kernel")

    def _stale_snapshot_window(self, be, sid, marker, clear, clear_writes):
        """Open the window the review named at the one place it opens (2026-09-21): _save_registry snapshots the row
        BEFORE it takes the registry lock, so this spy takes the loud end's snapshot, then starts `clear` (the writer
        that sets the field back to None and saves) and gives it two seconds to commit first; `clear_writes` is how
        many commits that writer makes (a send appends its queue entry, then its accepted turn clears the field).
        Every committed row's launchError is recorded in commit order. With the save under the session lock the
        clearer cannot take the lock until the loud record is on disk, so its None commits LAST; with the save after
        the release the stale loud snapshot commits over the None."""
        real_snapshot, real_write = be._registry_snapshot, be._write_registry_locked
        armed, writes = [], []

        def write(rows):
            writes.append((rows.get(sid) or {}).get("launchError"))
            return real_write(rows)

        def snapshot(sess):
            snap = real_snapshot(sess)
            le = snap.get("launchError") or {}
            if marker in str(le.get("text")) and not armed:
                n = len(writes)
                armed.append(threading.Thread(target=clear, daemon=True))
                armed[0].start()
                until(lambda: len([w for w in writes[n:] if w is None]) >= clear_writes, timeout=2.0)   # the window
            return snap
        be._registry_snapshot, be._write_registry_locked = snapshot, write
        return armed, writes

    def test_a_loud_ends_record_commits_under_the_lock_before_a_clearing_turn_can(self):
        # The status handler set launch_error under s.lock and saved the registry after releasing it, against
        # _save_registry's rule that every mutator keeps the session lock through the transaction; a turn accepted in
        # that window cleared the field and saved None, and the handler's stale snapshot then committed the red card
        # over it, so the next restart restored a card the turn had cleared (review find, 2026-09-21).
        be, fake, tmp, sid = self._turned()
        self.assertEqual(be.compact(sid), "")
        _status(fake, "T-1", "active")
        self.assertTrue(until(lambda: self._active_seen(be, sid)))
        armed, writes = self._stale_snapshot_window(be, sid, "systemError", lambda: be.send(sid, "after it"), clear_writes=2)
        _status(fake, "T-1", "systemError")
        self.assertTrue(until(lambda: be.compacting(sid) is False))
        self.assertTrue(armed, "the loud end's save took its snapshot")
        armed[0].join(5)
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)), "the turn after it ran")
        self.assertIsNone(be.launch_error(sid), "the accepted turn cleared the notice")
        # waited for, not read once: with the save after the release the loud write lands late (never lost), and a
        # read the moment the turn is no longer busy raced it, so the pre-fix run went red here instead of on the
        # ordering below (ten of ten runs; review find, 2026-09-21)
        self.assertTrue(until(lambda: any(w and "systemError" in w["text"] for w in writes)), "the loud record was committed")
        self.assertIsNone(writes[-1], "and the accepted turn's None committed LAST: the loud record never landed over it")
        self.assertIsNone(json.loads(be._reg_path().read_text())[sid]["launchError"])

    def test_the_client_deaths_record_commits_under_the_lock_too(self):
        # The pump's client-death end had the same shape (review find, 2026-09-21). No turn can run on a dead client,
        # so the clearing writer here is the accepted turn's own two lines on another thread.
        be, fake, tmp, sid = self._turned()
        s = be._session(sid)
        self.assertEqual(be.compact(sid), "")
        _status(fake, "T-1", "active")
        self.assertTrue(until(lambda: self._active_seen(be, sid)))

        def clear():
            with s.lock:
                s.launch_error = None
                be._save_registry(s, fields=("launchError",))
        armed, writes = self._stale_snapshot_window(be, sid, "app-server ended", clear, clear_writes=1)
        fake.close()
        self.assertTrue(until(lambda: be.compacting(sid) is False))
        self.assertTrue(armed, "the death's save took its snapshot")
        armed[0].join(5)
        self.assertTrue(until(lambda: len(writes) >= 2 and not armed[0].is_alive()), "both writers committed")
        self.assertIsNone(be.launch_error(sid))
        self.assertTrue(any(w and "app-server ended" in w["text"] for w in writes), "the loud record was committed")
        self.assertIsNone(writes[-1], "the None commits last: the stale record never overwrote it")

    # ── the bracket in the registry row (2026-09-21, the post-merge review of the native compaction) ──────────────

    def _row(self, be, sid):
        return json.loads(be._reg_path().read_text())[sid]

    def test_a_restart_mid_compaction_ends_the_bracket_as_an_unknown_outcome(self):
        # The registry load restored the launch error and no bracket, so after a kernel restart mid-compaction the row
        # read compacting False with no notice, and a wait that had seen compacting printed done over an outcome nobody
        # recorded (the post-merge review of the native compaction, 2026-09-21). The app-server is the kernel's child
        # and ended with it, so no status will ever end a restored bracket: the load turns a row still reading
        # compacting into a loud end worded as an unknown outcome (a noRetry notice, the mark the CLI's wait reads as a
        # compaction's end), replacing a restored notice, which is older than the restart, and writes compacting False
        # back so a second restart does not re-fire it. The row is the snapshot the latch leaves, written by hand here.
        be, fake, tmp, sid = self._turned()
        reg = be._reg_path()

        def plant(notice):
            rows = json.loads(reg.read_text())
            rows[sid]["compacting"] = True
            rows[sid]["launchError"] = notice
            reg.write_text(json.dumps(rows))
        plant(None)
        logs = []
        be2 = cb.CodexBackend(tmp, client_factory=lambda: fake, log=logs.append)   # the kernel restart
        self.assertIs(be2.compacting(sid), False, "no bracket is restored: nothing would ever end it")
        self.assertIs(be2.busy(sid), False)
        self.assertEqual(be2.live_sessions()[sid]["state"], "waiting")
        err = be2.launch_error(sid)
        self.assertIsNotNone(err, "the restart is a loud end, not a silent one")
        self.assertIn("restarted", err["text"])
        self.assertIn("compacting", err["text"])
        self.assertIn("unknown", err["text"])
        self.assertIs(err.get("noRetry"), True, "the mark the wait reads as a compaction's end")
        self.assertFalse(err["limit"])
        row = self._row(be2, sid)
        self.assertIs(row["compacting"], False, "written back: a second restart has nothing to re-fire")
        self.assertEqual(row["launchError"], err, "the notice survives the next restart as every launch error does")
        self.assertEqual([l for l in logs if l.startswith("compaction of")],
                         ["compaction of web ended: %s" % err["text"]], "logged in the shape of every loud end")
        # a notice restored beside the bracket is older than the restart: the restart's replaces it
        plant({"text": "an older synthetic failure", "at": 1.0, "limit": False})
        be3 = cb.CodexBackend(tmp, client_factory=lambda: fake, log=logs.append)
        err3 = be3.launch_error(sid)
        self.assertIn("restarted", err3["text"])
        self.assertNotIn("older synthetic failure", err3["text"])
        self.assertGreater(err3["at"], err["at"], "a new end, a new stamp: the wait's identity is (at, text)")
        self.assertEqual(self._row(be3, sid)["launchError"], err3)
        logs4 = []
        be4 = cb.CodexBackend(tmp, client_factory=lambda: fake, log=logs4.append)   # the second restart
        self.assertEqual(be4.launch_error(sid), err3, "restored as any launch error, at its original stamp")
        self.assertEqual([l for l in logs4 if l.startswith("compaction of")], [], "not re-fired")
        self.assertIs(be4.compacting(sid), False)
        # the row still runs, and the next accepted turn clears the notice, as it clears every bracket end's
        self.assertTrue(be4.send(sid, "after the restart"))
        self.assertTrue(until(lambda: not be4.busy(sid) and not be4.pending_queued(sid)))
        self.assertIsNone(be4.launch_error(sid))
        self.assertEqual(_boundaries(_records(tmp)), [], "no divider for an end nobody saw")

    def test_a_restart_over_a_recorded_clean_end_does_not_claim_the_conversation_holds_no_marker(self):
        # The clean end appends its compact_boundary to the transcript and then saves the bit to the registry row, two
        # writes in one locked section, so a kernel death between them leaves one boundary in the transcript with the
        # disk row still reading compacting.
        # The load's restart notice fires over that row, and it used to end by claiming that no compaction is marked
        # in the conversation, which the load cannot know, so the wait exited 1 quoting a claim the transcript
        # contradicted (the post-merge note on the durable bracket, 2026-09-22). The notice now says what the load
        # knows: the restart, the compaction, the unknown outcome. The death is staged by hand: a real clean end
        # records its boundary and writes the bit down, then the row is put back to compacting True.
        be, fake, tmp, sid = self._turned()
        self.assertEqual(be.compact(sid), "")
        _status(fake, "T-1", "active")
        _status(fake, "T-1", "idle")
        self.assertTrue(until(lambda: be.compacting(sid) is False), "the clean end")
        self.assertEqual(len(_boundaries(_records(tmp))), 1, "the boundary is recorded")
        self.assertIs(self._row(be, sid)["compacting"], False, "and the bit is down: both writes landed")
        reg = be._reg_path()
        rows = json.loads(reg.read_text())
        rows[sid]["compacting"] = True                 # the kernel died between the two writes
        reg.write_text(json.dumps(rows))
        logs = []
        be2 = cb.CodexBackend(tmp, client_factory=lambda: fake, log=logs.append)   # the kernel restart
        err = be2.launch_error(sid)
        self.assertIsNotNone(err, "the restart is still a loud end")
        self.assertIn("restarted", err["text"])
        self.assertIn("compacting", err["text"])
        self.assertIn("unknown", err["text"])
        self.assertNotIn("no compaction is marked", err["text"], "the load cannot know what the transcript holds")
        self.assertNotIn("marked in the conversation", err["text"])
        self.assertIs(err.get("noRetry"), True, "still the mark the wait reads as a compaction's end")
        self.assertEqual(len(_boundaries(_records(tmp))), 1, "the boundary the old clause denied is still there")
        self.assertIs(self._row(be2, sid)["compacting"], False, "written back as before")
        self.assertEqual([l for l in logs if l.startswith("compaction of")],
                         ["compaction of web ended: %s" % err["text"]])

    def test_a_row_saved_with_the_bracket_down_or_without_the_field_loads_quietly(self):
        # the snapshot carries the bracket (down after the first turn), and neither that row nor one from before the
        # field existed fires the restart notice
        be, fake, tmp, sid = self._turned()
        self.assertIs(self._row(be, sid)["compacting"], False, "the snapshot carries the bracket")
        logs = []
        be2 = cb.CodexBackend(tmp, client_factory=lambda: fake, log=logs.append)
        self.assertIsNone(be2.launch_error(sid))
        reg = be._reg_path()
        rows = json.loads(reg.read_text())
        del rows[sid]["compacting"]                   # the former schema
        reg.write_text(json.dumps(rows))
        be3 = cb.CodexBackend(tmp, client_factory=lambda: fake, log=logs.append)
        self.assertIsNone(be3.launch_error(sid))
        self.assertIs(be3.compacting(sid), False)
        self.assertEqual([l for l in logs if l.startswith("compaction of")], [])

    def test_a_message_parked_at_the_restart_clears_the_restart_notice_as_it_is_delivered(self):
        # The documented way out of a compaction Codex acknowledged but never ran is a kernel restart (docs/codex.md):
        # the load ends the cue with the unknown-outcome notice, and the same boot re-arms every queued session, so the
        # message that was waiting behind the cue is delivered at once and its accepted turn clears the notice as any
        # message does. The post-merge note on #1998 (2026-09-22) measured that notice readable for under two
        # milliseconds on such a row, against a wait that polls every two seconds; the restart tests above plant no
        # queued send beside the cue. This one plants both, the snapshot a latch and a send parked behind it leave on
        # disk, and pins the sentence the doc states: the notice stands only when nothing was waiting. What the row
        # records of the end once the notice is gone is the bracket-end record's business, not this test's.
        be, fake, tmp, sid = self._turned()
        reg = be._reg_path()

        def plant(text):
            rows = json.loads(reg.read_text())
            rows[sid]["compacting"] = True
            rows[sid]["queue"] = [{"id": "q-11111111222233334444555555555555", "text": text}]
            reg.write_text(json.dumps(rows))
        plant("parked behind the cue")
        logs = []
        be2 = cb.CodexBackend(tmp, client_factory=lambda: fake, log=logs.append)   # the kernel restart, re-arm and all
        self.assertTrue(until(lambda: not be2.busy(sid) and not be2.pending_queued(sid)),
                        "the boot re-armed the queued session: the parked message's turn ran")
        self.assertTrue(_lock_free(be2, sid))
        self.assertIn("parked behind the cue", Path(be2.transcript_path(sid)).read_text(), "delivered")
        self.assertIsNone(be2.launch_error(sid), "the delivered message cleared the restart's notice, as any message does")
        rows = json.loads(reg.read_text())
        self.assertEqual((rows[sid]["compacting"], rows[sid]["launchError"], registry_queue_texts(rows, sid)),
                         (False, None, []), "on disk too: a second restart restores neither the cue, the notice nor the message")
        ended = [l for l in logs if l.startswith("compaction of")]
        self.assertEqual(len(ended), 1, ended)
        for word in ("restarted", "compacting", "unknown"):
            self.assertIn(word, ended[0], "the load ended the cue loudly before the delivery: the log keeps the end")
        self.assertEqual(_boundaries(_records(tmp)), [], "no divider for an end nobody saw")
        # the notice stands exactly as long as the message waits: a boot whose re-arm is held shows it on the row
        # beside the parked message, and the two statements the boot runs per queued session deliver the message
        # and clear it
        plant("parked behind the cue again")
        logs3 = []
        with mock.patch.object(cb.CodexBackend, "_ensure_worker", lambda self, s: None):
            be3 = cb.CodexBackend(tmp, client_factory=lambda: fake, log=logs3.append)
        err = be3.launch_error(sid)
        self.assertIsNotNone(err, "with the message still waiting, the notice stands")
        self.assertIn("restarted", err["text"])
        self.assertIs(err.get("noRetry"), True, "the mark the wait reads as a compaction's end")
        self.assertEqual(be3.pending_queued(sid), ["parked behind the cue again"])
        self.assertEqual(self._row(be3, sid)["launchError"], err, "and it is in the row while the message waits")
        self.assertEqual([l for l in logs3 if l.startswith("compaction of")], ["compaction of web ended: %s" % err["text"]])
        s3 = be3._session(sid)
        be3._ensure_worker(s3)
        s3.kick.set()
        self.assertTrue(until(lambda: not be3.busy(sid) and not be3.pending_queued(sid)), "delivered")
        self.assertIsNone(be3.launch_error(sid), "the notice fell with the delivery: nothing else touched it")
        self.assertIsNone(self._row(be3, sid)["launchError"])

    def test_the_latch_the_relatch_and_the_clean_end_are_in_the_row(self):
        # compact() saves the bracket before the request goes out; the worker's re-latch on the server's Compact
        # refusal saves it too; the clean end writes it back down. Each save runs under s.lock, the lock compacting()
        # reads under, so the row is read the moment the flag is observed, no wait.
        be, fake, tmp, sid = self._turned()
        self.assertEqual(be.compact(sid), "")
        self.assertIs(self._row(be, sid)["compacting"], True, "saved at the latch, before the request returns")
        _status(fake, "T-1", "active")
        _status(fake, "T-1", "idle")
        self.assertTrue(until(lambda: be.compacting(sid) is False))
        row = self._row(be, sid)
        self.assertIs(row["compacting"], False, "the clean end writes it back")
        self.assertIsNone(row["launchError"])
        fake.compacting = True
        self.assertTrue(be.send(sid, "into a foreign compaction"))
        self.assertTrue(until(lambda: be.compacting(sid) is True), "the refusal latches the bracket")
        self.assertIs(self._row(be, sid)["compacting"], True, "the re-latch is in the row too")
        fake.compacting = False
        _status(fake, "T-1", "idle")
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))
        self.assertIs(self._row(be, sid)["compacting"], False)

    def _loud_end_lands_in_one_commit(self, be, sid, end, word):
        """Drive a loud end with end() after the latch, recording a deep copy of the session's row at every registry
        commit while the real writer still lands it, and assert the end reached the row in ONE commit: the window
        holds exactly one recorded commit (nothing is queued, so no other write is legitimate in it), that commit
        takes the bit from True to False, it carries the end's notice (word in its text), and no recorded row reads
        (False, None), the clean end's shape. The count is the assertion that closes every split: the three about
        the commit's shape pass a notice-first split, which commits (True, notice) and then (False, notice) and hands
        a restart between them a row reading compacting True beside the end's text, the shape the registry load
        replaces with the unknown-outcome notice (the review of this pin, 2026-09-22); they stay because they name
        the shape of the commit the bit fell in when they fail. Recording starts here, after compact() returned,
        since the latch's own (True, None) save is a legitimate separate write, and runs until the session lock is
        free again so the recorded sequence is complete when a message is built (a second save made under the end's
        lock hold is in it); the verdict does not rest on that wait, since compacting() reads under the same lock
        and the wait on it returns only after the hold."""
        s = be._session(sid)
        commits = []
        real = be._write_registry_locked

        def record_then_write(rows):
            if sid in rows:
                commits.append(json.loads(json.dumps(rows[sid])))
            real(rows)

        def lock_free():
            if s.lock.acquire(blocking=False):
                s.lock.release()
                return True
            return False
        self.assertIs(self._row(be, sid)["compacting"], True, "the latch's row stands before the end")
        with mock.patch.object(be, "_write_registry_locked", record_then_write):
            end()
            self.assertTrue(until(lambda: be.compacting(sid) is False))
            self.assertTrue(until(lock_free), "the end's transaction released the session lock")
        pairs = [(c["compacting"], c["launchError"]) for c in commits]
        was = [True] + [c["compacting"] for c in commits[:-1]]
        down = [c for c, up in zip(commits, was) if up is True and c["compacting"] is False]
        self.assertEqual(len(down), 1, "exactly one commit takes the bit down: %r" % (pairs,))
        self.assertIn(word, ((down[0]["launchError"] or {}).get("text") or ""),
                      "the commit that takes the bit down carries the end's notice: %r" % (pairs,))
        self.assertNotIn((False, None), pairs, "no commit reads (False, None), the clean end's shape: %r" % (pairs,))
        self.assertEqual(len(commits), 1, "the end is one commit, the bit and the notice together: %r" % (pairs,))
        return commits

    def test_the_loud_ends_write_the_bracket_down_and_the_notice_in_one_row(self):
        # systemError, then the client's death: the bit falls and the notice lands in the same registry write, so the
        # row a restart reads is the loud end's, never a clean-looking one and never an unknown outcome.
        # Every commit is recorded, not the final row alone (the post-merge review of the bracket's durable row,
        # 2026-09-22): read the final row only, and a kernel that split each loud end into the bit's save followed
        # by a launch-error save passed here while committing a row reading compacting False with no notice first,
        # the very row the one-write rule keeps off the disk; compacting() reads under the session lock, so the wait
        # on it returned only after that kernel's second save, and the final row looked whole.
        be, fake, tmp, sid = self._turned()
        self.assertEqual(be.compact(sid), "")

        def system_error():
            _status(fake, "T-1", "active")
            _status(fake, "T-1", "systemError")
        self._loud_end_lands_in_one_commit(be, sid, system_error, "systemError")
        row = self._row(be, sid)
        self.assertIs(row["compacting"], False)
        self.assertIn("systemError", row["launchError"]["text"])
        be, fake, tmp, sid = self._turned()
        self.assertEqual(be.compact(sid), "")

        def death():
            _status(fake, "T-1", "active")
            self.assertTrue(until(lambda: self._active_seen(be, sid)))
            fake.close()                              # the app-server is gone
        self._loud_end_lands_in_one_commit(be, sid, death, "app-server")
        row = self._row(be, sid)
        self.assertIs(row["compacting"], False)
        self.assertIn("app-server", row["launchError"]["text"])
        logs = []
        be2 = cb.CodexBackend(tmp, client_factory=lambda: FakeClient(), log=logs.append)   # the restart after it
        self.assertIn("app-server", be2.launch_error(sid)["text"], "the loud end's notice, not the restart's")
        self.assertIs(be2.compacting(sid), False)
        self.assertEqual([l for l in logs if l.startswith("compaction of")], [])

    def test_the_accepted_turn_kill_resume_and_a_raising_request_write_the_bracket_down(self):
        # the accepted turn: a bracket compact() latched that the server never took up (no active seen) is ended by a
        # send the server accepts, and the turn's ACK write carries the end
        be, fake, tmp, sid = self._turned()
        self.assertEqual(be.compact(sid), "")
        self.assertIs(self._row(be, sid)["compacting"], True)
        self.assertTrue(be.send(sid, "a send the server accepts"))
        self.assertTrue(until(lambda: not be.busy(sid) and not be.pending_queued(sid)))
        self.assertIs(self._row(be, sid)["compacting"], False, "the accepted turn's ACK carries the end")
        self.assertTrue(_lock_free(be, sid))
        # kill under a standing bracket, then a revive: kill's write carries the end, resume's the reset
        self.assertEqual(be.compact(sid), "")
        self.assertIs(self._row(be, sid)["compacting"], True)
        self.assertTrue(be.kill(sid))
        row = self._row(be, sid)
        self.assertEqual((row["dead"], row["compacting"]), (True, False), "kill's write carries the end")
        s = be._session(sid)
        with s.lock:                                  # a late latch on the dead row, as the resume test above plants it
            s.compacting = True
            be._save_registry(s, fields=("compacting",))
        self.assertIs(self._row(be, sid)["compacting"], True)
        self.assertTrue(be.resume("web", sid))
        row = self._row(be, sid)
        self.assertEqual((row["dead"], row["compacting"]), (False, False), "resume's write carries the reset")
        # a request that raises unlatches in the row too

        class Raising(FakeClient):
            def thread_compact(self, tid):
                self._rec("thread_compact", tid)
                raise RuntimeError("synthetic compact failure")
        fake2 = Raising()
        be2, _, tmp2 = build(factory=lambda: fake2)
        sid2 = be2.spawn("api", "/TESTDIR")
        self.assertTrue(be2.send(sid2, "first synthetic turn"))
        self.assertTrue(_lock_free(be2, sid2))
        self.assertTrue(be2.compact(sid2).startswith("Couldn't compact"))
        self.assertIs(self._row(be2, sid2)["compacting"], False)
        self.assertEqual(fake2.called("thread_compact"), [("thread_compact", "T-1")])

    def test_a_latch_the_row_cannot_hold_refuses_the_compaction_and_leaves_the_row_unchanged(self):
        # The latch's save is part of the request (review find, 2026-09-21): a bracket the registry cannot hold would
        # start a compaction whose restart outcome nothing could record, a false durability claim. So a raising
        # registry write at the latch unlatches under the same lock, before anything was published, and refuses in
        # words with the save's reason; no request goes out, the disk row is as it was, the end counter does not move,
        # and the row compacts once the registry is writable again.
        logs = []
        be, fake, tmp, sid = self._turned(log=logs.append)
        s = be._session(sid)
        before = json.loads(be._reg_path().read_text())
        with s.lock:
            ends = s.compact_ends

        def full(rows):
            raise OSError(28, "No space left on device")
        with mock.patch.object(be, "_write_registry_locked", full):
            why = be.compact(sid)
        self.assertTrue(why.startswith("Couldn't compact this conversation"), why)
        self.assertIn("record", why)
        self.assertIn("No space left on device", why, "the save's reason, in the refusal")
        self.assertEqual(fake.called("thread_compact"), [], "no request went out")
        self.assertIs(be.compacting(sid), False)
        self.assertIs(be.busy(sid), False)
        self.assertEqual(be.live_sessions()[sid]["state"], "waiting")
        self.assertIsNone(be.launch_error(sid), "a refusal in words, not a notice")
        self.assertEqual(json.loads(be._reg_path().read_text()), before, "the disk row is as it was")
        with s.lock:
            self.assertEqual(s.compact_ends, ends, "no bracket stood: the end counter does not move")
        self.assertTrue(any(l.startswith("compaction bracket registry save:") for l in logs), logs)
        self.assertEqual(be.compact(sid), "", "writable again: the row compacts, no stale bracket refuses it")
        self.assertEqual(fake.called("thread_compact"), [("thread_compact", "T-1")])
        self.assertIs(self._row(be, sid)["compacting"], True)

    # ── the worker's three saves carry the bracket down (2026-09-22, the post-merge review of the bracket's row) ──────

    def _ended_in_memory_with_its_save_failing(self, be, fake, sid, logs):
        """Stage the residual the bracket's save helper names (the post-merge review of the bracket's registry row,
        2026-09-22): latch, so the row reads compacting True; see the compaction's active status; then end the
        bracket cleanly while the registry writer raises, so the bit falls in memory and its own save fails and is
        logged. The writer is restored on return, and the disk row still reads compacting True with no notice: an end
        this kernel saw, which a restart would read as an unknown outcome. The worker's next save is what repairs it,
        since the in-memory bracket rides every save the worker makes, and the three cases below drive one of those
        saves each. Dropping the bit from any of the three left every test green, while the same drop at the accepted
        turn's ACK went red, so each case is the one pin its save has."""
        self.assertEqual(be.compact(sid), "")
        self.assertIs(self._row(be, sid)["compacting"], True, "saved at the latch")
        _status(fake, "T-1", "active")
        self.assertTrue(until(lambda: self._active_seen(be, sid)))
        n = len(logs)

        def full(rows):
            raise OSError(28, "No space left on device")
        with mock.patch.object(be, "_write_registry_locked", full):
            _status(fake, "T-1", "idle")
            # the end and its save run under one hold of s.lock, the lock compacting() reads under: the bit read down
            # means the save has already been tried
            self.assertTrue(until(lambda: be.compacting(sid) is False), "the clean end happened in memory")
        self.assertTrue(any(l.startswith("compaction bracket registry save:") for l in logs[n:]),
                        "and its own save failed, logged")
        row = self._row(be, sid)
        self.assertIs(row["compacting"], True, "the disk row still carries the bracket the end could not write down")
        self.assertIsNone(row["launchError"])

    def test_the_rejections_save_writes_the_bracket_down_after_a_clean_end_whose_save_failed(self):
        # The worker's rejection save carries the in-memory bracket, so a row left reading compacting True by a clean
        # end whose own save failed reads False again at the next rejection (the post-merge review of the bracket's
        # registry row, 2026-09-22: this save was pinned by nothing). The refusal has to arrive as the SDK's
        # InvalidParamsError, code -32602, the shape the worker parks on: a bare RuntimeError lands on the turn-failed
        # save, the next case, so the two cases carry two fakes. Killed at the end so no worker outlives the case.
        class InvalidParamsError(RuntimeError):
            def __init__(self, message):
                super().__init__(message)
                self.code = -32602

        class RejectingClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.rejecting = False           # the first turn runs; the send after the end is refused

            def turn_start(self, tid, input_items, params=None):
                if self.rejecting:
                    self._rec("turn_start", tid, input_items, params, None)
                    raise InvalidParamsError("model is not available")
                return super().turn_start(tid, input_items, params)
        fake = RejectingClient()
        logs = []
        be, _, tmp, sid = self._turned(factory=lambda: fake, log=logs.append)
        self._ended_in_memory_with_its_save_failing(be, fake, sid, logs)
        fake.rejecting = True
        self.assertTrue(be.send(sid, "a send the server rejects"))
        # launch_error() reads under the lock the handler sets the notice and saves under, so the row is read the
        # moment the notice is observed, no wait
        self.assertTrue(until(lambda: be.launch_error(sid) is not None), "the rejection is filed")
        row = self._row(be, sid)
        self.assertIn("rejected", row["launchError"]["text"], "the rejection's own notice: this save, not another")
        self.assertIs(row["compacting"], False, "the rejection's save carries the bracket down")
        self.assertEqual(be.pending_queued(sid), ["a send the server rejects"], "parked, as every rejection")
        self.assertTrue(be.kill(sid))

    def test_the_turn_failures_save_writes_the_bracket_down_after_a_clean_end_whose_save_failed(self):
        # The turn-failed save, the second of the worker's three (the post-merge review of the bracket's registry row,
        # 2026-09-22): a turn/start that raises anything but a permanent rejection or the Compact refusal lands here,
        # and the worker then backs off and retries it, re-filing the failure each time, so the session is killed at
        # the end rather than left retrying.
        class FailingClient(FakeClient):
            def __init__(self):
                super().__init__()
                self.failing = False

            def turn_start(self, tid, input_items, params=None):
                if self.failing:
                    self._rec("turn_start", tid, input_items, params, None)
                    raise RuntimeError("synthetic pre-ack failure")
                return super().turn_start(tid, input_items, params)
        fake = FailingClient()
        logs = []
        be, _, tmp, sid = self._turned(factory=lambda: fake, log=logs.append)
        self._ended_in_memory_with_its_save_failing(be, fake, sid, logs)
        fake.failing = True
        self.assertTrue(be.send(sid, "a send the server fails"))
        self.assertTrue(until(lambda: be.launch_error(sid) is not None), "the failure is filed")
        row = self._row(be, sid)
        self.assertIn("turn failed", row["launchError"]["text"], "the failure's own notice: this save, not another")
        self.assertIs(row["compacting"], False, "the turn failure's save carries the bracket down")
        self.assertTrue(be.kill(sid))

    def test_the_client_failures_save_writes_the_bracket_down_after_a_clean_end_whose_save_failed(self):
        # The client-failure save, the third (the post-merge review of the bracket's registry row, 2026-09-22). The
        # worker reaches it only when the client getter hands it None, and the getter returns its cached live client
        # for as long as it holds one: so the fake is closed first, and the pump that reads the close drops the client
        # and finds no bracket to end (the clean end already fell in memory, so the row's repair is the worker's
        # alone); the factory refuses the rebuild, so the send after it meets no app-server. The worker then backs
        # off and retries, so the session is killed at the end.
        fake = FakeClient()
        live = [fake]

        def factory():
            if live[0] is None:
                raise RuntimeError("synthetic unavailable client")
            return live[0]
        logs = []
        be, _, tmp, sid = self._turned(factory=factory, log=logs.append)
        self._ended_in_memory_with_its_save_failing(be, fake, sid, logs)
        n = len(logs)
        live[0] = None
        fake.close()                                  # the pump's read raises: the app-server is gone
        self.assertTrue(until(lambda: any(l.startswith("client unavailable:") for l in logs[n:])),
                        "the pump dropped the client")
        self.assertIsNone(be.launch_error(sid), "no bracket stood for the death to end")
        self.assertIs(self._row(be, sid)["compacting"], True, "and the row is as the failed save left it")
        self.assertTrue(be.send(sid, "a send with no app-server"))
        self.assertTrue(until(lambda: be.launch_error(sid) is not None), "the client failure is filed")
        row = self._row(be, sid)
        self.assertIn("isn't available", row["launchError"]["text"],
                      "the client failure's own notice: this save, not another")
        self.assertIs(row["compacting"], False, "the client failure's save carries the bracket down")
        self.assertTrue(be.kill(sid))

    def test_the_restart_end_is_recorded_so_the_record_outlives_the_notice_a_parked_message_clears(self):
        # The load's restart end wrote its notice and no record (found 2026-09-22 building the docs that follow the
        # post-merge note on #1998): the boot re-arms every queued session, so a message parked behind the compaction
        # is delivered at once and its accepted turn clears the notice within milliseconds, and the row then carried
        # no trace of the end. `romp compact --wait` judges the record precisely because the notice is erased that way,
        # so on a restart it printed done over an outcome nobody recorded, or from a zero baseline ran to its timeout.
        # The load now ends the compaction it finds still running as a loud end of this kernel's record too: the count
        # at one, the notice's words as the end's, a stamp, which the delivery does not erase. The row is the snapshot
        # a latch and a send parked behind it leave on disk, written by hand here.
        be, fake, tmp, sid = self._turned()
        reg = be._reg_path()
        rows = json.loads(reg.read_text())
        rows[sid]["compacting"] = True
        rows[sid]["queue"] = [{"id": "q-11111111222233334444555555555555", "text": "parked behind the compaction"}]
        reg.write_text(json.dumps(rows))
        logs = []
        before = time.time()
        be2 = cb.CodexBackend(tmp, client_factory=lambda: fake, log=logs.append)   # the kernel restart, re-arm and all
        self.assertTrue(until(lambda: not be2.busy(sid) and not be2.pending_queued(sid)),
                        "the boot re-armed the queued session: the parked message's turn ran")
        self.assertTrue(_lock_free(be2, sid))
        self.assertIn("parked behind the compaction", Path(be2.transcript_path(sid)).read_text(), "delivered")
        self.assertIsNone(be2.launch_error(sid), "the delivered message cleared the notice, as any message does")
        rec = be2.compact_end(sid)
        self.assertEqual((rec["ends"], rec["kind"]), (1, "loud"), "the restart's end is the record's first, and loud")
        for word in ("restarted", "compacting", "unknown"):
            self.assertIn(word, rec["text"], "the end's words are the notice's")
        self.assertIsNotNone(rec["at"])
        self.assertGreaterEqual(rec["at"], before, "stamped at the restart")
        self.assertEqual([l for l in logs if l.startswith("compaction of")],
                         ["compaction of web ended: %s" % rec["text"]], "logged once, in the shape of every loud end")
        self.assertIs(be2.compacting(sid), False, "no bracket is restored: nothing would ever end it")
        rows2 = json.loads(reg.read_text())
        self.assertEqual((rows2[sid]["compacting"], rows2[sid]["launchError"], registry_queue_texts(rows2, sid)),
                         (False, None, []), "on disk: a second restart restores neither the bracket, the notice nor the message")
        self.assertTrue(be2.send(sid, "after the restart"))
        self.assertTrue(until(lambda: not be2.busy(sid) and not be2.pending_queued(sid)))
        self.assertEqual(be2.compact_end(sid), rec, "a turn erases the notice, never the record")


class RestartCutTurn(unittest.TestCase):
    """A kernel restart while a Codex turn runs (2026-09-22). The app-server is the kernel's child and ends with it,
    and the kernel's exit drained only the SDK backend before os._exit, so nothing said the turn was cut: the
    acknowledgement had taken the prompt off the durable queue, the next kernel loaded the row idle with no notice
    and no retry, and the transcript's turn stayed open, so the chat read Working over a turn nothing ran and the
    next prompt was absorbed into the dead turn. The row now names the accepted turn until its end, and the next
    load settles it against the transcript: a turn whose end record landed is left alone (the review of the fix
    found a finished turn called cut), a turn with none ends with a notice nothing retries."""

    def _cut_mid_turn(self, ms=None, fake=None, sid=None, be=None, tmp=None):
        """Backend 1 is left frozen mid-turn (the user message, then a command started), as the dying kernel's was.
        Its worker is released only after the test's assertions, so nothing it writes stands in for the load's work.
        Wire stamps track the wall clock and precede the load by default, as the app-server's do before a restart."""
        fake = fake or FakeClient()
        fake.hold_open = True
        ms = int(time.time() * 1000) - 2000 if ms is None else ms
        fake.scripts = [[
            ("item/completed", {"threadId": "T-1", "turnId": "t-%d" % (fake._n + 1), "completedAtMs": ms,
                                "item": {"type": "userMessage", "id": "u-cut",
                                         "content": [{"type": "text", "text": "run the synthetic build"}]}}),
            ("item/started", {"threadId": "T-1", "turnId": "t-%d" % (fake._n + 1), "startedAtMs": ms + 1000,
                              "item": {"type": "commandExecution", "id": "c-cut", "command": "make synthetic",
                                       "cwd": "/TESTDIR", "status": "inProgress"}})]]
        if be is None:
            be, _, tmp = build(factory=lambda: fake)
            sid = be.spawn("web", "/TESTDIR")
        path = Path(be.transcript_path(sid))
        n = len(self._recs(path)) if path.exists() else 0
        self.assertTrue(be.send(sid, "run the synthetic build"))
        self.assertTrue(until(lambda: path.exists() and len(self._recs(path)) == n + 2 and be.busy(sid)))
        turn_id = "t-%d" % fake._n
        self.addCleanup(lambda: fake.turn_queues[turn_id].put(note("turn/completed", {
            "threadId": "T-1", "turn": {"id": turn_id, "items": [], "status": "completed"}})))
        return be, sid, tmp, path

    def _recs(self, path):
        return [json.loads(l) for l in Path(path).read_text().splitlines() if l.strip()]

    def _row(self, tmp, sid):
        return json.loads((Path(tmp) / "codex" / "registry.json").read_text())[sid]

    def _ended(self, path, sid):
        parsed = em.parse_session(str(path), rompuuid=sid, name="web", dir="/TESTDIR",
                                  candidate_files=[str(path)], sdk_human=True)
        return [t["ended"] for t in parsed["turns"]]

    def test_an_open_turn_is_what_a_kernel_exit_cuts(self):
        be, sid, tmp, _ = self._cut_mid_turn()
        self.assertEqual(be.inflight_turns(), [{"sid": sid, "name": "web", "backend": "codex"}],
                         "what the dying kernel's cut row names (kernel _drain_and_exit)")
        mark = self._row(tmp, sid)["turn"]
        self.assertEqual((mark["id"], mark["tid"]), ("t-1", "T-1"), "the row names the accepted turn and its thread")
        self.assertIsNone(mark["after"], "a thread's first turn begins at the file's start")
        be2 = cb.CodexBackend(tmp, client_factory=lambda: FakeClient(), log=lambda m: None)
        self.assertEqual(be2.inflight_turns(), [], "nothing is open on the new app-server")

    def test_the_next_load_ends_a_cut_turn_loudly(self):
        _, sid, tmp, path = self._cut_mid_turn()
        logs = []
        fake2 = FakeClient()
        be2 = cb.CodexBackend(tmp, client_factory=lambda: fake2, log=logs.append)
        self.assertFalse(be2.busy(sid), "nothing runs the cut turn on the new app-server")
        err = be2.launch_error(sid)
        self.assertIsNotNone(err, "the restart cut a turn and the next kernel said nothing")
        self.assertIn("restarted", err["text"])
        self.assertNotIn("noRetry", err, "on a launch error noRetry is the mark `romp compact --wait` reads as a "
                                         "compaction's end, which this is not")
        last = self._recs(path)[-1]
        self.assertEqual(last["type"], "assistant")
        self.assertEqual(last["message"]["stop_reason"], "end_turn", "the file's turn must end, or the chat reads Working")
        self.assertTrue(last.get("isApiErrorMessage"))
        self.assertIs(last.get("rompNoRetry"), True, "the record the kernel's auto-retry decides from says nothing retries it")
        self.assertEqual(last["message"]["content"][0]["text"], cb.CodexBackend.CUT_TURN_TEXT)
        self.assertEqual(self._ended(path, sid), [True])
        self.assertIsNone(self._row(tmp, sid)["turn"], "the mark is off the row")
        self.assertTrue(any("was cut by a kernel restart" in l for l in logs), logs)
        self.assertEqual(fake2.calls, [], "the settle asks nothing of the new app-server")
        # a second load has nothing left to end
        n = len(self._recs(path))
        cb.CodexBackend(tmp, client_factory=lambda: FakeClient(), log=lambda m: None)
        self.assertEqual(len(self._recs(path)), n, "a second restart re-settled a turn already ended")
        # the next prompt opens a turn of its own instead of being absorbed into the cut one
        self.assertTrue(be2.send(sid, "and the next thing"))
        self.assertTrue(until(lambda: not be2.busy(sid) and not be2.pending_queued(sid)))
        self.assertTrue(until(lambda: self._recs(path)[-1]["message"].get("stop_reason") == "end_turn"
                              and "next thing" in json.dumps(self._recs(path)[-1])))
        self.assertEqual(self._ended(path, sid), [True, True])
        self.assertIsNone(be2.launch_error(sid), "the next accepted turn clears the notice")
        self.assertIsNone(self._row(tmp, sid)["turn"], "and the row stops naming that turn once it ends")
        be2.kill(sid)

    def test_a_turn_that_finished_before_the_restart_is_not_called_cut(self):
        be, fake, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, "hello"))
        self.assertTrue(until(lambda: _lock_free(be, sid)))
        self.assertIsNone(self._row(tmp, sid).get("turn"), "a turn's end clears the row's mark")
        path = Path(be.transcript_path(sid))
        n = len(self._recs(path))
        be2 = cb.CodexBackend(tmp, client_factory=lambda: fake, log=lambda m: None)
        self.assertIsNone(be2.launch_error(sid))
        self.assertEqual(len(self._recs(path)), n)

    def test_a_finished_turn_whose_clear_failed_is_not_called_cut(self):
        # the review's case: the turn's end record lands, then the row's clear fails (a full disk), so the row still
        # names the turn. The transcript says it ended, and the load drops the mark without writing a thing
        be, fake, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        logs = []
        real = be._save_registry

        def save(s, *, fields=(), **k):
            if "turn" in fields and "launchError" not in fields:   # the turn's end, not its acknowledgement
                raise OSError(errno.ENOSPC, "No space left on device")
            return real(s, fields=fields, **k)
        be._save_registry = save
        be.log = logs.append
        self.assertTrue(be.send(sid, "hello"))
        self.assertTrue(until(lambda: _lock_free(be, sid)))
        self.assertTrue(any(l.startswith("turn end registry save (web)") for l in logs), logs)
        self.assertEqual(self._row(tmp, sid)["turn"]["id"], "t-1", "fixture: the failed clear left the mark")
        path = Path(be.transcript_path(sid))
        before = path.read_text()
        logs2 = []
        be2 = cb.CodexBackend(tmp, client_factory=lambda: fake, log=logs2.append)
        self.assertIsNone(be2.launch_error(sid), "a finished turn read as cut: a false notice")
        self.assertEqual(path.read_text(), before, "nothing is written over a turn that ended")
        self.assertIsNone(self._row(tmp, sid)["turn"], "the stale mark is dropped")
        self.assertTrue(any("had ended before the restart" in l for l in logs2), logs2)

    def test_a_finished_turns_stale_mark_whose_drop_fails_is_dropped_by_a_later_load(self):
        # the second verify pass of this lane's fold (2026-09-23): a finished turn's clear fails, and so does the
        # load's save that drops the stale mark; the log must not claim the mark was dropped, and a later load with
        # a working save drops it without writing a thing
        be, fake, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        logs = []
        self._fail_turn_clears(be, logs)
        self.assertTrue(be.send(sid, "hello"))
        self.assertTrue(until(lambda: _lock_free(be, sid)))
        self.assertEqual(self._row(tmp, sid)["turn"]["id"], "t-1", "fixture: the failed clear left the mark")
        path = Path(be.transcript_path(sid))
        before = path.read_text()
        real = cb.CodexBackend._save_registry

        def refuse_the_drop(self_, s, *, fields=(), **k):
            if tuple(fields) == ("turn",):
                raise OSError(errno.ENOSPC, "No space left on device")
            return real(self_, s, fields=fields, **k)
        logs2 = []
        with mock.patch.object(cb.CodexBackend, "_save_registry", refuse_the_drop):
            cb.CodexBackend(tmp, client_factory=lambda: fake, log=logs2.append)
        self.assertTrue(any("its stale mark could not be dropped" in l for l in logs2), logs2)
        self.assertFalse(any("its stale mark was dropped" in l for l in logs2), "no claim of a drop that failed")
        self.assertEqual(self._row(tmp, sid)["turn"]["id"], "t-1", "the mark stays for the next load")
        logs3 = []
        be3 = cb.CodexBackend(tmp, client_factory=lambda: fake, log=logs3.append)
        self.assertIsNone(self._row(tmp, sid)["turn"], "the later load drops it")
        self.assertIsNone(be3.launch_error(sid), "and calls nothing cut")
        self.assertEqual(path.read_text(), before, "nothing is written over a turn that ended")

    def test_a_death_between_the_end_record_and_the_clear_is_not_called_cut(self):
        # the other face (the review's probe): the row as the dying kernel left it when it exited after the end
        # record's write and before the clear's, rebuilt from the mark the row carried while the turn ran
        be, sid, tmp, path = self._cut_mid_turn()
        fake = be._client
        mark = self._row(tmp, sid)["turn"]
        ms = int(time.time() * 1000)
        fake.turn_queues["t-1"].put(note("item/completed", {"threadId": "T-1", "turnId": "t-1", "completedAtMs": ms,
                                                            "item": {"type": "agentMessage", "id": "a-fin",
                                                                     "text": "the synthetic build passed"}}))
        fake.turn_queues["t-1"].put(note("turn/completed", {"threadId": "T-1",
                                                            "turn": {"id": "t-1", "items": [], "status": "completed"}}))
        self.assertTrue(until(lambda: _lock_free(be, sid)))
        self.assertEqual(self._recs(path)[-1]["message"]["stop_reason"], "end_turn", "fixture: the end record landed")
        rows = json.loads((Path(tmp) / "codex" / "registry.json").read_text())
        rows[sid]["turn"] = mark
        (Path(tmp) / "codex" / "registry.json").write_text(json.dumps(rows))
        before = path.read_text()
        be2 = cb.CodexBackend(tmp, client_factory=lambda: FakeClient(), log=lambda m: None)
        self.assertIsNone(be2.launch_error(sid))
        self.assertEqual(path.read_text(), before, "no second end record after an ended turn")
        self.assertIsNone(self._row(tmp, sid)["turn"])

    def test_a_turn_accepted_before_its_first_record_is_still_cut(self):
        # the prompt was accepted and nothing of the turn reached the file: its last turn, the one before, ended.
        # The mark's anchor is what tells the two apart; a check of the file's last turn alone would drop the mark
        # and lose the prompt silently
        be, fake, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, "the first thing"))
        self.assertTrue(until(lambda: _lock_free(be, sid)))
        path = Path(be.transcript_path(sid))
        n = len(self._recs(path))
        fake.hold_open = True
        fake.scripts = [[]]
        self.assertTrue(be.send(sid, "a second thing, cut before any record"))
        self.assertTrue(until(lambda: be.busy(sid) and self._row(tmp, sid)["turn"] is not None))
        self.addCleanup(lambda: fake.turn_queues["t-2"].put(note("turn/completed", {
            "threadId": "T-1", "turn": {"id": "t-2", "items": [], "status": "completed"}})))
        self.assertEqual(len(self._recs(path)), n, "fixture: nothing of the second turn is in the file")
        self.assertEqual(self._row(tmp, sid)["turn"]["after"], self._recs(path)[-1]["uuid"],
                         "the anchor is the file's last record when the turn was accepted")
        be2 = cb.CodexBackend(tmp, client_factory=lambda: FakeClient(), log=lambda m: None)
        self.assertIsNotNone(be2.launch_error(sid), "the cut turn left no record and no notice either")
        self.assertIs(self._recs(path)[-1].get("rompNoRetry"), True)

    def test_the_notice_sorts_after_a_tail_stamped_ahead_of_the_clock(self):
        # a loading kernel whose clock is behind the file's tail (skew): the notice took the clock, sorted before the
        # turn's own records, and ended nothing, so the chat still read Working. The normalizer's floor is seeded
        # from the file's newest record
        _, sid, tmp, path = self._cut_mid_turn(ms=int(time.time() * 1000) + 3600 * 1000)
        cb.CodexBackend(tmp, client_factory=lambda: FakeClient(), log=lambda m: None)
        recs = self._recs(path)
        self.assertIs(recs[-1].get("rompNoRetry"), True)
        self.assertGreaterEqual(recs[-1]["timestamp"], max(r["timestamp"] for r in recs[:-1]))
        self.assertEqual(self._ended(path, sid), [True], "the notice must END the turn, not sort into the middle of it")

    def test_a_mark_from_an_earlier_conversation_is_dropped(self):
        # a stale mark (a failed clear) that outlived a clear: the row names a newer thread, which no open turn
        # allows, so the mark is dropped without reading a transcript it does not belong to
        be, fake, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, "hello"))
        self.assertTrue(until(lambda: _lock_free(be, sid)))
        rows = json.loads((Path(tmp) / "codex" / "registry.json").read_text())
        rows[sid]["turn"] = {"id": "t-old", "tid": "T-OLDER", "at": time.time() - 60, "after": "no-such-uuid"}
        (Path(tmp) / "codex" / "registry.json").write_text(json.dumps(rows))
        path = Path(be.transcript_path(sid))
        before = path.read_text()
        be2 = cb.CodexBackend(tmp, client_factory=lambda: fake, log=lambda m: None)
        self.assertIsNone(be2.launch_error(sid))
        self.assertEqual(path.read_text(), before)
        self.assertIsNone(self._row(tmp, sid)["turn"])

    def _fail_turn_clears(self, be, logs):
        """The row's clear of a turn's mark fails (a full disk); every other registry write lands."""
        real = be._save_registry

        def save(s, *, fields=(), **k):
            if "turn" in fields and "launchError" not in fields:   # the turn's end, not its acknowledgement
                raise OSError(errno.ENOSPC, "No space left on device")
            return real(s, fields=fields, **k)
        be._save_registry = save
        be.log = logs.append

    def test_a_notice_that_fails_to_write_keeps_the_mark_for_the_next_load(self):
        # the review of this lane (2026-09-23): the settle's transcript write failed and the row dropped the mark
        # anyway, so the notice was written zero times, the turn stayed open and no later load could retry
        _, sid, tmp, path = self._cut_mid_turn()
        before = path.read_bytes()
        logs = []
        with mock.patch.object(cb.CodexBackend, "_append",
                               side_effect=OSError(errno.EACCES, "Permission denied")):
            be2 = cb.CodexBackend(tmp, client_factory=lambda: FakeClient(), log=logs.append)
        self.assertEqual(path.read_bytes(), before, "fixture: nothing reached the transcript")
        self.assertEqual(self._row(tmp, sid)["turn"]["id"], "t-1", "the mark was dropped with no notice written")
        self.assertIsNotNone(be2.launch_error(sid), "the launch error is still saved")
        self.assertEqual(self._row(tmp, sid)["launchError"]["text"], cb.CodexBackend.CUT_TURN_TEXT)
        self.assertIsNone(be2._session(sid).norm, "the normalizer the failed write advanced is rebuilt from the file")
        self.assertTrue(any("could NOT be written" in l for l in logs), logs)
        self.assertFalse(any("ended with a notice" in l for l in logs), "the log claimed a notice that never landed")
        self.assertEqual(self._ended(path, sid), [False], "fixture: the turn is still open")
        # the next load, with a working disk, writes the notice once
        logs3 = []
        cb.CodexBackend(tmp, client_factory=lambda: FakeClient(), log=logs3.append)
        recs = self._recs(path)
        self.assertEqual(len(recs), len(before.splitlines()) + 1)
        self.assertIs(recs[-1].get("rompNoRetry"), True)
        self.assertEqual(self._ended(path, sid), [True])
        self.assertIsNone(self._row(tmp, sid)["turn"], "the mark leaves the row with the notice")
        self.assertTrue(any("ended with a notice" in l for l in logs3), logs3)

    def test_a_torn_multibyte_tail_still_ends_the_cut_turn_with_a_notice(self):
        # the review of this lane (2026-09-23): a write cut off at the exit left one byte of a multibyte character at
        # the tail. Both transcript scans decoded strictly and raised UnicodeDecodeError (not an OSError), so the load
        # wrote no notice and dropped the mark. The torn line is unparseable and skipped, the way the kernel reads
        _, sid, tmp, path = self._cut_mid_turn()
        with open(path, "ab") as f:
            f.write(b'{"type":"assistant","uuid":"torn-1","message":{"content":[{"type":"text","text":"caf\xc3')
        logs = []
        be2 = cb.CodexBackend(tmp, client_factory=lambda: FakeClient(), log=logs.append)
        recs = [json.loads(l) for l in path.read_text(errors="replace").splitlines()
                if l.strip() and not l.startswith('{"type":"assistant","uuid":"torn-1"')]
        self.assertIs(recs[-1].get("rompNoRetry"), True, logs)
        self.assertEqual(recs[-1]["message"]["content"][0]["text"], cb.CodexBackend.CUT_TURN_TEXT)
        self.assertEqual(self._ended(path, sid), [True], "the cut turn must end despite the torn tail")
        self.assertIsNone(self._row(tmp, sid)["turn"])
        self.assertIsNotNone(be2.launch_error(sid))
        self.assertTrue(any("ended mid-line" in l for l in logs), "the torn line is closed before the notice lands")
        self.assertFalse(any("cannot show whether it ended" in l for l in logs),
                         "the finished-turn scan read past the torn line instead of giving up on the file")

    def test_a_later_turn_that_finished_before_its_clear_failed_is_not_called_cut(self):
        # the anchored path (the review of this lane, 2026-09-23): every finished-turn case ran a thread's first turn,
        # whose anchor is None (a scan from the file's start), so a broken anchor match passed them all. Turn 1 runs
        # to completion; turn 2 finishes and its clear fails, so the mark carries turn 1's last record as its anchor
        be, fake, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, "the first thing"))
        self.assertTrue(until(lambda: _lock_free(be, sid)))
        path = Path(be.transcript_path(sid))
        first_last = self._recs(path)[-1]["uuid"]
        logs = []
        self._fail_turn_clears(be, logs)
        self.assertTrue(be.send(sid, "the second thing"))
        self.assertTrue(until(lambda: _lock_free(be, sid)))
        self.assertEqual(len(fake.called("turn_start")), 2)
        self.assertTrue(any(l.startswith("turn end registry save (web)") for l in logs), logs)
        mark = self._row(tmp, sid)["turn"]
        self.assertEqual(mark["id"], "t-2", "fixture: the failed clear left the second turn's mark")
        self.assertEqual(mark["after"], first_last, "the anchor is the first turn's last record")
        self.assertEqual(self._ended(path, sid), [True, True], "fixture: both turns ended in the file")
        before = path.read_text()
        logs2 = []
        be2 = cb.CodexBackend(tmp, client_factory=lambda: FakeClient(), log=logs2.append)
        self.assertIsNone(be2.launch_error(sid), "a finished later turn read as cut: a false notice")
        self.assertEqual(path.read_text(), before, "nothing is written over a turn that ended")
        self.assertIsNone(self._row(tmp, sid)["turn"], "the stale mark is dropped")
        self.assertTrue(any("had ended before the restart" in l for l in logs2), logs2)

    def test_a_completed_turn_with_no_final_reply_whose_clear_failed_is_not_called_cut(self):
        # #2052's review (2026-09-23) pinned a known false notice here: a turn that completes on a command, with no
        # final reply held, got no end record (codex_events ThreadNormalizer._turn_completed flushed only what was
        # held), so the load, which recognizes a finished turn by its end record, settled a lost clear on it as a
        # cut. _turn_completed now writes an empty end record when nothing is held (2026-09-23, the post-merge review
        # of the restart-cut fix), and this test flips as planned: the reload writes nothing and drops the mark, as
        # for a turn that ends on a reply
        be, fake, tmp = build()
        sid = be.spawn("web", "/TESTDIR")
        ms = int(time.time() * 1000) - 2000
        fake.scripts = [[
            ("item/completed", {"threadId": "T-1", "turnId": "t-1", "completedAtMs": ms,
                                "item": {"type": "userMessage", "id": "u-cmd",
                                         "content": [{"type": "text", "text": "run the synthetic build"}]}}),
            ("item/started", {"threadId": "T-1", "turnId": "t-1", "startedAtMs": ms + 100,
                              "item": {"type": "commandExecution", "id": "c-cmd", "command": "make synthetic",
                                       "cwd": "/TESTDIR", "status": "inProgress"}}),
            ("item/completed", {"threadId": "T-1", "turnId": "t-1", "completedAtMs": ms + 200,
                                "item": {"type": "commandExecution", "id": "c-cmd", "command": "make synthetic",
                                         "cwd": "/TESTDIR", "status": "completed", "exitCode": 0,
                                         "aggregatedOutput": "ok"}})]]      # turn/completed(completed) follows
        logs = []
        self._fail_turn_clears(be, logs)
        self.assertTrue(be.send(sid, "run the synthetic build"))
        self.assertTrue(until(lambda: _lock_free(be, sid)))
        self.assertTrue(any(l.startswith("turn end registry save (web)") for l in logs), logs)
        path = Path(be.transcript_path(sid))
        self.assertTrue(cb._events.ends_turn(self._recs(path)[-1]), "the completion wrote its own end record")
        self.assertEqual(self._ended(path, sid), [True])
        self.assertEqual(self._row(tmp, sid)["turn"]["id"], "t-1", "fixture: the failed clear left the mark")
        before = path.read_text()
        logs2 = []
        be2 = cb.CodexBackend(tmp, client_factory=lambda: FakeClient(), log=logs2.append)
        self.assertEqual(path.read_text(), before, "nothing is written over a turn that ended")
        self.assertIsNone(be2.launch_error(sid), "a finished turn read as cut: a false notice")
        self.assertIsNone(self._row(tmp, sid)["turn"], "the stale mark is dropped")
        self.assertTrue(any("had ended before the restart" in l for l in logs2), logs2)

    def test_a_kill_whose_interrupt_never_lands_is_cut_at_the_exit_and_noticed_at_the_load(self):
        # the review of this lane (2026-09-23): the load settles a dead row's mark (a kill whose interrupt never
        # landed leaves the turn open), and the exit's cut row skipped dead sessions, so the ledger counted a clean
        # restart over a turn the next load called cut. Both halves now agree
        class DeafClient(FakeClient):
            def turn_interrupt(self, tid, turn_id):
                self._rec("turn_interrupt", tid, turn_id)       # queues nothing: the interrupt never lands

        fake = DeafClient()
        with mock.patch.object(cb, "WORKER_JOIN_TIMEOUT", 0.05):
            be, sid, tmp, path = self._cut_mid_turn(fake=fake)
            self.assertTrue(be.kill(sid))
        self.assertEqual(len(fake.called("turn_interrupt")), 1, "fixture: the kill asked")
        row = self._row(tmp, sid)
        self.assertIs(row["dead"], True)
        self.assertEqual(row["turn"]["id"], "t-1", "fixture: the turn is still open when the kernel exits")
        self.assertEqual(be.inflight_turns(), [{"sid": sid, "name": "web", "backend": "codex"}],
                         "the exit's cut row names the ended session's open turn")
        logs = []
        be2 = cb.CodexBackend(tmp, client_factory=lambda: FakeClient(), log=logs.append)
        last = self._recs(path)[-1]
        self.assertIs(last.get("rompNoRetry"), True, "the load writes the notice the cut row promised")
        self.assertEqual(self._ended(path, sid), [True])
        self.assertIsNone(self._row(tmp, sid)["turn"])
        self.assertIsNotNone(be2.launch_error(sid))
        self.assertTrue(any("was cut by a kernel restart: ended with a notice" in l for l in logs), logs)


LETTER = "the nightly build is green\n<!-- romp-msg-id: 17811.x -->"


class MidTurnSends(unittest.TestCase):
    # Codex holds a steer in memory until its next model call, and a Stop or its own exit drops it (2026-12-28, seen on
    # runtimes 0.153.3 to 0.177.1): send() had answered True, the queue was empty, and the model never got the words.
    class DyingClient(FakeClient):
        TID = "01a26885-0001-7ff1-928d-19e12fca19c2"

        def thread_start(self, params=None):
            self._rec("thread_start", params)
            return SimpleNamespace(thread=SimpleNamespace(id=self.TID), model="gpt-5-test")

        def next_turn_notification(self, turn_id):
            n = super().next_turn_notification(turn_id)
            if isinstance(n, BaseException):               # the SDK router's shape: the dead transport's error
                raise n
            return n

    def _open(self, prompt="run the long job"):
        # a turn that runs a command: its prompt has landed, and it reads nothing more by itself
        fake = self.DyingClient()
        be, _, tmp = build(factory=lambda: fake, log=lambda m: None)
        fake.hold_open = True
        fake.scripts = [self._reads("t-1", prompt)]
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, prompt))
        self.assertTrue(until(lambda: be._session(sid).turn_id == "t-1" and be.live_atoms(sid) == []))
        self.addCleanup(lambda: fake.turn_queues["t-1"].put(note("turn/completed", {
            "threadId": fake.TID, "turn": {"id": "t-1", "items": [], "status": "completed"}})))
        return be, fake, tmp, sid

    def _reads(self, turn, *texts):
        # the script of a turn that has read what opened it, and runs on
        return [("item/completed", {"threadId": self.DyingClient.TID, "turnId": turn, "completedAtMs": int(time.time() * 1000),
                                    "item": {"type": "userMessage", "id": "u-0-" + turn,
                                             "content": [{"type": "text", "text": t} for t in texts]}})]

    def _read(self, fake, n, text, turn="t-1"):
        # Codex reads steer number n: its user item, with the id the steer carried
        fake.turn_queues[turn].put(note("item/completed", {
            "threadId": fake.TID, "turnId": turn, "completedAtMs": int(time.time() * 1000),
            "item": {"type": "userMessage", "id": "u-%d" % (n + 1), "clientId": fake.steer_ids[n],
                     "content": [{"type": "text", "text": text}]}}))

    def _row(self, tmp, sid):
        return json.loads((Path(tmp) / "codex" / "registry.json").read_text())[sid]

    def _kept(self, tmp, sid):
        return [e["text"] for e in self._row(tmp, sid)["steered"]]

    def _starts(self, fake):
        return [[i["text"] for i in c[2]] for c in fake.called("turn_start")]

    def _record(self, tid, *rows):
        # Codex's own record of the thread: (role, text, millis) rows after its first
        made = int(tid.replace("-", "")[:12], 16) / 1000
        d = Path(os.environ["CODEX_HOME"]) / "sessions" / time.strftime("%Y/%m/%d", time.localtime(made))
        d.mkdir(parents=True, exist_ok=True)
        f = d / ("rollout-2026-12-11T00-00-00-%s.jsonl" % tid)
        self.addCleanup(f.unlink)
        f.write_text(json.dumps({"type": "session_meta", "payload": {"id": tid}}) + "\n" + "".join(
            json.dumps({"timestamp": cb._events._iso(ms, time.time), "type": "response_item", "payload": {
                "type": "message", "role": role, "content": [{"type": "input_text", "text": text}]}}) + "\n"
            for role, text, ms in rows) + "{\"timestamp\": \"torn, \"user\"")

    def test_a_stop_puts_what_the_turn_had_not_read_back_at_the_head_of_the_queue(self):
        be, fake, tmp, sid = self._open(prompt="ok")
        for text in ("ok", "ok", "only fix the typo in README", LETTER):
            self.assertTrue(be.send(sid, text))
        self.assertEqual(self._kept(tmp, sid), ["ok", "ok", "only fix the typo in README", LETTER], "on disk until read")
        self._read(fake, 0, "ok")                          # the first is read; its twin and the turn's own "ok" are not it
        self.assertTrue(until(lambda: len(self._kept(tmp, sid)) == 3), "a read message leaves the row")
        s = be._session(sid)
        with s.lock:                                       # one more, that Codex refused and the queue took
            s.queue.append("last"); s.queue_ids.append("q-last")
            be._save_registry(s, queue_append={"id": "q-last", "text": "last"})
        fake.hold_open = False
        self.assertTrue(be.interrupt(sid))
        self.assertTrue(until(lambda: _lock_free(be, sid) and not be.pending_queued(sid)))
        said = [t for start in self._starts(fake)[1:] for t in start]
        self.assertEqual(said, ["ok", "only fix the typo in README", LETTER, "last"], "each once, in the order sent")
        self.assertTrue(until(lambda: be.live_atoms(sid) == []), "each has its record, so no bubble is left over")
        row = self._row(tmp, sid)
        self.assertEqual((row["steered"], row["queue"]), ([], []))

    def test_a_turn_that_read_its_messages_sends_none_again(self):
        be, fake, tmp, sid = self._open()
        be.send(sid, "also check the docs")
        self._read(fake, 0, "also check the docs")
        fake.turn_queues["t-1"].put(note("turn/completed", {"threadId": fake.TID, "turn": {"id": "t-1", "status": "completed"}}))
        self.assertTrue(until(lambda: _lock_free(be, sid)))
        self.assertEqual(self._starts(fake), [["run the long job"]])
        self.assertEqual(self._kept(tmp, sid), [])

    def test_a_kernel_restart_sends_what_codex_had_not_read_and_nothing_it_had(self):
        be, fake, tmp, sid = self._open(prompt="ok")
        t0 = int(time.time() * 1000)
        for text in ("ok", "only fix the typo", "ok"):
            be.send(sid, text)
        # Codex read the first two and the kernel died before their notifications came; the prompt's own "ok" is older
        # than every steer, an answer that says the same is no reading, and the last line is torn
        self._record(fake.TID, ("user", "ok", t0 - 5000), ("assistant", "ok", t0 + 60000), ("user", "ok", t0 + 60000),
                     ("user", "only fix the typo", t0 + 60001))
        fake2 = self.DyingClient()
        be2 = cb.CodexBackend(tmp, client_factory=lambda: fake2, log=lambda m: None)
        self.assertTrue(until(lambda: self._starts(fake2)))
        self.assertEqual(self._starts(fake2), [["ok"]], "the one unread message opens a turn, once")
        self.assertTrue(until(lambda: _lock_free(be2, sid)))
        self.assertEqual(self._kept(tmp, sid), [])
        recs = [json.loads(line) for line in Path(be2.transcript_path(sid)).read_text().splitlines()]
        notice = next(i for i, r in enumerate(recs) if r.get("isApiErrorMessage"))
        self.assertEqual([t for r in recs[:notice] if r["type"] == "user" for t in be2._rec_texts(r)],
                         ["ok", "ok", "only fix the typo"], "what it had read is in the chat, before the notice")

    def test_a_dead_app_server_sends_what_codex_had_not_read_and_nothing_it_had(self):
        be, fake, tmp, sid = self._open()
        t0 = int(time.time() * 1000)
        be.send(sid, "read, but its item never came"); be.send(sid, "never read")
        self._record(fake.TID, ("user", "read, but its item never came", t0 + 60000))
        fake.hold_open = False
        fake.turn_queues["t-1"].put(RuntimeError("synthetic: the app-server closed stdout"))
        self.assertTrue(until(lambda: len(self._starts(fake)) == 2 and _lock_free(be, sid)))
        self.assertEqual(self._starts(fake)[1], ["never read"])

    def test_an_ended_session_gets_none_back_and_neither_does_its_revival(self):
        be, fake, tmp, sid = self._open()
        be.send(sid, "too late")
        self.assertTrue(be.kill(sid))
        self.assertEqual((self._kept(tmp, sid), self._row(tmp, sid)["queue"]), ([], []))
        self.assertTrue(be.resume("web", sid))
        self.assertEqual(be.pending_queued(sid), [])
        self.assertEqual(self._starts(fake), [["run the long job"]])

    def test_a_steer_refused_because_its_turn_ended_is_queued_once(self):
        # the turn ends while the request is out: its end has put the message back already, and send() must not again
        be, fake, tmp, sid = self._open()
        fake.hold_open = False

        def ends_first(tid, expected_turn_id, input_items):
            fake.turn_queues["t-1"].put(note("turn/completed", {"threadId": tid, "turn": {"id": "t-1", "status": "completed"}}))
            self.assertTrue(until(lambda: len(self._starts(fake)) == 2))
            raise RuntimeError("synthetic: no active turn to steer")
        fake.turn_steer = ends_first
        self.assertTrue(be.send(sid, "just in time"))
        self.assertTrue(until(lambda: _lock_free(be, sid)))
        self.assertEqual(self._starts(fake)[1:], [["just in time"]])

        def refused(tid, expected_turn_id, input_items):
            raise RuntimeError("synthetic: this turn takes no steer")
        fake.turn_steer = refused                          # a turn that refuses and runs on: queued at once, as before
        fake.hold_open = True
        fake.scripts = [self._reads("t-3", "a long one")]
        be.send(sid, "a long one"); self.assertTrue(until(lambda: be._session(sid).turn_id == "t-3" and not self._kept(tmp, sid)))
        be.send(sid, "wait for it")
        self.assertEqual((be.pending_queued(sid), self._kept(tmp, sid)), (["wait for it"], []))
        fake.hold_open = False
        be.interrupt(sid)
        self.assertTrue(until(lambda: _lock_free(be, sid) and len(self._starts(fake)) == 4))

    def test_a_message_sent_while_the_turn_is_being_started_keeps_its_place(self):
        # it waited in the queue for the whole turn, and one sent after it was steered past it (2026-12-28)
        fake = self.DyingClient()
        be, _, tmp = build(factory=lambda: fake, log=lambda m: None)
        sid = be.spawn("web", "/TESTDIR")
        start = fake.turn_start

        def typed_meanwhile(*a):
            fake.turn_start = start
            be.send(sid, "second")
            return start(*a)
        fake.turn_start = typed_meanwhile
        fake.hold_open = True
        fake.scripts = [self._reads("t-1", "first")]
        be.send(sid, "first")
        self.assertTrue(until(lambda: len(fake.steer_ids) == 1))
        be.send(sid, "third")
        self.assertEqual([c[3][0]["text"] for c in fake.called("turn_steer")], ["second", "third"])
        self.assertTrue(until(lambda: self._kept(tmp, sid) == ["second", "third"]))
        self.assertEqual(be.pending_queued(sid), [])
        fake.hold_open = False
        be.interrupt(sid)
        self.assertTrue(until(lambda: _lock_free(be, sid) and len(self._starts(fake)) == 2))
        self.assertEqual(self._starts(fake), [["first"], ["second", "third"]])

    def test_a_letter_never_shares_a_record_with_what_the_user_typed(self):
        # the app-server files a turn's whole input as one user record, and a record with a letter's marker is that letter
        # to the chat and the board: the typed words beside it were nowhere (2026-12-28)
        fake = self.DyingClient()
        be, _, tmp = build(factory=lambda: fake, log=lambda m: None)
        sid = be.spawn("web", "/TESTDIR")
        be._ensure_worker = lambda s: None                 # hold the worker so all of them queue
        for text in ("fix the login page", "and its test", LETTER, "thanks"):
            be.send(sid, text)
        be._session(sid).echoes = []                       # as after a restart, which brings back the queue alone
        del be._ensure_worker
        fake.hold_open = True
        fake.scripts = [[]]
        be.wake(sid)
        self.assertTrue(until(lambda: len(fake.steer_ids) == 2))
        opened = ["fix the login page", "and its test"]
        self.assertEqual(self._starts(fake), [opened], "one speaker opens the turn")
        self.assertEqual([c[3][0]["text"] for c in fake.called("turn_steer")], [LETTER, "thanks"], "the rest follow it in")
        self.assertEqual(self._kept(tmp, sid), opened + [LETTER, "thanks"], "kept until read, like any mid-turn message")
        self.assertEqual([a["_echo_text"] for a in be.live_atoms(sid)], opened + [LETTER, "thanks"], "and shown until then")
        (method, item), = self._reads("t-1", *opened)
        item["item"]["clientId"] = fake.called("turn_start")[0][3]["clientUserMessageId"]
        fake.turn_queues["t-1"].put(note(method, item))
        self.assertTrue(until(lambda: self._kept(tmp, sid) == [LETTER, "thanks"]), "one item lands all that opened the turn")
        self._read(fake, 0, LETTER); self._read(fake, 1, "thanks")
        self.assertTrue(until(lambda: self._kept(tmp, sid) == [] and be.live_atoms(sid) == []))
        be.interrupt(sid)
        self.assertTrue(until(lambda: _lock_free(be, sid)))
        self.assertEqual(len(self._starts(fake)), 1)

    def test_a_notice_of_romps_never_shares_a_record_with_what_the_user_typed(self):
        # event_model files the whole record under romp: the typed words read as a part of the notice (2026-12-28)
        notice = "The watch you armed fired.\n\n<!-- romp-injected --><!-- romp-system -->"
        be, fake, tmp, sid = self._open()
        for text in (notice, notice, "leave that, fix the login page", LETTER):
            be.send(sid, text)
        fake.scripts = [self._reads("t-2", notice, notice)]
        be.interrupt(sid)
        self.assertTrue(until(lambda: len(fake.steer_ids) == 6))
        self.assertEqual(self._starts(fake)[1], [notice, notice])
        self.assertEqual([c[3][0]["text"] for c in fake.called("turn_steer")][4:], ["leave that, fix the login page", LETTER])
        fake.turn_queues["t-2"].put(note("turn/completed", {"threadId": fake.TID, "turn": {"id": "t-2", "status": "completed"}}))
        fake.hold_open = False
        self.assertTrue(until(lambda: _lock_free(be, sid) and not be.pending_queued(sid)))

    def test_a_message_sent_as_the_turn_opens_goes_behind_what_waited(self):
        # send() saw the open turn and steered at once, past what the worker had yet to hand over (2026-12-28)
        fake = self.DyingClient()
        be, _, tmp = build(factory=lambda: fake, log=lambda m: None)
        sid = be.spawn("web", "/TESTDIR")
        be._ensure_worker = lambda s: None
        for text in ("typed", LETTER, "and then this"):
            be.send(sid, text)
        del be._ensure_worker
        steer = fake.turn_steer

        def typed_meanwhile(*a):
            fake.turn_steer = steer
            self.assertTrue(be.send(sid, "stop, do the other thing"))
            return steer(*a)
        fake.turn_steer = typed_meanwhile
        fake.hold_open = True
        fake.scripts = [self._reads("t-1", "typed")]
        be.wake(sid)
        self.assertTrue(until(lambda: len(fake.called("turn_steer")) == 3))
        be.send(sid, "last")
        order = [LETTER, "and then this", "stop, do the other thing", "last"]
        self.assertEqual([c[3][0]["text"] for c in fake.called("turn_steer")], order)
        self.assertTrue(until(lambda: self._kept(tmp, sid) == order))
        be.kill(sid)

    def _unread(self, prompt="fix the README"):
        # a turn that compacts before it reads what opened it
        fake = self.DyingClient()
        be, _, tmp = build(factory=lambda: fake, log=lambda m: None)
        fake.hold_open = True
        fake.scripts = [[]]
        sid = be.spawn("web", "/TESTDIR")
        self.assertTrue(be.send(sid, prompt))
        self.assertTrue(until(lambda: be._session(sid).turn_id == "t-1" and self._kept(tmp, sid) == [prompt]), "on disk until read")
        fake.hold_open = False
        return be, fake, tmp, sid

    def test_a_turn_stopped_before_it_read_what_opened_it_gives_it_back(self):
        # Codex writes the opening text into the thread once the compaction before it is done, which can take minutes: a
        # Stop, a restart or a crash meanwhile lost the message (2026-12-28, seen on runtime 0.169.0)
        be, fake, tmp, sid = self._unread()
        be.send(sid, "and the docs")
        self.assertTrue(be.interrupt(sid))
        self.assertTrue(until(lambda: len(self._starts(fake)) == 2 and _lock_free(be, sid)))
        self.assertEqual(self._starts(fake)[1:], [["fix the README", "and the docs"]], "once, in the order sent")
        self.assertEqual((self._kept(tmp, sid), be.pending_queued(sid), be.live_atoms(sid)), ([], [], []))

        be, fake, tmp, sid = self._unread()
        fake.turn_queues["t-1"].put(RuntimeError("synthetic: the app-server closed stdout"))
        self.assertTrue(until(lambda: len(self._starts(fake)) == 2 and _lock_free(be, sid)))
        self.assertEqual(self._starts(fake)[1:], [["fix the README"]])

        be, fake, tmp, sid = self._unread()
        fake2 = self.DyingClient()
        fake2.hold_open = True
        fake2.scripts = [[]]
        be2 = cb.CodexBackend(tmp, client_factory=lambda: fake2, log=lambda m: None)
        self.assertTrue(until(lambda: self._starts(fake2) == [["fix the README"]] and be2.live_atoms(sid)))
        self.assertEqual([a["_echo_text"] for a in be2.live_atoms(sid)], ["fix the README"], "and the chat shows it meanwhile")
        be2.kill(sid)
        fake.turn_queues["t-1"].put(RuntimeError("synthetic: the end of the first kernel"))

    def test_what_codex_read_as_it_exited_is_in_the_chat_and_not_sent_again(self):
        # runtime 0.177.1 takes the opening text into its own record as it stops: the model has it, so the chat must too
        be, fake, tmp, sid = self._unread()
        self._record(fake.TID, ("user", "fix the README", int(time.time() * 1000) + 5))
        fake.turn_queues["t-1"].put(RuntimeError("synthetic: the app-server closed stdout"))
        self.assertTrue(until(lambda: self._kept(tmp, sid) == [] and be._session(sid).turn_id is None and be.live_atoms(sid) == []))
        said = [json.dumps(r["message"]["content"]) for r in _records(tmp, tid=fake.TID) if r["type"] in ("user", "assistant")]
        self.assertEqual(["fix the README" in t for t in said], [True, False], "the message, then the notice that ends its turn")
        self.assertEqual((self._starts(fake), be.pending_queued(sid)), ([["fix the README"]], []))

    def test_a_turn_that_ran_to_its_end_never_opens_again_with_the_same_text(self):
        # whatever became of the text: put back at every end, it would be sent for ever
        for status in ("completed", "failed"):
            with self.subTest(status=status):
                be, fake, tmp, sid = self._unread()
                fake.turn_queues["t-1"].put(note("turn/completed", {"threadId": fake.TID, "turn": {"id": "t-1", "status": status}}))
                self.assertTrue(until(lambda: self._kept(tmp, sid) == [] and _lock_free(be, sid)))
                self.assertEqual((self._starts(fake), be.pending_queued(sid)), ([["fix the README"]], []))

    def _mailed(self, be, back=None):
        # the kernel's hook: it notes what the backend gives back, and answers as the mail server does
        given = []
        be.postal_restore = lambda sid, mids: (given.append((sid, mids)), set(mids) if back is None else back())[1]
        return given

    def test_an_ended_sessions_unread_letters_go_back_to_the_mail_server(self):
        # their senders had been told read, and nobody ever read them (2026-12-28)
        def letter(n):
            return "letter %d\n<!-- romp-msg-id: 1781%d.x -->" % (n, n)
        be, fake, tmp, sid = self._open()
        given = self._mailed(be)
        be.send(sid, letter(1)); be.send(sid, letter(2)); be.send(sid, "typed, steered")
        self._read(fake, 0, letter(1))                     # Codex has read the first: it stays read
        self.assertTrue(until(lambda: letter(1) not in self._kept(tmp, sid)))
        steer, fake.turn_steer = fake.turn_steer, None     # a turn that takes no steer: these two queue
        be.send(sid, letter(3)); be.send(sid, "typed, queued")
        fake.turn_steer = steer
        self.assertTrue(be.kill(sid))
        self.assertTrue(until(lambda: len(given) == 2))
        self.assertEqual(given, [(sid, ["17812.x"]), (sid, ["17813.x"])], "by id, in the order they came")
        self.assertEqual(([e["text"] for e in self._row(tmp, sid)["queue"]], self._kept(tmp, sid)), (["typed, queued"], []))
        fake.hold_open = False
        be.resume("web", sid)
        self.assertTrue(until(lambda: len(self._starts(fake)) == 2 and _lock_free(be, sid)))
        self.assertEqual(self._starts(fake)[1], ["typed, queued"], "the revive reads none of them a second time")
        self.assertEqual([a["_echo_text"] for a in be.live_atoms(sid)], ["typed, steered"])

    def test_a_letter_that_opened_a_turn_goes_back_only_if_the_turn_never_read_it(self):
        be, fake, tmp, sid = self._unread(prompt=LETTER)
        given = self._mailed(be)
        be.kill(sid)
        self.assertTrue(until(lambda: given == [(sid, ["17811.x"])]))
        be, fake, tmp, sid = self._open(prompt=LETTER)
        given = self._mailed(be)
        worker = be._session(sid).worker
        be.kill(sid)
        self.assertTrue(until(lambda: not worker.is_alive()))
        self.assertEqual((given, self._row(tmp, sid)["queue"]), ([], []))

    def test_a_letter_the_mail_server_cannot_take_waits_for_a_revive(self):
        def down():
            raise OSError("synthetic: connection refused")
        for answer in (down, set):                         # it cannot be asked; or the letter is another machine's
            be, fake, tmp, sid = self._open()
            given = self._mailed(be, back=answer)
            be.send(sid, LETTER)
            be.kill(sid)
            self.assertTrue(until(lambda: given and be.pending_queued(sid) == [LETTER]))
            self.assertEqual([e["text"] for e in self._row(tmp, sid)["queue"]], [LETTER])
            fake.hold_open = False
            be.resume("web", sid)
            self.assertTrue(until(lambda: len(self._starts(fake)) == 2 and _lock_free(be, sid)))
            self.assertEqual((self._starts(fake)[1], len(given)), ([LETTER], 1))

    def test_a_kernel_that_stops_as_it_hands_the_letters_back_leaves_them_queued(self):
        # each leaves the row once the mail server has it: dropped first, one asked about as the kernel stopped was nowhere
        be, fake, tmp, sid = self._open()
        be.send(sid, LETTER); be.send(sid, LETTER.replace("17811", "17812"))
        rows = []
        be.postal_restore = lambda sid_, mids: (rows.append(len(self._row(tmp, sid)["queue"])), set(mids))[1]
        be.kill(sid)
        self.assertTrue(until(lambda: self._row(tmp, sid)["queue"] == [] and be.pending_queued(sid) == []))
        self.assertEqual(rows, [2, 1])

    def test_a_revive_before_the_turn_has_ended_keeps_the_letters(self):
        be, fake, tmp, sid = self._open()
        given = self._mailed(be)
        be.send(sid, LETTER); be.send(sid, "typed")
        stop, fake.turn_interrupt = fake.turn_interrupt, lambda *a: None     # the interrupt takes its time
        with mock.patch.object(cb, "WORKER_JOIN_TIMEOUT", 0.05):
            be.kill(sid)
        be.resume("web", sid)
        fake.hold_open = False
        stop(fake.TID, "t-1")
        self.assertTrue(until(lambda: len(self._starts(fake)) == 2 and _lock_free(be, sid)))
        self.assertEqual((self._starts(fake)[1], given), ([LETTER], []), "read once, by the revived session")
        be.kill(sid)

    def test_a_letter_whose_session_ends_under_the_request_goes_back_once(self):
        # the end has given it back already: a refusal now would have the mail server send it anew
        be, fake, tmp, sid = self._open()
        given = self._mailed(be)

        def ends_first(*a):
            be.kill(sid)
            self.assertTrue(until(lambda: given))
            raise RuntimeError("synthetic: no active turn to steer")
        fake.turn_steer = ends_first
        self.assertTrue(be.send(sid, LETTER))
        self.assertEqual((given, be.pending_queued(sid)), ([(sid, ["17811.x"])], []))
        be.resume("web", sid)
        self.assertEqual(len(self._starts(fake)), 1)


class ContextBattery(unittest.TestCase):
    def test_the_fill_outlives_a_kernel_restart_and_ends_with_a_compaction_or_a_clear(self):
        be, fake, tmp = build(log=lambda m: None)
        sid = be.spawn("web", "/TESTDIR")
        def turn():
            be.send(sid, "hello")
            self.assertTrue(until(lambda: _lock_free(be, sid) and be.live_sessions()[sid]["context"] == 20))
        def restarted():
            return cb.CodexBackend(tmp, client_factory=lambda: FakeClient(), log=lambda m: None).live_sessions()[sid]["context"]
        turn()
        self.assertEqual(restarted(), 20, "the reading stands before the next turn")
        self.assertEqual(be.compact(sid), "")
        for status in ("active", "idle"):
            fake.push_global("thread/status/changed", {"threadId": "T-1", "status": {"type": status}})
        self.assertTrue(until(lambda: be.compacting(sid) is False))
        self.assertIsNone(be.live_sessions()[sid]["context"], "the old fill stood after the compaction, as if nothing happened")
        self.assertIsNone(restarted())
        turn()
        self.assertEqual(be.clear(sid), "")
        self.assertIsNone(be.live_sessions()[sid]["context"])
        self.assertIsNone(restarted(), "the cleared conversation's fill came back with the restart")


class TurnEndsPredicate(unittest.TestCase):
    """codex_events.ends_turn reads a record the way the transcript's parser does (2026-09-22)."""

    def test_the_records_that_end_a_turn(self):
        ev = cb._events
        self.assertTrue(ev.ends_turn({"type": "assistant", "message": {"stop_reason": "end_turn"}}))
        self.assertTrue(ev.ends_turn({"type": "assistant", "message": {"stop_reason": "stop_sequence"}}))
        self.assertTrue(ev.ends_turn({"type": "user", "message": {"content": [
            {"type": "text", "text": ev.INTERRUPT_TEXT}]}}))
        self.assertFalse(ev.ends_turn({"type": "assistant", "message": {"stop_reason": None}}))
        self.assertFalse(ev.ends_turn({"type": "user", "message": {"content": [{"type": "text", "text": "go on"}]}}))
        self.assertFalse(ev.ends_turn({"type": "system", "subtype": "compact_boundary"}),
                         "a compaction mid-turn is not the turn's end")
        for stop in ("end_turn", "stop_sequence", None):
            self.assertEqual(ev.ends_turn({"type": "assistant", "message": {"stop_reason": stop}}),
                             stop in em.END_STOPS, "mirrors the parser's END_STOPS")


def _models_cache(home, rows, name="models_cache.json"):
    """A synthetic Codex model cache: rows of (slug, context_window, max_context_window), in the shape Codex writes."""
    Path(home).mkdir(parents=True, exist_ok=True)
    models = [{"slug": s, "context_window": c, "max_context_window": m} for s, c, m in rows]
    (Path(home) / name).write_text(json.dumps({"fetched_at": "2026-01-01T00:00:00Z", "models": models}))


class ContextWindowCeiling(unittest.TestCase):
    """Every Codex thread opens at the largest context window Codex allows (2026-11-27): the ceiling from Codex's own
    model caches rides every thread/start and thread/resume as config.model_context_window."""

    def test_the_largest_ceiling_across_models_and_files(self):
        home = tempfile.mkdtemp()
        _models_cache(home, [("gpt-5-test", 272000, 872000), ("gpt-5-other", 500000, 600000)])
        _models_cache(home, [("gpt-5-third", 272000, 900000)], name="models_cache.desktop.json")
        self.assertEqual(cb._max_context_window(home), 900000)

    def test_no_readable_ceiling_is_none(self):
        self.assertIsNone(cb._max_context_window(tempfile.mkdtemp()), "no cache at all")
        bad = tempfile.mkdtemp()
        (Path(bad) / "models_cache.json").write_text("{synthetic malformed json")
        self.assertIsNone(cb._max_context_window(bad), "an unreadable cache")
        odd = tempfile.mkdtemp()
        (Path(odd) / "models_cache.json").write_text(json.dumps({"models": [
            {"slug": "a", "context_window": 272000}, {"slug": "b", "max_context_window": True},
            {"slug": "c", "max_context_window": "872000"}, {"slug": "d", "max_context_window": -1}, "not a row"]}))
        self.assertIsNone(cb._max_context_window(odd), "no positive integer ceiling: no field, a bool, a string, -1")

    def test_a_changed_cache_is_read_again(self):
        home = tempfile.mkdtemp()
        _models_cache(home, [("gpt-5-test", 272000, 872000)])
        self.assertEqual(cb._max_context_window(home), 872000)
        _models_cache(home, [("gpt-5-test", 272000, 1000000), ("gpt-5-more", 272000, 1000000)])
        self.assertEqual(cb._max_context_window(home), 1000000)

    def test_every_thread_start_and_resume_carries_the_ceiling(self):
        home = tempfile.mkdtemp()
        _models_cache(home, [("gpt-5-test", 272000, 872000)])
        want = {"model_context_window": 872000}
        be, fake, tmp = build()
        be.codex_home = home
        sid = be.spawn("web", "/TESTDIR")
        self.assertEqual(fake.called("thread_start")[0][1].get("config"), want, "the spawn's thread/start")
        self.assertTrue(be.send(sid, "first synthetic turn"))
        self.assertTrue(_lock_free(be, sid))
        self.assertEqual(be.clear(sid), "")
        self.assertEqual(fake.called("thread_start")[-1][1].get("sessionStartSource"), "clear")
        self.assertEqual(fake.called("thread_start")[-1][1].get("config"), want, "the clear's thread/start")
        restored = cb.CodexBackend(tmp, client_factory=lambda: fake)
        restored.codex_home = home
        try:
            self.assertTrue(restored.send(sid, "second synthetic turn"))
            self.assertTrue(until(lambda: not restored.busy(sid)))
            resumes = fake.called("thread_resume")
            self.assertTrue(resumes, "a restored session resumes its thread")
            self.assertEqual(resumes[-1][2].get("config"), want, "the resume")
        finally:
            restored.kill(sid)

    def test_a_placeholder_recovery_creates_its_thread_at_the_ceiling(self):
        home = tempfile.mkdtemp()
        _models_cache(home, [("gpt-5-test", 272000, 872000)])

        def unavailable():
            raise RuntimeError("synthetic unavailable client")
        be, _, tmp = build(factory=unavailable)
        sid = be.spawn("web", "/TESTDIR")
        fake = FakeClient()
        restored = cb.CodexBackend(tmp, client_factory=lambda: fake)
        restored.codex_home = home
        try:
            self.assertTrue(restored.send(sid, "synthetic recovery"))
            self.assertTrue(until(lambda: not restored.busy(sid)))
            self.assertEqual(fake.called("thread_start")[-1][1].get("config"), {"model_context_window": 872000})
        finally:
            restored.kill(sid)

    def test_a_model_switch_runs_on_the_threads_ceiling(self):
        # the override is thread-level (turn/start carries no config), and the pinned runtime keeps it across a model
        # switch; a switch therefore starts no new thread and the next turn names the new model
        home = tempfile.mkdtemp()
        _models_cache(home, [("gpt-5-test", 272000, 872000)])
        be, fake, _ = build()
        be.codex_home = home
        sid = be.spawn("web", "/TESTDIR")
        try:
            self.assertTrue(be.set_model(sid, "gpt-5-other"))
            self.assertTrue(be.send(sid, "synthetic turn on the new model"))
            self.assertTrue(until(lambda: not be.busy(sid)))
            self.assertEqual(fake.called("turn_start")[-1][3].get("model"), "gpt-5-other")
            self.assertEqual(len(fake.called("thread_start")), 1, "the switch starts no new thread")
            self.assertEqual(fake.called("thread_start")[0][1].get("config"), {"model_context_window": 872000})
        finally:
            be.kill(sid)

    def test_no_ceiling_sends_no_config_and_says_so_once(self):
        logs = []
        be, fake, _ = build(log=logs.append)
        be.codex_home = tempfile.mkdtemp()
        a = be.spawn("web", "/TESTDIR")
        b = be.spawn("api", "/TESTDIR")
        try:
            for call in fake.called("thread_start"):
                self.assertNotIn("config", call[1], "no ceiling: Codex keeps its default window")
            said = [m for m in logs if "no context-window ceiling" in m]
            self.assertEqual(len(said), 1, "said once, at the first thread: %r" % said)
            self.assertIn("models_cache*.json", said[0])
        finally:
            be.kill(a)
            be.kill(b)


if __name__ == "__main__":
    unittest.main(verbosity=2)

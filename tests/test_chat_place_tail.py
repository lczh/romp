#!/usr/bin/env python3
"""An open chat learns that its session works elsewhere (2027-01-01).

The status bar, the tab's tooltip and the pull-request links read the session's directory, branch, work tree and repository off the chat's
message. Only a full frame carried them, which a page gets when it connects and hardly again: every later change goes as a chatTail. A page
open for days showed the branch of the day it was opened. A delta carries them now when the page holds others, and never otherwise; a change
of them alone is sent, with no event. Beside it: a settings file that cannot be read for a moment fails no tab's build, and a to-do that was
deleted is no open one. Synthetic data only."""
import json
import os
import tempfile
import unittest
from unittest import mock

from romp_load import load_source

HERE = os.path.dirname(os.path.realpath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin")
os.environ["ROMP_KERNEL_NO_OPEN"] = "1"
os.environ.setdefault("ROMP_SERVE_TOKEN", "testtok")
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
km = load_source("romp_kernel_chat_place", os.path.join(BIN, "romp-kernel"))

SID = "11111111-2222-3333-4444-00000000b0c6"
EVS = [{"uuid": "u1", "kind": "user"}, {"uuid": "a1", "kind": "assistant"}]
HERE_ = {"cwd": "~/notes-api", "gitBranch": "main", "workTree": None, "githubRepo": "o/notes-api", "branches": None, "mailOffWhy": ""}


def _m(evs=EVS, **k):
    return {"type": "session", "id": SID, "name": "api", "events": evs, "color": None, "ledger": None, "status": {"state": "idle"}, "bgTasks": None, **HERE_, **k}


class OnADelta(unittest.TestCase):
    def page(self, proto):
        sent = []
        c = {"send": sent.append, "sent": {}, **({"proto": proto} if proto else {})}
        km._send_chat(c, _m(), None, 0, False)
        self.assertEqual(json.loads(sent[-1])["gitBranch"], "main")
        return c, sent

    def test_each_change_of_place_reaches_a_page_that_is_caught_up_on_both_wires(self):
        for proto in (2, None):
            c, sent = self.page(proto)
            for k, v in (("gitBranch", "fix-login"), ("workTree", {"dir": "~/notes-api-fix", "branch": "fix"}), ("cwd", "~/web"), ("githubRepo", None),
                         ("branches", [{"sid": "s2", "name": "try", "cut": "u1", "t": 1}]), ("mailOffWhy", "flags")):
                with self.subTest(proto=proto, field=k):
                    now = _m(**{k: v}); n = len(sent); km._send_chat(c, now, None, km._chat_diff(EVS, EVS), False)
                    self.assertEqual(len(sent), n + 1, "a change of this alone is sent"); t = json.loads(sent[-1])
                    self.assertEqual((t["type"], t["events"], t[k]), ("chatTail", [], v))
                    self.assertEqual({x: t[x] for x in HERE_}, {**HERE_, k: v}, "all of it, so that the page need not ask what stayed")
                    km._send_chat(c, now, None, km._chat_diff(EVS, EVS), False); self.assertEqual(len(sent), n + 1, "once")
                    km._send_chat(c, _m(), None, km._chat_diff(EVS, EVS), False)          # and back

    def test_a_delta_for_another_reason_does_not_repeat_it(self):
        for proto in (2, None):
            c, sent = self.page(proto); more = EVS + [{"uuid": "u2", "kind": "user"}]
            km._send_chat(c, _m(more), None, km._chat_diff(EVS, more), False); t = json.loads(sent[-1])
            self.assertEqual((t["type"], [e["uuid"] for e in t["events"]]), ("chatTail", ["u2"])); self.assertEqual([k for k in HERE_ if k in t], [])


class TheTwoSmallOnes(unittest.TestCase):
    def test_settings_that_cannot_be_read_just_now_fail_no_build(self):
        def unreadable():
            raise km.jd._cred.CredentialError("half written")
        with mock.patch.object(km, "_auth_key_present", lambda: True), mock.patch.object(km, "_claude_account", lambda: {"id": "x"}):
            with mock.patch.object(km.jd._cred, "helper_source", unreadable):
                self.assertTrue(km._auth_both())
            with mock.patch.object(km.jd._cred, "helper_source", lambda: "managed"):
                self.assertFalse(km._auth_both())

    def test_a_deleted_to_do_is_no_open_one(self):
        leaf = os.path.join(tempfile.mkdtemp(), SID + ".jsonl")
        with open(leaf, "w") as f:
            f.write(json.dumps({"type": "user", "uuid": "u1", "parentUuid": None, "timestamp": "2026-12-01T10:00:00Z", "message": {"role": "user", "content": "plan it"}}) + "\n")
        task = lambda *st: [{"id": str(i), "subject": "part %d" % i, "activeForm": None, "status": s} for i, s in enumerate(st)]      # noqa: E731

        def card(fold, store):
            with mock.patch.object(km, "_sessions", lambda *a, **k: [{"sid": SID, "path": leaf, "name": "api", "anchor": SID}]), mock.patch.object(km, "_fold_tasks", lambda *a: fold), \
                    mock.patch.object(km, "_read_task_store", lambda *a: store):
                return [e for e in km.build_session(SID, 1796120000, {})["events"] if e["kind"] == "todo"]
        self.assertEqual(card(task("deleted"), None), [], "no store and nothing open: no word that the store cannot be read")
        self.assertEqual(card(task("completed", "deleted"), task("completed", "deleted")), [])
        self.assertIn("error", card(task("deleted", "pending"), None)[0]); self.assertEqual(len(card([], task("deleted", "pending"))[0]["tasks"]), 2)


if __name__ == "__main__":
    unittest.main()

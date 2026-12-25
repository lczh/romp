#!/usr/bin/env python3
"""A tool call whose input is not what its tool takes. The CLI writes the call into the transcript as the model made it and only then refuses it,
so a list can arrive as a text ("questions": "[...]"), or the whole input can. build_session raised on such a record on every build, and the
tab stopped at the last frame made before it (2026-12-25)."""
import json
import os
import tempfile
import unittest

from romp_load import load_source

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
fm = load_source("malformed_input_board", os.path.join(os.path.dirname(os.path.realpath(__file__)), "test_feed_session_memo.py"))   # its board
km, jd, NOW, T0 = fm.km, fm.jd, fm.NOW, fm.T0
SID = fm.SIDS[0]
CALLS = (("AskUserQuestion", {"questions": "[{}]"}), ("AskUserQuestion", {"questions": 3}), ("AskUserQuestion", {"questions": ["which?"]}),
         ("AskUserQuestion", {"questions": [{"question": "which?", "options": ["a", {"label": "b"}]}]}), ("AskUserQuestion", {"questions": [{"question": "which?", "options": "a, b"}]}),
         ("MultiEdit", {"file_path": "/a.py", "edits": "all of them"}), ("MultiEdit", {"file_path": "/a.py", "edits": ["x", {"old_string": "1", "new_string": "2"}]}),
         ("Edit", "a text"), ("Write", ["a", "list"]), ("Bash", "ls"), ("Agent", "go"), ("TaskCreate", "a task"), ("TaskUpdate", ["1"]), ("Read", 7))


class MalformedToolInput(fm._Board):
    def say(self, name, inp):
        call = fm.aline(T0 + 50, "", "x1", "a1", "tool_use"); call["message"]["content"] = [{"type": "tool_use", "id": "k", "name": name, "input": inp}]
        back = fm.uline(T0 + 51, [{"type": "tool_result", "tool_use_id": "k", "content": "InputValidationError", "is_error": True}], "x2", "x1")
        self.tpath[SID].write_text(self._transcript_body(SID) + json.dumps(call) + "\n" + json.dumps(back) + "\n" + json.dumps(fm.aline(T0 + 60, "Once more.", "x3", "x2")) + "\n")
        km._chat_fold.pop(SID, None)

    def test_the_tab_goes_on(self):
        for name, inp in CALLS:
            with self.subTest(name=name, input=inp):
                self.say(name, inp)
                events = km.build_session(SID, NOW, self.live)["events"]
                self.assertIn("Once more.", [e.get("md") for e in events])
                rows = [e for e in events if e["kind"] == "tool"]
                if name.startswith("Task"):
                    self.assertEqual(rows, [])                # those are folded into the checklist
                else:
                    self.assertEqual([(e["name"], e["input"], e["isError"]) for e in rows], [(name, json.dumps(inp), True)], "shown as it was written")

    def test_what_is_well_formed_in_it_is_kept(self):
        self.say(*CALLS[3])
        row = next(e for e in km.build_session(SID, NOW, self.live)["events"] if e["kind"] == "tool")
        self.assertEqual([o["label"] for o in row["askAnswer"][0]["options"]], ["b"])
        self.say(*CALLS[6])
        row = next(e for e in km.build_session(SID, NOW, self.live)["events"] if e["kind"] == "tool")
        self.assertEqual(row["diff"], "- 1\n+ 2")

    def test_the_feed_the_timeline_and_the_scans_go_on(self):
        for name, inp in CALLS:
            with self.subTest(name=name, input=inp):
                self.say(name, inp)
                km._parse(str(self.tpath[SID]), SID, NOW)
                self.assertIn(SID, {a["sid"] for a in self._build()["asks"]})
                self.assertTrue(km.build_timeline(NOW, self.live)["turns"][SID])
                km._bg_scan_all_cached(str(self.tpath[SID])); km._session_meta(str(self.tpath[SID]))


if __name__ == "__main__":
    unittest.main()

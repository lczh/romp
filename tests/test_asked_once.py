#!/usr/bin/env python3
"""Three answers the quiet kernel looked up again on every push and pass (2026-12-25): the jobs' memo written though nothing in it had
moved, the parse looked up for a question the backend answers, and a registration decoded for each look at its launch error."""
import json
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock
from romp_load import load_source

HERE = Path(os.path.realpath(__file__)).parent
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
os.environ["ROMP_KERNEL_NO_OPEN"] = "1"
os.environ.setdefault("ROMP_SERVE_TOKEN", "test-token-DO-NOT-USE")
km = load_source("romp_kernel_asked_once", str(HERE.parent / "bin" / "romp-kernel"))
sb = load_source("romp_sdk_backend_asked_once", str(HERE.parent / "kernel" / "sdk_backend.py"))


class TheJobsMemo(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        for obj, name, value in ((km.jd, "STATE", Path(d.name)), (km, "_TICK_SEEN", {}), (km, "_TICK_SEEN_DIRTY", [False])):
            p = mock.patch.object(obj, name, value); p.start(); self.addCleanup(p.stop)

    def test_it_is_written_when_a_value_moved_and_not_when_it_is_said_again(self):
        s, a, b = {"sid": "s1"}, (("f", 1, 2), None), (("f", 1, 3), None)
        for say in (lambda st: km._tick_job_done("lift", s, st), lambda st: km._nudge_look_done(s, st, [5.0], "resting")):
            say(a); self.assertTrue(km._persist_tick_seen())
            text = km._tick_seen_path().read_text()
            for _ in range(3):
                say(a); self.assertFalse(km._persist_tick_seen(), "the same again")
            say(b); self.assertTrue(km._persist_tick_seen())
            self.assertNotEqual(km._tick_seen_path().read_text(), text)

    def test_the_flip_and_the_verdict_are_part_of_the_value(self):
        for notes, verdict in (([5.0], "resting"), ([6.0], "resting"), ([6.0], "working"), ([None], "working"), ([], None)):
            km._nudge_look_done({"sid": "s1"}, (1,), notes, verdict)
            self.assertTrue(km._persist_tick_seen(), (notes, verdict))

    def test_an_entry_read_back_from_the_file_is_the_same_value(self):
        row = (1, 2.5, None, "x", 5, 6)
        km._tick_job_done("lift", {"sid": "s1"}, row); km._persist_tick_seen()
        km._TICK_SEEN.clear(); self.assertEqual(km._load_tick_seen(), 1)
        km._tick_job_done("lift", {"sid": "s1"}, row)
        self.assertFalse(km._persist_tick_seen())


class IsItCompacting(unittest.TestCase):
    def ask(self, word, **k):
        looked = []
        be = types.SimpleNamespace(compacting=word) if callable(word) else types.SimpleNamespace(compacting=lambda sid: word)
        with mock.patch.object(km.Sessions, "backend_for", lambda sid: be), mock.patch.object(km, "_path_of", lambda sid: looked.append("path") or "/t"), \
                mock.patch.object(km, "_parse_cached", lambda p: looked.append("parse") or {"turns": []}), \
                mock.patch.object(km, "_live_map", lambda: looked.append("live") or {"s1": {"state": "compacting", "since": 1}}):
            return km._compacting_now("s1", **k), looked

    def test_the_backends_word_needs_no_parse(self):
        self.assertEqual((self.ask(True), self.ask(False)), ((True, []), (False, [])))

    def test_without_one_the_transcript_is_asked_as_before(self):
        def broken(sid):
            raise RuntimeError
        for word in (None, broken):
            self.assertEqual(self.ask(word), (True, ["live", "path", "parse"]))
        self.assertEqual(self.ask(None, tm={"state": "waiting"}, path=None), (False, []))


class TheLaunchError(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        self.state, self.reads = Path(d.name), []
        real = sb.read_reg
        for name, value in (("read_reg", lambda *a: self.reads.append(1) or real(*a)), ("_LAUNCH_ERRORS", {})):
            p = mock.patch.object(sb, name, value); p.start(); self.addCleanup(p.stop)

    def ask(self, sid="s1"):
        return sb.SdkBackend.launch_error(types.SimpleNamespace(_sdk_missing=False, state_dir=self.state), sid)

    def test_the_file_is_read_once_for_each_version_of_it(self):
        self.assertIsNone(self.ask())
        for err in ({"text": "no login", "at": 5, "limit": False}, None, {"text": "no room"}, {"at": 5}, "a word"):
            sb.write_reg(self.state, "s1", {"sid": "s1", "launchError": err}); self.reads.clear()
            want = err if isinstance(err, dict) and err.get("text") else None
            for _ in range(4):
                self.assertEqual(self.ask(), want)
            self.assertEqual(len(self.reads), 1)

    def test_what_a_caller_does_with_it_stays_with_the_caller(self):
        sb.write_reg(self.state, "s1", {"launchError": {"text": "x"}})
        self.ask()["text"] = "changed"
        self.assertEqual(self.ask(), {"text": "x"})

    def test_a_file_that_is_no_record_is_asked_again(self):
        sb.write_reg(self.state, "s1", {"sid": "s1"}); p = sb._reg_path(self.state, "s1")
        for text in ("{", "[1]"):
            p.write_text(text); self.reads.clear()
            self.assertEqual((self.ask(), self.ask(), len(self.reads)), (None, None, 2))
        p.write_text(json.dumps({"launchError": {"text": "y"}}))
        self.assertEqual(self.ask(), {"text": "y"})


if __name__ == "__main__":
    unittest.main()

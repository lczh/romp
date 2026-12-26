#!/usr/bin/env python3
"""The turn-end usage refresh asks the CLI for the plan's rate limits only, never its transcript scan (2026-10-08).

romp refreshes the account's /usage bars at every turn end by sending the session's own CLI a `get_usage`
control request (e885e85c8, 2026-07-02). Without `skip_behaviors` that request also builds the answer's
`behaviors` section, which the CLI documents as a scan that "reads every transcript touched in the last
seven days". romp never reads that section (_record_usage_snapshot takes rate_limits alone), and the scan
holds the CLI's input while it runs: the hook answer the CLI's next turn waits for and any message sent
meanwhile sit unread until it finishes.

Measured with a real CLI (a fresh lab session, a UserPromptSubmit callback registered as romp registers one,
the request sent at every result as romp sends it): each turn the CLI started from its own queue began only
after the previous result's request finished, 2.6 to 4.2 s per turn on a small machine, and a message sent
behind five queued background-command notifications was answered 21.9 s later; with `skip_behaviors` the
request took 0.03 to 0.05 s, the turns started at once, and the same message was answered in 2.5 s. On a
machine whose last week of transcripts runs to gigabytes the request took 14 to 30 s after every result, so
a session working through queued background-task notifications (one turn each, as the CLI runs them) spent
about half a minute per notification before reaching the user's next message, while showing as idle.

Every string here is invented."""
import asyncio
import json
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
from romp_load import load_source  # noqa: E402

BIN = os.path.join(os.path.dirname(HERE), "bin")
# Hermetic state BEFORE the load: the backend resolves its state root at import time.
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()
os.environ.pop("ROMP_STATE_DIR", None)
sb = load_source("romp_sdk_backend", os.path.join(BIN, "romp_sdk_backend.py"))

SID = "5e7a1c2d-0b3f-4e6a-9d8c-2f1e0a9b8c7d"     # a private synthetic sid


class _Query:
    """The SDK client's control channel, recording what the session asks the CLI."""

    def __init__(self, answer):
        self.sent = []
        self.answer = answer

    async def _send_control_request(self, req):
        self.sent.append(dict(req))
        return self.answer


class _Client:
    def __init__(self, q):
        self._query = q


class UsageRefreshAsksOnlyForRateLimits(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        (Path(self.d) / "session-hosts").write_text("off\n")   # this root is the test's own: no session host
        self.logs = []
        self.be = sb.SdkBackend(self.d, "/bin/true", lambda *a, **k: None, log=self.logs.append)
        self.s = sb.SdkSession(self.be, {"sid": SID, "name": "api", "cwd": self.d})
        self.s.api_key_auth = False

    def _refresh(self, answer):
        q = _Query(answer)
        self.s.client = _Client(q)
        asyncio.run(self.s._do_refresh_usage())
        return q.sent

    def test_the_refresh_asks_the_cli_to_skip_its_transcript_scan(self):
        sent = self._refresh({"rate_limits": None, "behaviors": None})
        self.assertEqual(sent, [{"subtype": "get_usage", "skip_behaviors": True}],
                         "the request names skip_behaviors: without it the CLI scans every transcript touched in the "
                         "last seven days and holds its next turn and every incoming message until the scan ends")

    def test_the_rate_limits_still_land_without_the_scan(self):
        """skip_behaviors leaves the answer's rate_limits as they are (the CLI nulls only `behaviors`), and those are all
        the snapshot reads, so the bars still update from the same request."""
        self._refresh({"rate_limits": {"five_hour": {"utilization": 37.0, "resets_at": "2026-10-08T14:00:00Z"},
                                       "seven_day": {"utilization": 12.0, "resets_at": "2026-10-12T00:00:00Z"}},
                       "behaviors": None, "subscription_type": "max"})
        usage = json.loads((Path(self.d) / "usage.json").read_text())
        self.assertEqual(((usage.get("five_hour") or {}).get("pct"), (usage.get("seven_day") or {}).get("pct")), (37, 12),
                         "the snapshot came from rate_limits alone: %r" % usage)


def _remembered(week, fable=None):
    """The answer of a CLI that could not reach the usage endpoint: the windows its last API reply named, nothing else."""
    rl = {"seven_day": {"utilization": week, "resets_at": "2027-03-08T03:00:00.000Z"}}
    if fable is not None:
        rl["model_scoped"] = [{"display_name": "Fable", "utilization": fable, "resets_at": "2027-03-08T03:00:00.000Z"}]
    return {"rate_limits": rl, "behaviors": None}


def _served(week, fable=0):
    """The usage endpoint's own body (a shortened one): limits[] and the documented fields."""
    at = "2027-03-08T03:00:00+00:00"
    return {"rate_limits": {
        "five_hour": None, "seven_day": {"utilization": week, "resets_at": at}, "extra_usage": None,
        "limits": [{"kind": "weekly_all", "percent": week, "resets_at": at, "scope": None},
                   {"kind": "weekly_scoped", "percent": fable, "resets_at": at,
                    "scope": {"model": {"display_name": "Fable"}}}]}, "behaviors": None}


class NumbersFromMemory(unittest.TestCase):
    """The weekly bar after a reset (the user 2026-12-25): it read 57% against a real 24%. A CLI that cannot reach the
    usage endpoint answers with the numbers of its last API reply, and a session idle since before the reset gave its old
    number again and again. A remembered answer is as old as the reply it came with, and counts as that old."""

    def setUp(self):
        self.d = tempfile.mkdtemp()
        (Path(self.d) / "session-hosts").write_text("off\n")
        self.be = sb.SdkBackend(self.d, "/bin/true", lambda *a, **k: None, log=lambda *a, **k: None)
        self.idle, self.busy = self._session("idle"), self._session("busy")
        self.clock = 1_800_000_000.0
        self._time = sb.time.time
        sb.time.time = lambda: self.clock
        self.addCleanup(setattr, sb.time, "time", self._time)

    def _session(self, name):
        s = sb.SdkSession(self.be, {"sid": name, "name": name, "cwd": self.d})
        s.api_key_auth = False
        return s

    def _reply(self, s, model="claude-opus-4-8"):
        s._on_message(_Reply(model), _Reply, _Never, _Never)

    def _answer(self, s, answer, after=60):
        self.clock += after
        s.client = _Client(_Query(answer))
        asyncio.run(s._do_refresh_usage())
        u = json.loads((Path(self.d) / "usage.json").read_text())
        return (u.get("seven_day") or {}).get("pct"), (u.get("fable") or {}).get("pct")

    def test_an_idle_session_does_not_bring_back_the_number_from_before_a_reset(self):
        self._reply(self.idle)
        self.assertEqual(self._answer(self.idle, _remembered(57)), (57, None), "its own reply is the newest word so far")
        self.assertEqual(self._answer(self.busy, _served(2, 1)), (2, 1), "the reset: a lower number, the same reset time")
        for _ in range(3):
            self.assertEqual(self._answer(self.idle, _remembered(57)), (2, 1), "57 is from before the reading on file")
        self._reply(self.busy)
        self.assertEqual(self._answer(self.busy, _remembered(3, 2), after=1), (3, 2), "a working session's are current")
        self.assertEqual(self._answer(self.idle, _remembered(57)), (3, 2))
        self.assertEqual(self._answer(self.idle, _served(4, 2)), (4, 2), "what the endpoint says counts, whoever asked")

    def test_a_remembered_limit_does_not_come_back_either(self):
        self._reply(self.idle)
        self._answer(self.idle, _remembered(100))
        self._answer(self.busy, _served(0))
        self.assertEqual(self._answer(self.idle, _remembered(100))[0], 0, "at 100 romp pauses every retry and judge")

    def test_of_two_remembered_answers_the_later_reply_wins(self):
        self._reply(self.idle)
        self.clock += 600
        self._reply(self.busy)
        self.assertEqual(self._answer(self.busy, _remembered(20)), (20, None))
        self.assertEqual(self._answer(self.idle, _remembered(12)), (20, None), "its reply came ten minutes earlier")
        self._reply(self.idle)
        self.assertEqual(self._answer(self.idle, _remembered(21)), (21, None), "it has heard from the API since")

    def test_only_an_api_reply_dates_the_numbers(self):
        self._reply(self.busy, model="<synthetic>")
        self.assertEqual(self.busy._usage_heard_at, 0.0, "the CLI's own error line carries no usage")
        self._reply(self.busy)
        self.assertEqual(self.busy._usage_heard_at, self.clock)
        self.clock += 5
        self.busy._on_message(types.SimpleNamespace(rate_limit_info=types.SimpleNamespace(
            rate_limit_type="seven_day", status="allowed", utilization=None, resets_at=None)), _Never, _Never, _Never)
        self.assertEqual(self.busy._usage_heard_at, self.clock)

    def test_a_session_whose_answer_was_no_use_is_asked_last(self):
        asked = []
        for s in (self.idle, self.busy):
            s.client, s.loop, s.ended = object(), object(), False
            s.refresh_usage = lambda s=s: asked.append(s.name) or True
        self.be.sessions = {"idle": self.idle, "busy": self.busy}
        self.be.refresh_usage()
        self._answer(self.busy, _served(2))
        self._answer(self.idle, _remembered(57))
        self.be.refresh_usage()
        self._answer(self.busy, {"rate_limits": None})
        self.be.refresh_usage()
        self._answer(self.idle, _served(3))
        self.be.refresh_usage()
        self.assertEqual(asked, ["idle", "busy", "idle", "idle"], "both missed: the one that missed longer ago first")


class _Never:
    pass


class _Reply:
    def __init__(self, model):
        self.model, self.content = model, []



if __name__ == "__main__":
    unittest.main()

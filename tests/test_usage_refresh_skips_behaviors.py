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
import collections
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


AT = 1_804_474_800        # the week's reset, the same moment as the answers' "2027-03-08T03:00:00"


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


def _saved(week):
    """The answer of a CLI that cannot reach the endpoint and has had no API reply yet: a body some CLI on this machine
    saved up to an hour ago, its limits[] taken out."""
    rl = dict(_served(week)["rate_limits"], seven_day_opus=None, extra_usage={"is_enabled": False})
    del rl["limits"]
    return {"rate_limits": rl, "behaviors": None}


class NumbersFromBefore(unittest.TestCase):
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

    def _file(self):
        return json.loads((Path(self.d) / "usage.json").read_text())

    def _answer(self, s, answer, after=60):
        self.clock += after
        s.client = _Client(_Query(answer))
        asyncio.run(s._do_refresh_usage())
        u = self._file()
        return (u.get("seven_day") or {}).get("pct"), (u.get("fable") or {}).get("pct")

    def test_an_idle_session_does_not_bring_back_the_number_from_before_a_reset(self):
        self._reply(self.idle)
        self.assertEqual(self._answer(self.idle, _remembered(57)), (57, None), "its own reply is the newest word so far")
        self.assertEqual(self._file()["seven_day"]["resets_at"], AT, "its time is written with a Z, the endpoint's with +00:00")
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
        heard = int(self.clock)
        self.assertEqual(self._answer(self.busy, _remembered(20), after=300), (20, None))
        self.assertEqual(self._file()["t"], heard, "the reading is dated by its reply, not by the question")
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

    def test_numbers_of_an_unknown_age_are_better_than_none(self):
        self.assertEqual(self._answer(self.idle, _remembered(20)), (20, None))
        self.assertEqual(self._file()["t"], int(self.clock), "nothing says when it was heard: the page dates it by now")
        self.assertEqual(self._answer(self.busy, _served(2)), (2, 0))

    def test_each_window_is_dated_by_itself(self):
        self._answer(self.busy, _served(20, 40))
        self._reply(self.idle)                                 # a Fable reply: its headers put Fable at the limit
        self.clock += 2
        self._reply(self.busy)
        self.assertEqual(self._answer(self.busy, _remembered(21), after=1), (21, 40))
        self.assertEqual(self._answer(self.idle, _remembered(20, 100), after=1), (21, 100),
                         "its Fable number is news although its weekly one is not")

    def test_a_saved_body_counts_as_an_hour_old(self):
        self._answer(self.busy, _served(2))
        self.assertEqual(self._answer(self.idle, _saved(57)), (2, 0), "it may be from before the reset")
        self.assertEqual(self._answer(self.idle, _saved(8), after=3700), (8, 0), "no older than the reading on file")

    def _turn(self, s, replay, written=None):
        """A turn as the session's host hands it over: the reply, then the result record with its journal tag."""
        async def noop():
            pass

        async def go():
            self._reply(s)
            s._host = types.SimpleNamespace(hello=None, journal_dir=None,
                                            result_tags=collections.deque([dict(
                                                {"offset": 7, "replay": replay}, **({"replied": written} if written else {}))]))
            s._do_refresh_context = s._do_refresh_usage = noop
            s._on_message(_Result(), _Reply, _Result, _Never)
            await asyncio.sleep(0)
        asyncio.run(go())
        del s._do_refresh_usage, s._do_refresh_context

    def test_a_reply_handed_over_again_after_a_restart_is_as_old_as_its_record(self):
        # a restarted kernel gets the records it had not acknowledged: they arrive now and were written earlier, by a
        # session idle since before the reset, or by one whose turn ended while no kernel ran
        def iso(ago):
            return sb.time.strftime("%Y-%m-%dT%H:%M:%S.250Z", sb.time.gmtime(self.clock - ago))
        self._answer(self.busy, _served(2))
        self.clock += 60
        for written in (None, "no time", iso(3600)):
            self._turn(self.idle, replay=True, written=written)
            self.assertEqual(self._answer(self.idle, _remembered(57), after=1), (2, 0), written)
        self._turn(self.idle, replay=True, written=iso(20))
        self.assertEqual(self._answer(self.idle, _remembered(3), after=1), (3, 0), "written after the reading on file")
        self._turn(self.idle, replay=False)
        self.assertEqual(self._answer(self.idle, _remembered(4)), (4, 0), "a live turn's reply is of now")

    def test_the_transport_names_when_a_replayed_turn_was_answered(self):
        ht = load_source("romp_host_transport_replied", os.path.join(os.path.dirname(HERE), "kernel", "host_transport.py"))
        t = ht.HostTransport.__new__(ht.HostTransport)
        t.replay_end, t.result_tags = 10, collections.deque()
        t._tag(1, {"type": "result"})
        t._tag(2, {"type": "assistant", "timestamp": "2027-03-01T10:00:00.000Z", "message": {"model": "claude-opus-4-8"}})
        t._tag(3, {"type": "assistant", "timestamp": "2027-03-01T10:00:09.000Z", "message": {"model": "<synthetic>"}})
        t._tag(4, {"type": "assistant", "message": "not a record"})
        t._tag(5, {"type": "result"})
        t._tag(11, {"type": "result"})
        self.assertEqual(list(t.result_tags), [{"offset": 1, "replay": True},
                                               {"offset": 5, "replay": True, "replied": "2027-03-01T10:00:00.000Z"},
                                               {"offset": 11, "replay": False}], "a live result is dated by its arrival")

    def _polls(self, answers, n):
        """refresh_usage n times, a minute apart, each session answering what `answers` holds for it; who was asked."""
        asked = []
        for name, s in (("idle", self.idle), ("busy", self.busy)):
            s.client, s.loop, s.ended = object(), object(), False
            s.refresh_usage = lambda s=s, name=name: asked.append(name) or self._answer(s, answers[name]) or True
        self.be.sessions = {"idle": self.idle, "busy": self.busy}
        for _ in range(n):
            self.be.refresh_usage()
        return asked

    def test_a_session_that_only_repeats_its_own_number_makes_way_for_the_others(self):
        # its number is the one on file, so the answer changes nothing and is not older either: at 100% every retry and
        # judge waits for a better one, and only another session can bring it
        self._reply(self.idle)
        self._answer(self.idle, _remembered(100))
        self.idle._usage_miss_at = 0.0
        self.assertEqual(self._polls({"idle": _remembered(100), "busy": _served(0)}, 3), ["idle", "busy", "busy"])
        self.assertEqual(self._file()["seven_day"]["pct"], 0)

    def test_a_number_from_memory_is_recorded_and_the_next_question_still_goes_to_another_session(self):
        self._reply(self.idle)
        self.assertEqual(self._polls({"idle": _remembered(20), "busy": _served(21)}, 2), ["idle", "busy"])
        self.assertEqual(self._file()["seven_day"]["pct"], 21)

    def _event(self, s, utilization):
        s._on_message(types.SimpleNamespace(rate_limit_info=types.SimpleNamespace(
            rate_limit_type="seven_day", status="allowed_warning", utilization=utilization, resets_at=AT)),
            _Never, _Never, _Never)

    def test_a_number_an_event_brings_is_news_too(self):
        self._answer(self.busy, _served(80))
        self._reply(self.idle)
        self.clock += 60
        self._event(self.busy, 0.9)
        self.assertEqual(self._answer(self.idle, _remembered(81)), (90, 0), "its reply came before the event")
        self.assertEqual(self._answer(self.busy, _remembered(91)), (91, 0), "the reply the event came with is its own")
        self._reply(self.idle)
        self.clock += 60
        self._event(self.busy, None)
        self.assertEqual(self._answer(self.idle, _remembered(92)), (92, 0), "an event without a number says nothing")

    def test_word_that_the_account_is_not_limited_is_news(self):
        self._reply(self.idle)
        self._answer(self.idle, _remembered(100))
        self.clock += 60
        self.busy._on_message(types.SimpleNamespace(rate_limit_info=types.SimpleNamespace(
            rate_limit_type="seven_day", status="allowed", utilization=None, resets_at=AT)), _Never, _Never, _Never)
        self.assertEqual(self._file()["seven_day"]["pct"], 99)
        self.assertEqual(self._answer(self.idle, _remembered(100))[0], 99, "a limit remembered from before it")

    def _login(self, digest):
        real = sb.acct_digest
        self.addCleanup(setattr, sb, "acct_digest", real)
        sb.acct_digest = lambda: digest

    def test_after_a_change_of_login_the_old_ones_numbers_stay_out(self):
        self._login("one")
        self._reply(self.idle)
        self._answer(self.busy, _served(97))
        self._login("two")
        self.assertEqual(self._answer(self.idle, _remembered(100)), (97, 0), "a reply under the first login")
        self.assertEqual(self._file()["acct"], "one", "the page drops these bars: they are not the new login's")
        self.assertEqual(self._answer(self.busy, _saved(5)), (5, 0), "a saved body is the login's own")
        self.assertEqual((self._file()["acct"], self._file()["t"] < self.clock), ("two", True))
        self.assertEqual(self._answer(self.idle, _remembered(100)), (5, 0), "still the first login's")
        self._reply(self.idle)
        self.assertEqual(self._answer(self.idle, _remembered(6)), (6, 0))

    def test_an_account_that_cannot_be_read_just_now_is_not_another_one(self):
        self._login("one")
        self._reply(self.idle)
        self._answer(self.busy, _served(24))
        self._login("")
        self._event(self.busy, None)
        self.assertEqual(self._answer(self.busy, _saved(57)), (24, 0))
        self._login("one")
        self.assertEqual(self._answer(self.idle, _remembered(100)), (24, 0))

    def test_only_what_is_on_file_counts_as_known(self):
        self._answer(self.busy, _served(100))
        self.clock += 60
        self._reply(self.idle)
        real = sb.os.replace

        def full(*a):
            raise OSError("No space left on device")
        sb.os.replace = full
        try:
            self.assertEqual(self._answer(self.busy, _served(2)), (100, 0), "the write failed")
        finally:
            sb.os.replace = real
        self.assertEqual(self._answer(self.idle, _remembered(2)), (2, 0), "newer than the reading that is on file")
        self._reply(self.idle)
        self.clock += 60
        sb.os.replace = full
        try:
            self._event(self.busy, 0.9)
        finally:
            sb.os.replace = real
        self.assertEqual(self._answer(self.idle, _remembered(3)), (3, 0), "an event's number that was not written either")

    def test_a_reading_confirmed_later_is_as_new_as_its_confirmation(self):
        self._answer(self.busy, _served(20))
        self._reply(self.idle)
        self._answer(self.busy, _served(20))
        self.assertEqual(self._answer(self.idle, _remembered(18)), (20, 0), "the endpoint said 20 again after its reply")
        self._reply(self.idle)
        self.clock += 60
        self._event(self.busy, 0.2)
        self.assertEqual(self._answer(self.idle, _remembered(18)), (20, 0), "and so did an event")

    def test_an_event_whose_number_is_not_taken_is_no_news(self):
        self._answer(self.busy, _served(90))
        self.clock += 60
        self._reply(self.idle)
        self.clock += 60
        self._event(self.busy, 0.5)
        self.assertEqual(self._file()["seven_day"]["pct"], 90, "inside a window an event only raises the number")
        self.assertEqual(self._answer(self.idle, _remembered(50)), (50, 0), "the 90 is still the older word")

    def test_a_file_gone_or_dated_ahead_refuses_nothing(self):
        self._reply(self.idle)
        self._answer(self.busy, _served(20))
        (Path(self.d) / "usage.json").unlink()
        self.assertEqual(self._answer(self.idle, _remembered(18)), (18, None), "nothing newer is on file")
        self.be._usage_at = None                               # a new kernel, whose file a clock that ran ahead has dated
        (Path(self.d) / "usage.json").write_text(json.dumps(dict(self._file(), t=self.clock + 7200)))
        self.assertEqual(self._answer(self.idle, _remembered(20)), (18, None), "older than this kernel's first look")
        self._reply(self.busy)
        self.assertEqual(self._answer(self.busy, _remembered(3)), (3, None), "a reply since then is news")

    def test_an_account_without_windows_is_not_given_old_ones_back(self):
        self._reply(self.idle)
        self._answer(self.idle, _remembered(100))
        self._answer(self.busy, {"rate_limits": {"five_hour": None, "seven_day": None, "extra_usage": None}})
        self.assertTrue(self._file().get("noWindows"))
        self.assertEqual(self._answer(self.idle, _remembered(100)), (None, None))

    def test_who_missed_longest_ago_is_asked_first_and_an_answer_clears_it(self):
        self._answer(self.busy, _served(2))
        none = {"rate_limits": None}
        self.assertEqual(self._polls({"idle": none, "busy": none}, 4), ["idle", "busy", "idle", "busy"])
        self.assertEqual(self._polls({"idle": _served(3), "busy": none}, 3), ["idle"] * 3)
        self.assertEqual((self.idle._usage_miss_at, self.busy._usage_miss_at > 0), (0.0, True))

    def test_a_request_that_times_out_is_a_miss(self):
        class Slow:
            async def _send_control_request(self, req):
                raise TimeoutError("Control request timeout: get_usage")
        self.idle.client = _Client(Slow())
        asyncio.run(self.idle._do_refresh_usage())
        self.assertGreater(self.idle._usage_miss_at, 0)


class _Never:
    pass


class _Result:
    subtype, total_cost_usd, model_usage, usage = "success", 0.0, {}, {}


class _Reply:
    def __init__(self, model):
        self.model, self.content = model, []



if __name__ == "__main__":
    unittest.main()

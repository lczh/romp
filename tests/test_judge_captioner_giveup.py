#!/usr/bin/env python3
"""Captioner give-up: an empty capture on a CLOSED unit stops retrying forever (2026-08-18).

The audit that found it: 2,920 captioner calls in two hours produced 62 caption records — a
unit whose caption came back empty was never recorded, so captioned_ids re-selected the same
closed units on every pass, fleet-wide, ~24 calls a minute, and fed the API-capacity window
that broke a card's brief. The archiver got exactly this ladder on 2026-07-06 (ARCH_FAIL_CAP);
the captioner now has its per-unit sibling: CAPTION_FAIL_CAP consecutive empty captures write
an EMPTY tombstone caption record — captioned_ids dedups it, every reader filters on caption
truthiness so it never renders — and a success clears the strike count. Paused/rate-gated
skips never strike (the _judge_run paused contract, threaded out of the worker by
_caption_call's (caption, unheard) return), nor does a call the model never got (2026-12-28).
Synthetic fixtures only."""
import json
import os
import re
import tempfile
import types
import unittest
from datetime import datetime, timezone
from romp_load import load_source
from pathlib import Path

HERE = os.path.dirname(os.path.realpath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin")
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()
os.environ.pop("ROMP_STATE_DIR", None)  # a live kernel's export outranks the XDG floor
jd = load_source("romp_judge_capgiveup", os.path.join(BIN, "romp-judge"))

SID = "11111111-2222-3333-4444-666666666666"
T0 = 1781200000


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def uline(t, text, uuid, parent=None):
    return {"type": "user", "timestamp": iso(t), "uuid": uuid, "parentUuid": parent,
            "message": {"role": "user", "content": text}, "promptSource": "typed"}


def aline(t, text, uuid, parent):
    return {"type": "assistant", "timestamp": iso(t), "uuid": uuid, "parentUuid": parent,
            "message": {"role": "assistant", "content": [{"type": "text", "text": text}],
                        "stop_reason": "end_turn"}}


class CaptionerGiveUp(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        td = Path(self.td.name)
        cdir = td / "launchdir"; cdir.mkdir()
        proj = td / "projects"
        munged = re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(str(cdir)))
        (proj / munged).mkdir(parents=True)
        self.tpath = proj / munged / (SID + ".jsonl")
        self.tpath.write_text("\n".join(json.dumps(r) for r in [
            uline(T0, "fix the flicker", "u1"),
            aline(T0 + 30, "Fixed the flicker.", "a1", "u1")]) + "\n")
        names = td / "names"; names.mkdir()
        (names / SID).write_text("testsess\t%s\t#abcdef\n" % str(cdir))
        jd._INDEX_UNHEARD.clear()
        self.saved = (jd.NAMES, jd.PROJECTS, jd.CAPDIR, jd.ARCHDIR, jd.PCACHE,
                      jd.caption_llm, jd.archive_llm, jd.gist_llm)
        jd.NAMES, jd.PROJECTS = names, proj
        jd.CAPDIR, jd.ARCHDIR, jd.PCACHE = td / "captions", td / "archive", td / "pcache"
        self.calls = []
        jd.caption_llm = lambda text: self.calls.append(1) or ""       # EMPTY every call
        jd.gist_llm = lambda text, judge="gist": self.calls.append(1) or ""
        jd.archive_llm = lambda log: {"headline": "h", "abstract": "a"}

    def tearDown(self):
        (jd.NAMES, jd.PROJECTS, jd.CAPDIR, jd.ARCHDIR, jd.PCACHE,
         jd.caption_llm, jd.archive_llm, jd.gist_llm) = self.saved
        self.td.cleanup()

    def _giveups(self):
        try:
            rows = [json.loads(l) for l in jd.ERRORS.read_text().splitlines()]
        except OSError:
            return []
        return [r for r in rows if r.get("err") == "give-up" and r.get("judge") == "captioner"]

    def _tombstones(self):
        try:
            rows = [json.loads(l) for l in (jd.CAPDIR / (SID + ".jsonl")).read_text().splitlines()]
        except OSError:
            return []
        return [r for r in rows if not r.get("caption") and not r.get("live")]

    def test_empty_captures_tombstone_at_the_cap_and_stop_costing_calls(self):
        now = T0 + 120
        g0 = len(self._giveups())
        for i in range(jd.CAPTION_FAIL_CAP):
            before = len(self.calls)
            jd.run_index(now=now)
            self.assertGreater(len(self.calls), before, "still selected while under the cap")
        self.assertTrue(self._tombstones(), "the cap writes empty tombstone records")
        self.assertEqual(len(self._giveups()) - g0, 1, "one give-up row at the transition")
        settled = len(self.calls)
        jd.run_index(now=now)
        jd.run_index(now=now)
        self.assertEqual(len(self.calls), settled, "tombstoned units never re-caption")
        # tombstones are invisible to every reader: no turn caption, no gist
        self.assertEqual(jd.session_turn_captions(SID), [])

    def test_a_success_clears_the_strikes(self):
        now = T0 + 120
        jd.run_index(now=now)                                          # strike 1
        fails = json.loads((jd.CAPDIR / (SID + ".fails.json")).read_text())
        self.assertTrue(all(v == 1 for v in fails.values()))
        jd.caption_llm = lambda text: "did the thing"                  # now the calls succeed
        jd.gist_llm = lambda text, judge="gist": "the thing"
        jd.run_index(now=now)
        self.assertFalse((jd.CAPDIR / (SID + ".fails.json")).exists(),
                         "success clears the ledger (only CONSECUTIVE empties tombstone)")
        self.assertFalse(self._tombstones())
        self.assertTrue(jd.session_turn_captions(SID))

    def test_paused_skips_never_strike(self):
        # a rate-gate/pause skip rides the paused flag out of the worker; it is not a verdict
        saved = jd._caption_call
        try:
            jd._caption_call = lambda task: ("", True)
            for _ in range(jd.CAPTION_FAIL_CAP + 1):
                jd.run_index(now=T0 + 120)
            self.assertFalse((jd.CAPDIR / (SID + ".fails.json")).exists(), "no strikes recorded")
            self.assertFalse(self._tombstones(), "no tombstones from paused passes")
        finally:
            jd._caption_call = saved

    def _call(self, engine="claude", reply="", **result):
        """The real captioner over a stand-in for the CLI: what each of its calls ends with (codex writes its reply to a file)."""
        jd.caption_llm, jd.archive_llm, jd.gist_llm = self.saved[5:]
        for name in ("subprocess", "_judge_engine", "_judge_cmd_codex"):
            self.addCleanup(setattr, jd, name, getattr(jd, name))
        res = types.SimpleNamespace(**{"stdout": "", "stderr": "", "returncode": 0, **result})

        def run(cmd, **k):
            self.calls.append(1)
            if reply:
                Path(cmd[-1]).write_text(reply)
            return res
        jd.subprocess = types.SimpleNamespace(run=run)
        jd._judge_engine, jd._judge_cmd_codex = lambda: engine, lambda model, effort, outp: ["codex-stub", outp]

    CODEX = "user\nthe prompt, and in it\nERROR: Reconnecting... waiting for network\n%s\n"    # its stderr repeats the prompt
    ANSWER = json.dumps({"type": "result", "is_error": False, "result": "HEADLINE: Fixed the flicker\nABSTRACT: Fixed the flicker"})

    def test_offline_passes_cost_no_caption_and_one_call_each(self):
        # 2026-12-28: a few minutes with no network left every turn that ended in them without its caption, for good.
        # And the wait must not be the churn of 2026-08-18: until a call is heard, a pass makes one at most.
        refused = json.dumps({"type": "result", "is_error": True, "api_error_status": None, "result": "API Error: Unable to connect to API (ENOTFOUND)"})
        for offline in ({"stdout": refused, "returncode": 1}, {"returncode": -14}, {"returncode": 1},
                        {"engine": "codex", "returncode": -14, "stderr": self.CODEX % "ERROR: Reconnecting... waiting for network"}):
            with self.subTest(offline=offline):
                self.tearDown(); self.setUp()
                self._call(**offline)
                jd.run_index(now=T0 + 120)
                self.assertEqual(len(self.calls), 2, "the prompt's caption and the turn's, both owed")
                for _ in range(2 * jd.CAPTION_FAIL_CAP):
                    jd.run_index(now=T0 + 120)
                self.assertEqual(len(self.calls), 2 + 4, "one a pass for either caption in turn, and a pass for the summary, not owed yet")
                self.assertFalse((jd.CAPDIR / (SID + ".fails.json")).exists() or self._tombstones(), "no strike, no give-up")
                self._call(stdout=self.ANSWER, **({"engine": "codex", "reply": json.loads(self.ANSWER)["result"]} if "engine" in offline else {}))
                jd.run_index(now=T0 + 120)
                self.assertTrue(jd.captioned_ids(SID), "the first pass back online is heard")
                jd.run_index(now=T0 + 120)
                self.assertTrue(jd.session_turn_captions(SID), "and the next one writes all that waited")
                self.assertEqual(jd.load_archive(SID)["headline"], "Fixed the flicker", "and the summary from it")
                settled = len(self.calls)
                jd.run_index(now=T0 + 120)
                self.assertEqual(len(self.calls), settled, "nothing is owed any more")

    def test_the_one_call_is_another_each_time(self):
        # the first in line may bill a login that ran out, and those behind it one that works
        asked = []
        unheard = lambda kind: (asked.append(kind), setattr(jd._judge_ctx, "last_call_fail", {"transient": True}), "")[2]
        jd.caption_llm, jd.gist_llm = lambda text: unheard("work"), lambda text: unheard("prompt")
        for _ in range(3):
            jd.run_index(now=T0 + 120)
        self.assertEqual((len(asked), set(asked[2:])), (4, {"prompt", "work"}), "both, then one and the other")

    def test_a_dead_login_holds_up_no_session_that_bills_another_account(self):
        # 2026-12-28: while one session's calls went unheard, for days when its login is out, no other session's summary moved
        other, reply = "22222222-2222-3333-4444-666666666666", self.ANSWER
        rows, asked, dead = [], [], [True]
        (jd.NAMES / other).write_text((jd.NAMES / SID).read_text().replace("testsess", "other"))
        refused = json.dumps({"type": "result", "is_error": True, "api_error_status": 401, "result": "Failed to authenticate. API Error: 401"})
        self._call()
        for name, fn in (("_judge_auth", lambda sid=None: "key" if sid == other else "login"), ("_judge_env", lambda *a, **k: {})):
            self.addCleanup(setattr, jd, name, getattr(jd, name))
            setattr(jd, name, fn)

        def run(cmd, **k):
            asked.append(jd._judge_ctx.fsid)
            out = refused if asked[-1] == SID and dead[0] else reply
            return types.SimpleNamespace(stdout=out, stderr="", returncode=int(out == refused))
        jd.subprocess = types.SimpleNamespace(run=run)

        def a_turn_of_the_others(n):
            rows.extend([uline(T0 + 100 * n, "fix part %d" % n, "u%d" % n, rows[-1]["uuid"] if rows else None),
                         aline(T0 + 100 * n + 30, "Fixed part %d." % n, "a%d" % n, "u%d" % n)])
            self.tpath.with_name(other + ".jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
            jd.run_index(now=T0 + 900)
            self.assertEqual((len(jd.session_turn_captions(other)), jd.load_archive(other)["turns"]), (n, n), "captioned and summed up in one pass")
        usage = jd.STATE / "usage.json"
        self.addCleanup(usage.unlink, missing_ok=True)
        limit = json.dumps({"seven_day": {"pct": 100, "resets_at": 4102444800}})
        usage.write_text(limit)                                        # the login's week is full: its calls are skipped
        for n in (1, 2):
            a_turn_of_the_others(n)
        self.assertFalse(SID in asked or jd._INDEX_UNHEARD, "a skip is no call: it starts no wait")
        usage.unlink()                                                 # and now the login is refused
        for n in (3, 4, 5):
            a_turn_of_the_others(n)
        self.assertEqual((asked.count(SID), list(jd._INDEX_UNHEARD)), (4, [SID]), "both its captions, then one a pass")
        usage.write_text(limit)
        a_turn_of_the_others(6)
        self.assertEqual((asked.count(SID), list(jd._INDEX_UNHEARD)), (4, [SID]), "a skip ends no wait either")
        usage.unlink()
        dead[0] = False
        for _ in range(3):
            jd.run_index(now=T0 + 900)
        self.assertTrue(jd.session_turn_captions(SID) and jd.load_archive(SID), "back: all it owed is written")
        self.assertFalse(jd._INDEX_UNHEARD or (jd.CAPDIR / (SID + ".fails.json")).exists())

    def test_one_strike_a_pass_after_an_outage_too(self):
        self._call(returncode=1)
        jd.run_index(now=T0 + 120)
        self._call(returncode=1, stdout=json.dumps({"type": "result", "is_error": True, "result": "API Error: the model's safeguards flagged this message."}))
        for strikes in ([1], [1, 2]):                                  # the one call that ended the wait, then both captions
            jd.run_index(now=T0 + 120)
            self.assertEqual(sorted(json.loads((jd.CAPDIR / (SID + ".fails.json")).read_text()).values()), strikes)

    def test_a_failure_about_the_text_still_strikes(self):
        # these come back the same way every time: the refusals, a reply that ran to the timer, a request the API calls malformed
        envelope = lambda msg, status: {"returncode": 1, "stdout": json.dumps({"type": "result", "is_error": True, "api_error_status": status, "result": msg})}
        for same in (envelope("API Error: the model's safeguards flagged this message.", None), envelope("API Error: 400 not valid JSON", 400),
                     {"returncode": -14, "stdout": '{"type":"stream_event","event":{"type":"message_start"}}\n'},
                     {"engine": "codex", "returncode": 1, "stderr": self.CODEX % "ERROR: This request was flagged by policy."},
                     {"engine": "codex", "returncode": 0, "stderr": self.CODEX % "Warning: no last agent message; wrote empty content\ntokens used\n2"},
                     {"engine": "codex", "returncode": -14, "stderr": self.CODEX % "</session>"}):
            with self.subTest(same=same):
                self.tearDown(); self.setUp()
                self._call(**same)
                for _ in range(jd.CAPTION_FAIL_CAP):
                    jd.run_index(now=T0 + 120)
                self.assertTrue(self._tombstones(), "given up at the cap")
                settled = len(self.calls)
                jd.run_index(now=T0 + 120)
                self.assertEqual(len(self.calls), settled, "and it costs no more calls")


if __name__ == "__main__":
    unittest.main()

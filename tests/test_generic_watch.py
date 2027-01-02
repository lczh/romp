#!/usr/bin/env python3
"""Kernel-owned GENERIC watches (T121 part 2, 2026-08-27): sessions kept arming in-process
background watchers for every non-PR wait, and kernel restarts killed them mid-wait. A generic
watch is a PREDICATE COMMAND the kernel runs on a cadence — exit 0 = the condition holds → ONE
[romp] mail (with the check's output tail) and the watch retires; the TIMEOUT mails the giving-up
notice (the standing watcher rule's other end); a first-run exec failure (127/126) retires loudly
at once. Persisted (watches.json), boot re-armed, the pr-watch pump's discipline end to end.
Synthetic only; hermetic state; predicates are stubbed at _watch_run."""
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr
from romp_load import load_source
from pathlib import Path

HERE = os.path.dirname(os.path.realpath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin")
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()
os.environ.pop("ROMP_STATE_DIR", None)
os.environ["ROMP_KERNEL_NO_OPEN"] = "1"
os.environ.setdefault("ROMP_SERVE_TOKEN", "testtok")
load_source("romp_event_model", os.path.join(BIN, "romp-event-model"))
load_source("romp_judge", os.path.join(BIN, "romp-judge"))
km = load_source("romp_kernel_gw", os.path.join(BIN, "romp-kernel"))
jd = km.jd

SID = "11111111-2222-3333-4444-6666666666aa"


class _Watches(unittest.TestCase):
    def setUp(self):
        with km._watch_lock:
            km._watches[:] = []
        try:
            km.WATCH_FILE.unlink()
        except OSError:
            pass
        self.mails = []
        self._saved_deliver = km._pr_watch_deliver
        self._saved_run = km._watch_run
        km._pr_watch_deliver = lambda sid, text: self.mails.append((sid, text)) or True

    def tearDown(self):
        km._pr_watch_deliver = self._saved_deliver
        km._watch_run = self._saved_run
        with km._watch_lock:
            km._watches[:] = []
        try:
            km.WATCH_FILE.unlink()
        except OSError:
            pass


class Register(_Watches):
    def test_add_persists_and_boot_rearms(self):
        row, err = km.add_watch("test -f /tmp/x", SID, every=30, timeout_s=600, note="the file", now=100)
        self.assertIsNone(err)
        self.assertEqual((row["every"], row["timeoutS"], row["note"]), (30, 600, "the file"))
        # the store survives a "restart": clear runtime, reload from disk
        with km._watch_lock:
            km._watches[:] = []
        km._watches_load()
        rows = km.list_watches()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], row["id"], "the watch re-arms on boot — a restart moves it, never kills it")

    def test_refusals_are_loud_and_floors_hold(self):
        row, err = km.add_watch("", SID)
        self.assertIsNotNone(err)
        row, err = km.add_watch("true", SID, every=1)
        self.assertEqual(row["every"], km.WATCH_MIN_EVERY, "the cadence floor — a watch never hammers")
        row, err = km.add_watch("true", SID)
        self.assertEqual(row["timeoutS"], km.WATCH_DEFAULT_TIMEOUT, "an unbounded watch is a leak — 24h default")

    def test_cancel_retires_early(self):
        row, _ = km.add_watch("true", SID)
        self.assertTrue(km.cancel_watch(row["id"]))
        self.assertFalse(km.cancel_watch(row["id"]))
        self.assertEqual(km.list_watches(), [])


class Tick(_Watches):
    def test_met_mails_once_with_the_output_tail_and_retires(self):
        km.add_watch("check thing", SID, note="the deploy finished", now=0)
        km._watch_run = lambda cmd: (1, "not yet")
        km._watch_tick(10.0)
        self.assertEqual(self.mails, [], "not-yet keeps waiting quietly")
        km._watch_run = lambda cmd: (0, "deployed v2 OK")
        km._watch_tick(100.0)
        self.assertEqual(len(self.mails), 1)
        sid, text = self.mails[0]
        self.assertEqual(sid, SID)
        self.assertIn("now HOLDS: the deploy finished", text, "the user's note leads — their words for the wait")
        self.assertIn("deployed v2 OK", text, "the check's output rides along")
        self.assertIn("<!-- romp-tag: watch -->", text)
        # T130: marker-classified like every romp injection (see test_pr_watch's twin pin)
        self.assertIn("<!-- romp-injected --><!-- romp-system -->", text)
        self.assertEqual(km.list_watches(), [], "one mail, then the watch retires")

    def test_a_short_caller_bound_softens_and_the_default_cap_gives_up(self):
        """The 2026-08-29 hardening: two overnight cluster watches died at 1h caller-habit bounds
        while their conditions held later. A bound SHORTER than the kernel default is now a
        CHECK-IN, not an end: one still-watching mail (naming the cancel id), then the watch keeps
        going through the default cap, where the giving-up notice ends it as ever."""
        row, _ = km.add_watch("never", SID, every=15, timeout_s=60, now=0)
        km._watch_run = lambda cmd: (1, "")
        km._watch_tick(30.0)
        self.assertEqual(self.mails, [])
        km._watch_tick(61.0)
        self.assertEqual(len(self.mails), 1)
        self.assertIn("Still watching", self.mails[0][1])
        self.assertIn("--cancel %s" % row["id"], self.mails[0][1], "the check-in hands over the off switch")
        self.assertEqual(len(km.list_watches()), 1, "the caller's short bound no longer ends the watch")
        km._watch_tick(200.0)
        self.assertEqual(len(self.mails), 1, "the check-in mails ONCE, not per cadence")
        km._watch_tick(km.WATCH_DEFAULT_TIMEOUT + 1.0)
        self.assertEqual(len(self.mails), 2)
        self.assertIn("gave up watching", self.mails[1][1])
        self.assertIn("never held", self.mails[1][1])
        self.assertIn(km._fmt_span_s(km.WATCH_DEFAULT_TIMEOUT), self.mails[1][1],
                      "the giving-up notice names the REAL span watched, not the softened bound")
        self.assertEqual(km.list_watches(), [], "the standing watcher rule: never a silent dead loop")

    def test_the_soft_checkin_mark_survives_a_restart(self):
        km.add_watch("never", SID, every=15, timeout_s=60, now=0)
        km._watch_run = lambda cmd: (1, "")
        km._watch_tick(61.0)
        self.assertEqual(len(self.mails), 1)
        with km._watch_lock:
            km._watches[:] = []
        km._watches_load()
        km._watch_run = lambda cmd: (1, "")
        km._watch_tick(200.0)
        self.assertEqual(len(self.mails), 1, "a reboot must not repeat the check-in — soft is persisted")

    def test_an_explicit_long_bound_ends_where_the_caller_said(self):
        km.add_watch("never", SID, every=15, timeout_s=2 * km.WATCH_DEFAULT_TIMEOUT, now=0)
        km._watch_run = lambda cmd: (1, "")
        km._watch_tick(km.WATCH_DEFAULT_TIMEOUT + 10.0)
        self.assertEqual(self.mails, [], "a bound past the default is an explicit choice — no check-in")
        km._watch_tick(2 * km.WATCH_DEFAULT_TIMEOUT + 1.0)
        self.assertEqual(len(self.mails), 1)
        self.assertIn("gave up watching", self.mails[0][1])

    def test_a_met_condition_survives_a_failed_delivery(self):
        """Delivery is best-effort transport; retiring on a failed send silently LOST the met mail
        (2026-08-29 audit find). The row now stays and retries next cadence."""
        km.add_watch("check", SID, every=15, note="the job finished", now=0)
        km._watch_run = lambda cmd: (0, "held")
        km._pr_watch_deliver = lambda sid, text: False
        km._watch_tick(1.0)
        self.assertEqual(len(km.list_watches()), 1, "met but unheard — the watch must not vanish")
        km._pr_watch_deliver = lambda sid, text: self.mails.append((sid, text)) or True
        km._watch_tick(20.0)
        self.assertEqual(len(self.mails), 1)
        self.assertIn("now HOLDS", self.mails[0][1])
        self.assertEqual(km.list_watches(), [])

    def test_an_undeliverable_watch_is_bounded_not_a_zombie(self):
        km.add_watch("never", SID, every=15, timeout_s=60, now=0)
        km._watch_run = lambda cmd: (1, "")
        km._pr_watch_deliver = lambda sid, text: False
        km._watch_tick(km.WATCH_DEFAULT_TIMEOUT + 3601.0)
        self.assertEqual(km.list_watches(), [], "an hour past the cap with no ear to mail, the row drops")

    def test_first_run_exec_failure_retires_loudly_at_once(self):
        km.add_watch("nosuchbinary --flag", SID, now=0)
        km._watch_run = lambda cmd: (127, "sh: nosuchbinary: not found")
        km._watch_tick(1.0)
        self.assertEqual(len(self.mails), 1)
        self.assertIn("could not run at all", self.mails[0][1])
        self.assertEqual(km.list_watches(), [], "a typo'd command must not wait silently for its timeout")

    def test_a_rearmed_watch_never_takes_the_first_run_retire(self):
        km.add_watch("flaky", SID, now=0)
        with km._watch_lock:
            km._watches[:] = []
        km._watches_load()   # the boot path marks rows as already-run
        km._watch_run = lambda cmd: (127, "transient PATH blip on boot")
        km._watch_tick(1.0)
        self.assertEqual(self.mails, [], "a boot blip is not a typo — the re-armed watch keeps waiting")
        self.assertEqual(len(km.list_watches()), 1)

    def test_rate_gate_and_cadence(self):
        km.add_watch("slow", SID, every=60, now=0)
        runs = []
        km._watch_run = lambda cmd: runs.append(1) or (1, "")
        km._watch_tick(1.0)
        km._watch_tick(2.0)
        self.assertEqual(len(runs), 1, "the per-row gate holds between polls")
        km._watch_tick(62.0)
        self.assertEqual(len(runs), 2)


class Repeat(_Watches):
    """`romp watch --repeat` (the user 2027-01-01): one mail each time the check comes to hold, and the watch stays."""

    def setUp(self):
        super().setUp()
        self.code, self.out, self.ended, self.runs = 1, "", False, 0
        self._saved_end, km._pr_watch_end_marker = km._pr_watch_end_marker, lambda sid: self.ended
        self.addCleanup(setattr, km, "_pr_watch_end_marker", self._saved_end)
        km._watch_run = self.run_check

    def run_check(self, cmd):
        self.runs += 1
        return self.code, self.out

    def add(self, **kw):
        row, err = km.add_watch("check", SID, **dict({"note": "a job waits too long", "every": 60, "repeat": True, "now": 0}, **kw))
        self.assertIsNone(err)
        return row

    def at(self, t, code=None, out=""):
        """The tick at `t`, the check answering `code`; how many mails it made."""
        self.code, self.out = self.code if code is None else code, out
        n = len(self.mails)
        km._watch_tick(float(t))
        return len(self.mails) - n

    def test_a_mail_each_time_it_comes_to_hold_and_none_while_it_goes_on_holding(self):
        row = self.add()
        self.assertEqual([self.at(1, 1), self.at(61, 0, "job 7"), self.at(121), self.at(5000), self.at(5060, 1), self.at(5120, 0, "job 9"), self.at(5180)], [0, 1, 0, 0, 0, 1, 0])
        first, second = (t for _s, t in self.mails)
        self.assertIn("now HOLDS: a job waits too long. This watch stays", first)
        self.assertIn("at most once in 10m", first)
        self.assertIn("romp watch --cancel %s" % row["id"], first)
        self.assertNotIn("This watch is done", first)
        self.assertIn("job 7", first); self.assertIn("job 9", second)
        self.assertIn("<!-- romp-tag: watch -->", first); self.assertIn("romp-gist: ", first)
        self.assertEqual([(r["fired"], r["held"]) for r in km.list_watches()], [(2, True)])

    def test_one_that_holds_already_when_registered_is_told(self):
        self.add()
        self.assertEqual(self.at(1, 0), 1)

    def test_the_gap_between_mails_holds_and_what_still_holds_after_it_is_told(self):
        self.add(gap_s=300)
        self.assertEqual([self.at(1, 0), self.at(61, 1), self.at(121, 0), self.at(181), self.at(241), self.at(301)], [1, 0, 0, 0, 0, 1])
        self.assertEqual(self.runs, 3, "not asked while no mail could go")
        self.assertEqual([self.at(361, 1), self.at(421, 0), self.at(481, 1), self.at(661, 1)], [0, 0, 0, 0])      # came and went inside it

    def test_it_lives_a_week_unless_told_otherwise_and_says_its_end(self):
        self.assertEqual(self.add()["timeoutS"], 7 * 86400)
        self.assertEqual([self.at(1, 0), self.at(7 * 86400 - 1, 1), self.at(7 * 86400 + 60)], [1, 0, 1])
        self.assertIn("come to its end after 168h. It mailed you once.", self.mails[-1][1])
        self.assertEqual(km.list_watches(), [])
        self.add(timeout_s=600)                                                 # a short bound is its end too, with no extension
        self.assertEqual(self.at(601, 1), 1)
        self.assertEqual(km.list_watches(), [])

    def test_a_mail_not_taken_is_tried_again_at_the_next_look(self):
        self.add()
        take, km._pr_watch_deliver = km._pr_watch_deliver, lambda sid, text: False
        self.assertEqual(self.at(1, 0), 0)
        km._pr_watch_deliver = take
        self.assertEqual([self.at(61), self.at(121)], [1, 0])

    def test_a_restart_repeats_no_mail_and_keeps_the_watch(self):
        self.add()
        self.at(1, 0)
        with km._watch_lock:
            km._watches[:] = []
        km._watches_load()
        self.assertEqual([self.at(62), self.at(700, 1), self.at(761, 0)], [0, 0, 1])

    def test_a_check_that_says_nothing_is_neither(self):
        self.add()
        self.assertEqual(self.at(1, 0), 1)
        for nothing in (None, 75, 255, -15, 143):
            km._watch_run = lambda cmd: (nothing, "ran past 45s")
            self.now = getattr(self, "now", 640) + 60
            self.assertEqual(self.at(self.now), 0)
        km._watch_run = self.run_check
        self.assertEqual(self.at(900, 0), 0, "still the same holding")

    def test_one_that_cannot_run_says_so_at_once_and_one_that_breaks_later_after_three_looks(self):
        self.add()
        self.assertEqual((self.at(1, 127, "no such command"), km.list_watches()), (1, []))
        self.assertIn("could not run at all", self.mails[-1][1]); self.assertIn("`romp watch --repeat`", self.mails[-1][1])
        self.add()
        self.assertEqual([self.at(1, 1), self.at(61, 127), self.at(121, 1), self.at(181, 126), self.at(241), self.at(301)], [0, 0, 0, 0, 0, 1])
        self.assertIn("can no longer run its check", self.mails[-1][1])
        self.assertEqual(km.list_watches(), [])

    def test_it_ends_with_its_session_and_by_a_cancel_even_while_its_check_runs(self):
        self.add()
        self.ended = True
        self.assertEqual((self.at(1, 0), self.runs, km.list_watches()), (0, 0, []))
        self.ended = False
        row = self.add()
        km._watch_run = lambda cmd: (km.cancel_watch(row["id"]), (0, ""))[1]
        self.assertEqual((self.at(1), km.list_watches()), (0, []))

    def test_nobody_waits_for_it(self):
        self.add()
        self.assertIsNone(km._watch_awaiting(SID))
        self.assertEqual(km._watches_awaited(SID), [])
        km.add_watch("one shot", SID, note="the deploy", now=0)
        self.assertEqual((km._watch_awaiting(SID)["count"], len(km._watches_awaited(SID))), (1, 1))

    def test_a_one_shot_is_written_as_it_was(self):
        km.add_watch("x", SID, now=5)
        self.add()
        one, rep = json.loads(km.WATCH_FILE.read_text())
        self.assertEqual(set(one), set(km._WATCH_KEYS))
        self.assertEqual(set(rep), set(km._WATCH_KEYS + km._WATCH_REPEAT_KEYS))

    def test_each_exit_0_is_news_and_none_is_lost(self):
        """A check that tells each thing once, as a manager's GPU script does: a second job's alert in the very next look is a mail too."""
        row = self.add(each=True, gap_s=300, every=60)
        self.assertEqual([self.at(1, 0, "job A"), self.at(61, 0), self.at(121, 0), self.at(301, 0, "job B"), self.at(661, 0, "job C"), self.at(1000, 1)], [1, 0, 0, 1, 1, 0])
        self.assertEqual(self.runs, 4, "not asked inside the gap: it would say its news to nobody")
        self.assertIn("has something NEW: a job waits too long. This watch stays: it mails each time its check exits 0, at most once in 5m", self.mails[0][1])
        self.assertEqual(["job " + x in m for x, (_s, m) in zip("ABC", self.mails)], [True] * 3)
        take, km._pr_watch_deliver = km._pr_watch_deliver, lambda sid, text: False
        self.assertEqual(self.at(1400, 0, "job D"), 0)
        with km._watch_lock:                                                    # …nor when the mail is not taken and romp restarts
            km._watches[:] = []
        km._watches_load()
        km._pr_watch_deliver = take
        self.assertEqual([self.at(1460, 1), self.at(1900, 1)], [1, 0])
        self.assertIn("job D", self.mails[-1][1])
        self.assertEqual(km.list_watches()[0]["fired"], 4)
        self.assertIn(row["id"], self.mails[-1][1])

    def test_no_second_mail_while_the_first_waits_to_be_taken(self):
        for each in (False, True):
            row = self.add(each=each, gap_s=60)
            self.addCleanup(km._pending_ops.pop, SID, None)
            self.assertEqual(self.at(1, 0), 1)
            km._pending_ops[SID] = [("send", self.mails[-1][1], None)]          # parked: a compaction, a usage limit
            self.assertEqual([self.at(t, t % 2) for t in (100, 201, 300, 401, 500)], [0] * 5)
            del km._pending_ops[SID]
            self.assertEqual(self.at(600, 0), 1)
            km.cancel_watch(row["id"])

    def test_a_week_it_could_not_see_is_said_at_its_end(self):
        self.add(every=3600)
        self.at(1, 1)
        km._watch_run = lambda cmd: (255, "")
        for h in range(1, 168):
            self.at(1 + h * 3600)
        self.assertEqual(self.at(7 * 86400 + 60), 1)
        self.assertIn("It mailed you never. Its check has not been able to tell for the last 168h", self.mails[-1][1])

    def test_an_end_mail_not_taken_is_tried_for_an_hour_from_the_first_try(self):
        self.add()
        km._pr_watch_deliver = lambda sid, text: False
        late = 9 * 86400
        self.at(late, 1)
        self.assertEqual(len(km.list_watches()), 1)
        with redirect_stderr(io.StringIO()) as err:
            self.at(late + 3601)
        self.assertEqual(km.list_watches(), [])
        self.assertIn("would not deliver", err.getvalue())

    def test_the_gap_has_a_floor_and_a_word_is_no_number(self):
        self.assertEqual([self.add(gap_s=g)["gapS"] for g in (0, 5, None)], [km.WATCH_REPEAT_MIN_GAP, km.WATCH_REPEAT_MIN_GAP, km.WATCH_REPEAT_GAP])
        self.assertEqual(self.add(timeout_s=int("9" * 400))["timeoutS"], km.WATCH_REPEAT_MAX)
        self.assertIn("gap", km.add_watch("x", SID, repeat=True, gap_s="soon")[1])


class Wiring(_Watches):
    def test_pump_and_boot_are_wired_beside_the_pr_watch(self):
        src = open(os.path.join(os.path.dirname(HERE), "kernel", "kernel.py")).read()
        self.assertIn("_watch_tick(now)             # generic predicate watches (T121 part 2)", src,
                      "the generic tick rides the same supervisor pass as the pr-watch pump")
        self.assertIn("_watches_load()                                            # …and the generic watches", src,
                      "…and the same boot re-arm")

    def test_the_real_watch_run_contract(self):
        code, out = km._watch_run("exit 3")
        self.assertEqual(code, 3)
        code, out = km._watch_run("echo held; exit 0")
        self.assertEqual((code, out), (0, "held"))
        scratch = km.jd.STATE / "watch-scratch"
        self.assertEqual(list(scratch.glob("*.sh")), [], "each run cleans its script file")

    @unittest.skipUnless(shutil.which("pgrep"), "pgrep not installed")
    def test_the_runner_never_matches_its_own_argv(self):
        """The self-match bug: under `sh -c <text>` the wrapper's argv CONTAINED the predicate, so a
        `pgrep -f <pattern>` watch matched its own wrapper and said still-running forever (35 min
        past actual completion, 2026-08-28 overnight). Script-file execution: no process the runner
        owns carries the pattern, so a token nothing else runs must come back not-found."""
        code, _ = km._watch_run("pgrep -f romptest_selfmatch_e5c1a9")
        self.assertNotEqual(code, 0, "the runner's own argv must never satisfy the predicate")

    def test_pgrep_f_registration_answers_with_the_remote_wrapper_hint(self):
        self.assertIn("pgrep -x", km._watch_reg_hint("pgrep -f 'train.py'") or "")
        self.assertIn("self-match", km._watch_reg_hint("ssh box pkill -0 -f job") or "")
        self.assertIsNone(km._watch_reg_hint("test -f /tmp/done"))
        self.assertIsNone(km._watch_reg_hint("pgrep -x trainer"), "-x is the fix, not the footgun")
        src = open(os.path.join(os.path.dirname(HERE), "kernel", "kernel.py")).read()
        self.assertIn('hint = _watch_reg_hint(b.get("cmd"))', src,
                      "the /watch route surfaces the hint to the registering CLI")


if __name__ == "__main__":
    unittest.main()

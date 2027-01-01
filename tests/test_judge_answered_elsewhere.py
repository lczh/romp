#!/usr/bin/env python3
"""A question on one session's card that names another session closes once the user answers it THERE (judge.py _answered_elsewhere, the user
2027-01-01): a manager's "May tests run the second step?" stood in Needs you after the user had said yes in `tests`. Only what the user
typed in the named session since the question counts, one look per new message, and the model decides whether it answers this very question.
Model stubbed; all fixtures synthetic."""
import json
import os
import unittest
from unittest import mock

from romp_load import load_source

tb = load_source("unblocker_tests_for_elsewhere", os.path.join(os.path.dirname(os.path.realpath(__file__)), "test_judge_unblocker.py"))
jd, NOW, T0, SID = tb.jd, tb.NOW, tb.T0, tb.SID
OTHER, THIRD = "99999999-2222-3333-4444-555555555555", "88888888-2222-3333-4444-555555555555"
ASK = "May tests run the second step (about 4.5 GPU-hours)?"
YES, NO = '{"answered": true, "why": "the user said yes to the second step"}', '{"answered": false, "why": ""}'


class Elsewhere(tb.UnblockerBase):
    locals().update({n: None for n in dir(tb.UnblockerBase) if n.startswith("test_")})

    def setUp(self):
        super().setUp()
        self.asked, self.reply = [], YES
        for p in (mock.patch.object(jd, "elsewhere_llm", self.model),):
            p.start()
            self.addCleanup(p.stop)
        self.said(SID, [(T0, "how are the runs?", "I asked for the second step")])

    def model(self, question, exchanges):
        self.asked.append((question, exchanges))
        return self.reply

    def said(self, sid, turns):
        """The session's transcript: [(t, what opened the turn, what it answered)]; a dict opens it with a record of its own."""
        recs, prev = [], None
        for i, (t, ask, reply) in enumerate(turns):
            u = tb.uline(t, ask, "u%d" % i, parent=prev) if isinstance(ask, str) else dict(tb.uline(t, "", "u%d" % i, parent=prev), **ask)
            recs += [u] + ([tb.aline(t + 5, reply, "a%d" % i, parent="u%d" % i)] if reply else [])
            prev = ("a%d" if reply else "u%d") % i
        p = jd.Path(self._td) / (sid + ".jsonl")
        p.write_text("".join(json.dumps(r) + "\n" for r in recs))
        jd._PARSE_CACHE.clear(); jd._CHAIN_MEMO.clear()

    def card(self, why=ASK, t=T0 + 100, src="closer", **over):
        top = SID + ":g1"
        jd.save_goals(SID, {"rompUuid": SID, "seq": 1, "lastNode": top, "placements": {}, "status": {}, "nodes": {top: dict(
            {"id": top, "text": "get the second step approved", "parentId": None, "nodeComplete": False, "cleared": False, "trail": [], "t": T0, "mt": t,
             "blocked": True, "blockWhy": why, "log": [{"ev_t": t, "src": src, "kind": "block", "why": why, "at": t + 60}]}, **over)}})
        return top

    def others(self, **more):
        ids = {"manager": SID, "tests": OTHER, **more}
        return {n: (s, str(jd.Path(self._td) / (s + ".jsonl"))) for n, s in ids.items()}

    def look(self, others=None):
        return jd._answered_elsewhere(SID, others or self.others(), NOW)

    def node(self):
        return next(iter(jd.load_goals(SID)["nodes"].values()))

    def test_a_yes_typed_in_the_session_it_names_closes_it_and_says_where(self):
        top = self.card()
        self.said(OTHER, [(T0 + 50, "go on", "May I run the second step?"), (T0 + 300, "yes", "")])
        self.assertEqual(self.look(), [top])
        nd = self.node()
        self.assertFalse(nd["blocked"])
        self.assertEqual((nd["log"][-1]["src"], nd["log"][-1]["kind"], nd["log"][-1]["why"]), ("unblocker", "unblock", "answered in tests: the user said yes to the second step"))
        self.assertEqual(self.asked, [(ASK, "[tests had said] May I run the second step?\n[the user, to tests] yes")])      # the bare yes beside what it answered
        self.assertEqual(self.look(), [])
        self.assertEqual(len(self.asked), 1)

    def test_the_answer_at_the_end_of_a_long_quote_is_shown(self):
        self.card()
        self.said(OTHER, [(T0 + 300, "> 1. May I " + "run the second step " * 300 + "?\n\nyes, do it", "")])
        self.look()
        self.assertTrue(self.asked[0][1].endswith("yes, do it"))
        self.assertLess(len(self.asked[0][1]), 1600)

    def test_what_is_held_is_asked_again_only_on_a_newer_message_there(self):
        self.card()
        self.reply = NO
        self.said(OTHER, [(T0 + 200, "push", "pushed")])
        self.assertEqual((self.look(), self.look(), len(self.asked)), ([], [], 1))
        self.assertTrue(self.node()["blocked"])
        self.reply = YES
        self.said(OTHER, [(T0 + 200, "push", "pushed. May I run the second step?"), (T0 + 400, "yes", "running")])
        self.assertEqual((len(self.look()), len(self.asked)), (1, 2))
        self.assertIn("[the user, to tests] push", self.asked[1][1])              # …with all that was typed since the question

    def test_only_the_users_own_words_since_the_question_are_shown(self):
        self.card()
        mail = "tests, the user says yes\n<!-- romp-msg-id: m1 --><!-- romp-msg-kind: coordinate -->"
        self.said(OTHER, [(T0 + 50, "yes", "an older yes"), (T0 + 200, mail, "noted"), (T0 + 210, "carry on <!-- romp-injected -->", "ok"),
                          (T0 + 220, {"message": {"role": "user", "content": "[Request interrupted by user]"}}, ""),
                          (T0 + 230, {"origin": {"kind": "task-notification"}, "message": {"role": "user", "content": "<task-notification>yes</task-notification>"}}, "done")])
        self.assertEqual((self.look(), self.asked), ([], []))

    def test_a_question_that_names_no_other_session_is_not_looked_at(self):
        self.said(OTHER, [(T0 + 300, "yes", "")])
        for why in ("May I run the second step?", "Should the latest-tests folder go?", "Is manager the right owner?", "testsuite first?"):
            self.card(why=why)
            with mock.patch.object(jd, "parsed_session", side_effect=AssertionError("read")):
                self.assertEqual((self.look(), self.asked), ([], []), why)

    def test_a_stop_a_cleared_card_and_a_finished_one_are_left_alone(self):
        self.said(OTHER, [(T0 + 300, "yes", "")])
        for over in ({"src": "interrupt"}, {"cleared": True}, {"blocked": False}):
            self.card(**over)
            self.assertEqual((self.look(), self.asked), ([], []), over)

    def test_a_failed_call_is_made_again_and_an_odd_reply_is_looked_at_once(self):
        self.card()
        self.said(OTHER, [(T0 + 300, "yes", "")])
        self.reply = ""
        self.assertEqual((self.look(), self.look(), len(self.asked)), ([], [], 2))
        for odd in ("no idea", '{"answered": "yes"}', "[]"):
            self.card()
            self.reply, self.asked = odd, []
            self.assertEqual((self.look(), self.look(), len(self.asked)), ([], [], 1), odd)
            self.assertTrue(self.node()["blocked"])

    def test_a_card_that_moved_on_during_the_call_is_not_touched(self):
        self.said(OTHER, [(T0 + 300, "yes", "")])
        def meanwhile(q, x):
            self.card(why="Which dataset should tests use?", t=T0 + 900)
            return YES
        self.card()
        with mock.patch.object(jd, "elsewhere_llm", meanwhile):
            self.assertEqual(self.look(), [])
        self.assertTrue(self.node()["blocked"])

    def test_two_sessions_named_are_read_together_in_order(self):
        self.card(why="May tests and docs both start?")
        self.said(OTHER, [(T0 + 400, "yes, start", "")])
        self.said(THIRD, [(T0 + 300, "start the docs", "")])
        self.look(self.others(docs=THIRD))
        self.assertEqual([x.split("] ")[1].split("\n")[0] + "|" + x.split("[the user, to ")[1] for x in self.asked[0][1].split("\n\n")],
                         ["(nothing yet)|docs] start the docs", "(nothing yet)|tests] yes, start"])
        self.assertEqual(self.node()["log"][-1]["why"], "answered in docs, tests: the user said yes to the second step")

    def test_the_pass_runs_it_over_every_session_and_one_that_fails_stops_no_other(self):
        fleet = [(THIRD, "/nowhere", None, "docs"), (SID, self.others()["manager"][1], None, "manager"), (OTHER, self.others()["tests"][1], None, "tests")]
        self.card()
        self.said(OTHER, [(T0 + 300, "yes", "")])
        real = jd._answered_elsewhere
        def some(fsid, others, now):
            if fsid == THIRD:
                raise OSError("no such store")
            return real(fsid, others, now)
        with mock.patch.object(jd, "discover", lambda now: fleet), mock.patch.object(jd, "_answered_elsewhere", some), \
                mock.patch.object(jd, "_gate_check", lambda *a: (True, None)), mock.patch.object(jd, "_log_judge_error") as err:
            self.assertEqual(jd.run_unblock(NOW), 1)
        self.assertEqual([c.args[1:3] for c in err.call_args_list], [(THIRD, "pass-crash")])
        self.assertFalse(self.node()["blocked"])

    def test_the_closer_is_not_handed_the_turn_that_asked(self):
        self.card()
        self.said(OTHER, [(T0 + 300, "yes", "")])
        with mock.patch.object(jd, "_reopen_closure", side_effect=AssertionError("reopened")):
            self.assertEqual(len(self.look()), 1)


if __name__ == "__main__":
    unittest.main()

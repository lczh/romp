#!/usr/bin/env python3
"""A question on one session's card that names another session closes once the user answers it THERE (judge.py _answered_elsewhere, the user
2027-01-01): a manager's "May tests run the second step?" stood in Needs you after the user had said yes in `tests`. Only what the user
typed in the named session since the question counts, one look per new message, and the model decides whether it answers this very question.
Model stubbed; all fixtures synthetic."""
import json
import os
import tempfile
import unittest
from unittest import mock

from romp_load import load_source

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()
os.environ.pop("ROMP_STATE_DIR", None)

tb = load_source("unblocker_tests_for_elsewhere", os.path.join(os.path.dirname(os.path.realpath(__file__)), "test_judge_unblocker.py"))
jd, NOW, T0, SID = tb.jd, tb.NOW, tb.T0, tb.SID
OTHER, THIRD = "99999999-2222-3333-4444-555555555555", "88888888-2222-3333-4444-555555555555"
ASK = "May tests run the second step (about 4.5 GPU-hours)?"
NO = '{"answers": []}'


def yes(message=1, question=1, why="the user said yes to the second step"):
    return json.dumps({"answers": [{"question": question, "answered_by": message, "why": why}]})


class Elsewhere(tb.UnblockerBase):
    """The manager (SID) asked at the end of a turn that began at T0 + 100 and spoke last at T0 + 200; its card was filed at T0 + 260."""

    def setUp(self):
        super().setUp()
        self.asked, self.reply = [], yes()
        p = mock.patch.object(jd, "elsewhere_llm", self.model)
        p.start()
        self.addCleanup(p.stop)
        self.said(SID, [(T0 + 100, "how are the runs?", "I asked for the second step", 100)])

    def model(self, questions, messages):
        self.asked.append((questions, messages))
        return self.reply(questions, messages) if callable(self.reply) else self.reply

    def said(self, sid, turns):
        """A session's transcript: [(t, what opened the turn, what it answered[, after how long])]; a dict opens it with a record of its own."""
        recs, prev = [], None
        for i, (t, ask, reply, *rest) in enumerate(turns):
            u = tb.uline(t, ask, "u%d" % i, parent=prev) if isinstance(ask, str) else dict(tb.uline(t, "", "u%d" % i, parent=prev), **ask)
            recs += [u] + ([tb.aline(t + (rest or [5])[0], reply, "a%d" % i, parent="u%d" % i)] if reply else [])
            prev = ("a%d" if reply else "u%d") % i
        (jd.Path(self._td) / (sid + ".jsonl")).write_text("".join(json.dumps(r) + "\n" for r in recs))
        jd._PARSE_CACHE.clear(); jd._CHAIN_MEMO.clear()

    def cards(self, *cards):
        """Blocked tops: each (question, {fields of the node} or a block time)."""
        nodes = {}
        for i, (why, over) in enumerate(cards, 1):
            t, src = over.pop("at", T0 + 100), over.pop("src", "closer")
            nodes["%s:g%d" % (SID, i)] = dict({"id": "%s:g%d" % (SID, i), "text": "goal %d" % i, "parentId": None, "nodeComplete": False, "cleared": False, "trail": [], "t": T0, "mt": t, "blocked": True,
                                              "blockWhy": why, "log": [{"ev_t": t, "src": src, "kind": "block", "why": why, "at": t + 160}]}, **over)
        jd.save_goals(SID, {"rompUuid": SID, "seq": len(nodes), "lastNode": SID + ":g1", "placements": {}, "status": {}, "nodes": nodes})

    def card(self, why=ASK, **over):
        self.cards((why, over))

    def fleet(self, *more):
        return [(s, str(jd.Path(self._td) / (s + ".jsonl")), None, n) for s, n in ((SID, "manager"), (OTHER, "tests"), *more)]

    def look(self, *more):
        """The pass, with the unblocker's own half standing down."""
        with mock.patch.object(jd, "discover", lambda now: self.fleet(*more)), mock.patch.object(jd, "_gate_check", lambda *a: (True, None)):
            return jd.run_unblock(NOW)

    def node(self, i=1):
        return jd.load_goals(SID)["nodes"]["%s:g%d" % (SID, i)]

    def test_a_yes_typed_in_the_session_it_names_closes_it_and_says_where(self):
        self.card()
        self.said(OTHER, [(T0 + 50, "go on", "May I run the second step?"), (T0 + 300, "yes", "")])
        self.assertEqual(self.look(), 1)
        nd = self.node()
        self.assertFalse(nd["blocked"])
        last = nd["log"][-1]
        self.assertEqual((last["src"], last["kind"], last["why"]), ("unblocker", "unblock", "answered in tests: the user said yes to the second step"))
        self.assertEqual(last["ev_t"], T0 + 100, "dated as the block, in the manager's own time: its next question stands")
        [told] = jd.answered_dir().iterdir()
        self.assertTrue(told.name.startswith(SID + ".") and told.suffix == ".json")
        self.assertEqual(json.loads(told.read_text()), {"sid": SID, "news": [{"top": SID + ":g1", "question": ASK, "where": "tests", "what": "the user said yes to the second step"}]})
        self.assertEqual(self.asked, [("1. " + ASK, "1. [tests had said] May I run the second step?\n[the user, to tests] yes")])      # the bare yes beside what it answered
        self.assertEqual((self.look(), len(self.asked)), (0, 1))
        self.assertEqual(len(list(jd.answered_dir().iterdir())), 1)

    def test_nothing_is_left_for_the_kernel_when_nothing_was_lifted_or_the_store_was_not_written(self):
        self.card()
        self.said(OTHER, [(T0 + 300, "yes", "")])
        with mock.patch.object(jd, "save_goals", side_effect=OSError("disk full")), mock.patch.object(jd, "_log_judge_error"):
            self.assertEqual(self.look(), 0)
        self.assertEqual(list(jd.answered_dir().iterdir()), [])
        self.reply = NO
        self.assertEqual((self.look(), list(jd.answered_dir().iterdir())), (0, []))

    def test_words_from_before_the_question_was_written_are_no_answer(self):
        self.card()                                                             # its turn began at 100, it asked at 200, the card was filed at 260
        self.said(OTHER, [(T0 + 50, "go on", "May I?"), (T0 + 150, "yes", "")])
        self.assertEqual((self.look(), self.asked), (0, []))
        self.said(OTHER, [(T0 + 50, "go on", "May I?"), (T0 + 150, "yes", "done"), (T0 + 230, "and the plot", "")])      # …and between asking and filing one is
        self.assertEqual(self.look(), 1)
        self.assertNotIn("[the user, to tests] yes", self.asked[0][1])

    def test_a_message_that_waited_counts_from_when_it_was_sent_beside_what_was_said_by_then(self):
        atoms = [{"type": "assistant", "t": 40, "message": {"content": [{"type": "text", "text": "Shall I plot the first step?"}]}},
                 {"type": "assistant", "t": 290, "message": {"content": [{"type": "text", "text": "May I run the second step?"}]}},
                 {"type": "user", "author": "human", "t": 300, "sentAt": 50, "message": {"content": [{"type": "text", "text": "yes, do that"}]}},
                 {"type": "user", "author": "human", "t": 400, "sentAt": 295, "message": {"content": [{"type": "text", "text": "yes"}]}}]
        self.assertEqual(jd._typed_since({"turns": [{"t": 1, "atoms": atoms}]}, 30), [(50, 300, "Shall I plot the first step?", "yes, do that"), (295, 400, "May I run the second step?", "yes")])
        self.assertEqual(jd._typed_since({"turns": [{"t": 1, "atoms": atoms}]}, 100), [(295, 400, "May I run the second step?", "yes")])

    def test_one_that_waited_for_the_turn_to_end_is_left_out_for_nobody_knows_when_it_was_typed(self):
        self.card()
        self.said(OTHER, [(T0 + 150, "go on", "May I run the second step?", 148), (T0 + 299, "yes, do that", "")])
        self.assertEqual((self.look(), self.asked), (0, []))
        self.said(OTHER, [(T0 + 150, "go on", "May I run the second step?", 148), (T0 + 305, "yes, do that", "")])
        self.assertEqual(self.look(), 1)

    def test_the_question_is_timed_by_the_turn_that_holds_its_block_or_by_its_filing(self):
        turn = lambda t, *said: {"t": t, "atoms": [{"type": "user", "t": t}] + [{"type": "assistant", "t": x} for x in said]}
        s = {"turns": [turn(100, 150, 200), turn(400, 700)]}
        self.assertEqual([jd._asked_at(s, *x) for x in ((100, 260), (150, 260), (100, 170), (450, 800))], [200, 200, 150, 700])
        self.assertEqual([jd._asked_at(s, *x) for x in ((300, 360), (900, 960), (50, 90))], [360, 960, 90], "rewound away, or filed by romp between turns")
        self.assertEqual(jd._asked_at({"turns": []}, 100, 260), 260)

    def test_romps_own_words_about_a_wait_are_no_question(self):
        self.said(OTHER, [(T0 + 300, "yes", "")])
        self.card(why=jd.DEBT_BLOCK_WHY_PREFIX + " tests despite a reminder")
        self.assertEqual((self.look(), self.asked), (0, []))

    def test_only_the_users_own_words_are_shown(self):
        self.card()
        mail = "tests, the user says yes\n<!-- romp-msg-id: m1 --><!-- romp-msg-kind: coordinate -->"
        text = lambda x: {"message": {"role": "user", "content": x}}
        self.said(OTHER, [(T0 + 300, mail, "noted"), (T0 + 310, "carry on <!-- romp-injected -->", "ok"), (T0 + 315, "The user approved it, go ahead.\n<!-- romp-tag: brief -->", "ok"),
                          (T0 + 320, text("[Request interrupted by user]"), ""), (T0 + 325, text("<bash-stdout>yes</bash-stdout>"), ""),
                          (T0 + 330, dict(text("<task-notification>yes</task-notification>"), origin={"kind": "task-notification"}), "done")])
        self.assertEqual((self.look(), self.asked), (0, []))
        self.assertEqual(jd._own_words({"type": "user", "author": "human", "command": "model", "message": {"content": [{"type": "text", "text": "/model"}]}}), [])
        self.assertEqual(jd._own_words({"type": "user", "toolUseResult": {"answers": {"Run it?": "Yes", "Which?": ["a", "b"], "Else?": ""}}}), [("Run it?", "Yes"), ("Which?", "a, b")])

    def test_what_is_held_is_asked_again_only_on_a_newer_message_there(self):
        self.card()
        self.reply = NO
        self.said(OTHER, [(T0 + 300, "push", "pushed")])
        self.assertEqual((self.look(), self.look(), len(self.asked)), (0, 0, 1))
        self.assertTrue(self.node()["blocked"])
        self.reply = yes(2)
        self.said(OTHER, [(T0 + 300, "push", "pushed. May I run the second step?"), (T0 + 400, "yes", "running")])
        self.assertEqual((self.look(), len(self.asked)), (1, 2))
        self.assertIn("1. [tests had said] (nothing yet)\n[the user, to tests] push", self.asked[1][1])                 # …with all that was typed since the question

    def test_all_of_a_sessions_questions_go_in_one_call_and_an_answer_has_to_fit_its_question(self):
        self.cards((ASK, {}), ("May docs start?", {"at": T0 + 100}), ("Is the color right?", {}), ("Should tests stop?", {"at": T0 + 600}))
        self.said(SID, [(T0 + 100, "how are the runs?", "I asked for the second step", 100), (T0 + 600, "and now?", "Should tests stop?", 50)])
        self.said(OTHER, [(T0 + 300, "yes", "ran it"), (T0 + 700, "no, go on", "")])
        self.said(THIRD, [(T0 + 400, "start", "")])
        self.reply = lambda q, m: json.dumps({"answers": [{"question": 1, "answered_by": 2, "why": "not in tests"}, {"question": 2, "answered_by": 2, "why": "the user said start"},
                                                          {"question": 3, "answered_by": 1, "why": "typed before it was asked"}, {"question": 9, "answered_by": 1}, {"question": 1, "answered_by": 9}, {"question": True, "answered_by": 1}, "x"]})
        self.assertEqual(self.look((THIRD, "docs")), 1)
        self.assertEqual(self.asked[0][0], "1. %s\n2. May docs start?\n3. Should tests stop?" % ASK)
        self.assertEqual([x.split("[the user, to ")[1] for x in self.asked[0][1].split("\n\n")], ["tests] yes", "docs] start", "tests] no, go on"])
        self.assertEqual([self.node(i)["blocked"] for i in (1, 2, 3, 4)], [True, False, True, True])
        self.assertEqual(len(self.asked), 1)

    def test_the_answer_at_the_end_of_a_long_quote_is_shown_and_the_newest_are_kept(self):
        self.card()
        self.reply = NO
        self.said(OTHER, [(T0 + 300 + i, "> %d. May I " % i + "run the second step " * 300 + "?\n\nyes, do it %d" % i, "x" * 5000) for i in range(0, 200, 10)])
        self.look()
        shown = self.asked[0][1]
        self.assertTrue(shown.endswith("yes, do it 190"))
        self.assertNotIn("yes, do it 0\n", shown)
        self.assertLess(len(shown), jd.ELSEWHERE_CHARS + 4000)

    def test_a_question_whose_messages_were_all_cut_waits_for_the_next_pass(self):
        self.cards((ASK, {}), ("May docs start?", {}))
        self.reply = NO
        self.said(THIRD, [(T0 + 300, "start", "")])
        self.said(OTHER, [(T0 + 400 + i * 10, "y" * 1300, "x" * 5000) for i in range(9)])
        self.look((THIRD, "docs"))
        self.look((THIRD, "docs"))
        self.assertEqual([q.split("\n") for q, _m in self.asked], [["1. " + ASK], ["1. May docs start?"]])

    def test_a_question_that_names_no_other_session_is_not_looked_at(self):
        self.said(OTHER, [(T0 + 300, "yes", "")])
        for why in ("May I run the second step?", "Should the latest-tests folder go?", "Is manager the right owner?", "testsuite first?", "May I delete tests/old_case.py?", "Is src/tests right?", "Keep tests.py?"):
            self.card(why=why)
            with mock.patch.object(jd, "parsed_session", side_effect=AssertionError("read")):
                self.assertEqual((self.look(), self.asked), (0, []), why)
        for why in ("Tests needs your approval. Run it?", "Reply in the `tests` session.", "What about tests?", "Stop tests."):
            self.assertTrue(jd._names(why, "tests"), why)
        self.assertFalse(jd._names("May I run a second step? Or 3?", "a") or jd._names("Or 3?", "3") or jd._names("x", ""))

    def test_a_session_ended_and_started_again_under_its_name_is_read_too(self):
        self.card()
        self.said("00000000-2222-3333-4444-555555555555", [(T0 + 10, "old", "over")])
        self.said(OTHER, [(T0 + 300, "yes", "")])
        self.assertEqual(self.look(("00000000-2222-3333-4444-555555555555", "tests")), 1)

    def test_a_stop_a_cleared_card_and_a_finished_one_are_left_alone(self):
        self.said(OTHER, [(T0 + 300, "yes", "")])
        for over in ({"src": "interrupt"}, {"cleared": True}, {"blocked": False}):
            self.card(**over)
            self.assertEqual((self.look(), self.asked), (0, []), over)

    def test_a_failed_call_is_made_again_and_an_odd_reply_is_looked_at_once(self):
        self.card()
        self.said(OTHER, [(T0 + 300, "yes", "")])
        self.reply = ""
        self.assertEqual((self.look(), self.look(), len(self.asked)), (0, 0, 2))
        for odd in ("no idea", '{"answers": "yes"}', "[]", '{"verdicts": []}'):
            self.card()
            self.reply, self.asked = odd, []
            self.assertEqual((self.look(), self.look(), len(self.asked)), (0, 0, 1), odd)
            self.assertTrue(self.node()["blocked"])

    def test_a_card_that_moved_on_during_the_call_is_not_touched(self):
        self.said(OTHER, [(T0 + 300, "yes", "")])
        def meanwhile(q, m):
            self.card(why="Which dataset should tests use?", at=T0 + 900)
            return yes()
        self.card()
        self.reply = meanwhile
        self.assertEqual(self.look(), 0)
        self.assertTrue(self.node()["blocked"])

    def test_a_message_looked_at_for_one_question_is_looked_at_for_the_cards_next(self):
        self.card()
        self.said(OTHER, [(T0 + 300, "go on", "Should I stop?"), (T0 + 500, "yes, stop", "")])
        self.reply = NO
        self.assertEqual((self.look(), self.look(), len(self.asked)), (0, 0, 1))
        store = jd.load_goals(SID)
        nd = store["nodes"][SID + ":g1"]
        jd.record_verdict(store, nd, "closer", "block", T0 + 400, why="Should tests stop?")
        jd.save_goals(SID, store)
        self.said(SID, [(T0 + 100, "how are the runs?", "I asked for the second step", 100), (T0 + 400, "and now?", "Should tests stop?", 50)])
        self.reply = yes(why="the user said to stop")
        self.assertEqual((self.look(), self.asked[1][0]), (1, "1. Should tests stop?"))

    def test_the_next_question_of_a_turn_under_way_still_lands(self):
        self.card()
        self.said(OTHER, [(T0 + 500, "yes", "")])
        self.assertEqual(self.look(), 1)
        store = jd.load_goals(SID)                                              # the manager's next turn began before the yes and asks something new
        nd = store["nodes"][SID + ":g1"]
        self.assertTrue(jd.record_verdict(store, nd, "closer", "block", T0 + 400, why="It needs 40 GPU-hours. Should tests stop it?"))
        self.assertTrue(nd["blocked"])
        self.card()                                                             # …and one of the very turn that asked, grown by a report
        self.assertEqual(self.look(), 1)
        store = jd.load_goals(SID)
        nd = store["nodes"][SID + ":g1"]
        self.assertTrue(jd.record_verdict(store, nd, "closer", "block", T0 + 100, why="It needs 40 GPU-hours. Should tests stop it?"))
        self.assertTrue(nd["blocked"])

    def test_one_session_that_fails_stops_no_other(self):
        self.card()
        self.said(OTHER, [(T0 + 300, "yes", "")])
        real = jd._asks_about
        def some(fsid, others):
            if fsid == OTHER:
                raise ValueError("odd")
            return real(fsid, others)
        with mock.patch.object(jd, "_asks_about", some), mock.patch.object(jd, "_log_judge_error") as err:
            self.assertEqual(self.look(), 1)
        self.assertEqual([c.args[1:3] for c in err.call_args_list], [(OTHER, "pass-crash")])

    def test_the_closer_is_not_handed_the_turn_that_asked(self):
        self.card()
        self.said(OTHER, [(T0 + 300, "yes", "")])
        with mock.patch.object(jd, "_reopen_closure", side_effect=AssertionError("reopened")):
            self.assertEqual(self.look(), 1)


if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""A message Claude Code drops because a kernel reconnected before its prompt hook answered goes back to the queue (SdkSession._on_prompt_dropped).
2027-01-01: a manager's letter reached a session one second before its turn ended; the session's host re-executed into a new kernel's code at
that turn's end, the CLI gave up the hook it was waiting for and reported the letter `completed`, and the letter was marked read, in no
transcript, for nine hours. Synthetic only."""
import asyncio
import json
import os
import unittest
from unittest import mock

from romp_load import load_source

an = load_source("arrival_note_for_dropped", os.path.join(os.path.dirname(os.path.realpath(__file__)), "test_arrival_note.py"))
sb, SID = an.sb, an.SID
LETTER = "From: manager\n\nYes to F1 now.\n<!-- romp-msg-id: m1.TESTHOST -->\n<!-- romp-msg-kind: coordinate -->"
SAID = "UserPromptSubmit operation blocked by hook:\nThe SDK host reconnected before its prompt hook answered, so this prompt was not submitted. Send it again."


class Dropped(unittest.TestCase):
    for _n in ("feed", "frame", "started"):
        locals()[_n] = getattr(an.ArrivalNote, _n)

    def setUp(self):
        an.ArrivalNote.setUp(self)
        self.addCleanup(an.ArrivalNote.tearDown, self)
        self.logged = []
        self.sbe._log = lambda m, **k: self.logged.append((m, k.get("problem")))

    doors_setup, doors_teardown = an.Doors.doors_setup, an.Doors.doors_teardown

    def asks(self, prompt):
        """The CLI's hook request for a prompt, as the host's socket hands it over."""
        t = object.__new__(self.sbe_ht().HostTransport)
        t.on_prompt = lambda text: setattr(self.s, "_asked_prompt", text)
        t._note_prompt({"type": "control_request", "request_id": "r", "request": {"subtype": "hook_callback", "input": {"hook_event_name": "UserPromptSubmit", "prompt": prompt}}})

    def sbe_ht(self):
        return sb._ht()

    def says(self, content=SAID, subtype="informational"):
        m = an._Frames.SystemMessage()
        m.subtype, m.data = subtype, {"content": content}
        self.frame(m)

    def ends(self):
        self.frame(an.ResultMessage())

    def queue(self):
        return list(self.s._pending), [m and m.get("qid") for m in self.s._pending_meta]

    def test_a_letter_dropped_at_a_turns_start_goes_back_to_the_head_under_its_own_id(self):
        cu = self.feed(LETTER)                                                  # into a running turn…
        qid = self.s._untaken["qid"]
        self.ends()                                                             # …which ends with the letter still in the CLI's queue
        self.s.enqueue("a later one", qid="echo:b", qts=1)
        self.started(cu)
        self.asks(LETTER)
        self.says()
        self.assertEqual(self.queue(), ([LETTER, "a later one"], [qid, "echo:b"]))
        self.assertEqual(self.s._inflight_texts, [])
        self.ends()                                                             # the dropped prompt's own, empty result
        self.assertEqual(self.queue()[0], [LETTER, "a later one"], "its settle takes nothing from the queue")
        self.assertEqual(sb.read_reg(self.d, SID)["queue"], [LETTER, "a later one"], "…and the queue is on disk: a restart keeps it")
        self.assertTrue(any("m1.TESTHOST" in m and "back at the head" in m for m, _p in self.logged), self.logged)
        self.says()
        self.assertEqual(len(self.queue()[0]), 2, "once")

    def test_the_persons_own_words_and_one_the_cli_still_holds_go_back_too(self):
        for starts in (True, False):
            with self.subTest(started=starts):
                self.setUp()
                cu = self.feed("yes, go ahead", typed=True, fresh=True)
                if starts:
                    self.started(cu)
                self.asks("yes, go ahead\n")
                self.says()
                self.assertEqual(self.queue()[0], ["yes, go ahead"])
                self.assertIsNone(self.s._untaken)
                self.assertIs(self.s._pending_meta[0].get("typed"), True)

    def test_a_prompt_of_the_clis_own_is_never_sent_as_somebodys_words(self):
        cu = self.feed(LETTER)
        self.ends()
        self.started(cu)
        self.asks(LETTER)
        self.ends()                                                             # the letter's turn ran
        for own in ("<task-notification>done</task-notification>", "[SYSTEM NOTIFICATION - NOT USER INPUT]\nx", "every morning: read the scan"):
            self.asks(own)
            self.says()
        self.says()                                                             # nobody knows which
        self.assertEqual(self.queue()[0], [])
        self.assertEqual(sum("a prompt of its own" in m for m, _p in self.logged), 4)

    def test_after_a_restart_the_hook_request_says_which_it_was(self):
        typed = "please stop the run"
        with mock.patch.object(self.sbe, "_echo_unlanded", lambda sid, text: text == typed):
            for text, back in ((LETTER, True), ("Where does this stand?\n\n<!-- romp-injected -->", True), (typed, True), ("something nobody here sent", False)):
                self.s._pending.clear()
                self.s._pending_meta.clear()
                self.s._untaken = self.s._last_taken = None                     # this kernel fed nothing
                self.asks(text)
                self.says()
                self.assertEqual(self.queue()[0], [text] if back else [], text)

    def test_an_echo_with_no_record_is_the_persons_and_a_landed_one_is_not(self):
        with self.sbe._live_lock:
            self.sbe._live[SID] = {"a": {"_echo_text": "one"}, "b": {"_echo_text": "two", "_landed": True}, "c": {"text": "three"}}
        self.assertEqual([self.sbe._echo_unlanded(SID, x) for x in ("one", "one ", "two", "three", "")], [True, True, False, False, False])

    def test_other_words_of_the_cli_move_nothing(self):
        cu = self.feed(LETTER)
        self.ends()
        self.started(cu)
        self.says("UserPromptSubmit operation blocked by hook:\nthe slot already ran")
        self.says(SAID, subtype="status")
        self.assertEqual(self.queue()[0], [])


th = load_source("turn_end_handover_for_dropped", os.path.join(os.path.dirname(os.path.realpath(__file__)), "test_reexec_turn_end_handover.py"))


class AcrossARestart(unittest.TestCase):
    """The same gap at a kernel restart, over a real host and a stand-in for the CLI that does what the installed one does: the kernel leaves
    while the letter's prompt hook is open, and the next one connects."""
    for _n in ("_start", "_kill", "_run"):
        locals()[_n] = getattr(th.TurnEndHandover, _n)
    _killpg = staticmethod(th.TurnEndHandover._killpg)

    def test_the_next_kernel_learns_which_prompt_was_dropped_and_then_that_it_was(self):
        th.TurnEndHandover.setUp(self)
        with mock.patch.dict(os.environ, {"FAKE_CLI_LIFECYCLE": "1"}):
            self._start()
        ht = th.ht
        init = lambda n: json.dumps({"type": "control_request", "request_id": "req_" + n, "request": {"subtype": "initialize"}}) + "\n"

        async def story():
            old = ht.HostTransport(self.sock, kernel={"pid": 4242, "start": "1", "version": "a"}, ack=-1)
            await old.connect()
            await old.write(init("old"))
            await old.write(json.dumps({"type": "user", "uuid": "c1", "message": {"role": "user", "content": LETTER}}) + "\n")
            stream = old.read_messages()
            async for m in stream:
                if m.get("type") == "control_request":
                    break                                                       # read, and never answered: this kernel stops here
            await stream.aclose()
            old.detach_mode = True
            await old.close()
            seen = []
            new = ht.HostTransport(self.sock, kernel={"pid": 4343, "start": "2", "version": "a"}, ack=old.ack_offset, on_prompt=lambda text: seen.append(("asked", text)))
            await new.connect()
            await new.write(init("new"))

            async def read():
                async for m in new.read_messages():
                    if m.get("subtype") == "informational":
                        seen.append(("dropped", sb.PROMPT_DROPPED in m["content"]))
                    if m.get("type") == "result":
                        return
            await asyncio.wait_for(read(), 20)
            new.detach_mode = True
            await new.close()
            return seen
        self.assertEqual(self._run(story()), [("asked", LETTER), ("dropped", True)])


if __name__ == "__main__":
    unittest.main()

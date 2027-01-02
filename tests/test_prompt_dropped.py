#!/usr/bin/env python3
"""A message Claude Code drops because a kernel reconnected before its prompt hook answered goes back to the queue (SdkSession._on_prompt_dropped).
2027-01-01: a manager's letter reached a session one second before its turn ended; the session's host re-executed into a new kernel's code at
that turn's end, the CLI gave up the hook it was waiting for and reported the letter `completed`, and the letter was marked read, in no
transcript, for nine hours. Synthetic only."""
import asyncio
import json
import os
import tempfile
import unittest
from unittest import mock

from romp_load import load_source

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()
os.environ.pop("ROMP_STATE_DIR", None)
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

    def wire(self, rec):
        """A record of the CLI's as the host's socket hands it over, which is before the session reads it. Wired as the backend does it."""
        if getattr(self.s, "wired", None) is None:
            with mock.patch.object(self.sbe, "_kernel_identity", lambda: {"pid": 1, "start": "1", "version": "a"}, create=True):
                self.s.wired = self.sbe._new_host_transport(self.s, "/nowhere", -1)
        self.s.wired._note_prompt(rec)

    def asks(self, prompt, rid="r", cancel=True):
        """The CLI's hook request for a prompt, taken back as it is when a kernel reconnects."""
        self.wire({"type": "control_request", "request_id": rid, "request": {"subtype": "hook_callback", "input": {"hook_event_name": "UserPromptSubmit", "prompt": prompt}}})
        if cancel:
            self.wire({"type": "control_cancel_request", "request_id": rid})

    def says(self, content=SAID, subtype="informational", read=True):
        self.wire({"type": "system", "subtype": subtype, "content": content})
        if read:
            self.reads(content, subtype)

    def reads(self, content=SAID, subtype="informational"):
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
        self.asks(LETTER)
        self.says()
        self.assertEqual(len(self.queue()[0]), 2, "nor when a later kernel is handed the same records again")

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
        self.assertEqual(self.s._inflight_texts, [])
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

    def test_the_next_prompts_request_may_be_in_before_the_session_reads_of_the_drop(self):
        other = LETTER.replace("m1.", "m2.")
        for first, then, back in ((LETTER, other, [LETTER]), (LETTER, "<task-notification>x</task-notification>", [LETTER]), ("<task-notification>x</task-notification>", LETTER, [])):
            with self.subTest(first=first[:20], then=then[:20]):
                self.setUp()
                self.asks(first, "r1")
                self.says(read=False)
                self.asks(then, "r2", cancel=False)                             # the CLI runs the next one at once
                self.reads()
                self.assertEqual(self.queue()[0], back)

    def test_two_dropped_in_a_row_are_told_apart(self):
        other = LETTER.replace("m1.", "m2.")
        for text, rid in ((LETTER, "r1"), (other, "r2")):
            self.asks(text, rid)
            self.says(read=False)
        self.reads()
        self.assertEqual(self.queue()[0], [LETTER])
        self.reads()
        self.assertEqual(sorted(self.queue()[0]), sorted([LETTER, other]))

    def test_a_letter_the_reconnect_gave_back_to_the_mail_server_is_not_queued_too(self):
        cu = self.feed(LETTER)
        self.ends()
        self.started(cu)
        self.s._inflight_texts.clear()                                          # the host's hello does that
        self.asks(LETTER)
        self.says()
        self.assertEqual(self.queue()[0], [LETTER], "gone from the list is not gone back")
        self.setUp()
        cu = self.feed(LETTER)
        self.ends()
        self.started(cu)
        self.s.resume_sid = "r"
        self.sbe.postal_restore = lambda sid, mids: set(mids)
        self.s._strand_texts([LETTER])
        self.asks(LETTER)
        self.says()
        self.assertEqual(self.queue()[0], [])
        self.assertTrue(any("on its way again already" in m for m, _p in self.logged), self.logged)

    def test_a_drop_the_last_connection_never_read_of_does_not_answer_for_the_next(self):
        other = LETTER.replace("m1.", "m2.")
        self.asks(other)
        self.says(read=False)
        self.s.wired = None                                                     # torn down, and a new connection
        cu = self.feed(LETTER)
        self.ends()
        self.started(cu)
        self.asks(LETTER)
        self.says()
        self.assertEqual(self.queue()[0], [LETTER])

    def test_the_cancel_may_come_on_one_connection_and_the_line_on_the_next(self):
        """Every deploy: the new kernel connects, the CLI takes the request back, and the host re-executes into the new code before the kernel has
        read on. Live 2027-01-01 11:16 PM: the line said nothing of which, and a letter would have been left to the look, a person's words lost."""
        for cut in (1, 2):                                                       # before the cancel, and after it
            with self.subTest(cut=cut):
                self.setUp()
                request = {"type": "control_request", "request_id": "r", "request": {"subtype": "hook_callback", "input": {"hook_event_name": "UserPromptSubmit", "prompt": LETTER}}}
                for i, rec in enumerate((request, {"type": "control_cancel_request", "request_id": "r"})):
                    if i == cut:
                        self.s.wired = None
                    self.wire(rec)
                if cut == 2:
                    self.s.wired = None
                self.says()
                self.assertEqual(self.queue()[0], [LETTER])

    def test_a_request_taken_back_for_another_reason_answers_for_no_later_drop(self):
        self.asks(LETTER, "r1")                                                 # a stop while the hook waited: no line follows
        self.asks("<task-notification>x</task-notification>", "r2", cancel=False)
        self.says()
        self.assertEqual(self.queue()[0], [])

    def test_the_two_halves_look_for_the_same_words(self):
        self.assertEqual(self.sbe_ht().PROMPT_DROPPED, sb.PROMPT_DROPPED)

    def sbe_ht(self):
        return sb._ht()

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
            new = ht.HostTransport(self.sock, kernel={"pid": 4343, "start": "2", "version": "a"}, ack=old.ack_offset, on_prompt_dropped=lambda text: seen.append(("dropped", text)))
            await new.connect()
            await new.write(init("new"))

            async def read():
                async for m in new.read_messages():
                    if m.get("subtype") == "informational":
                        seen.append(("read of it", sb.PROMPT_DROPPED in m["content"]))
                    if m.get("type") == "result":
                        return
            await asyncio.wait_for(read(), 20)
            new.detach_mode = True
            await new.close()
            return seen
        self.assertEqual(self._run(story()), [("dropped", LETTER), ("read of it", True)])


if __name__ == "__main__":
    unittest.main()

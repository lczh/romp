#!/usr/bin/env python3
"""Peer mail fed to a session and stranded by a connection rebuild is HANDED BACK to the bus, never dropped.

The bus delivers a message by writing it into the recipient's maildir, CLAIMING it (new/ -> cur/), and POSTing
the banner to the kernel's /deliver; the kernel enqueues it and answers `injected: true`, on which the bus treats
its durable copy as spent. `injected` only ever meant "queued in kernel memory". When the session's connection is
rebuilt (a model or effort pin does this silently) after the banner was FED but before its turn resulted,
SdkSession._reconcile_stranded takes the fed text off the in-flight list; on a RESUMABLE conversation its documented
policy is flag-only (a re-feed could duplicate a turn that genuinely landed), and the flag it flips is the send's
input ECHO. Peer mail has no echo by design (SdkBackend.deliver), so until 2026-09-12 the banner was dropped with no
queue entry, no flag, no log line and no word to the bus, whose only copy sat in cur/ where nothing reads it again:
fifteen messages to two sessions vanished in twenty minutes while every sender was told "delivered".

The fix: a banner names its own messages (`<!-- romp-msg-id: <id> -->`), and the bus already knows how to put a
claimed message back under its original id (restore, the roll-back the not-injected push takes). On the resumable
branch a stranded banner's ids are handed back to the bus (SdkBackend.postal_restore, the kernel-installed hook that
POSTs the bus's /restore), which puts them back in new/ and wakes the session, so the mail re-delivers under the same
identity. A banner the bus could not take back (no bus, a refusal), or whose ids it holds NONE of (another host's bus
does: the wake-router forwarded it here), is re-headed in the queue instead: a banner landing twice in the resumed
conversation beats a peer told "delivered" for mail nobody read. The duplicate is accepted only when the transcript
scan (_text_landed) cannot rule it out: a banner that already landed before the teardown stays where it is. Every
OTHER fed text keeps the flag-only path exactly as before (ReconnectStrandIsFlagOnly in test_sdk_echo_durability
pins it).

SYNTHETIC fixtures only: invented text, placeholder uuids, no real session names or message ids."""
import json
import os
import tempfile
import threading
import time
import unittest
import uuid
import urllib.error
import urllib.request
from unittest import mock
from http.server import ThreadingHTTPServer
from romp_load import load_source

HERE = os.path.dirname(os.path.realpath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin")
# Hermetic state BEFORE the loads — both modules resolve their state root at import time.
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()
os.environ.pop("ROMP_STATE_DIR", None)  # a live kernel's export outranks the XDG floor
sb = load_source("romp_sdk_backend_putback", os.path.join(BIN, "romp_sdk_backend.py"))
pm = load_source("romp_postal_putback", os.path.join(BIN, "romp-postal-service"))

SID = "11111111-2222-3333-4444-555555555555"
PEER = "22222222-3333-4444-5555-666666666666"
MID1 = "1700000000.111111.TESTHOST"
MID2 = "1700000001.222222.TESTHOST"
MID3 = "1700000002.333333.TESTHOST"


def _banner(*mids, body="the pod is up; please take the next fire"):
    """A bus banner exactly as _push hands it to /deliver: one message per id, the bus's own formatter."""
    return pm.format_push([{"from": "alpha", "from_id": PEER, "body": body, "id": m, "date": ""} for m in mids])


class _StrandWorld(unittest.TestCase):
    """A registry + empty transcript for one RESUMABLE SDK session, registered without its thread (no loop), the
    same harness ReconnectStrandIsFlagOnly uses: _text_landed answers False, the exact 'missed scan' shape the
    resumable branch refuses to trust with a re-feed."""

    def setUp(self):
        self.state = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.state, "sdk"))
        with open(os.path.join(self.state, "session-hosts"), "w") as f:
            f.write("off")                            # a self-minted state root pins per-session hosts off
        os.environ["CLAUDE_CONFIG_DIR"] = os.path.join(self.state, "claude")
        self.cwd = os.path.join(self.state, "proj")
        os.makedirs(self.cwd, exist_ok=True)
        tp = sb.transcript_path(self.cwd, SID)
        os.makedirs(os.path.dirname(tp), exist_ok=True)
        open(tp, "w").close()
        self.logged = []
        self.be = sb.SdkBackend(self.state, "/bin/true", lambda *a, **k: None, log=self.logged.append)

    def tearDown(self):
        os.environ.pop("CLAUDE_CONFIG_DIR", None)

    def _sess(self, **extra):
        reg = {"sid": SID, "name": "web", "mode": "acceptEdits",
               "alive": True, "cwd": self.cwd, "lastSid": SID}
        reg.update(extra)
        sb.write_reg(self.be.state_dir, SID, reg)
        s = sb.SdkSession(self.be, dict(reg))
        self.be.sessions[SID] = s
        return s

    def _strand(self, s, *texts):
        s.inflight = len(texts)
        s._inflight_texts.extend(texts)
        s._reconcile_stranded()

    def _stash_echo(self, text, t=100):
        e = {"type": "user", "uuid": "echo:" + text[:10], "session_id": SID, "t": t,
             "parentUuid": None, "author": "human", "_echo_text": text,
             "message": {"role": "user", "content": [{"type": "text", "text": text}]}}
        self.be._live.setdefault(SID, {})[e["uuid"]] = e
        return e


class StrandedMailGoesBackToTheBus(_StrandWorld):

    def test_a_stranded_banner_is_handed_back_to_the_bus_by_message_id(self):
        s = self._sess()                                  # lastSid set → resumable: the flag-only branch
        self.assertEqual(s.resume_sid, SID)
        handed = []
        self.be.postal_restore = lambda sid, mids: (handed.append((sid, list(mids))), set(mids))[1]
        self._strand(s, _banner(MID1, MID2))
        self.assertEqual(handed, [(SID, [MID1, MID2])],
                         "a fed-but-unresulted postal banner is handed back to the bus by its message ids; "
                         "before the fix it was dropped: no echo to flag, no queue entry, no word to the bus")
        self.assertEqual(s.pending(), [], "the bus re-delivers under the same ids; nothing is re-fed here")
        self.assertEqual((sb.read_reg(self.be.state_dir, SID) or {}).get("queue") or [], [])
        self.assertEqual(s.inflight, 0, "the strand still settles the counters")
        self.assertTrue(any(MID1 in ln and MID2 in ln for ln in self.logged),
                        "one log line names the ids handed back: %r" % (self.logged,))

    def test_an_id_the_bus_holds_under_a_pending_fault_is_said_so_and_not_re_fed(self):
        # round four of the lows PR: with unknown ids folded into the held set, a permanently unreadable cur/ leaves the mail
        # with the bus and the banner is not re-headed (no second id, an honest pending receipt, a durable record, recovery
        # when cur/ reads); the kernel's own line says the pending fault beside the ids handed back
        s = self._sess()
        class _Held(set):
            held = frozenset()
        def hook(sid, mids):
            out = _Held(mids); out.held = {MID2}
            return out
        self.be.postal_restore = hook
        self._strand(s, _banner(MID1, MID2))
        self.assertEqual(s.pending(), [], "neither id is re-fed")
        line = next(ln for ln in self.logged if "handed back to the bus" in ln)
        self.assertIn(MID1, line.split("PENDING fault")[0], "the put-back id is named as handed back")
        self.assertIn("held by the bus under a PENDING fault", line); self.assertIn(MID2, line.split("PENDING fault")[1])
        self.assertIn("receipt reads pending", line)
        # round five, low (a): the one shape a real unlistable cur/ produces, every claim held at once: no empty "handed back ()"
        s2 = self._sess(); self.logged.clear()
        def hook_all(sid, mids):
            out = _Held(mids); out.held = set(mids)
            return out
        self.be.postal_restore = hook_all
        self._strand(s2, _banner(MID1, MID2))
        self.assertEqual(s2.pending(), [], "held, not re-fed, not re-headed")
        line = next(ln for ln in self.logged if "stranded mail" in ln and "PENDING fault" in ln)
        self.assertNotIn("handed back to the bus by id", line, "nothing was put back: the clause is suppressed")
        self.assertNotIn("()", line)
        self.assertIn(MID1, line); self.assertIn(MID2, line)

    def test_a_banner_the_bus_cannot_take_back_is_re_headed_not_dropped(self):
        s = self._sess()
        def refuse(sid, mids):
            raise ConnectionRefusedError("no bus on the port")
        self.be.postal_restore = refuse
        banner = _banner(MID1)
        self._strand(s, banner)
        self.assertEqual(s.pending(), [banner],
                         "with no bus to hold it, the banner goes back to the head of the queue for the new "
                         "client — a duplicate in the resumed conversation beats a silent loss")
        self.assertEqual((sb.read_reg(self.be.state_dir, SID) or {}).get("queue") or [], [banner],
                         "…and it is persisted, so a restart in between cannot lose it either")
        self.assertTrue(any(MID1 in ln and "re-head" in ln for ln in self.logged),
                        "the log names the id and says it was re-headed: %r" % (self.logged,))

    def test_an_id_the_bus_no_longer_holds_is_not_re_fed(self):
        # The bus's answer is authoritative about its own files: in a PARTIAL answer, an id it did not put back is
        # gone from its box (recalled by its sender, or swept) and must not come back through the queue on the
        # kernel's say-so. (An answer holding none of the ids is another matter: the next case.)
        s = self._sess()
        self.be.postal_restore = lambda sid, mids: {MID1}            # MID2 was recalled meanwhile
        self._strand(s, _banner(MID1, MID2))
        self.assertEqual(s.pending(), [], "the bus answered: what it holds re-delivers, what it lost is gone")
        self.assertTrue(any(MID2 in ln for ln in self.logged), "the missing id is named: %r" % (self.logged,))

    def test_a_bus_that_holds_none_of_the_ids_gets_the_banner_re_headed(self):
        # The wake-router case: the banner was forwarded from another host, whose bus holds the claimed file;
        # the local bus answers with nothing put back. Nothing else removes a live session's cur/ file, so an
        # empty answer is "never held", not "gone", and the banner text is the last copy of the mail.
        s = self._sess()
        self.be.postal_restore = lambda sid, mids: set()
        banner = _banner(MID1, MID2)
        self._strand(s, banner)
        self.assertEqual(s.pending(), [banner], "re-headed for the new client, not dropped")
        self.assertEqual((sb.read_reg(self.be.state_dir, SID) or {}).get("queue") or [], [banner], "and persisted")
        self.assertTrue(any(MID1 in ln and MID2 in ln and "re-head" in ln for ln in self.logged),
                        "a problem line names both ids and says it was re-headed: %r" % (self.logged,))

    def test_a_banner_that_landed_before_the_teardown_is_not_handed_back(self):
        # The teardown can come AFTER the CLI wrote the banner's user record (a stream error or timeout mid-turn,
        # the record written before the model call). The resumed conversation already carries the mail; the bus
        # re-delivering it under the same id would put the delegate in front of the agent twice. The transcript
        # scan answers True here, which is definitive, so the banner is left where it is.
        s = self._sess()
        banner = _banner(MID1)
        with open(sb.transcript_path(self.cwd, SID), "a") as f:
            f.write(json.dumps({"type": "user", "timestamp": "2026-01-01T00:00:00.000Z",
                                "message": {"role": "user", "content": [{"type": "text", "text": banner}]}}) + "\n")
        self.assertIs(self.be._text_landed(SID, banner), True)
        called = []
        self.be.postal_restore = lambda sid, mids: called.append(list(mids)) or set(mids)
        self._strand(s, banner)
        self.assertEqual(called, [], "the bus is not asked to put back mail the conversation already carries")
        self.assertEqual(s.pending(), [], "and nothing is re-fed")
        self.assertEqual((sb.read_reg(self.be.state_dir, SID) or {}).get("queue") or [], [])
        self.assertEqual(len([ln for ln in self.logged if MID1 in ln and "landed" in ln]), 1,
                         "one log line names the id and says it landed: %r" % (self.logged,))

    def test_a_banner_the_scan_cannot_place_is_still_handed_back(self):
        # The skip needs a DEFINITIVE answer. The harness's empty transcript reads False (readable, nothing landed:
        # the incident's shape) and a transcript that cannot be read reads None; neither proves the banner landed,
        # since the abandoned client may still have been flushing its record, so both hand back as before.
        handed = []
        self.be.postal_restore = lambda sid, mids: handed.append(list(mids)) or set(mids)
        s = self._sess()
        self.assertIs(self.be._text_landed(SID, _banner(MID1)), False)
        self._strand(s, _banner(MID1))
        os.remove(sb.transcript_path(self.cwd, SID))
        s = self._sess()
        self.assertIsNone(self.be._text_landed(SID, _banner(MID2)))
        self._strand(s, _banner(MID2))
        self.assertEqual(handed, [[MID1], [MID2]], "False and None both proceed to the bus; only True skips")
        self.assertEqual(s.pending(), [])

    def test_without_a_hook_installed_the_banner_is_still_not_lost(self):
        # A stand-in backend (older kernels, tests) with no postal_restore: the fallback is the re-head.
        s = self._sess()
        self.assertFalse(callable(getattr(self.be, "postal_restore", None)))
        banner = _banner(MID1)
        self._strand(s, banner)
        self.assertEqual(s.pending(), [banner])

    def test_a_typed_send_keeps_the_flag_only_path(self):
        # Unchanged for everything that is not a postal banner (ReconnectStrandIsFlagOnly's contract).
        s = self._sess()
        called = []
        self.be.postal_restore = lambda sid, mids: called.append(mids) or set(mids)
        text = "typed while the reconnect tore the client down"
        e = self._stash_echo(text, t=300)
        self._strand(s, text)
        self.assertEqual(called, [], "a typed send carries no message id; the bus is never asked about it")
        self.assertEqual(s.pending(), [], "flag-only: never re-fed")
        self.assertTrue(e.get("dropped"), "the loss surfaces on the echo as before")

    def test_a_mixed_strand_hands_back_the_mail_and_flags_the_typing(self):
        s = self._sess()
        handed = []
        self.be.postal_restore = lambda sid, mids: (handed.append(list(mids)), set(mids))[1]
        text = "and the human's follow-up, fed the same second"
        e = self._stash_echo(text, t=300)
        self._strand(s, _banner(MID1), text)
        self.assertEqual(handed, [[MID1]])
        self.assertEqual(s.pending(), [])
        self.assertTrue(e.get("dropped"))

    def test_a_fresh_conversation_still_re_heads_everything(self):
        # The other branch is untouched: no init ever streamed → the queue re-head is the loss-proof path.
        s = self._sess(lastSid="")
        self.assertIsNone(s.resume_sid)
        called = []
        self.be.postal_restore = lambda sid, mids: called.append(mids) or set(mids)
        banner = _banner(MID1)
        self._strand(s, banner)
        self.assertEqual(s.pending(), [banner])
        self.assertEqual(called, [], "re-headed here, not handed back: the new client feeds it itself")

    def test_postal_mids_reads_the_banner_and_nothing_else(self):
        self.assertEqual(sb.postal_mids(_banner(MID1, MID2)), [MID1, MID2])
        self.assertEqual(sb.postal_mids(_banner(MID1, MID1)), [MID1], "deduped, order kept")
        self.assertEqual(sb.postal_mids("a typed line with no marker"), [])
        self.assertEqual(sb.postal_mids(""), [])
        self.assertEqual(sb.postal_mids(None), [])


class TheMailOfAnEndedSessionGoesBack(_StrandWorld):
    """The user ends a session (SdkBackend.kill, behind every End door) while peer mail waits in its queue: the mail goes back to
    the bus by id, once the session's thread has ended. Until 2026-12-28 it stayed in the ended session's queue, its sender told
    it was read."""

    def setUp(self):
        super().setUp()
        self.handed = []
        self.be.postal_restore = lambda sid, mids: (self.handed.extend(mids), set(mids))[1]

    def _queue(self):
        return (sb.read_reg(self.be.state_dir, SID) or {}).get("queue")

    def _waiting(self):
        """A session in one long command: the CLI holds the first letter, the rest waits behind it, among the user's own words. What
        an End schedules on its loop is done at once."""
        s = self._sess(queue=[_banner(MID2), "typed by the user", _banner(MID3)])
        s.loop, s.client = mock.Mock(call_soon_threadsafe=lambda f, *a: f(*a)), object()
        s._untaken = {"text": _banner(MID1), "item": _banner(MID1), "fresh": False, "settled": False, "t": 100, "off": 0, "fsid": SID}
        return s

    def _thread_ends(self, s):
        async def over():
            pass
        with mock.patch.object(s, "_amain", over):
            s._run()

    def _hand_backs(self):
        for t in [t for t in threading.enumerate() if t.name.startswith("end-mail:")]:
            t.join(10)

    def test_the_letters_go_back_once_the_thread_has_ended_and_the_users_words_stay(self):
        s = self._waiting()
        self.be.kill(SID)
        self.assertEqual(self.handed, [], "the CLI may still take the letter it holds")
        self._thread_ends(s)
        self.assertEqual(self.handed, [MID1, MID2, MID3], "each letter once, the held one too")
        self.assertEqual(self._queue(), ["typed by the user"], "a revive finds the letters in the box, not here as well")

    def test_words_that_quote_a_letters_marker_stop_no_letter(self):
        quote = "it writes <!-- romp-msg-id: <id> --> under each letter"
        s = self._waiting()
        sb.write_reg(self.be.state_dir, SID, dict(sb.read_reg(self.be.state_dir, SID), queue=[_banner(MID2) + quote, quote, _banner(MID3)]))
        self.be.kill(SID)
        self._thread_ends(s)
        self.assertEqual([m for m in self.handed if m != "<id>"], [MID1, MID2, MID3])
        self.assertEqual(self._queue(), [quote], "the user's own words, for a revive")

    def test_a_letter_the_cli_took_before_the_end_is_not_handed_back(self):
        s = self._waiting()
        with open(sb.transcript_path(self.cwd, SID), "a") as f:
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": _banner(MID1)}]}}) + "\n")
        self.be.kill(SID)
        self._thread_ends(s)
        self.assertEqual(self.handed, [MID2, MID3])
        self.assertEqual(self._queue(), ["typed by the user"])

    def _revive(self):
        self.be.resume("web", SID)
        s = self.be.sessions[SID] = sb.SdkSession(self.be, sb.read_reg(self.be.state_dir, SID))
        return s

    def test_a_session_revived_while_its_thread_was_ending_keeps_the_queue_it_read(self):
        s = self._waiting()
        self.be.kill(SID)
        s2 = self._revive()
        self._thread_ends(s)
        self.assertEqual(self.handed, [])
        self.assertEqual(s2.pending(), [_banner(MID1), _banner(MID2), "typed by the user", _banner(MID3)],
                         "the letter the old CLI held too, each once and in order")

    def test_a_letter_held_across_a_reconnect_reaches_the_session_revived_before_its_old_thread_ended(self):
        s = self._waiting()
        s.client = None                                  # between two connections: no CLI to stop, the hold is carried
        self.be.kill(SID)
        self._revive()
        with mock.patch.object(self.be, "deliver") as deliver:
            self._thread_ends(s)
        self.assertEqual(deliver.mock_calls, [mock.call(SID, _banner(MID1))])

    def test_a_session_revived_while_the_bus_does_not_answer_loses_and_repeats_nothing(self):
        s, revived = self._waiting(), []

        def stalled(sid, mids):
            revived.append(self._revive())
            revived[0].unqueue(0)                        # its CLI is fed the first letter
            raise TimeoutError("timed out")
        self.be.postal_restore = stalled
        self.be.kill(SID)
        self._thread_ends(s)
        self.assertEqual(len(revived), 1, "asked about the first letter only: the session lives")
        self.assertEqual(self._queue(), [_banner(MID2), "typed by the user", _banner(MID3)], "the running session's queue, as it saved it")
        self.assertEqual(revived[0].pending(), self._queue())

    def test_a_letter_the_bus_took_as_the_session_was_revived_leaves_the_queue_it_runs_on(self):
        s, revived = self._waiting(), []
        self.be.postal_restore = lambda sid, mids: (revived.append(self._revive()), self.handed.extend(mids), set(mids))[2]
        self.be.kill(SID)
        self._thread_ends(s)
        self.assertEqual(self.handed, [MID1], "it comes from the mailbox now")
        self.assertEqual(revived[0].pending(), [_banner(MID2), "typed by the user", _banner(MID3)])
        self.assertEqual(self._queue(), revived[0].pending())

    def test_a_kernel_that_dies_as_it_asks_the_bus_leaves_the_letters_to_the_next_one(self):
        class Dies(BaseException):
            pass
        s = self._waiting()
        self.be.postal_restore = mock.Mock(side_effect=Dies)
        self.be.kill(SID)
        with self.assertRaises(Dies):
            self._thread_ends(s)
        self.assertEqual(self._queue(), [_banner(MID1), _banner(MID2), "typed by the user", _banner(MID3)])

    def test_the_next_kernel_hands_back_what_an_end_left_but_not_the_letters_of_long_ago(self):
        new = ["%d.1_a.TESTHOST" % (time.time() - ago) for ago in (3600, 60)]
        queue = [_banner(MID1), _banner(new[0]), "typed by the user", _banner(new[1])]
        self._sess(queue=queue, alive=False)
        sb.write_reg(self.be.state_dir, PEER, {"sid": PEER, "name": "api", "alive": True, "cwd": self.cwd, "queue": [_banner(new[0])]})
        with mock.patch.object(sb, "BOOT_MAIL_WAIT_S", 0), mock.patch.object(self.be, "_ensure"), mock.patch.object(self.be, "_start_test_root_sweep"):
            self.be._boot_reconcile(sb.list_regs(self.be.state_dir))
            for t in [t for t in threading.enumerate() if t.name == "boot-mail"]:
                t.join(10)
        self.assertEqual(self.handed, new, "of the ended session alone")
        self.assertEqual(self._queue(), [_banner(MID1), "typed by the user"], "the old letter waits for a revive, as it did")

    def test_a_registry_from_before_it_named_its_session_loses_nothing(self):
        self._waiting()
        del self.be.sessions[SID]
        reg = sb.read_reg(self.be.state_dir, SID)
        del reg["sid"]
        sb.write_reg(self.be.state_dir, SID, reg)
        self.be.kill(SID)
        self._hand_backs()
        self.assertEqual((self.handed, self._queue()), ([MID2, MID3], ["typed by the user"]))

    def test_mail_that_waited_for_a_cli_that_never_came_up_goes_back_too(self):
        self._waiting()
        del self.be.sessions[SID]                        # no thread: the queue is in the registry alone
        self.be.kill(SID)
        self._hand_backs()
        self.assertEqual((self.handed, self._queue()), ([MID2, MID3], ["typed by the user"]))

    def test_a_second_end_while_the_first_is_under_way_hands_nothing_back_twice(self):
        s, over = self._waiting(), threading.Event()

        async def until_over():
            over.wait(10)
        with mock.patch.object(s, "_amain", until_over):
            s.start()
            self.be.kill(SID)
            self.be.kill(SID)                            # the dashboard's End and a `romp end`
            self._hand_backs()
            over.set()
            s.thread.join(10)
        self.assertEqual((self.handed, self._queue()), ([MID1, MID2, MID3], ["typed by the user"]))

    def test_a_bus_that_does_not_answer_leaves_the_letters_for_a_revive(self):
        s = self._waiting()
        self.be.postal_restore = mock.Mock(side_effect=ConnectionRefusedError("no bus on the port"))
        self.be.kill(SID)
        self._thread_ends(s)
        self.assertEqual(self._queue(), [_banner(MID1), _banner(MID2), "typed by the user", _banner(MID3)])

    def test_a_thread_that_ends_for_another_reason_keeps_its_queue(self):
        # the kernel's own shutdown, or an idle CLI closed to save memory: the session lives and its next CLI is fed the letters
        s = self._waiting()
        with mock.patch.object(s, "_stop_for_end"):
            s.shutdown()
        self._thread_ends(s)
        self.assertEqual((self.handed, self._queue()), ([], [_banner(MID1), _banner(MID2), "typed by the user", _banner(MID3)]))


class TheBusPutsAStrandedMessageBack(unittest.TestCase):
    """The bus side of the hand-back: POST /restore {id, mids} moves each named message from cur/ back to new/
    under its ORIGINAL id (restore), retracts the exec row, and wakes the session so it re-delivers."""

    def setUp(self):
        self.saved = (pm._wake_when_ready, pm.SERVE_TOKEN)
        self.woken = []
        pm._wake_when_ready = lambda sid: self.woken.append(sid)
        self.sid = str(uuid.uuid4())                  # a fresh synthetic mailbox per test: no leak between claims

    def tearDown(self):
        pm._wake_when_ready, pm.SERVE_TOKEN = self.saved

    def _claimed(self, body):
        """Deliver one message to self.sid and CLAIM it the way the push does: it now sits in cur/."""
        mid = pm.deliver(self.sid, "alpha", PEER, body)
        got = pm.read_box(self.sid, consume=True)
        self.assertEqual([m["id"] for m in got], [mid])
        self.assertTrue((pm.MAILROOT / self.sid / "cur" / mid).is_file())
        self.assertFalse((pm.MAILROOT / self.sid / "new" / mid).exists())
        return mid

    def test_restore_stranded_puts_the_named_messages_back_in_new(self):
        m1 = self._claimed("first, fed and lost")
        m2 = self._claimed("second, fed and lost")
        payload, status = pm.restore_stranded({"id": self.sid, "mids": [m1, m2, "1700000002.333333.TESTHOST"]})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["restored"], [m1, m2])
        self.assertEqual(payload["missing"], ["1700000002.333333.TESTHOST"], "an id not in cur/ is named, not invented")
        for m in (m1, m2):
            self.assertTrue((pm.MAILROOT / self.sid / "new" / m).is_file(), "back in new/ under its ORIGINAL id")
            self.assertFalse((pm.MAILROOT / self.sid / "cur" / m).exists())
        self.assertEqual(self.woken, [self.sid], "the session is woken so the mail re-delivers now")
        rows = [json.loads(ln) for ln in (pm.TLDIR / "messages.jsonl").read_text().splitlines() if ln.strip()]
        self.assertEqual([r["ev"] for r in rows if r.get("id") == m1], ["sent", "exec", "unexec"],
                         "the claim is retracted on the ledger, so the sender's receipt reads pending again")

    def test_the_grace_of_an_ended_sessions_mail_counts_from_the_hand_back(self):
        # it had waited behind a long command for longer than the grace, and the first sweep after the End sent it back (2026-12-28)
        mid = self._claimed("behind a long command")
        f = pm.MAILROOT / self.sid / "cur" / mid
        os.utime(f, (time.time() - 2 * pm.ORPHAN_GRACE,) * 2)
        pm.restore_stranded({"id": self.sid, "mids": [mid]})
        new = pm.MAILROOT / self.sid / "new" / mid
        pm._sweep_box(new.parent.parent, [], {}, {}, time.time() + pm.ORPHAN_GRACE - 60)
        self.assertTrue(new.is_file(), "a revive still finds it")
        pm._sweep_box(new.parent.parent, [], {}, {}, time.time() + pm.ORPHAN_GRACE + 60)
        self.assertFalse(new.exists())

    def test_nothing_to_restore_wakes_nobody(self):
        payload, status = pm.restore_stranded({"id": self.sid, "mids": ["1700000003.444444.TESTHOST"]})
        self.assertEqual((status, payload["restored"], payload["missing"]), (200, [], ["1700000003.444444.TESTHOST"]))
        self.assertEqual(self.woken, [])

    def test_a_malformed_ask_is_refused(self):
        for bad in ({"id": "", "mids": ["x"]}, {"id": self.sid, "mids": "x"}, {"id": self.sid, "mids": [1]},
                    {"id": "../etc", "mids": ["x"]}, {"id": self.sid}):
            payload, status = pm.restore_stranded(bad)
            self.assertEqual(status, 400, bad)
            self.assertFalse(payload["ok"])
        payload, status = pm.restore_stranded({"id": self.sid, "mids": ["../escape"]})
        self.assertEqual((status, payload["restored"], payload["missing"]), (200, [], ["../escape"]),
                         "an unsafe message id is reported missing, never resolved to a path")

    def test_the_route_answers_over_http_behind_the_token(self):
        m1 = self._claimed("over the wire")
        pm.SERVE_TOKEN = "test-token-DO-NOT-USE"
        srv = ThreadingHTTPServer(("127.0.0.1", 0), pm.Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True); t.start()
        try:
            url = "http://127.0.0.1:%d/restore" % srv.server_address[1]
            body = json.dumps({"id": self.sid, "mids": [m1]}).encode()
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(urllib.request.Request(url, body, {"Content-Type": "application/json"}), timeout=5)
            self.assertEqual(cm.exception.code, 403, "no token, no route")
            self.assertTrue((pm.MAILROOT / self.sid / "cur" / m1).is_file(), "…and nothing moved")
            req = urllib.request.Request(url, body, {"Content-Type": "application/json",
                                                     "X-Romp-Token": "test-token-DO-NOT-USE"})
            with urllib.request.urlopen(req, timeout=5) as r:
                ans = json.loads(r.read())
            self.assertEqual((ans["ok"], ans["restored"], ans["missing"]), (True, [m1], []))
            self.assertTrue((pm.MAILROOT / self.sid / "new" / m1).is_file())
            self.assertEqual(self.woken, [self.sid])
        finally:
            srv.shutdown(); srv.server_close()


if __name__ == "__main__":
    unittest.main()

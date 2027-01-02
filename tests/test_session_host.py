#!/usr/bin/env python3
"""The per-session host (T315, stage 4 of the restart-surviving sessions program): the pure pieces
(frames, the journal, the parked table, the neutral hook answers) and the host as a real process driving
the fake CLI (tests/fixtures/fake_claude.py) while this test plays the kernel over the Unix socket.

Hermetic: a temp state root per test, the fake CLI on a temp path, no scopes (the host is a plain child
here), every process killed by the test, synthetic ids. The host runs on its built-in pipe transport when
the SDK is not importable (CI, the plain test venv); one test runs the SDK transport when the machine has
the SDK venv, and skips otherwise.
"""
import ast
import asyncio
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import types
import unittest
import uuid
from pathlib import Path
from unittest import mock
from romp_load import load_source

HERE = os.path.dirname(os.path.realpath(__file__))
ROOT = os.path.dirname(HERE)
BIN = os.path.join(ROOT, "bin")
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # hermetic BEFORE the loads
os.environ.pop("ROMP_STATE_DIR", None)
sh = load_source("romp_session_host", os.path.join(ROOT, "kernel", "session_host.py"))
sb = load_source("romp_sdk_backend_host", os.path.join(BIN, "romp_sdk_backend.py"))
FAKE = os.path.join(HERE, "fixtures", "fake_claude.py")
SDK_SITE = next(iter(sorted(Path(os.path.expanduser("~/.local/state/romp/sdkvenv/lib")).glob(
    "python%d.%d/site-packages" % sys.version_info[:2]))), None) if os.path.isdir(os.path.expanduser("~/.local/state/romp/sdkvenv")) else None
SID = "11111111-2222-3333-4444-0000000000a1"          # the romp sid the lease is filed under
FSID = "11111111-2222-3333-4444-0000000000f1"         # the fake CLI's own conversation id (distinct on purpose)


RUST_HOST = Path(os.environ.get("ROMP_HOST_BIN") or os.path.join(ROOT, "rust", "target", "ext", "romp-host"))


class Frames(unittest.TestCase):
    def test_frames_round_trip_and_junk_is_dropped(self):
        fr = sh.FrameReader()
        a = sh.encode_frame({"t": "ping"}) + b"not json\n" + sh.encode_frame({"t": "in", "data": "x"})[:5]
        got = fr.feed(a)
        self.assertEqual(got, [{"t": "ping"}])
        got = fr.feed(sh.encode_frame({"t": "in", "data": "x"})[5:] + b"\n\n")
        self.assertEqual(got, [{"t": "in", "data": "x"}])


class JournalRules(unittest.TestCase):
    def test_offsets_are_ordinals_and_reads_start_anywhere(self):
        d = tempfile.mkdtemp(); j = sh.Journal(d)
        for i in range(5):
            self.assertEqual(j.append({"type": "assistant", "n": i}), i)
        self.assertEqual([o for o, _ in j.read_from(0)], [0, 1, 2, 3, 4])
        self.assertEqual([r["n"] for _, r in j.read_from(3)], [3, 4])
        self.assertEqual(list(j.read_from(5)), [])
        self.assertEqual([r["n"] for _, r in sh.read_journal_dir(d, 2)], [2, 3, 4], "the orphan reader agrees")

    def test_segments_rotate_at_a_turn_boundary_and_acked_ones_are_dropped(self):
        d = tempfile.mkdtemp(); j = sh.Journal(d, segment_bytes=200)
        for i in range(6):
            j.append({"type": "assistant", "pad": "x" * 60, "n": i})
        self.assertEqual(j.segments(), [0], "no rotation before a result record")
        j.append({"type": "result", "n": 6})
        self.assertEqual(j.segments(), [0, 7], "a result past the size starts a new segment, named by its first offset")
        self.assertTrue((Path(d) / "journal-7.jsonl").exists())
        for i in range(7, 10):
            j.append({"type": "assistant", "n": i})
        j.ack(6)                                    # everything in the first segment
        j.append({"type": "result", "n": 10})
        self.assertEqual(j.segments(), [7], "a fully acknowledged, non-current segment is deleted at the next boundary")
        self.assertEqual([r["n"] for _, r in j.read_from(7)], [7, 8, 9, 10], "the rest still reads")
        self.assertEqual([r["n"] for _, r in j.read_from(0)], [7, 8, 9, 10], "a read below the dropped segment skips it")
        # the ORPHAN reader numbers records from the surviving segment's first offset, not from zero (the
        # review's finding 1: an orphan replay after a deletion used to misnumber the very records it exists for)
        self.assertEqual([(o, r["n"]) for o, r in sh.read_journal_dir(d, 0)], [(7, 7), (8, 8), (9, 9), (10, 10)])
        self.assertEqual([o for o, _ in sh.read_journal_dir(d, 9)], [9, 10])

    def test_a_failed_raw_write_leaves_nothing_behind_and_the_numbering_holds(self):
        # the commit-5 review's finding a: a buffered handle kept a failed write's bytes and landed them later at a
        # stale position; the journal now writes unbuffered and truncates back to the last good position
        d = tempfile.mkdtemp(); j = sh.Journal(d)
        j.append({"type": "assistant", "n": 0})
        real = j._fh
        class Raw:
            def __init__(self): self.failed = False
            def write(self, b):
                if not self.failed:
                    self.failed = True
                    raise OSError(28, "no space left on device")
                return real.write(b)
            def fileno(self): return real.fileno()
            def seek(self, *a): return real.seek(*a)
            def tell(self): return real.tell()
            def close(self): return real.close()
        j._fh = Raw()
        size_before = os.path.getsize(j._path(0))
        with self.assertRaises(OSError):
            j.append({"type": "assistant", "n": 1})
        self.assertEqual((j.next_offset, len(j._index), os.path.getsize(j._path(0))), (1, 1, size_before), "nothing moved on the failure")
        j.append({"type": sh.GAP_TYPE, "offset": 1})          # the writer's gap marker takes offset 1
        j.append({"type": "assistant", "n": 2})
        self.assertEqual([(o, r["n"]) for o, r in j.read_from(0)], [(0, 0), (2, 2)], "the marker is skipped, the numbering holds")
        self.assertEqual([(o, r["n"]) for o, r in sh.read_journal_dir(d, 0)], [(0, 0), (2, 2)], "the orphan reader agrees")
        # finding b: a marker that fails too becomes a zero-length index entry; index and offsets stay in lockstep
        j.note_gap(3)
        j.append({"type": "result", "n": 4})
        self.assertEqual(j.next_offset, 5); self.assertEqual(len(j._index), 5)
        self.assertEqual([(o, r["n"]) for o, r in j.read_from(2)], [(2, 2), (4, 4)])
        self.assertEqual([(o, r["n"]) for o, r in j.read_from(3, 5)], [(4, 4)], "a replay spanning the hole reads past it")
        self.assertEqual([(o, r["n"]) for o, r in sh.read_journal_dir(d, 0)], [(0, 0), (2, 2), (4, 4)],
                         "the orphan reader, with no index, numbers past the unrecorded gap from gaps.json")

    def test_a_write_that_will_not_truncate_leaves_the_segment_behind_for_a_fresh_one(self):
        # the commit 6-7 review's item 11, untested until now: a partial write that ftruncate cannot undo makes the
        # segment's byte positions unreliable; a fresh segment starts at the failed offset and the numbering holds
        d = tempfile.mkdtemp(); j = sh.Journal(d)
        j.append({"type": "assistant", "n": 0})
        real = j._fh
        class Raw:
            def __init__(self): self.failed = False
            def write(self, b):
                if not self.failed:
                    self.failed = True
                    real.write(b[:5])                       # a partial line lands, then the disk is gone
                    raise OSError(28, "no space left on device")
                return real.write(b)
            def fileno(self): return real.fileno()
            def seek(self, *a): return real.seek(*a)
            def tell(self): return real.tell()
            def close(self): return real.close()
        j._fh = Raw()
        with mock.patch.object(sh.os, "ftruncate", side_effect=OSError(5, "input/output error")):
            with self.assertRaises(OSError):
                j.append({"type": "assistant", "n": 1})
        self.assertEqual(j._seg, 1, "a fresh segment, named by the failed offset")
        self.assertTrue(os.path.exists(j._path(1)))
        self.assertEqual(j.next_offset, 1, "nothing advanced")
        j.append({"type": sh.GAP_TYPE, "offset": 1})
        j.append({"type": "result", "n": 2})
        self.assertEqual([(o, r["n"]) for o, r in j.read_from(0)], [(0, 0), (2, 2)], "the old segment still serves record 0; the new one the rest")
        self.assertEqual([(o, r["n"]) for o, r in sh.read_journal_dir(d, 0)], [(0, 0), (2, 2)], "the orphan reader numbers across both")

    def test_the_gap_record_on_disk_survives_a_rewrite_that_fails(self):
        # item 2 (medium): gaps.json was rewritten in place; on the full disk that made the gap the truncation
        # succeeded and the write failed, erasing the record the orphan reader needs
        d = tempfile.mkdtemp(); j = sh.Journal(d)
        j.append({"type": "assistant", "n": 0})
        j.note_gap(1)
        self.assertEqual(json.loads(Path(d, "gaps.json").read_text()), [1])
        real_open = open
        class TruncatesThenFails:
            """the full disk's shape: the open (and its truncation) succeeds, the write does not"""
            def __init__(self, f): self.f = f
            def write(self, b): raise OSError(28, "no space left on device")
            def __enter__(self): return self
            def __exit__(self, *a): self.f.close(); return False
        def failing_open(p, *a, **kw):
            f = real_open(p, *a, **kw)
            return TruncatesThenFails(f) if (str(p).startswith(d) and "gaps" in str(p)) else f
        j.append({"type": "assistant", "n": 2})
        with mock.patch("builtins.open", failing_open):
            j.note_gap(3)                                   # the rewrite fails after its truncation; the previous record must stand
        self.assertEqual(json.loads(Path(d, "gaps.json").read_text()), [1], "the old record stands, not an empty file")
        self.assertEqual(sorted(p.name for p in Path(d).glob("gaps*")), ["gaps.json"], "no temp file left behind")
        j.append({"type": "result", "n": 4})
        self.assertEqual([(o, r["n"]) for o, r in j.read_from(0)], [(0, 0), (2, 2), (4, 4)])

    def test_a_replay_read_is_bounded_by_its_end(self):
        # finding 2: the replay covers the records that existed when the attach began; later ones follow from the
        # live backlog, so a drain that yields during the replay cannot send a record twice
        d = tempfile.mkdtemp(); j = sh.Journal(d)
        for i in range(5):
            j.append({"type": "assistant", "n": i})
        self.assertEqual([o for o, _ in j.read_from(0, 3)], [0, 1, 2])
        self.assertEqual([o for o, _ in j.read_from(2, 99)], [2, 3, 4], "an end past the journal reads to the end")
        self.assertEqual(list(j.read_from(3, 3)), [])


class ParkedRules(unittest.TestCase):
    def _req(self, rid, kind, event=None):
        req = {"subtype": kind}
        if kind == "hook_callback":
            req.update(callback_id="hook_0", input={"hook_event_name": event})
        return {"type": "control_request", "request_id": rid, "request": req}

    def test_park_cancel_answer_and_due_hooks(self):
        p = sh.Parked(self_answer_s=100)
        p.park(self._req("a", "can_use_tool"), 1, now=1000, attached=False)
        p.park(self._req("b", "hook_callback", "Stop"), 2, now=1000, attached=False)
        p.park(self._req("c", "hook_callback", "PostToolUse"), 3, now=1050, attached=False)
        self.assertEqual(p.ids(), ["a", "b", "c"])
        self.assertEqual([o for o, _ in p.records()], [1, 2, 3], "records in offset order, for the re-send on attach")
        self.assertEqual(p.due_hooks(1099), [])
        self.assertEqual(p.due_hooks(1100), ["b"], "a hook is due after the self-answer wait; a permission never is")
        self.assertEqual(p.due_hooks(1200), ["b", "c"])
        # a request delivered LIVE is tracked too (finding 4); its unattended clock starts only when the kernel leaves
        p.park(self._req("d", "hook_callback", "Stop"), 4, now=1000, attached=True)
        self.assertNotIn("d", p.due_hooks(5000), "attached: never self-answered")
        p.detached(now=5000)
        self.assertIn("d", p.due_hooks(5100), "unattended since the detach, due after the wait")
        p.attached()
        self.assertNotIn("d", p.due_hooks(9999), "a kernel is back: its answer is awaited")
        self.assertTrue(p.cancel("c")); self.assertFalse(p.cancel("c"))
        self.assertTrue(p.answer("b")); self.assertFalse(p.answer("b"), "a second answer is a late duplicate")
        self.assertEqual(p.ids(), ["a", "d"])
        self.assertEqual(sh.neutral_hook_response("b", "Stop"),
                         {"type": "control_response", "response": {"subtype": "success", "request_id": "b", "response": {}}})

    def test_every_hook_event_the_kernel_registers_has_a_neutral_answer(self):
        src = open(os.path.join(BIN, "romp_sdk_backend.py")).read()
        start = src.index("hooks={\"Stop\"")
        block = src[start:src.index("permission_mode=sess.mode", start)]
        events = set(__import__("re").findall(r'"([A-Z][A-Za-z]+)": \[HookMatcher', block))
        self.assertTrue(events, "the kernel's hook table was found")
        self.assertTrue(events <= set(sh.HOOK_NEUTRAL_OUTPUT), "missing neutral answers: %r" % (events - set(sh.HOOK_NEUTRAL_OUTPUT)))
        self.assertEqual(sh.LEASE_HEARTBEAT_S, sb.LEASE_HEARTBEAT_S, "the host beats at the stage 1 cadence")
        self.assertLess(sh.HOOK_SELF_ANSWER_S, sh.HOOK_TIMEOUT_S)
        self.assertLess(sh.HOOK_TIMEOUT_S, 600.0, "inside the CLI's default hook budget (the T303 probe)")


# ── the host as a process, this test as the kernel ─────────────────────────────────────────────
class KernelSide:
    """A tiny synchronous kernel stand-in over the host's socket."""

    def __init__(self, sock_path, timeout=10.0, rcvbuf=None):
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.s.settimeout(timeout)
        if rcvbuf:                                       # a kernel that holds little: the host's writer backs up behind it
            self.s.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, int(rcvbuf))
        self.s.connect(sock_path)
        self.fr = sh.FrameReader()
        self.frames = []

    def send(self, frame):
        self.s.sendall(sh.encode_frame(frame))

    def recv_until(self, pred, timeout=10.0):
        deadline = time.time() + timeout
        while time.time() < deadline:   # loop-ok: a bounded socket read
            for f in self.frames:
                if pred(f):
                    return f
            try:
                chunk = self.s.recv(65536)
            except socket.timeout:
                continue
            if not chunk:
                break
            self.frames.extend(self.fr.feed(chunk))
        for f in self.frames:
            if pred(f):
                return f
        raise AssertionError("no frame matched; got %r" % [f.get("t") for f in self.frames])

    def outs(self):
        return [f for f in self.frames if f.get("t") == "out"]

    def close(self):
        try:
            self.s.close()
        except OSError:
            pass


class JournalReopenOracle(unittest.TestCase):
    """Journal.reopen (the re-exec road) against the live journal it rebuilds: equality, not plausibility."""

    @staticmethod
    def _state(j):
        reads = {o: [(a, b.get("n")) for a, b in j.read_from(o, o + 1)] for o in range(j.next_offset)}
        return {"index": list(j._index), "next": j.next_offset, "segLast": dict(j._seg_last), "seg": j._seg, "pos": j._pos,
                "gaps": set(j.gaps), "segments": j.segments(), "all": [(o, r.get("n")) for o, r in j.read_from(0)], "each": reads}

    def _live(self, d, delete):
        j = sh.Journal(d, segment_bytes=100)
        j.append({"type": "assistant", "pad": "x" * 80, "n": 0})
        j.append({"type": "result", "n": 1})               # past the size: the next segment starts at 2
        j.note_gap(2)                                      # a gap at the new segment's HEAD (round two: counted at both segments)
        j.append({"type": "assistant", "n": 3})
        j.note_gap(4)                                      # a gap between two records
        j.append({"type": "assistant", "pad": "y" * 80, "n": 5})
        j.append({"type": "result", "n": 6})               # the next segment starts at 7
        if delete:
            j.ack(6)
        j.append({"type": "assistant", "n": 7})
        j.append({"type": "result", "n": 8})               # the boundary that deletes the acknowledged segments, when asked
        j.note_gap(9)                                      # a gap after the last record
        return j

    def test_a_reopened_journal_equals_the_live_one_entry_for_entry(self):
        """The shape the verifier drove (2026-09-18): segment_bytes 100, a rotation, a gap at the new segment's head, three
        records. Live reads gave (3, 3), (4, 4), (5, 5); cold gave (4, 3), (5, 4): the head gap entered the index twice, so
        every offset past it read the record before, the newest was unreachable, and appends kept the drift. Here the whole
        state is compared: index, next offset, the per-segment last offsets, the open segment and position, the gaps, the
        segment list, a read of everything and a read of each offset alone; with and without an early segment deleted."""
        for delete in (False, True):
            d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d, True)
            j = self._live(d, delete)
            files = sorted(p.name for p in Path(d).glob("journal-*.jsonl"))
            self.assertEqual(files, ["journal-7.jsonl"] if delete else ["journal-0.jsonl", "journal-2.jsonl", "journal-7.jsonl"])
            live = self._state(j)
            j.close()
            r = sh.Journal.reopen(d, segment_bytes=100)
            cold = self._state(r)
            for key in live:
                self.assertEqual(cold[key], live[key], "%s differs after the reopen (segment deleted: %r)" % (key, delete))
            if delete:
                self.assertEqual(live["all"], [(7, 7), (8, 8)], "a deleted segment's offsets read as nothing, live and cold alike")
            else:
                self.assertEqual(live["all"], [(0, 0), (1, 1), (3, 3), (5, 5), (6, 6), (7, 7), (8, 8)])
            off = r.append({"type": "result", "n": 10})
            self.assertEqual((off, [x for x in r.read_from(9)]), (10, [(10, {"type": "result", "n": 10})]), "and it appends where it should")
            r.close()

    def test_an_empty_directory_reopens_at_offset_zero(self):
        d = tempfile.mkdtemp(); self.addCleanup(shutil.rmtree, d, True)
        r = sh.Journal.reopen(d)
        self.assertEqual((r.next_offset, r._index, r.segments()), (0, [], [0]))
        r.close()


class AdoptedCli(unittest.TestCase):
    """The CLI a re-executed host inherits: the handoff's descriptors are trusted only once the CLI's own table agrees, and
    an exit the new process cannot learn is unknown, never a clean zero (round two of the re-exec review)."""

    def test_the_adoption_confirms_the_descriptors_against_the_clis_own_table(self):
        if not sys.platform.startswith("linux"):
            self.skipTest("the confirmation reads /proc")
        match = getattr(sh, "_pipe_fds_match_cli", None)
        self.assertIsNotNone(match, "one confirmation body for the old process and the new one (the base confirmed in the old process only)")
        child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        def stop():
            child.kill(); child.wait(timeout=10)
        self.addCleanup(stop)
        ours = {"stdin": child.stdin.fileno(), "stdout": child.stdout.fileno(), "stderr": child.stderr.fileno()}
        self.assertTrue(match(child.pid, ours), "the child's own pipes agree")
        r, w = os.pipe(); self.addCleanup(os.close, r); self.addCleanup(os.close, w)
        wrong = dict(ours, stdout=r)
        self.assertFalse(match(child.pid, wrong), "another pipe under the CLI's stdout name does not")
        t = sh.AdoptedCliTransport({"max_buffer_size": 65536}, lambda line: None, {"cli_pid": child.pid, "fds": wrong})
        loop = asyncio.new_event_loop()
        try:
            with self.assertRaises(RuntimeError, msg="the adoption refuses a handoff the CLI's table contradicts"):
                loop.run_until_complete(t.connect())
        finally:
            loop.close()

    def test_an_exit_the_adopted_process_cannot_learn_is_unknown_not_clean(self):
        p = subprocess.Popen(["true"]); p.wait()           # reaped already: waitpid raises ChildProcessError
        a = sh._AdoptedProcess(p.pid, None, None, None)
        a._waitpid()
        self.assertEqual((a.returncode, getattr(a, "exited", None)), (None, True),
                         "gone with the exit unknown: returncode None (the exit frame's word for unknown), never 0")

    def test_an_adopted_clis_descriptors_are_found_for_the_next_re_exec_until_its_stdin_closes(self):
        """2026-11-25: cli_pipe_fds read only a subprocess transport, which an adopted CLI has none of, so a host that had
        re-executed once could never hand its CLI over again. The adopted transport keeps its three pipe transports; the
        descriptors are found through them, and a closed stdin (an `end`) is still no descriptors."""
        child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        def stop():
            child.kill(); child.wait(timeout=10)
        self.addCleanup(stop)
        # the adoption takes ownership of the descriptors it is handed (os.fdopen): give it duplicates
        fds = {"stdin": os.dup(child.stdin.fileno()), "stdout": os.dup(child.stdout.fileno()), "stderr": os.dup(child.stderr.fileno())}
        t = sh.AdoptedCliTransport({"max_buffer_size": 65536}, lambda line: None, {"cli_pid": child.pid, "fds": fds})
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(t.connect())
            self.assertEqual(sh.cli_pipe_fds(t), fds, "the adopted CLI's three descriptors, as the handoff named them")
            loop.run_until_complete(t.end_input())
            loop.run_until_complete(asyncio.sleep(0.05))             # the pipe transport closes its file on the next pass
            self.assertIsNone(sh.cli_pipe_fds(t), "a closed stdin: no descriptors to hand over")
            for pt in t._pipe_transports.values():
                pt.close()
            loop.run_until_complete(asyncio.sleep(0.05))
        finally:
            if t._stderr_task is not None:
                t._stderr_task.cancel()
                try:
                    loop.run_until_complete(t._stderr_task)
                except BaseException:
                    pass
            loop.close()


class AnEndingHostTakesNoInput(unittest.TestCase):
    """2026-11-25: a line from the kernel while the host ends its CLI (an `end` has closed the CLI's stdin) is refused with
    an `input-closed` fault BEFORE any bookkeeping. It used to be counted (a user line opened a turn that could never close,
    a hook answer marked its request answered) and then queued behind the end sentinel, to fail at the closed stdin with a
    `write-failed` fault. In-process host on a private state root, the kernel's writer a stand-in."""

    def setUp(self):
        self.state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.state, True)

    def _host(self):
        d = Path(self.state) / "hosts" / SID
        d.mkdir(parents=True, mode=0o700)
        p = d / "spawn.json"
        p.write_text(json.dumps({"sid": SID, "name": "web", "version": "abc12345", "state_dir": self.state, "protocol": 1,
                                 "cli_path": FAKE, "cwd": self.state, "max_buffer_size": 65536}))
        h = sh.SessionHost(str(p), lease_api={"write_lease": lambda *a, **k: None, "remove_lease": lambda *a, **k: None,
                                              "proc_start": lambda pid: "1"})
        self.addCleanup(h.journal.close)
        h._stdin_q = asyncio.Queue()
        h.attached = _Writer()
        return h

    def test_a_line_fed_to_an_ending_host_is_refused_before_any_bookkeeping(self):
        h = self._host()
        user = json.dumps({"type": "user", "message": {"role": "user", "content": "a synthetic question"}})
        answer = json.dumps({"type": "control_response", "response": {"subtype": "success", "request_id": "req_9_aaaa", "response": {}}})
        h._queue_in(user)                                              # not ending: counted and queued, as before
        self.assertEqual((h.inflight, h.main_turns, h._stdin_q.qsize()), (1, 1, 1))
        h.ending = (h.now() + 60, "end")
        h._queue_in(user)
        h._queue_in(answer)
        self.assertEqual((h.inflight, h.main_turns), (1, 1), "the refused user line opened no turn")
        self.assertNotIn("req_9_aaaa", h.parked.answered, "the refused answer marked nothing answered")
        self.assertEqual(h._stdin_q.qsize(), 1, "nothing queued behind the closed stdin")
        self.assertEqual([(f["t"], f["kind"], f["text"]) for f in h.attached.frames],
                         [("fault", "input-closed", "the CLI is ending; its stdin is closed")] * 2)
        rows = [json.loads(l) for l in (Path(self.state) / "hosts" / SID / "host.log").read_text().splitlines()]
        self.assertEqual([(r["kind"], r.get("line")) for r in rows if r["kind"] == "input-closed"],
                         [("input-closed", "user"), ("input-closed", "control_response")])
        self.assertNotIn("a synthetic question", json.dumps(rows), "the kind of the line, never its text")

    def test_a_re_exec_asked_of_an_ending_host_is_refused_as_ending_before_the_descriptor_read(self):
        h = self._host()
        h.transport = types.SimpleNamespace()                          # no descriptors to find: the old refusal's road
        h.cli_pid = 4242
        frame = {"python": sys.executable, "launcher": os.path.join(BIN, "romp-session-host")}
        self.assertEqual(h._reexec_check(frame), (None, "the CLI's descriptors could not be confirmed"),
                         "not ending: the descriptor read decides, as before")
        h.ending = (h.now() + 60, "end")
        self.assertEqual(h._reexec_check(frame), (None, "the CLI is ending"))


class _Writer:
    """The kernel connection's writer as _on_client uses it: frames written, a drain, a close."""
    def __init__(self):
        self.frames, self.closed = [], False

    def write(self, b):
        self.frames.extend(sh.FrameReader().feed(b))

    async def drain(self):
        pass

    def close(self):
        self.closed = True


class AMessageTheCliHolds(unittest.TestCase):
    def test_one_it_never_speaks_of_counts_for_ten_seconds_and_one_it_says_it_holds_until_it_says_otherwise(self):
        h = object.__new__(sh.SessionHost)
        for at, holds in (({}, False), ({"a": None}, True), ({"a": time.monotonic()}, True), ({"a": time.monotonic() - sh.UNSPOKEN_S - 1}, False)):
            h._queued = at
            self.assertIs(h._holds_a_message(), holds, at)


class TheHostSignalsOnlyItsLiveCli(unittest.TestCase):
    """The review of #281 (2026-10-18): the `signal` frame (a Restart's TERM, Stop's INT and KILL) called os.kill on the
    CLI's pid number whatever had become of the CLI, so a frame that arrived after the CLI exited and was reaped, in the
    seconds before the host itself ends, could reach an unrelated process that had been given the same pid. The host now
    signals only a CLI it has not reaped, and on Linux through a pidfd opened at the spawn, which names the process
    itself. In-process hosts on a private state root; the children are this test's own short-lived processes."""

    def setUp(self):
        self.state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.state, True)

    def _host(self):
        d = Path(self.state) / "hosts" / SID
        d.mkdir(parents=True, mode=0o700)
        p = d / "spawn.json"
        p.write_text(json.dumps({"sid": SID, "name": "web", "version": "abc12345", "state_dir": self.state, "protocol": 1,
                                 "cli_path": FAKE, "cwd": self.state, "max_buffer_size": 65536}))
        h = sh.SessionHost(str(p), lease_api={"write_lease": lambda *a, **k: None, "remove_lease": lambda *a, **k: None,
                                              "proc_start": lambda pid: "1"})
        self.addCleanup(h.journal.close)
        return h

    def _frames_through_the_socket_road(self, h, *frames):
        """Drive the host's own connection handler (_on_client) with an attach and then `frames`, as a kernel would."""
        async def go():
            r = asyncio.StreamReader()
            r.feed_data(b"".join(sh.encode_frame(f) for f in (
                {"t": "attach", "kernel": {"pid": 4242, "start": "1", "version": "abc12345"}, "ack": -1},) + frames))
            r.feed_eof()
            await h._on_client(r, _Writer())
        asyncio.run(go())

    def _hostlog(self):
        p = Path(self.state) / "hosts" / SID / "host.log"
        return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []

    def test_a_signal_frame_after_the_cli_exited_and_was_reaped_signals_nothing(self):
        h = self._host()

        async def spawn_and_reap():
            t = sh.PipeCliTransport({"cli_path": "true"}, lambda line: None)
            t.proc = await asyncio.create_subprocess_exec("true")
            await t.proc.wait()                  # exited AND reaped: its pid is free for any new process now
            return t
        h.transport = asyncio.run(spawn_and_reap())
        h.cli_pid = h.transport.pid
        with mock.patch.object(sh.os, "kill") as kill, \
                mock.patch.object(sh.signal, "pidfd_send_signal", create=True) as via_fd:
            self._frames_through_the_socket_road(h, {"t": "signal", "sig": "TERM"}, {"t": "signal", "sig": "KILL"})
        self.assertEqual((kill.call_args_list, via_fd.call_args_list), ([], []),
                         "a reaped CLI's pid may name another process: nothing is signalled")
        skipped = [r for r in self._hostlog() if r["kind"] == "signal-skipped"]
        self.assertEqual([r["sig"] for r in skipped], ["TERM", "KILL"], "said in the host log, once per frame")
        self.assertNotIn("signalled", [r["kind"] for r in self._hostlog()])

    def test_the_pidfd_keeps_a_signal_off_a_reused_pid_even_before_the_host_sees_the_reap(self):
        # the handle can lag the reap (a child watcher on a thread sets the return code a moment after its waitpid); the
        # pidfd taken at the spawn names the process itself, so a signal through it fails with ESRCH instead of landing on
        # whatever process holds the pid next
        if not (hasattr(os, "pidfd_open") and hasattr(signal, "pidfd_send_signal")):
            self.skipTest("pidfds are Linux-only")
        h = self._host()
        child = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: child.poll() is None and (child.kill(), child.wait()))
        handle = types.SimpleNamespace(returncode=None, pid=child.pid)
        h.transport = types.SimpleNamespace(proc=handle)
        h.cli_pid = child.pid
        h._open_cli_pidfd()
        self.addCleanup(lambda: h._cli_pidfd is not None and os.close(h._cli_pidfd))
        self.assertIsNotNone(h._cli_pidfd, "opened at the spawn, while the child is unreaped")
        self.assertEqual(h._signal_cli(signal.SIGCONT), "sent", "a live child is signalled through it")
        child.kill(); child.wait()               # reaped behind the handle's back: returncode still reads None
        with mock.patch.object(sh.os, "kill") as kill:
            self.assertEqual(h._signal_cli(signal.SIGTERM), "gone")
        self.assertEqual(kill.call_args_list, [], "never the bare pid number")

    def test_a_pidfd_send_that_fails_for_another_reason_still_signals_the_unreaped_cli(self):
        # the review of #283: a pidfd send that failed with anything but "no such process" (a closed or bad descriptor, a
        # refusal) was a host-log line and nothing else, so Stop's INT never reached a CLI that was still running. The CLI
        # is still this host's unreaped child, whose pid no other process can hold, so the signal goes by the pid instead
        h = self._host()
        child = subprocess.Popen(["sleep", "30"])
        self.addCleanup(lambda: child.poll() is None and (child.kill(), child.wait()))
        h.transport = types.SimpleNamespace(proc=types.SimpleNamespace(returncode=None, pid=child.pid))
        h.cli_pid = child.pid
        h._cli_pidfd = 987654                    # a descriptor the send refuses below
        with mock.patch.object(sh.signal, "pidfd_send_signal", create=True, side_effect=OSError(9, "Bad file descriptor")), \
                mock.patch.object(sh.os, "kill") as kill:
            self.assertEqual(h._signal_cli(signal.SIGINT), "sent")
        self.assertEqual(kill.call_args_list, [mock.call(child.pid, signal.SIGINT)], "by the still-unreaped child's pid")
        fell = [r for r in self._hostlog() if r["kind"] == "signal-pidfd-failed"]
        self.assertEqual([(r["sig"], r["error"]) for r in fell], [(int(signal.SIGINT), "OSError")], "the pidfd's failure is logged")
        # …and a CLI the host reaped meanwhile is still never signalled by its number
        h.transport.proc.returncode = 0
        with mock.patch.object(sh.signal, "pidfd_send_signal", create=True, side_effect=OSError(9, "Bad file descriptor")), \
                mock.patch.object(sh.os, "kill") as kill:
            self.assertEqual(h._signal_cli(signal.SIGINT), "gone")
        self.assertEqual(kill.call_args_list, [])


class HostProcess(unittest.TestCase):
    """Each test starts one host on the fake CLI in a private state root and kills everything after."""

    def setUp(self):
        self.state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.state, True)
        self.fake_log = os.path.join(self.state, "fake-cli.log")
        self.tdir = os.path.join(self.state, "transcripts")

    def _spec(self, **over):
        d = Path(self.state) / "hosts" / SID
        d.mkdir(parents=True, mode=0o700)
        spec = {"sid": SID, "name": "web", "version": "abc12345", "state_dir": self.state, "protocol": 1,
                "cli_path": FAKE, "cwd": self.state, "permission_prompt_tool_name": "stdio", "permission_mode": "default",
                "env": {"FAKE_CLI_LOG": self.fake_log, "FAKE_CLI_TRANSCRIPT_DIR": self.tdir, "FAKE_CLI_SESSION_ID": FSID,
                        "ROMP_CANARY_SECRET": "canary-" + uuid.uuid4().hex},
                "max_buffer_size": 1024 * 1024, "hook_self_answer_s": 2, "unattached_grace_s": 3600}
        extra = over.pop("env_extra", None)
        spec.update(over)
        if extra:
            spec["env"].update(extra)
        p = d / "spawn.json"
        p.write_text(json.dumps(spec)); p.chmod(0o600)
        return str(p), spec

    def _start(self, sdk=False, **over):
        spec_path, spec = self._spec(**over)
        env = dict(os.environ, PYTHONUNBUFFERED="1")
        env.pop("ROMP_SDK_SITE", None)
        if sdk:
            env["ROMP_SDK_SITE"] = str(SDK_SITE)
        else:
            env["ROMP_SDK_SITE"] = os.path.join(self.state, "no-sdk-here")
        host = subprocess.Popen([sys.executable, os.path.join(BIN, "romp-session-host"), spec_path],
                                stdout=subprocess.DEVNULL, stderr=open(os.path.join(self.state, "host.stderr"), "w"), env=env,
                                start_new_session=True)
        self.addCleanup(self._kill_group, host)
        sock = Path(self.state) / "hosts" / (SID[:8] + ".sock")
        deadline = time.time() + 15
        while time.time() < deadline and not (sock.exists() and self._lease()):   # loop-ok: a bounded wait on two events
            if host.poll() is not None:
                break
            time.sleep(0.05)
        self.assertIsNone(host.poll(), "the host is running: " + open(os.path.join(self.state, "host.stderr")).read()[-800:])
        self.assertTrue(sock.exists(), "the socket exists")
        self.assertTrue(self._lease(), "the lease is written once the CLI has a pid")
        self._started(str(sock))
        return host, str(sock), spec

    def _started(self, sock):
        """A host is up and nothing is attached (the Rust host's tests take it over here)."""

    @staticmethod
    def _kill_group(proc):
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):    # macOS answers EPERM for a group that is only exiting processes;
                pass                                          # the wait below still insists that it ends
            proc.wait(timeout=10)

    def _lease(self):
        return sb.read_lease(self.state, SID)

    def _hostlog(self):
        p = Path(self.state) / "hosts" / SID / "host.log"
        return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []

    def _attach(self, sock, ack=-1, pid=4242):
        k = KernelSide(sock)
        k.send({"t": "attach", "kernel": {"pid": pid, "start": "1", "version": "abc12345"}, "ack": ack})
        hello = k.recv_until(lambda f: f.get("t") == "hello")
        return k, hello

    def _user(self, text):
        return json.dumps({"type": "user", "message": {"role": "user", "content": text}})

    def _journal_landed(self, n, timeout=15):
        """The journal once the writer has landed `n` records: the host forwards a record to the kernel at once and
        journals it on its own writer task, so a frame on the socket says nothing about the disk yet (the writer may
        lag by design, and a slow runner's disk shows it: the macOS cell read three records where the socket had four,
        2026-09-16). The event waited on is the n-th record on disk, never a fixed pause. On the deadline it fails, naming
        how many of the n landed, instead of returning the short journal: a caller's assertion on that would read exactly
        like the race this wait removes, so a record that never lands would be taken for the flake, and an n one too large
        would pass once the deadline expired (review of the re-exec fix, 2026-09-29; `_lease_version_becomes` fails the same way)."""
        d = os.path.join(self.state, "hosts", SID)
        deadline = time.time() + timeout
        journal = list(sh.read_journal_dir(d))
        while time.time() < deadline and len(journal) < n:                # loop-ok: the event is the writer's n-th record on disk
            time.sleep(0.005)
            journal = list(sh.read_journal_dir(d))
        if len(journal) < n:
            self.fail("the writer landed %d of %d records within %ss: %r"
                      % (len(journal), n, timeout, [r.get("type") for _, r in journal]))
        return journal

    def test_the_hello_echoes_the_specs_launch_record(self):
        """The kernel's launch record (the picks the spawn carried: effort, the billing pick, the fast flag, the mode, an env
        digest; 2026-10-01) rides the spec as a host key and comes back in every hello as cli.launch, so a kernel attaching
        to this CLI after a restart can tell whether a pick that was waiting for a relaunch reached it. The whole record,
        not the picks alone: its fastGuess (whether the launch's login rode the environment without the org-check skip)
        is how that kernel judges the CLI's fast-mode "preference" (tests/test_fast_mode_token_login.py)."""
        rec = {"effort": "high", "auth": "login", "authLogin": "", "fast": False, "mode": "default", "env": "0123456789abcdef",
               "fastGuess": True}
        host, sock, spec = self._start(launch=rec)
        k, hello = self._attach(sock)
        self.assertEqual(hello["cli"]["launch"], rec)
        self.assertIn("launch", sh.SPEC_HOST_KEYS, "a host key, never an option field the CLI is launched from")

    def test_the_lease_and_the_hello_carry_the_clis_spawn_time_once_and_the_specs_login(self):
        """The host is the authority for when ITS CLI spawned: the lease's spawnedAt is stamped once at the spawn and stands
        across the beats (before 2026-09-14 every beat rewrote it with the beat's time, so a kernel copying it would have
        moved the CLI's epoch at every attach), the hello's cli carries the same value, and cli.login echoes the spec's login
        identifier, so the kernel that first sees the CLI stamps its epoch and the login its launch billed."""
        host, sock, spec = self._start(login="login-rec-1")
        lease = self._lease()
        self.assertIsInstance(lease.get("spawnedAt"), int)
        k, hello = self._attach(sock)
        self.assertEqual((hello["cli"]["spawnedAt"], hello["cli"]["login"], hello["cli"]["pid"]),
                         (lease["spawnedAt"], "login-rec-1", lease["pid"]))
        self.assertIsNone(hello["cli"]["launch"], "a spec written before the launch record: the hello says it has none")
        deadline = time.time() + 3 * sh.LEASE_HEARTBEAT_S
        while time.time() < deadline and self._lease().get("t") == lease["t"]:   # loop-ok: a bounded wait on the next beat
            time.sleep(0.1)
        later = self._lease()
        self.assertNotEqual(later["t"], lease["t"], "a beat rewrote the lease")
        self.assertEqual(later["spawnedAt"], lease["spawnedAt"], "the spawn time stands across the beat")

    def test_a_turn_flows_through_the_host_and_is_journaled_under_a_host_held_lease(self):
        host, sock, spec = self._start()
        lease = self._lease()
        self.assertEqual((lease["holder"]["pid"], lease["holder"]["kind"], lease["version"]), (host.pid, "host", "abc12345"))
        self.assertEqual(sb.lease_state(lease, time.time()), "valid")
        k, hello = self._attach(sock)
        self.assertEqual((hello["cli"]["pid"], hello["journal"]["next"], hello["parked"], hello["inflight"]), (lease["pid"], 0, [], 0))
        k.send({"t": "in", "data": json.dumps({"type": "control_request", "request_id": "req_0_aaaa",
                                                 "request": {"subtype": "initialize", "hooks": {"Stop": [{"matcher": None, "hookCallbackIds": ["hook_0"], "timeout": 540}]}}})})
        resp = k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "control_response")
        self.assertEqual(resp["data"]["response"]["request_id"], "req_0_aaaa")
        k.send({"t": "in", "data": self._user("hello sleep=0.3")})
        res = k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result")
        offsets = [f["offset"] for f in k.outs()]
        self.assertEqual(offsets, list(range(len(offsets))), "offsets are ordinals from zero")
        kinds = [f["data"]["type"] for f in k.outs()]
        self.assertEqual(kinds, ["control_response", "system", "assistant", "result"])
        journal = self._journal_landed(len(kinds))                        # the writer lands them behind the socket, by design
        self.assertEqual([r["type"] for _, r in journal], kinds, "the journal holds every record the CLI emitted, in order")
        # review 2026-09-30: the wait fails at its deadline, never handing back a short journal; one record past a finished
        # turn's last can never land, so that wait must raise
        with self.assertRaises(AssertionError):
            self._journal_landed(len(kinds) + 1, timeout=0.2)
        self.assertEqual(self._lease()["fsid"], FSID, "the lease's conversation id follows the init (it started as the romp sid)")
        k.send({"t": "ack", "offset": res["offset"]})
        # secrets: the canary environment value appears nowhere the host writes or sends
        canary = spec["env"]["ROMP_CANARY_SECRET"]
        blob = json.dumps(self._hostlog()) + json.dumps([r for _, r in journal]) + json.dumps(k.frames)
        self.assertNotIn(canary, blob, "no environment value in host.log, the journal or a frame")
        self.assertNotIn("FAKE_CLI_LOG", json.dumps(self._hostlog()), "no spec content in host.log")
        k.close()

    def test_the_journal_lands_every_record_behind_the_socket_when_the_writer_lags(self):
        """The reorder forced through the host's own seam: a writer that lands each record 0.4 s late. The socket
        delivers the whole turn first (the host never pauses the reader for the disk); a journal read at that instant
        holds fewer records than the socket did (the macOS cell's failure, 2026-09-16, with no seam: a slower disk), and
        the journal holds them all, in order, once the writer has landed them. The test reads the journal at the frame
        and again at the event, so the ordering the host promises (every record, in order, eventually) is what is pinned,
        never the instant the disk catches up."""
        host, sock, spec = self._start(_test_journal_delay_s=0.4)
        k, _ = self._attach(sock)
        k.send({"t": "in", "data": self._user("hello sleep=0")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result", timeout=15)
        kinds = [f["data"]["type"] for f in k.outs()]
        self.assertEqual(kinds[-1], "result")
        at_the_frame = list(sh.read_journal_dir(os.path.join(self.state, "hosts", SID)))
        self.assertLess(len(at_the_frame), len(kinds), "with the writer lagging, the disk trails the socket at the frame (the shape the assertion must not read)")
        journal = self._journal_landed(len(kinds), timeout=20)
        self.assertEqual([r["type"] for _, r in journal], kinds, "and holds every record, in the socket's order, once the writer landed them")
        k.close()

    def _reexec(self, k, version="def67890", launcher=None):
        k.send({"t": "reexec", "python": sys.executable, "launcher": launcher or os.path.join(BIN, "romp-session-host"), "version": version})
        return k.recv_until(lambda f: f.get("t") == "reexec", timeout=15)

    def _lease_version_becomes(self, version, timeout=20):
        # the re-executed host's lease naming `version`, its socket up, AND its adoption logged. The lease is written one line
        # before the `reexeced` row (session_host.py: _write_lease then log("reexeced")), so waiting on the lease alone returns
        # before that row and a caller reading the log kinds right after would race it; every caller is a re-exec handover, so
        # the exit also waits for the `reexeced` row (PR 2081 follow-up). The row match is bound to this handover's version
        # (session_host.py logs version=self.version, a string), so a state root that saw two handovers waits for the right
        # one, not an earlier row. On the deadline the helper fails naming the unmet condition rather than returning a lease
        # that would pass the caller's version check and then fail 25 s later at the kinds read (the flake PR 2081 fixed).
        deadline = time.time() + timeout
        while time.time() < deadline:                                   # loop-ok: the event is the re-executed host's lease and adoption row
            l = self._lease()
            if l and str(l.get("version") or "") == version and (Path(self.state) / "hosts" / (SID[:8] + ".sock")).exists() \
                    and any(r["kind"] == "reexeced" and r.get("version") == version for r in self._hostlog()):
                return l
            time.sleep(0.05)
        self.fail(f"the re-executed host's lease named {version!r} with its socket up and its `reexeced` row logged within {timeout}s")

    def test_a_host_re_execs_into_the_kernels_code_keeping_its_cli_journal_and_pid(self):
        """The version-skew fix (2026-09-18): a host kept its code for its session's life, so a host bug outlived every kernel
        deploy. Asked by a newer kernel, an idle host execs itself into the kernel's launcher on the same pid with the CLI's
        pipes held across the exec: the same CLI pid, the same host pid, the journal continued from its files, one attach
        after, and a send that round-trips."""
        host, sock, spec = self._start()                                # spec version abc12345, the "old" code
        k, hello0 = self._attach(sock)
        k.send({"t": "in", "data": self._user("before sleep=0")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result", timeout=15)
        n0 = len(k.outs()); cli_pid = self._lease()["pid"]
        spec_path = Path(self.state) / "hosts" / SID / "spawn.json"
        spec_path.write_text(json.dumps(dict(json.loads(spec_path.read_text()), version="def67890")))   # the kernel rewrites it first
        ans = self._reexec(k)
        self.assertEqual((ans.get("ok"), ans.get("when")), (True, "now"), "an idle host accepts at once (the base has no such frame): %r" % ans)
        k.close()
        lease = self._lease_version_becomes("def67890")
        self.assertEqual(lease.get("version"), "def67890", "the lease follows the code the host now runs")
        self.assertEqual((lease["pid"], lease["holder"]["pid"]), (cli_pid, host.pid), "the same CLI, the same host pid across the exec")
        self.assertIsNone(host.poll(), "the host process lives on (exec, not a restart)")
        k2, hello = self._attach(sock, ack=n0 - 1, pid=4343)
        self.assertEqual((hello["host"]["version"], hello["cli"]["pid"], hello["journal"]["next"], hello["inflight"]),
                         ("def67890", cli_pid, n0, 0), "the hello names the new version, the same CLI, the journal where it was, no open turn")
        k2.send({"t": "in", "data": self._user("after sleep=0")})
        res = k2.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result", timeout=15)
        self.assertEqual(res["offset"], n0 + 1, "the journal numbering continues across the exec (assistant, then result)")
        # the writer lands the result behind its frame, by design: read the journal at its n-th record, never at the frame
        # (CI read it at the frame and saw the second turn's assistant without its result, 2026-09-24 and 09-26)
        journal = self._journal_landed(res["offset"] + 1)
        self.assertEqual([r["type"] for _, r in journal][-4:], ["assistant", "result", "assistant", "result"], "one journal, both turns")
        log = self._hostlog()
        self.assertEqual([r["kind"] for r in log if r["kind"] in ("reexec", "reexeced")], ["reexec", "reexeced"], "the exec and the adoption, once each")
        self.assertEqual(sum(1 for r in log if r["kind"] == "attached"), 2, "one attach before, one after; none lost to a death")
        self.assertEqual([r["kind"] for r in log if r["kind"] in ("reexec", "socket-ready", "reexeced")],
                         ["socket-ready", "reexec", "socket-ready", "reexeced"],
                         "the re-executed host serves its socket BEFORE it writes the lease and logs the adoption (round two: the lease "
                         "came first, and a kernel that read it could connect to a path nobody served yet)")
        ready_t = [r["t"] for r in log if r["kind"] == "socket-ready"][-1]
        self.assertGreaterEqual(lease["t"], ready_t - 0.001, "the lease with the new version is stamped after the socket is served")
        self.assertFalse((Path(self.state) / "hosts" / SID / "reexec.json").exists(), "the handoff file is consumed")
        k2.close()

    def test_a_re_exec_asked_mid_turn_waits_for_the_turns_result_then_tells_the_kernel(self):
        host, sock, spec = self._start()
        k, _ = self._attach(sock)
        spec_path = Path(self.state) / "hosts" / SID / "spawn.json"
        spec_path.write_text(json.dumps(dict(json.loads(spec_path.read_text()), version="def67890")))
        k.send({"t": "in", "data": self._user("slow sleep=1.2")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "assistant", timeout=15)
        ans = self._reexec(k)
        self.assertEqual((ans.get("ok"), ans.get("when")), (True, "at-turn-end"), "a turn is open: deferred to its result, never a timer")
        res = k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result", timeout=15)
        now = k.recv_until(lambda f: f.get("t") == "reexec-now", timeout=15)
        self.assertTrue(now, "the kernel is told before the socket closes")
        kinds = [f.get("t") for f in k.frames]
        self.assertLess(kinds.index("reexec-now"), len(kinds), "the result came first, then the handover")
        self.assertGreater(kinds.index("reexec-now"), [i for i, f in enumerate(k.frames) if f.get("t") == "out" and f["data"].get("type") == "result"][0])
        k.close()
        lease = self._lease_version_becomes("def67890")
        self.assertEqual(lease.get("version"), "def67890")
        k2, hello = self._attach(sock, ack=res["offset"], pid=4343)
        self.assertEqual((hello["host"]["version"], hello["inflight"]), ("def67890", 0))
        k2.send({"t": "in", "data": self._user("after sleep=0")})
        k2.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result", timeout=15)
        k2.close()

    def _log_row(self, pred, timeout=15):
        deadline = time.time() + timeout
        while time.time() < deadline:                                   # loop-ok: the event is the host.log row the test waits for
            for r in self._hostlog():
                if pred(r):
                    return r
            time.sleep(0.02)
        return None

    def _transcript_records(self):
        p = Path(self.tdir) / (FSID + ".jsonl")
        return [json.loads(l) for l in p.read_text().splitlines() if l.strip()] if p.exists() else []

    def test_output_arriving_while_a_slow_kernel_drains_defers_the_handover_and_loses_nothing(self):
        """Round three of the re-exec review (2026-09-19): the quiet check ran BEFORE the kernel's drain was awaited and was never
        re-read, so a kernel behind on its socket (a burst it had not read) opened up to five seconds in which the CLI's output
        entered the stream buffer while the reader was held, and the exec discarded it: with three bookkeeping rows emitted a
        second after the request, the journal kept the one row the in-flight read had taken and lost the other two, the counts
        agreed (no drift row, no fault, no line), and a turn had re-opened right before the exec. Now the kernel's backlog is
        drained first and the check is the last thing before the exec: a kernel that does not drain within the bound defers the
        handover (`reexec-deferred`, kernel-behind), the rows are read and journaled meanwhile, the next result hands over, and
        the journal equals what the CLI emitted, record for record."""
        trigger = os.path.join(self.state, "trigger")
        host, sock, spec = self._start(env_extra={"FAKE_CLI_TRIGGER": trigger, "FAKE_CLI_TRIGGER_DELAY": "1.0", "FAKE_CLI_TRIGGER_COUNT": "3"})
        k = KernelSide(sock, timeout=30.0, rcvbuf=2048)                 # a kernel that will not read for a while
        k.send({"t": "attach", "kernel": {"pid": 4242, "start": "1", "version": "abc12345"}, "ack": -1})
        k.recv_until(lambda f: f.get("t") == "hello")
        sp = Path(self.state) / "hosts" / SID / "spawn.json"
        sp.write_text(json.dumps(dict(json.loads(sp.read_text()), version="def67890")))
        k.send({"t": "in", "data": self._user("padded pad=600000 sleep=0")})
        self.assertEqual([r["type"] for _, r in self._journal_landed(3, timeout=20)], ["system", "assistant", "result"],
                         "the turn is over in the host (its writer backs up behind the kernel, which has not read)")
        open(trigger, "w").close()                                       # a second from now: three rows outside any turn
        k2 = KernelSide(sock)                                            # the request over a second connection: the answer must not queue behind the burst
        ans = self._reexec(k2)
        self.assertEqual((ans.get("ok"), ans.get("when")), (True, "now"), "idle: accepted at once: %r" % ans)
        row = self._log_row(lambda r: r["kind"] in ("reexec-deferred", "reexec"), timeout=20)
        self.assertEqual((row or {}).get("kind"), "reexec-deferred", "a kernel behind on its socket defers the handover, never an exec over "
                         "output the reader could not take (the base execed after the drain's bound and lost two rows): %r" % row)
        self.assertEqual(row.get("reason"), "kernel-behind")
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("n") == "trigger2", timeout=30)   # the kernel catches up
        k.send({"t": "in", "data": self._user("after sleep=0")})
        k.recv_until(lambda f: f.get("t") == "reexec-now", timeout=25)
        seen = {f["offset"]: (f["data"].get("type"), f["data"].get("uuid")) for f in k.outs()}
        k.close(); k2.close()
        self.assertEqual(self._lease_version_becomes("def67890", timeout=25).get("version"), "def67890", "the next result handed over")
        emitted = [(r["type"], r.get("uuid")) for r in self._transcript_records()]
        journal = self._journal_landed(len(emitted), timeout=20)
        self.assertEqual([(r["type"], r.get("uuid")) for _, r in journal], emitted, "the journal holds every record the CLI emitted, the three "
                         "bookkeeping rows included")
        self.assertEqual([o for o, _ in journal], list(range(len(emitted))))
        by_offset = {o: (r["type"], r.get("uuid")) for o, r in journal}
        self.assertEqual({o: by_offset.get(o) for o in seen}, seen, "every frame the kernel saw sits at its own offset")
        # _lease_version_becomes above waits for the `reexeced` row, so the kinds read no longer races it (PR 2081 follow-up)
        log = self._hostlog()
        self.assertEqual([r["kind"] for r in log if r["kind"] in ("reexec-deferred", "reexec", "reexeced")], ["reexec-deferred", "reexec", "reexeced"])
        self.assertTrue(any(r["kind"] == "turn-reopened" for r in log), "the bookkeeping rows re-opened a turn, which the after turn's result closed")
        self.assertEqual([r for r in log if r["kind"] in ("journal-offset-drift", "journal-write-failed")], [])

    def _told(self, **over):
        cli, ctl = os.path.join(self.state, "told"), os.path.join(self.state, "ctl")
        Path(cli).write_text(TOLD_CLI); os.chmod(cli, 0o755)

        def tell(src):
            with socket.socket(socket.AF_UNIX) as c:
                c.connect(ctl); f = c.makefile("rw"); f.write(json.dumps(src) + "\n"); f.flush()
                return json.loads(f.readline())
        host, sock, spec = self._start(cli_path=cli, env_extra={"TOLD_SOCK": ctl}, **over)
        deadline = time.time() + 10
        while not os.path.exists(ctl):                      # loop-ok: a bounded wait on the fake CLI's own start
            self.assertLess(time.time(), deadline)
            time.sleep(0.01)
        return host, sock, tell

    def _until(self, fn, why, timeout=15):
        deadline = time.time() + timeout
        while not fn():                                       # loop-ok: a bounded wait on the condition named
            self.assertLess(time.time(), deadline, "%s: %r" % (why, self._hostlog()[-8:]))
            time.sleep(0.01)

    def test_a_message_the_cli_has_said_nothing_of_yet_is_waited_for_and_so_is_an_open_hook(self):
        """A line written just before the turn's result: the CLI's `queued` comes after it. And a result while a request is open (a hook of
        a prompt nothing here fed): the last look before the exec is at all of it."""
        host, sock, tell = self._told()
        tell("reader()")
        k, _ = self._attach(sock)
        row = lambda state, cu: "out({'type':'command_lifecycle','state':%r,'command_uuid':%r})\n" % (state, cu)
        ends = "out({'type':'result','subtype':'success','is_error':False})\n"
        why = lambda: [r.get("reason") for r in self._hostlog() if r["kind"] in ("reexec-deferred", "reexec")][1:]      # past the one at the ask
        sent = lambda cu: k.send({"t": "in", "data": json.dumps({"type": "user", "uuid": cu, "message": {"role": "user", "content": cu}})})
        sent("c1")
        tell(row("started", "c1"))
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("state") == "started")
        sp = Path(self.state) / "hosts" / SID / "spawn.json"
        sp.write_text(json.dumps(dict(json.loads(sp.read_text()), version="def67890")))
        self.assertEqual(self._reexec(k).get("when"), "at-turn-end")
        sent("c2")
        k.send({"t": "ping"})
        k.recv_until(lambda f: f.get("t") == "pong")
        tell(ends)
        self._until(lambda: why() == ["message-queued"], "the line just written")
        tell(row("queued", "c2") + row("started", "c2") + "out({'type':'control_request','request_id':'h1','request':{'subtype':'hook_callback','callback_id':'hook_0',"
             "'input':{'hook_event_name':'UserPromptSubmit','prompt':'c2'}}})\n")
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("request_id") == "h1")
        k.frames.clear()                                                 # recv_until gives the first match it ever had
        self.assertEqual(self._reexec(k).get("when"), "at-turn-end", "asked while the hook waits, with no turn counted")
        tell(ends)
        self._until(lambda: why()[-1:] == ["request-open"], "the open hook")
        k.send({"t": "in", "data": json.dumps({"type": "control_response", "response": {"subtype": "success", "request_id": "h1", "response": {}}})})
        k.send({"t": "ping"})
        k.recv_until(lambda f: f.get("t") == "pong")
        # the handover begins at a result with nothing held, and reads the next record, in the same write, before its last look
        tell("os.write(1, (json.dumps({'type':'result','subtype':'success','is_error':False}) + chr(10)"
             " + json.dumps({'type':'command_lifecycle','state':'queued','command_uuid':'c3'}) + chr(10)).encode())")
        self._until(lambda: why()[-1:] == ["message-queued"], "held since the result")
        tell(row("started", "c3") + ends)
        k.recv_until(lambda f: f.get("t") == "reexec-now", timeout=25)
        k.close()
        self.assertEqual(self._lease_version_becomes("def67890", timeout=25).get("version"), "def67890")

    def test_a_message_that_waits_for_the_turns_end_defers_the_handover_past_its_own_turn(self):
        """2027-01-01: a manager's letter, queued in the CLI one second before the turn's end. The host re-executed at that end, the kernel
        reconnected while the CLI waited for the letter's prompt hook, and the CLI dropped the letter. The handover now waits for the
        turn the letter starts, and while a request of the CLI's is open."""
        host, sock, spec = self._start(env_extra={"FAKE_CLI_LIFECYCLE": "1"})
        k, _ = self._attach(sock)
        sp = Path(self.state) / "hosts" / SID / "spawn.json"
        sp.write_text(json.dumps(dict(json.loads(sp.read_text()), version="def67890")))
        def sent(text, cu):
            k.send({"t": "in", "data": json.dumps({"type": "user", "uuid": cu, "message": {"role": "user", "content": text}})})
        def asked(text):
            return k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "control_request" and f["data"]["request"]["input"].get("prompt") == text, timeout=15)["data"]
        def answers(req):
            k.send({"t": "in", "data": json.dumps({"type": "control_response", "response": {"subtype": "success", "request_id": req["request_id"], "response": {}}})})
        sent("one sleep=1.2", "c1")
        answers(asked("one sleep=1.2"))
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "assistant", timeout=15)
        sent("the letter sleep=0", "c2")
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("state") == "queued" and f["data"].get("command_uuid") == "c2", timeout=15)
        self.assertEqual(self._reexec(k).get("when"), "at-turn-end")
        req = asked("the letter sleep=0")                                # its turn starts, on the host that was there
        self.assertEqual([(r["kind"], r.get("reason")) for r in self._hostlog() if r["kind"] in ("reexec-deferred", "reexec")][-1], ("reexec-deferred", "message-queued"))
        answers(req)
        k.recv_until(lambda f: f.get("t") == "reexec-now", timeout=25)
        k.close()
        self.assertEqual(self._lease_version_becomes("def67890", timeout=25).get("version"), "def67890")
        rows = [r for r in self._transcript_records()]
        self.assertEqual([r["type"] for r in rows].count("result"), 2)
        self.assertFalse([r for r in rows if r.get("subtype") == "informational"], "nothing was dropped")

    def test_a_turn_re_opened_during_the_handovers_flush_defers_it(self):
        """The other deferral (a pin: the base deferred here too, before its drain): a row arriving while the journal flush runs
        (the writer lagging through the spec's seam) re-opens a turn, and the handover waits for that turn's result."""
        trigger = os.path.join(self.state, "trigger")
        host, sock, spec = self._start(_test_journal_delay_s=0.4, env_extra={"FAKE_CLI_TRIGGER": trigger, "FAKE_CLI_TRIGGER_DELAY": "0", "FAKE_CLI_TRIGGER_COUNT": "1"})
        k, _ = self._attach(sock)
        sp = Path(self.state) / "hosts" / SID / "spawn.json"
        sp.write_text(json.dumps(dict(json.loads(sp.read_text()), version="def67890")))
        k.send({"t": "in", "data": self._user("one sleep=0")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result", timeout=15)
        open(trigger, "w").close()
        ans = self._reexec(k)
        self.assertEqual((ans.get("ok"), ans.get("when")), (True, "now"))
        row = self._log_row(lambda r: r["kind"] in ("reexec-deferred", "reexec"), timeout=20)
        self.assertEqual(((row or {}).get("kind"), (row or {}).get("reason"), (row or {}).get("inflight")), ("reexec-deferred", "output-arriving", 1), "%r" % row)
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("n") == "trigger0", timeout=15)
        k.send({"t": "in", "data": self._user("two sleep=0")})
        k.recv_until(lambda f: f.get("t") == "reexec-now", timeout=25)
        k.close()
        self.assertEqual(self._lease_version_becomes("def67890", timeout=25).get("version"), "def67890")
        emitted = [(r["type"], r.get("uuid")) for r in self._transcript_records()]
        journal = self._journal_landed(len(emitted), timeout=20)
        self.assertEqual([(r["type"], r.get("uuid")) for _, r in journal], emitted)

    def _transcript_types(self):
        p = Path(self.tdir) / (FSID + ".jsonl")
        return [json.loads(l).get("type") for l in p.read_text().splitlines() if l.strip()] if p.exists() else []

    def _transcript_results(self, n, timeout=25):
        deadline = time.time() + timeout
        types_ = self._transcript_types()
        while time.time() < deadline and types_.count("result") < n:      # loop-ok: the event is the fake CLI's n-th result
            time.sleep(0.02)
            types_ = self._transcript_types()
        return types_

    def test_a_lagging_writer_and_a_queued_turn_lose_no_record_at_the_handover(self):
        """Round two of the re-exec review (2026-09-18): the reader ran on through the handover, so with the writer lagging
        (the spec's own seam) and a second message queued behind the first turn, the rows read after the journal flush were
        counted in the handoff and lost with the process: the disk held three records where the hello said five, every later
        record landed one offset below the offset the kernel was told (journal-offset-drift rows), and a replay served the
        third turn's rows under the second turn's offsets. Now the reader is held at the handover, a turn that re-opened
        meanwhile defers the exec to its own result, and every record read is on disk before the exec: the journal holds
        exactly what the CLI emitted, numbered contiguously, every frame's offset is its journal offset, no drift row."""
        host, sock, spec = self._start(_test_journal_delay_s=0.4)
        k, _ = self._attach(sock)
        sp = Path(self.state) / "hosts" / SID / "spawn.json"
        sp.write_text(json.dumps(dict(json.loads(sp.read_text()), version="def67890")))
        k.send({"t": "in", "data": self._user("first slow sleep=1.5")})
        k.send({"t": "in", "data": self._user("second sleep=0")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "assistant", timeout=15)
        ans = self._reexec(k)
        self.assertEqual((ans.get("ok"), ans.get("when")), (True, "at-turn-end"))
        k.recv_until(lambda f: f.get("t") == "reexec-now", timeout=25)
        seen = {f["offset"]: f["data"].get("type") for f in k.outs()}
        k.close()
        lease = self._lease_version_becomes("def67890", timeout=25)
        self.assertEqual(lease.get("version"), "def67890", "the exec happened")
        d = os.path.join(self.state, "hosts", SID)
        k2, hello = self._attach(sock, ack=-1, pid=4343)
        k2.send({"t": "in", "data": self._user("third sleep=0")})
        emitted = self._transcript_results(3)
        self.assertEqual(emitted.count("result"), 3, "three turns ran: %r" % emitted)
        last = k2.recv_until(lambda f: f.get("t") == "out" and f["offset"] == len(emitted) - 1, timeout=20)
        self.assertEqual(last["data"].get("type"), "result", "the last frame is the third turn's result at the last offset")
        journal = self._journal_landed(len(emitted), timeout=20)
        self.assertEqual([r.get("type") for _, r in journal], emitted, "the journal holds every record the CLI emitted, across the exec")
        self.assertEqual([o for o, _ in journal], list(range(len(emitted))), "numbered contiguously: nothing skipped, nothing twice")
        by_offset = {o: r.get("type") for o, r in journal}
        seen.update({f["offset"]: f["data"].get("type") for f in k2.outs()})
        self.assertEqual({o: by_offset.get(o) for o in seen}, seen, "every frame the kernels saw sits at its own offset in the journal")
        self.assertEqual([r for r in self._hostlog() if r["kind"] in ("journal-offset-drift", "journal-write-failed")], [], "no drift")
        self.assertEqual([r["kind"] for r in self._hostlog() if r["kind"] in ("reexec", "reexeced")], ["reexec", "reexeced"], "one exec")
        k2.close()

    def test_a_re_exec_it_cannot_do_is_refused_and_the_host_serves_on(self):
        host, sock, spec = self._start()
        k, _ = self._attach(sock)
        ans = self._reexec(k, launcher=os.path.join(self.state, "no-such-launcher"))
        self.assertEqual((ans.get("ok"), ans.get("reason")), (False, "no such launcher"), "a bad launcher is a refusal, not an exec")
        k.send({"t": "in", "data": self._user("still here sleep=0")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result", timeout=15)
        self.assertEqual(self._lease().get("version"), "abc12345", "the old host, the old version, still serving")
        self.assertEqual([r["kind"] for r in self._hostlog() if r["kind"].startswith("reexec")], ["reexec-refused"])
        k.close()

    def _logged(self, kind, timeout=10):
        """The first host.log row of `kind`, waited for (the event the host writes), failing at the deadline."""
        deadline = time.time() + timeout
        while time.time() < deadline:                                   # loop-ok: the event is the host's own log row
            rows = [r for r in self._hostlog() if r["kind"] == kind]
            if rows:
                return rows[0]
            time.sleep(0.05)
        self.fail("no %r row in host.log within %ss: %r" % (kind, timeout, [r["kind"] for r in self._hostlog()]))

    def test_a_host_ending_its_cli_refuses_a_re_exec_as_ending_says_so_in_the_hello_and_closes_input(self):
        """The 2026-11-25 restart incident, synthetic: an earlier kernel's reconnect sent `end`, which closed the CLI's stdin,
        and the CLI lived on (a background task kept the real one alive past the EOF; a long turn stands in for it here).
        That kernel left mid-close. The next kernel's re-exec request was refused as "the CLI's descriptors could not be
        confirmed" (the closed stdin pipe's fileno() raised), the hello said nothing of the end, so the kernel attached as
        is, and its initialize failed with write-failed after a 60 s timeout, twice. Now the refusal names the ending, the
        host lives on, the hello says `ending`, and a line fed to it is refused with `input-closed` before any bookkeeping:
        a user line opens no turn."""
        host, sock, spec = self._start()
        k, _ = self._attach(sock, pid=1111)
        k.send({"t": "in", "data": self._user("long sleep=20")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "assistant", timeout=15)
        k.send({"t": "end", "grace": 60})                               # the earlier kernel's reconnect teardown
        self._logged("end-requested")
        k.close()                                                       # that kernel leaves mid-close: no detach
        self._logged("kernel-lost")
        k2 = KernelSide(sock)                                           # the next kernel's re-exec request (its own connection)
        ans = self._reexec(k2)
        k2.close()
        self.assertEqual((ans.get("ok"), ans.get("reason")), (False, "the CLI is ending"),
                         "refused as ending, never as descriptors it could not confirm: %r" % ans)
        self.assertEqual(sh.REEXEC_REFUSED_ENDING, "the CLI is ending", "the constant the kernel matches")
        self.assertIsNone(host.poll(), "the host lives on, ending its CLI")
        self.assertEqual([r.get("reason") for r in self._hostlog() if r["kind"] == "reexec-refused"], ["the CLI is ending"])
        k3, hello = self._attach(sock, pid=2222)
        self.assertIs(hello.get("ending"), True, "the hello says the CLI is being ended: %r" % hello)
        self.assertIs(hello.get("exited"), False)
        self.assertEqual(hello["inflight"], 1, "the long turn still runs")
        k3.send({"t": "in", "data": self._user("one more sleep=0")})
        fault = k3.recv_until(lambda f: f.get("t") == "fault", timeout=10)
        self.assertEqual((fault["kind"], fault["text"]), ("input-closed", "the CLI is ending; its stdin is closed"),
                         "refused, not queued behind the closed stdin")
        self.assertEqual([r.get("line") for r in self._hostlog() if r["kind"] == "input-closed"], ["user"], "the line's kind, never its text")
        self.assertNotIn("write-failed", [r["kind"] for r in self._hostlog()])
        k3.send({"t": "detach"})
        k4, hello4 = self._attach(sock, pid=3333)
        self.assertEqual(hello4["inflight"], 1, "the refused user line opened no turn (it read 2 before the fix)")
        self.assertNotIn("one more", open(self.fake_log).read(), "nothing reached the CLI")
        k4.close()

    def test_a_host_re_execs_twice(self):
        """An adopted CLI's descriptors are found for the next re-exec (2026-11-25): AdoptedCliTransport kept no subprocess
        transport, so cli_pipe_fds found nothing and every host that had re-executed once refused every later re-exec with
        "the CLI's descriptors could not be confirmed". The transport now keeps its three pipe transports: a second re-exec
        runs on the same host pid and the same CLI, and a turn round-trips after each."""
        host, sock, spec = self._start()
        spec_path = Path(self.state) / "hosts" / SID / "spawn.json"
        cli_pid = self._lease()["pid"]

        def bump(version):                                              # what the kernel rewrites before it asks
            spec_path.write_text(json.dumps(dict(json.loads(spec_path.read_text()), version=version)))
        k, _ = self._attach(sock)
        bump("def67890")
        ans1 = self._reexec(k, version="def67890")
        self.assertEqual((ans1.get("ok"), ans1.get("when")), (True, "now"), "the first re-exec: %r" % ans1)
        k.close()
        self._lease_version_becomes("def67890")
        k2, hello2 = self._attach(sock, pid=4343)
        self.assertEqual(hello2["host"]["version"], "def67890")
        k2.send({"t": "in", "data": self._user("after one sleep=0")})
        k2.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result", timeout=15)
        bump("0123abcd")
        ans2 = self._reexec(k2, version="0123abcd")
        self.assertEqual((ans2.get("ok"), ans2.get("when")), (True, "now"),
                         "the adopted host re-execs again (it refused with the descriptors reason before the fix): %r" % ans2)
        k2.close()
        lease = self._lease_version_becomes("0123abcd")
        self.assertEqual((lease["pid"], lease["holder"]["pid"]), (cli_pid, host.pid), "the same CLI, the same host pid, twice over")
        k3, hello3 = self._attach(sock, pid=4444)
        self.assertEqual((hello3["host"]["version"], hello3["cli"]["pid"]), ("0123abcd", cli_pid))
        k3.send({"t": "in", "data": self._user("after two sleep=0")})
        res = k3.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result", timeout=15)
        self.assertEqual(res["data"]["type"], "result")
        self.assertEqual([r["kind"] for r in self._hostlog() if r["kind"] in ("reexec", "reexeced", "reexec-refused")],
                         ["reexec", "reexeced", "reexec", "reexeced"])
        k3.close()

    def test_a_re_exec_deferred_to_the_turns_end_is_dropped_when_the_cli_is_ended_meanwhile(self):
        """A re-exec deferred to a turn's end, and an `end` before that end (2026-11-25): the handover would read the closed
        stdin's descriptors and fail, and its `reexec-failed` fault made the kernel file a host.reexec-failed row for a CLI
        that was simply ending. It is dropped, logged, and the CLI ends as asked."""
        host, sock, spec = self._start()
        k, _ = self._attach(sock)
        spec_path = Path(self.state) / "hosts" / SID / "spawn.json"
        spec_path.write_text(json.dumps(dict(json.loads(spec_path.read_text()), version="def67890")))
        k.send({"t": "in", "data": self._user("slow sleep=1.5")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "assistant", timeout=15)
        ans = self._reexec(k)
        self.assertEqual((ans.get("ok"), ans.get("when")), (True, "at-turn-end"))
        k.send({"t": "end", "grace": 30})
        ex = k.recv_until(lambda f: f.get("t") == "exit", timeout=20)
        self.assertEqual(ex["cause"], "end")
        self.assertEqual(self._logged("reexec-dropped").get("reason"), "the CLI is ending")
        kinds = [r["kind"] for r in self._hostlog()]
        self.assertNotIn("reexec-failed", kinds)
        self.assertNotIn("reexec", kinds)
        self.assertEqual([f for f in k.frames if f.get("t") == "fault"], [], "no fault: nothing failed, the CLI was ending")
        k.close()

    def test_a_turn_that_folded_a_queued_message_leaves_no_open_turn_for_the_next_attach(self):
        """The stuck-Working shape (2026-09-18): the host counted every user line fed and took one off per result, so a
        turn that folded a second message (the real CLI answers messages typed while it works with the running turn's
        single result) left the count at one for good, and every kernel that attached afterwards adopted it: Ready on the
        page, Working to the drain, every send parked. One result now closes everything fed."""
        host, sock, spec = self._start()
        k, _ = self._attach(sock)
        k.send({"t": "in", "data": self._user("one sleep=0.6 merge=1")})
        k.send({"t": "in", "data": self._user("two sleep=0")})                   # queued while the turn runs; folded into it
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result", timeout=15)
        self.assertEqual(sum(1 for f in k.outs() if f["data"].get("type") == "result"), 1, "one result answered both messages")
        k.send({"t": "detach"}); k.close()
        k2, hello = self._attach(sock, ack=-1, pid=4343)
        self.assertEqual(hello["inflight"], 0, "no open turn after the fold's result (the base reported one: fed two, resulted one)")
        k2.send({"t": "in", "data": self._user("three sleep=0")})                 # and the idle CLI takes the next send at once
        k2.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result" and f["data"].get("uuid") not in
                      {g["data"].get("uuid") for g in k.outs() if g["data"].get("type") == "result"}, timeout=15)
        k2.close()

    def test_a_queued_line_the_cli_runs_as_its_own_turn_re_opens_the_count_and_holds_the_grace_gate(self):
        """Round two of 1838: zeroing the count on every result read 0 during a genuinely separate queued turn (two lines
        fed before the first result, the CLI running the second as its own turn): the hello said idle, the drain fed into
        the running turn, and the unattached grace gate ended a working CLI. The count re-opens from the OUTPUT side: the
        second turn's first assistant row after the result. A fold (one result for both) still reads 0."""
        host, sock, spec = self._start(unattached_grace_s=1.5)
        k, _ = self._attach(sock)
        k.send({"t": "in", "data": self._user("one sleep=0.3")})
        k.send({"t": "in", "data": self._user("two sleep=1.0")})                   # queued; the fake runs it as its own turn
        first = k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result", timeout=15)
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "assistant" and f["offset"] > first["offset"], timeout=15)
        k.send({"t": "detach"}); k.close()                                          # unattached while the second turn runs
        k2, hello = self._attach(sock, ack=first["offset"], pid=4343)
        self.assertEqual(hello["inflight"], 1, "the second turn counts as open once its output started (the fold-only settle read 0)")
        second = k2.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result" and f["offset"] > first["offset"], timeout=15)
        k2.send({"t": "detach"}); k2.close()
        k3, hello3 = self._attach(sock, ack=second["offset"], pid=4344)
        self.assertEqual((hello3["inflight"], hello3["exited"]), (0, False), "idle after the second result, the CLI alive")
        kinds = [r["kind"] for r in self._hostlog()]
        self.assertNotIn("unattached-grace-expired", kinds, "the grace gate saw the open turn and did not end a working CLI")
        self.assertEqual(kinds.count("turn-reopened"), 1, "the re-open happened once, for the queued turn")
        k3.close()

    def test_a_backgrounded_subagents_output_after_the_result_opens_no_main_turn_and_still_holds_the_grace_gate(self):
        """The stale "a turn in flight" after a kernel restart (2026-10-08): the host re-opened its count on ANY assistant or
        user row after a result, a backgrounded subagent's too, though the kernel counts no subagent frame (since the feed
        hold, 2026-09-19); the hello carried that count and the attaching kernel adopted it, so an idle session read as mid-turn
        until the main conversation's next result. The hello now reports the MAIN conversation's turns (inflightScope "main");
        the host's own count still re-opens on the subagent's rows, so the unattached grace gate leaves the working CLI alone."""
        host, sock, spec = self._start(unattached_grace_s=1.0)
        k, _ = self._attach(sock)
        k.send({"t": "in", "data": self._user("one sleep=0.1 bgagent=4")})
        res = k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result", timeout=15)
        rows = []
        while len(rows) < 4:                                                        # loop-ok: bounded by recv_until's own deadline
            f = k.recv_until(lambda f: f.get("t") == "out" and f["offset"] > max([res["offset"]] + [r["offset"] for r in rows])
                             and f["data"].get("parent_tool_use_id"), timeout=15)
            rows.append(f)
        self.assertEqual({r["data"]["type"] for r in rows}, {"assistant", "user"}, "the subagent's rows streamed after the result")
        k.send({"t": "detach"}); k.close()
        k2, hello = self._attach(sock, ack=rows[-1]["offset"], pid=4343)
        self.assertEqual((hello["inflight"], hello.get("inflightScope")), (0, "main"),
                         "no main turn is open after the result, whatever a subagent streams (the base reported 1)")
        k2.send({"t": "detach"}); k2.close()
        time.sleep(3.0)                                                             # past the 1 s grace and the gate's 1 s tick
        kinds = [r["kind"] for r in self._hostlog()]
        self.assertNotIn("unattached-grace-expired", kinds, "the subagent's output still holds the grace gate: the CLI is at work")
        self.assertEqual([r.get("main") for r in self._hostlog() if r["kind"] == "turn-reopened"], [False],
                         "the host's own count re-opened once, on the subagent's first row, and said it was not the main turn")
        k3, hello3 = self._attach(sock, ack=rows[-1]["offset"], pid=4344)
        self.assertEqual((hello3["inflight"], hello3["exited"]), (0, False), "still idle to a kernel, the CLI alive")
        k3.close()

    def test_the_main_turn_count_opens_on_main_frames_only_and_a_result_closes_both_counts(self):
        """The two counts frame by frame (_track): every assistant or user row re-opens the host's own count (the grace gate
        and the re-exec's quiet check read it), only a main-conversation frame re-opens the main count the hello reports (an
        init or a row without parent_tool_use_id, the kernel's _turn_frame rule), and a result closes both."""
        spec_path, spec = self._spec()
        h = sh.SessionHost(spec_path, lease_api={"write_lease": lambda *a, **k: None, "remove_lease": lambda *a, **k: None,
                                                 "proc_start": lambda pid: "1"})
        h.fsid = FSID
        sub = {"parent_tool_use_id": "toolu_task1"}
        steps = [({"type": "assistant", **sub}, (1, 0)), ({"type": "user", **sub}, (1, 0)),
                 ({"type": "result"}, (0, 0)),
                 ({"type": "system", "subtype": "init", "session_id": FSID, **sub}, (0, 0)),
                 ({"type": "system", "subtype": "init", "session_id": FSID}, (0, 1)),
                 ({"type": "assistant"}, (1, 1)), ({"type": "result"}, (0, 0)),
                 ({"type": "user"}, (1, 1)), ({"type": "assistant", **sub}, (1, 1)), ({"type": "result"}, (0, 0))]
        for i, (msg, want) in enumerate(steps):
            h._track(msg, i)
            self.assertEqual((h.inflight, h.main_turns), want, "after %r" % (msg,))

    def test_the_clis_echo_of_a_model_switch_opens_neither_count(self):
        """2026-10-09: the CLI answers a set_model control request by streaming its command output as a user row (flagged
        isReplay) with no init before it and no result after it. Both counts took it for a turn the CLI had opened itself,
        and nothing closed them: the hello handed the stale turn to every kernel that attached, and the session read as a
        turn in flight for good (Always fast's reconnect, which waits for quiet, never ran). It is no turn; the next real
        turn still opens on its init, and a row after a result still re-opens."""
        spec_path, spec = self._spec()
        h = sh.SessionHost(spec_path, lease_api={"write_lease": lambda *a, **k: None, "remove_lease": lambda *a, **k: None,
                                                 "proc_start": lambda pid: "1"})
        h.fsid = FSID
        echo = {"type": "user", "message": {"role": "user", "content": "<local-command-stdout>Set model to `claude-opus-5-5`"
                                                                          "</local-command-stdout>"},
                "parent_tool_use_id": None, "isReplay": True}
        steps = [(echo, (0, 0)),
                 ({"type": "system", "subtype": "init", "session_id": FSID}, (0, 1)),
                 ({"type": "assistant"}, (1, 1)), ({"type": "result"}, (0, 0)),
                 (echo, (0, 0)), ({"type": "user"}, (1, 1)), ({"type": "result"}, (0, 0))]
        for i, (msg, want) in enumerate(steps):
            h._track(msg, i)
            self.assertEqual((h.inflight, h.main_turns), want, "after %r" % (msg,))
        self.assertTrue(sh._command_echo(echo))
        self.assertTrue(sh._command_echo(dict(echo, message={"content": [{"type": "text", "text": echo["message"]["content"]}]})))
        self.assertFalse(sh._command_echo({"type": "user", "message": {"content": "a row of a turn the CLI runs itself"}}))
        self.assertFalse(sh._command_echo({"type": "user", "message": {"content": [{"type": "tool_result", "content": "x"}]}}))
        h.journal.close()

    def test_a_handover_from_code_without_the_main_count_starts_it_from_the_quiet_inflight(self):
        """A host re-executed from code older than the main count hands over no main_turns; the handover runs only when the
        host's own count is zero (the quiet check), so the main count starts there, and a newer handoff's own value wins."""
        spec_path, spec = self._spec()
        for handoff, want in (({"inflight": 0}, 0), ({"inflight": 0, "main_turns": 0}, 0), ({"inflight": 2, "main_turns": 1}, 1)):
            hp = os.path.join(self.state, "reexec.json")
            Path(hp).write_text(json.dumps(dict({"cli_pid": 1, "cli_start": "1", "fsid": FSID, "fds": {}, "read_count": 0,
                                                 "acked": -1, "parked": [], "answered": []}, **handoff)))
            h = sh.SessionHost(spec_path, lease_api={"write_lease": lambda *a, **k: None, "remove_lease": lambda *a, **k: None,
                                                     "proc_start": lambda pid: "1"}, reexec_path=hp)
            self.assertEqual(h.main_turns, want, "from the handoff %r" % (handoff,))
            h.journal.close()

    def test_only_a_user_line_carrying_text_opens_a_turn(self):
        fn = getattr(sh, "_opens_turn", None)
        self.assertIsNotNone(fn, "the host decides which user lines open a turn (the base counted every one)")
        self.assertTrue(fn({"type": "user", "message": {"role": "user", "content": "hello"}}))
        self.assertTrue(fn({"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]}}))
        self.assertFalse(fn({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}]}}))
        self.assertFalse(fn({"type": "user", "message": {"role": "user", "content": ""}}))
        self.assertFalse(fn({"type": "user"}))

    def test_a_detached_kernel_reattaches_and_replays_from_its_ack_while_the_turn_kept_running(self):
        host, sock, spec = self._start()
        k, _ = self._attach(sock)
        k.send({"t": "in", "data": self._user("long sleep=2.5")})
        first = k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "assistant")
        k.send({"t": "ack", "offset": first["offset"]})
        k.send({"t": "detach"}); k.close()
        time.sleep(0.5)
        self.assertIsNone(host.poll(), "the host keeps running the turn")
        self.assertEqual(sb.lease_state(self._lease(), time.time()), "valid", "and keeps the lease")
        k2, hello = self._attach(sock, ack=first["offset"], pid=4343)
        self.assertEqual(hello["inflight"], 1, "the host reports the open turn, so the new kernel knows it is mid-turn")
        res = k2.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result", timeout=10)
        offs = [f["offset"] for f in k2.outs()]
        self.assertEqual(offs[0], first["offset"] + 1, "replay starts after the acknowledged offset")
        self.assertEqual(offs, list(range(offs[0], offs[0] + len(offs))), "replay then live, in order, no gap")
        self.assertEqual(res["data"]["result"], "done", "the turn the first kernel started finished under the second")
        log_kinds = [r["kind"] for r in self._hostlog()]
        self.assertIn("detached", log_kinds); self.assertEqual(log_kinds.count("attached"), 2)
        k2.close()

    def test_a_permission_request_parks_while_unattached_and_the_late_answer_reaches_the_cli(self):
        host, sock, spec = self._start()
        k, _ = self._attach(sock)
        k.send({"t": "in", "data": self._user("please ask=permission after=0.6 sleep=0.2")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "assistant")
        k.send({"t": "detach"}); k.close()
        deadline = time.time() + 10
        while time.time() < deadline and not any(r["kind"] == "request-open" for r in self._hostlog()):   # loop-ok
            time.sleep(0.05)
        opened = [r for r in self._hostlog() if r["kind"] == "request-open"]
        self.assertEqual([r["attached"] for r in opened], [False], "the request opened while no kernel was attached")
        k2, hello = self._attach(sock, ack=-1)
        self.assertEqual(len(hello["parked"]), 1, "the parked request is named on attach")
        rid = hello["parked"][0]
        req = k2.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "control_request")
        self.assertEqual(req["data"]["request_id"], rid)
        k2.send({"t": "in", "data": json.dumps({"type": "control_response", "response": {"subtype": "success", "request_id": rid,
                                                                                            "response": {"behavior": "allow", "updatedInput": {}}}})})
        res = k2.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result")
        texts = [c["text"] for f in k2.outs() if f["data"].get("type") == "assistant" for c in f["data"]["message"]["content"]]
        self.assertIn("permission answered", texts, "the late answer reached the CLI and the turn went on")
        # a second answer for the same id is a late duplicate the host drops
        k2.send({"t": "in", "data": json.dumps({"type": "control_response", "response": {"subtype": "success", "request_id": rid, "response": {}}})})
        k2.send({"t": "ping"}); k2.recv_until(lambda f: f.get("t") == "pong")
        self.assertIn("late-answer-dropped", [r["kind"] for r in self._hostlog()])
        k2.close()

    def test_a_parked_hook_is_answered_by_the_host_at_the_deadline_and_said_loudly(self):
        host, sock, spec = self._start(hook_self_answer_s=1)
        k, _ = self._attach(sock)
        k.send({"t": "in", "data": json.dumps({"type": "control_request", "request_id": "req_0_bbbb",
                                                 "request": {"subtype": "initialize", "hooks": {"Stop": [{"matcher": None, "hookCallbackIds": ["hook_3"], "timeout": 540}]}}})})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "control_response")
        k.send({"t": "in", "data": self._user("go hook=Stop after=0.6 sleep=0.1")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "assistant")
        k.send({"t": "detach"}); k.close()
        deadline = time.time() + 10
        while time.time() < deadline and not any(r["kind"] == "hook-self-answered" for r in self._hostlog()):   # loop-ok
            time.sleep(0.1)
        rows = [r for r in self._hostlog() if r["kind"] == "hook-self-answered"]
        self.assertEqual(len(rows), 1, "the host answered the parked hook itself once")
        self.assertEqual((rows[0]["event"], rows[0]["callbackId"]), ("Stop", "hook_3"))
        self.assertGreaterEqual(rows[0]["parkedS"], 1.0)
        k2, hello = self._attach(sock)
        self.assertEqual(hello["parked"], [], "nothing left parked")
        # …and the attaching kernel is TOLD (the review of #230): no kernel ran that Stop hook, so no kernel stamped the turn
        # end, and the kernel counts it from this report into its restart's summary, with the moment the hook began waiting
        (told,) = hello["selfAnswered"]
        self.assertEqual((told["event"], told["rid"]), ("Stop", rows[0]["requestId"]))
        self.assertLessEqual(told["t"], rows[0]["t"] - 1.0, "when the turn ended, not when the host answered for it")
        k2.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result")
        texts = [c["text"] for f in k2.outs() if f["data"].get("type") == "assistant" for c in f["data"]["message"]["content"]]
        self.assertIn("hook answered", texts, "the CLI took the neutral answer and went on")
        k2.close()
        k3, again = self._attach(sock)
        self.assertEqual(again["selfAnswered"], hello["selfAnswered"], "every hello repeats it: a kernel stamps it once")
        k3.close()

    def test_a_cancel_from_the_cli_drops_the_parked_request(self):
        host, sock, spec = self._start()
        k, _ = self._attach(sock)
        k.send({"t": "in", "data": self._user("go ask=permission after=0.6 cancel-after=0.5 sleep=0.1")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "assistant")
        k.send({"t": "detach"}); k.close()
        deadline = time.time() + 10
        while time.time() < deadline and not any(r["kind"] == "request-cancelled" for r in self._hostlog()):   # loop-ok
            time.sleep(0.1)
        self.assertIn("request-cancelled", [r["kind"] for r in self._hostlog()])
        k2, hello = self._attach(sock)
        self.assertEqual(hello["parked"], [])
        k2.close()

    def test_end_closes_stdin_and_the_cli_exits_then_the_lease_goes(self):
        host, sock, spec = self._start()
        k, hello = self._attach(sock)
        k.send({"t": "in", "data": self._user("hi sleep=0.1")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result")
        k.send({"t": "end", "grace": 30})
        ex = k.recv_until(lambda f: f.get("t") == "exit")
        self.assertEqual((ex["cause"], ex["code"]), ("end", 0))
        host.wait(timeout=10)
        self.assertEqual(host.returncode, 0)
        self.assertIsNone(self._lease(), "the lease is removed when the host leaves")
        self.assertFalse(os.path.exists(sock), "the socket is removed")
        k.close()

    def test_end_with_a_short_grace_forces_a_cli_that_will_not_leave(self):
        host, sock, spec = self._start()
        k, hello = self._attach(sock)
        k.send({"t": "in", "data": self._user("slow sleep=30")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "assistant")
        k.send({"t": "end", "grace": 1})
        ex = k.recv_until(lambda f: f.get("t") == "exit", timeout=15)
        self.assertEqual(ex["cause"], "end-forced")
        self.assertIn("end-forced", [r["kind"] for r in self._hostlog()])
        host.wait(timeout=10)
        k.close()

    def test_a_restarts_term_then_end_ends_a_cli_that_outlives_eof_without_the_end_grace(self):
        # Restart session's teardown (SdkSession.relaunch_now, 2026-10-17): a CLI with a background agent running does
        # not exit on EOF, so the plain `end` left it up until the end grace (two minutes) ran out and SIGKILLed it.
        # The relaunch asks the host to signal TERM before its `end`; a turn that would hold the CLI thirty seconds past
        # the EOF stands in for the agent, and the CLI is gone in seconds with the long grace still standing.
        host, sock, spec = self._start()
        k, hello = self._attach(sock)
        k.send({"t": "in", "data": self._user("slow sleep=30")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "assistant")
        t0 = time.monotonic()
        k.send({"t": "signal", "sig": "TERM"})
        k.send({"t": "end", "grace": 120})
        ex = k.recv_until(lambda f: f.get("t") == "exit", timeout=15)
        self.assertLess(time.monotonic() - t0, 10, "ended by the TERM, not by the end grace")
        self.assertEqual(ex["cause"], "end", "the kernel's end, never end-forced")
        self.assertIn("signalled", [r["kind"] for r in self._hostlog()])
        host.wait(timeout=10)
        k.close()

    def test_signal_reaches_the_cli_and_a_second_kernel_is_told_busy(self):
        host, sock, spec = self._start()
        k, hello = self._attach(sock)
        k.send({"t": "in", "data": self._user("slow sleep=30")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "assistant")
        other = KernelSide(sock)
        other.send({"t": "attach", "kernel": {"pid": 9, "start": "1", "version": ""}, "ack": -1})
        self.assertEqual(other.recv_until(lambda f: f.get("t") == "busy")["kernel"]["pid"], 4242)
        other.close()
        k.send({"t": "signal", "sig": "INT"})
        res = k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result", timeout=10)
        self.assertEqual(res["data"]["result"], "interrupted")
        k.close()

    def test_an_unattached_idle_cli_is_ended_after_the_grace(self):
        host, sock, spec = self._start(unattached_grace_s=1)
        k, hello = self._attach(sock)
        k.send({"t": "in", "data": self._user("hi sleep=0.1")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result")
        k.send({"t": "detach"}); k.close()
        host.wait(timeout=15)
        kinds = [r["kind"] for r in self._hostlog()]
        self.assertIn("unattached-grace-expired", kinds)
        self.assertEqual(kinds[-1], "host-exited")
        self.assertIsNone(self._lease())

    def test_socket_loss_without_detach_is_a_kernel_death_the_host_survives(self):
        host, sock, spec = self._start()
        k, hello = self._attach(sock)
        k.send({"t": "in", "data": self._user("long sleep=2")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "assistant")
        k.close()                                   # no detach: the kernel died
        time.sleep(0.5)
        self.assertIsNone(host.poll())
        self.assertIn("kernel-lost", [r["kind"] for r in self._hostlog()])
        k2, hello = self._attach(sock)
        res = k2.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result", timeout=10)
        self.assertEqual(res["data"]["result"], "done")
        k2.close()

    def test_a_request_delivered_live_to_a_kernel_that_dies_is_still_open_and_re_sent_on_attach(self):
        # finding 4: the kernel RECEIVED the permission request (and acknowledged past it) but died before the
        # user answered; the next kernel must see the request again or the CLI hangs on it forever
        host, sock, spec = self._start()
        k, _ = self._attach(sock)
        k.send({"t": "in", "data": self._user("please ask=permission after=0.3 sleep=0.2")})
        req = k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "control_request")
        k.send({"t": "ack", "offset": req["offset"]}); k.send({"t": "ping"}); k.recv_until(lambda f: f.get("t") == "pong")
        k.close()                                       # the kernel dies with the request unanswered
        k2, hello = self._attach(sock, ack=req["offset"], pid=4343)
        self.assertEqual(hello["parked"], [req["data"]["request_id"]], "still open, named on attach")
        again = k2.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "control_request")
        self.assertEqual(again["offset"], req["offset"], "re-sent with its original offset although acknowledged")
        rid = req["data"]["request_id"]
        k2.send({"t": "in", "data": json.dumps({"type": "control_response", "response": {"subtype": "success", "request_id": rid,
                                                                                            "response": {"behavior": "allow", "updatedInput": {}}}})})
        k2.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result")
        texts = [c["text"] for f in k2.outs() if f["data"].get("type") == "assistant" for c in f["data"]["message"]["content"]]
        self.assertIn("permission answered", texts)
        k2.close()

    def test_a_journal_write_fault_is_a_fault_frame_not_the_clis_death(self):
        # finding 3: a failed journal write used to end the read loop and be reported as the CLI dying
        host, sock, spec = self._start(_test_journal_fault_at=1)
        k, _ = self._attach(sock)
        k.send({"t": "in", "data": self._user("hi sleep=0.2")})
        res = k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result")
        # the fault frame and its host.log row come from the journal writer, which may still be behind the result's frame:
        # wait for the frame itself (the row is written just before it), and read the journal at its landed records
        k.recv_until(lambda f: f.get("t") == "fault" and f.get("kind") == "journal-write-failed")
        faults = [f for f in k.frames if f.get("t") == "fault"]
        self.assertEqual([f["kind"] for f in faults], ["journal-write-failed"])
        self.assertIsNone(host.poll(), "the host and its CLI are still running")
        kinds = [r["kind"] for r in self._hostlog()]
        self.assertIn("journal-write-failed", kinds); self.assertNotIn("cli-exited", kinds)
        # live delivery was complete (the kernel got every record) even though offset 1 is missing from the journal
        self.assertEqual([f["offset"] for f in k.outs()], list(range(len(k.outs()))))
        offs = [o for o, _ in self._journal_landed(len(k.outs()) - 1)]      # every record but the failed one, which readers skip
        self.assertNotIn(1, offs, "the failed record is a gap the readers skip")
        self.assertEqual(offs, [o for o in range(len(k.outs())) if o != 1], "the numbering around the gap holds")
        k.send({"t": "end", "grace": 10})
        ex = k.recv_until(lambda f: f.get("t") == "exit")
        self.assertEqual(ex["cause"], "end")
        k.close()

    def test_a_slow_journal_writer_raises_the_reader_behind_fault_and_the_reader_keeps_reading(self):
        # finding 5: the check used to be dead (the write ran on the reader's path); with the writer on its own
        # task, a throttled writer lets the reader run ahead and the fault fires once
        host, sock, spec = self._start(_test_journal_delay_s=0.4, reader_behind_records=1)
        k, _ = self._attach(sock)
        k.send({"t": "in", "data": self._user("one sleep=0.1")})
        k.send({"t": "in", "data": self._user("two sleep=0.1")})
        fault = k.recv_until(lambda f: f.get("t") == "fault" and f.get("kind") == "reader-behind", timeout=15)
        self.assertTrue(fault)
        first = k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result", timeout=15)
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result" and f is not first, timeout=15)
        self.assertEqual(sum(1 for f in k.outs() if f["data"].get("type") == "result"), 2,
                         "both turns' results reached the kernel live while the writer lagged")
        self.assertEqual([r["kind"] for r in self._hostlog()].count("reader-behind"), 1)
        k.close()

    def test_a_second_end_with_a_shorter_grace_pulls_the_deadline_in(self):
        # finding 8
        host, sock, spec = self._start()
        k, _ = self._attach(sock)
        k.send({"t": "in", "data": self._user("slow sleep=30")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "assistant")
        k.send({"t": "end", "grace": 60})
        k.send({"t": "end", "grace": 1})
        t0 = time.time()
        ex = k.recv_until(lambda f: f.get("t") == "exit", timeout=15)
        self.assertEqual(ex["cause"], "end-forced")
        self.assertLess(time.time() - t0, 10, "the shorter grace won")
        self.assertIn("end-grace-shortened", [r["kind"] for r in self._hostlog()])
        k.close()

    def test_the_heartbeat_keeps_the_lease_valid_past_a_short_ttl(self):
        # finding 10: every other check happens within a beat of the write; this one waits past a TTL shorter
        # than the wait, so only real beats keep the lease valid
        host, sock, spec = self._start()
        with mock.patch.object(sb, "LEASE_TTL_S", 4.0):
            time.sleep(5.0)
            lease = self._lease()
            self.assertEqual(sb.lease_state(lease, time.time()), "valid", "beats kept it fresh: t=%r now=%r" % (lease.get("t"), time.time()))
        self.assertGreater(lease["t"], spec_t if (spec_t := 0) else 0)

    def test_a_double_journal_fault_never_breaks_a_later_attach(self):
        # finding b: an unrecorded gap used to leave the index short of the offsets; the next replay across it
        # raised inside the host's client loop and the kernel read a bare EOF
        host, sock, spec = self._start(_test_journal_fault_at=1, _test_journal_gap_fault=True)
        k, _ = self._attach(sock)
        k.send({"t": "in", "data": self._user("hi sleep=0.2")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result")
        k.send({"t": "detach"}); k.close()
        deadline = time.time() + 10
        while time.time() < deadline and not any(r["kind"] == "journal-gap-unrecorded" for r in self._hostlog()):   # loop-ok
            time.sleep(0.05)
        k2, hello = self._attach(sock, ack=-1, pid=4343)
        k2.send({"t": "ping"}); k2.recv_until(lambda f: f.get("t") == "pong")
        offs = [f["offset"] for f in k2.outs()]
        self.assertEqual(offs, [o for o in range(hello["journal"]["next"]) if o != 1], "everything but the hole replayed, no fault, no EOF")
        self.assertNotIn("client-loop-failed", [r["kind"] for r in self._hostlog()])
        self.assertIsNone(host.poll())
        k2.close()

    def test_an_attach_while_the_writer_lags_sends_the_unwritten_records_from_memory(self):
        # finding c: records read but not yet journaled were neither replayed nor backlogged. The shape that lost
        # them to a replay built from two snapshots (the journal as of the attach, then memory): more than two
        # hundred records landed when the kernel attaches, so the replay reaches its drain, a kernel not reading
        # yet and send buffers small enough (the seam) that the drain WAITS, and records the writer lands during
        # that wait, gone from memory before a second pass could read them. Only a replay that resolves each
        # offset at its own moment sends every record exactly once (the commit-8 review's item 9).
        turns = 160                                                       # 1 init + 160 (assistant, result) pairs
        total = 1 + 2 * turns
        host, sock, spec = self._start(_test_journal_delay_s=0.01, _test_socket_small_buffers=True)
        k, _ = self._attach(sock)
        for i in range(turns):
            k.send({"t": "in", "data": self._user("turn%d sleep=0" % i)})
        k.recv_until(lambda f: sum(1 for g in k.outs() if g["data"].get("type") == "result") == turns, timeout=60)
        k.send({"t": "detach"}); k.close()
        seg = Path(self.state) / "hosts" / SID / "journal-0.jsonl"
        landed = lambda: sum(1 for _ in open(seg, "rb")) if seg.exists() else 0
        deadline = time.time() + 30
        while time.time() < deadline and landed() < 210:                  # loop-ok: the event is the writer's 210th record on disk
            time.sleep(0.002)
        self.assertLess(landed(), total, "records are still unwritten when the second kernel attaches (else the shape is not exercised)")
        k2, hello = self._attach(sock, ack=-1, pid=4343)
        self.assertEqual(hello["journal"]["next"], total, "the hello counted every record read, landed or not")
        deadline = time.time() + 30
        while time.time() < deadline and landed() < total:                # loop-ok: the writer landing the last record, while the replay waits on us
            time.sleep(0.01)
        self.assertEqual(landed(), total)
        k2.recv_until(lambda f: sum(1 for g in k2.outs() if g["data"].get("type") == "result") == turns, timeout=60)
        k2.send({"t": "ping"}); k2.recv_until(lambda f: f.get("t") == "pong")
        offs = [f["offset"] for f in k2.outs()]
        self.assertEqual(offs, list(range(total)), "every record once, in order, whether from disk, memory or the backlog; host log: %r"
                         % [(r["kind"], r.get("at"), r.get("error")) for r in self._hostlog()][-8:])
        k2.close()

    def test_an_end_right_after_a_line_lets_the_line_reach_the_cli_first(self):
        # finding d: `end` used to close stdin ahead of lines still queued on the pump
        host, sock, spec = self._start()
        k, _ = self._attach(sock)
        # one socket write carrying both frames: the host reads them together and queues the line, then the end
        # sentinel, on the stdin pump; no sleep, no timing (the review's item 10)
        k.s.sendall(sh.encode_frame({"t": "in", "data": self._user("last words sleep=0.1")}) + sh.encode_frame({"t": "end", "grace": 20}))
        ex = k.recv_until(lambda f: f.get("t") == "exit", timeout=15)
        self.assertEqual(ex["cause"], "end")
        self.assertIn("last words", open(self.fake_log).read(), "the queued line reached the CLI before its stdin closed")
        self.assertEqual(sum(1 for f in k.outs() if f["data"].get("type") == "result"), 1, "and its turn ran to its result")
        k.close()

    def test_an_open_request_whose_journal_write_failed_is_still_re_sent_on_attach(self):
        # finding e: the re-send came from the journal, which skips a gap; it comes from the parked table now
        host, sock, spec = self._start(_test_journal_fault_at=2)      # 0 init, 1 assistant, 2 the permission request
        k, _ = self._attach(sock)
        k.send({"t": "in", "data": self._user("please ask=permission after=0.3 sleep=0.2")})
        req = k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "control_request")
        self.assertEqual(req["offset"], 2)
        k.send({"t": "ack", "offset": 1}); k.send({"t": "ping"}); k.recv_until(lambda f: f.get("t") == "pong")
        k.close()
        k2, hello = self._attach(sock, ack=1, pid=4343)
        self.assertEqual(hello["parked"], [req["data"]["request_id"]])
        again = k2.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "control_request")
        self.assertEqual(again["data"]["request_id"], req["data"]["request_id"], "re-sent from the table although its journal write failed")
        k2.close()

    def test_a_switch_teardown_ends_a_cli_its_end_left_running_with_sigterm_through_the_real_host(self):
        # 2026-11-25, the kernel's half (HostTransport.term_after_result) against this host, not the protocol stand-in: a
        # switch's teardown sends `end` with the 1200 s grace; the CLI runs one more turn, starts background work and does
        # not exit. The host must forward the kernel's `signal TERM` while ending, and the `end` with the kill bound that
        # follows must pull its deadline in; the CLI's own SIGTERM shutdown (143) then ends the wait, not the grace's SIGKILL
        host, sock, spec = self._start(env_extra={"FAKE_CLI_EOF_TURN": "1"})
        ht = sb._ht()

        async def go():
            t = ht.HostTransport(sock, kernel={"pid": 4242, "start": "1", "version": "abc12345"}, ack=-1, end_grace=1200.0)
            t.term_after_result = 0.5
            said = []
            t.on_post_end_term = said.append
            await t.connect()
            first = asyncio.ensure_future(t.read_messages().__anext__())
            await t.write(json.dumps({"type": "control_request", "request_id": "req_1_x", "request": {"subtype": "initialize"}}))
            await asyncio.wait_for(first, 10)           # the initialize answered: close() takes the `end` road
            t0 = time.time()
            await asyncio.wait_for(t.close(), 30)
            return time.time() - t0, t.exit_info, said

        took, exit_info, said = asyncio.run(go())
        self.assertLess(took, 15.0, "ended within the bound, never the 1200 s grace")
        self.assertEqual(((exit_info or {}).get("code"), (exit_info or {}).get("cause")), (143, "end"),
                         "the CLI's own SIGTERM shutdown, not the forced end's SIGKILL")
        self.assertEqual(said, [None])
        rows = [(r["kind"], r.get("graceS"), r.get("sig")) for r in self._hostlog()
                if r["kind"] in ("end-requested", "signalled", "end-grace-shortened", "end-forced")]
        self.assertEqual(rows, [("end-requested", 1200.0, None), ("signalled", None, "TERM"),
                                ("end-grace-shortened", sh.END_GRACE_KILL_S, None)], rows)

    @unittest.skipUnless(SDK_SITE, "the SDK venv is not on this machine; the pipe transport covered the host")
    def test_the_sdk_transport_drives_the_fake_cli_the_same_way(self):
        host, sock, spec = self._start(sdk=True)
        k, hello = self._attach(sock)
        k.send({"t": "in", "data": self._user("hi sleep=0.1")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result")
        spawned = [r for r in self._hostlog() if r["kind"] == "cli-spawned"]
        self.assertEqual(spawned[0]["transport"], "sdk", "the SDK's own SubprocessCLITransport spawned the CLI")
        k.send({"t": "end", "grace": 10})
        k.recv_until(lambda f: f.get("t") == "exit")
        k.close()


# A CLI that does what the test tells it, a line of Python at a time over a socket of its own: when to write, read or close.
TOLD_CLI = """#!%s
import json, os, socket, threading, time
got = []
def out(o): os.write(1, (json.dumps(o) + chr(10)).encode())
def read():
    b = b""
    while True:
        c = os.read(0, 65536)
        if not c: got.append("EOF"); return
        b += c
        while b.count(bytes([10])): l, b = b.split(bytes([10]), 1); got.append(len(l))
def reader(): threading.Thread(target=read, daemon=True).start()
s = socket.socket(socket.AF_UNIX); s.bind(os.environ["TOLD_SOCK"]); s.listen(5)
while True:
    c, _ = s.accept(); f = c.makefile("rw"); ret = None
    exec(json.loads(f.readline()), globals()); f.write(json.dumps(ret) + chr(10)); f.flush(); c.close()
""" % sys.executable


@unittest.skipUnless(RUST_HOST.exists(), "scripts/build-rust-ext.sh was not run")
class RustHostProcess(HostProcess):
    """Every test above over the Rust host (rust/crates/romp-host, 2026-12-24): the Python host starts the CLI and hands it over
    before the test begins, by the re-exec a newer kernel asks for. What a test then says is what both hosts promise."""

    def _started(self, sock):
        self._hand_to(sock, str(RUST_HOST))
        self._taken = True

    # ── what an independent review broke (2026-12-24), each with the CLI doing exactly what it takes ──
    def _ask_reexec(self, sock, program=None):
        k = KernelSide(sock)
        k.send({"t": "reexec", "python": program or str(RUST_HOST), "launcher": os.path.join(BIN, "romp-session-host"), "version": "x"})
        got = k.recv_until(lambda f: f.get("t") == "reexec")
        k.close()
        return got

    def test_a_gap_the_disk_would_not_record_holds_the_handover_until_it_does(self):
        """The record, its marker and gaps.json all refused (a full disk): only this process knows the numbering, so a host that
        took over then counted one short and ended, and the CLI with it."""
        host, sock, tell = self._told(_test_journal_fault_at=1, _test_journal_gap_fault=True)
        d = Path(self.state) / "hosts" / SID
        (d / "gaps.json.tmp").mkdir()                       # what refuses the write
        tell("[out({'type': 'x', 'n': n}) for n in range(3)]")
        self._until(lambda: len(list(sh.read_journal_dir(d))) == 2, "two of three records on disk")
        self.assertTrue(self._ask_reexec(sock)["ok"])
        self._until(lambda: "reexec-failed" in [r["kind"] for r in self._hostlog()], "the handover refused")
        self.assertIsNone(host.poll())
        (d / "gaps.json.tmp").rmdir()
        self._hand_to(sock, str(RUST_HOST))
        self.assertEqual(json.loads((d / "gaps.json").read_text()), [1])
        tell("out({'type': 'x', 'n': 3})")
        k, hello = self._attach(sock)
        k.recv_until(lambda f: f.get("t") == "out" and f["data"]["n"] == 3)
        self.assertEqual([(f["offset"], f["data"]["n"]) for f in k.outs()], [(0, 0), (2, 2), (3, 3)])
        k.close()

    def test_a_write_to_a_closed_cli_after_a_failed_exec_is_a_fault_not_the_hosts_end(self):
        host, sock, tell = self._told()
        k, _ = self._attach(sock)
        broken = os.path.join(self.state, "no-interpreter")
        Path(broken).write_text("#!/no/such/program\n"); os.chmod(broken, 0o755)
        self.assertTrue(self._ask_reexec(sock, broken)["ok"])
        self._until(lambda: "reexec-failed" in [r["kind"] for r in self._hostlog()], "the exec failed")
        k.close()                                             # told of the handover: it reconnects
        self._until(lambda: self._hostlog()[-1]["kind"] in ("kernel-lost", "reexec-failed"), "let go")
        tell("os.close(0)")
        k, _ = self._attach(sock)
        k.send({"t": "in", "data": self._user("hello")})
        self.assertEqual(k.recv_until(lambda f: f.get("t") == "fault")["text"], "BrokenPipeError")
        self.assertIsNone(host.poll())
        k.close()

    def _behind(self):
        """A handover waiting for an attached kernel that has 4 MB of records to read."""
        host, sock, tell = self._told()
        k, _ = self._attach(sock)
        tell("threading.Thread(target=lambda: [out({'type': 'x', 'n': n, 'p': 'y' * 1000}) for n in range(4000)]).start()")
        self._until(lambda: len(list(sh.read_journal_dir(Path(self.state) / "hosts" / SID))) == 4000, "all written")
        self.assertEqual(self._ask_reexec(sock)["when"], "now")
        return host, sock, tell, k

    def test_a_long_line_that_comes_while_a_handover_waits_reaches_the_cli_whole(self):
        host, sock, tell, k = self._behind()
        line = json.dumps({"type": "user", "message": {"role": "user", "content": [{"type": "image", "source": {"data": "A" * 300000}}]}})
        k.send({"t": "in", "data": line})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("n") == 3999)
        self.assertEqual(sum(r["kind"] == "reexeced" for r in self._hostlog()), 0, "not while half a line is written")
        tell("reader()")
        k.recv_until(lambda f: f.get("t") == "reexec-now")
        k.close()
        self._until(lambda: "reexeced" in [r["kind"] for r in self._hostlog()], "handed over")
        k, _ = self._attach(sock, ack=3999)
        k.send({"t": "in", "data": '{"type":"second"}'})
        self._until(lambda: len(tell("ret = got")) == 2, "both lines")
        self.assertEqual(tell("ret = got"), [len(line), len('{"type":"second"}')])
        k.close()

    def test_an_end_that_comes_while_a_handover_waits_is_seen_through_by_this_host(self):
        host, sock, tell, k = self._behind()
        k.send({"t": "end", "grace": 1})
        exit_ = k.recv_until(lambda f: f.get("t") == "exit")
        self.assertEqual((exit_["cause"], exit_["code"]), ("end-forced", -9), "the kernel stays and hears the exit")
        self.assertEqual([f["offset"] for f in k.outs()], list(range(4000)))
        kinds = [r["kind"] for r in self._hostlog()]
        self.assertIn("reexec-dropped", kinds); self.assertNotIn("reexec-failed", kinds)
        host.wait(timeout=10)
        k.close()

    def test_a_spec_that_names_the_rust_host_is_served_by_it_from_the_start(self):
        """STATE/rust-host on: the Python host spawns the CLI and is the Rust host before it serves, one pid throughout."""
        with mock.patch.object(type(self), "_started", lambda self, sock: self._wait_reexeced()):
            host, sock, spec = self._start(rust_host=str(RUST_HOST))
        lease = self._lease()
        self.assertEqual((lease["holder"]["impl"], lease["holder"]["pid"]), ("rust", host.pid))
        self.assertEqual(sb.lease_state(lease, time.time()), "valid")
        self.assertEqual([r["kind"] for r in self._hostlog()],
                         ["host-started", "cli-spawned", "reexec", "host-started", "socket-ready", "reexeced"], "nothing served before")
        k, hello = self._attach(sock)
        self.assertEqual((hello["host"]["impl"], hello["cli"]["pid"], hello["journal"]["next"]), ("rust", lease["pid"], 0))
        k.send({"t": "in", "data": self._user("hello sleep=0")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result", timeout=15)
        self.assertEqual([f["offset"] for f in k.outs()], list(range(len(k.outs()))))
        k.close()

    def _wait_reexeced(self):
        deadline = time.time() + 15
        while not any(r["kind"] == "reexeced" for r in self._hostlog()):   # loop-ok: a bounded wait on the taking over
            self.assertLess(time.time(), deadline, self._hostlog())
            time.sleep(0.01)

    def test_a_rust_host_that_cannot_run_leaves_the_python_host_serving(self):
        broken = os.path.join(self.state, "not-a-program")
        Path(broken).write_text("no\n"); os.chmod(broken, 0o755)
        with mock.patch.object(type(self), "_started", lambda self, sock: None):
            host, sock, spec = self._start(rust_host=broken)
        self.assertIn("rust-host-unused", [r["kind"] for r in self._hostlog()])
        k, hello = self._attach(sock)
        self.assertIsNone(hello["host"].get("impl"))
        k.send({"t": "in", "data": self._user("hello sleep=0")})
        k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result", timeout=15)
        k.close()

    def test_a_session_goes_to_rust_and_back_with_its_records_whole(self):
        """The setting on and off again under one running CLI: Python to Rust to Python to Rust, a turn on each, every record once."""
        host, sock, spec = self._start()
        cli = self._lease()["pid"]
        ack, seen = -1, []
        for n, program in enumerate((None, sys.executable, str(RUST_HOST))):
            if program:
                self._hand_to(sock, program)
            k, hello = self._attach(sock, ack=ack)
            self.assertEqual((hello["cli"]["pid"], hello["journal"]["next"], hello["inflight"]), (cli, len(seen), 0))
            text = "turn %d \u00e9 \U0001f600 sleep=0" % n
            k.send({"t": "in", "data": self._user(text)})
            k.recv_until(lambda f: f.get("t") == "out" and f["data"].get("type") == "result", timeout=15)
            seen += [f["data"] for f in k.outs()]
            ack = len(seen) - 1
            k.send({"t": "ack", "offset": ack})
            self._journal_landed(len(seen))
            k.send({"t": "detach"}); k.close()
        self.assertEqual([r for _, r in sh.read_journal_dir(Path(self.state) / "hosts" / SID)], seen)

    def _hostlog(self):
        """The log without the taking over's own rows, so a test counts the handovers it asked for."""
        rows, drop = super()._hostlog(), {"socket-ready", "reexec", "reexeced"} if getattr(self, "_taken", False) else set()
        out = []
        for r in rows:
            if r["kind"] in drop:
                drop.discard(r["kind"])
            else:
                out.append(r)
        return out

    def _hand_to(self, sock, program):
        n = len([r for r in self._hostlog() if r["kind"] == "reexeced"])
        k = KernelSide(sock)
        k.send({"t": "reexec", "python": program, "launcher": os.path.join(BIN, "romp-session-host"), "version": "abc12345"})
        self.assertTrue(k.recv_until(lambda f: f.get("t") == "reexec")["ok"])
        k.close()
        deadline = time.time() + 15
        while len([r for r in self._hostlog() if r["kind"] == "reexeced"]) <= n:   # loop-ok: a bounded wait on the taking over
            self.assertLess(time.time(), deadline, self._hostlog())
            time.sleep(0.01)
        self.assertEqual((self._lease()["holder"].get("impl") == "rust"), program == str(RUST_HOST))


class LiveJournalReads(unittest.TestCase):
    """The shape behind two of this module's CI flakes: a test read the host's journal at the instant a socket frame
    arrived. The host forwards each record to the kernel at once and journals it on its own writer task, so a frame says
    nothing about the disk (by design: the reader never waits for the disk, and an attach is served the unwritten records
    from memory). The 2026-09-16 fix moved the turn test onto `_journal_landed`; the re-exec test, added two days later,
    read the journal at the frame again and failed the same way on 2026-09-24 and 09-26. So inside HostProcess
    `read_journal_dir` runs on a live host's journal only inside `_journal_landed`, the wait on the writer's n-th record,
    except in the one test that reads at the frame on purpose, to show the disk trailing the socket."""

    AT_THE_FRAME_ON_PURPOSE = {"test_the_journal_lands_every_record_behind_the_socket_when_the_writer_lags"}

    def test_host_process_reads_a_live_journal_only_through_the_landed_wait(self):
        tree = ast.parse(Path(os.path.realpath(__file__)).read_text(encoding="utf-8"))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "HostProcess")
        readers = {fn.name for fn in cls.body if isinstance(fn, ast.FunctionDef) for node in ast.walk(fn)
                   if isinstance(node, ast.Call) and getattr(node.func, "attr", getattr(node.func, "id", None)) == "read_journal_dir"}
        self.assertIn("_journal_landed", readers, "the scan found the wait's own read (else it scanned nothing)")
        self.assertIn(next(iter(self.AT_THE_FRAME_ON_PURPOSE)), readers, "and the deliberate read at the frame")
        self.assertEqual(sorted(readers - {"_journal_landed"} - self.AT_THE_FRAME_ON_PURPOSE), [],
                         "these read a live host's journal directly, which races its writer: wait with _journal_landed(n)")


if __name__ == "__main__":
    unittest.main()

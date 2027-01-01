#!/usr/bin/env python3
"""Tests for build_timeline's token-usage split:
  _session_tokens  — per-session transcript token sums (the SESSIONS half), one row per API
                     response across the main transcript and its subagents' (_session_tok_rows)
  _judge_usage     — the judge PIPELINE rollup from judge-usage.jsonl (per-judge / per-tier)
Synthetic data only (placeholder usage numbers, a temp state dir)."""
import json
import os
import pathlib
import tempfile
import shutil
import sys
import time
import unittest
from datetime import datetime, timezone
from unittest import mock
from romp_load import load_source

BIN = os.path.join(os.path.dirname(__file__), "..", "bin")
# Hermetic state BEFORE the loads — they resolve their state root at import time, and only
# pytest runs conftest's floor (a bare unittest or script run otherwise writes REAL state).
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()
os.environ.pop("ROMP_STATE_DIR", None)  # a live kernel's export outranks the XDG floor
jd = load_source("romp_judge", os.path.join(BIN, "romp-judge"))
km = load_source("romp_kernel", os.path.join(BIN, "romp-kernel"))
cx = load_source("romp_codex_events_tokens", os.path.join(os.path.dirname(__file__), "..", "kernel", "codex_events.py"))

NOW = 1781100000


def iso(epoch):
    return datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _asst(usage, ts=None, model=None, mid=None):
    msg = {"role": "assistant", "content": [], "usage": usage}
    if model is not None:
        msg["model"] = model
    if mid is not None:
        msg["id"] = mid
    o = {"type": "assistant", "message": msg}
    if ts is not None:
        o["timestamp"] = ts
    return json.dumps(o)


class SessionTokens(unittest.TestCase):
    def test_sums_windowed_usage_across_assistant_messages(self):
        t0 = NOW - 3600
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
            f.write(_asst({"input_tokens": 10, "output_tokens": 5,
                           "cache_creation_input_tokens": 100, "cache_read_input_tokens": 200}, iso(NOW - 100)) + "\n")
            f.write(json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n")  # ignored
            f.write(_asst({"input_tokens": 3, "output_tokens": 7, "cache_read_input_tokens": 50}, iso(NOW - 50)) + "\n")  # missing cache_w
            f.write(_asst({"input_tokens": 999, "output_tokens": 999}, iso(NOW - 99999)) + "\n")  # OUTSIDE the window → dropped
            path = f.name
        try:
            self.assertEqual(km._session_tokens(path, t0),
                             {"in": 13, "out": 12, "cache_w": 100, "cache_r": 250})
        finally:
            os.unlink(path)

    def test_missing_file_returns_zeros(self):
        self.assertEqual(km._session_tokens("/no/such/transcript.jsonl", NOW - 3600),
                         {"in": 0, "out": 0, "cache_w": 0, "cache_r": 0})

    def test_records_sharing_a_message_id_count_once(self):
        """The CLI writes a multi-block response as several assistant records sharing one message.id;
        summing records counted each response 2.3-3.0x. In a MAIN transcript the records repeat one usage
        block (2,515 groups measured, none differing); subagent transcripts differ — see the next test.
        One row per id, the largest output count kept; an id-less record stands alone."""
        u = {"input_tokens": 10, "output_tokens": 5, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 200}
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.jsonl")
            with open(p, "w") as f:
                for _ in range(3):
                    f.write(_asst(u, iso(NOW - 100), mid="msg_aaaa") + "\n")         # a 3-block response
                f.write(_asst({"input_tokens": 1, "output_tokens": 1}, iso(NOW - 90)) + "\n")   # no id
                f.write(_asst({"input_tokens": 1, "output_tokens": 1}, iso(NOW - 80)) + "\n")   # no id
                f.write(_asst({"input_tokens": 7, "output_tokens": 2}, iso(NOW - 70), mid="msg_bbbb") + "\n")
                # a split response whose LAST record carries a larger output count (a final tally): the
                # larger figure is the one kept, never both
                f.write(_asst({"input_tokens": 4, "output_tokens": 1}, iso(NOW - 60), mid="msg_cccc") + "\n")
                f.write(_asst({"input_tokens": 4, "output_tokens": 9}, iso(NOW - 59), mid="msg_cccc") + "\n")
            self.assertEqual(km._session_tokens(p, NOW - 3600),
                             {"in": 10 + 2 + 7 + 4, "out": 5 + 2 + 2 + 9, "cache_w": 100, "cache_r": 200})

    def test_subagent_same_id_records_keep_the_final_tally_whatever_their_order(self):
        """A SUBAGENT transcript's same-id records DIFFER: every record but the last carries the
        stream-start snapshot (a few output tokens) and the last the final tally — measured on one
        installation's subagent files, about nine in ten multi-record groups (88% and 94% on two
        samples), the last record the maximum in every one. The fold keeps the LARGEST output count, in either order, so a first-record fold (about
        a tenth of the subagents' output) or a last-record fold cannot quietly replace it."""
        first = {"input_tokens": 4000, "output_tokens": 3, "cache_read_input_tokens": 50000}    # stream start
        last = {"input_tokens": 4000, "output_tokens": 1950, "cache_read_input_tokens": 50000}  # final tally
        with tempfile.TemporaryDirectory() as d:
            for name, order in (("a.jsonl", (first, first, last)), ("b.jsonl", (last, first, first))):
                pth = os.path.join(d, name)
                with open(pth, "w") as f:
                    for k, u in enumerate(order):
                        f.write(_asst(u, iso(NOW - 100 + k), mid="msg_sub") + "\n")
                self.assertEqual(km._session_tokens(pth, NOW - 3600),
                                 {"in": 4000, "out": 1950, "cache_w": 0, "cache_r": 50000},
                                 name + ": one row, the final tally's output count")

    def test_subagent_transcripts_beside_the_main_one_count_and_refresh_the_cache(self):
        """`<sid>/subagents/agent-<id>.jsonl` holds each spawned agent's conversation; its tokens are the
        session's spend too. Each contributing file caches on its own stamp, so a subagent landing
        later refreshes the sum while the main file rests."""
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "11111111-2222-3333-4444-555555555555.jsonl")
            with open(p, "w") as f:
                f.write(_asst({"input_tokens": 10, "output_tokens": 5}, iso(NOW - 100), mid="m1") + "\n")
            sub = pathlib.Path(d) / "11111111-2222-3333-4444-555555555555" / "subagents"
            sub.mkdir(parents=True)
            (sub / "agent-a1.jsonl").write_text(
                _asst({"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 1000},
                      iso(NOW - 90), mid="m2") + "\n"
                + _asst({"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 1000},
                        iso(NOW - 89), mid="m2") + "\n"                       # a split block, deduped too
                + _asst({"input_tokens": 999, "output_tokens": 999}, iso(NOW - 99999), mid="m3") + "\n")  # out of window
            (sub / "notes.txt").write_text("not a transcript\n")
            # a Workflow agent's transcript one level down (Claude Code 2.1.261 writes
            # subagents/workflows/wf_<id>/agent-<id>.jsonl): the walk is recursive, so it counts too
            wf = sub / "workflows" / "wf_1111-2222"
            wf.mkdir(parents=True)
            (wf / "agent-c3.jsonl").write_text(_asst({"input_tokens": 1000, "output_tokens": 500}, iso(NOW - 80), mid="m5") + "\n")
            # …but the walk never leaves the session's own tree: a symlinked directory is not followed
            other = pathlib.Path(d) / "elsewhere"
            other.mkdir()
            (other / "agent-zz.jsonl").write_text(_asst({"input_tokens": 7777, "output_tokens": 7777}, iso(NOW - 70), mid="m6") + "\n")
            os.symlink(other, sub / "linked")
            # …nor is a symlinked FILE: os.walk lists one like any other file (only DIRECTORY links go
            # unfollowed), so a reader that trusted the listing would open it wherever it points
            os.symlink(other / "agent-zz.jsonl", sub / "agent-link.jsonl")
            self.assertEqual(km._session_tokens(p, NOW - 3600), {"in": 1110, "out": 555, "cache_w": 0, "cache_r": 1000})
            # a second subagent lands; the main transcript's mtime has not moved
            mt = os.path.getmtime(p)
            (sub / "agent-b2.jsonl").write_text(_asst({"input_tokens": 1, "output_tokens": 1}, iso(NOW - 10), mid="m4") + "\n")
            os.utime(p, (mt, mt))
            self.assertEqual(km._session_tokens(p, NOW - 3600)["in"], 1111, "the new subagent file refreshes the rows")
            # a NESTED file growing refreshes them too (its mtime is in the fingerprint like any other)
            with (wf / "agent-c3.jsonl").open("a") as f:
                f.write(_asst({"input_tokens": 1, "output_tokens": 1}, iso(NOW - 5), mid="m7") + "\n")
            os.utime(p, (mt, mt))
            self.assertEqual(km._session_tokens(p, NOW - 3600)["in"], 1112, "a nested file's growth refreshes the rows")
            self.assertEqual(km._subagent_transcripts(p),
                             [str(sub / "agent-a1.jsonl"), str(sub / "agent-b2.jsonl"), str(wf / "agent-c3.jsonl")],
                             "sorted, nested files included, the symlinked directory not walked, the symlinked file skipped")
            self.assertEqual(km._subagent_transcripts(os.path.join(d, "no-such.jsonl")), [])
            self.assertEqual(km._subagent_transcripts(os.path.join(d, "x.txt")), [])

    def test_each_transcript_caches_on_its_own_stamp_so_one_file_moving_parses_only_itself(self):
        """The row cache is per FILE (path -> (stamp, rows)), not per session: a subagent file landing or
        growing parses that file alone while the main transcript's rows stay cached, and the main file
        moving leaves every subagent's rows in place. A per-session fingerprint re-parsed the whole tree
        (main transcript plus every subagent file) whenever any one of them moved — on a live session
        with Workflow agents running, that is every build, on the GIL, in the /analytics handler."""
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "11111111-2222-3333-4444-555555555555.jsonl")
            with open(p, "w") as f:
                f.write(_asst({"input_tokens": 10, "output_tokens": 5}, iso(NOW - 100), mid="m1") + "\n")
            sub = pathlib.Path(d) / "11111111-2222-3333-4444-555555555555" / "subagents"
            sub.mkdir(parents=True)
            a1 = sub / "agent-a1.jsonl"
            a1.write_text(_asst({"input_tokens": 100, "output_tokens": 50}, iso(NOW - 90), mid="m2") + "\n")
            self.assertEqual(km._session_tokens(p, NOW - 3600)["in"], 110)
            main_rows, a1_rows = km._session_tok_cache[p][1], km._session_tok_cache[str(a1)][1]
            self.assertEqual([r[1] for r in main_rows], [10], "the main transcript's own rows, cached under its path")
            self.assertEqual([r[1] for r in a1_rows], [100], "the subagent's own rows, cached under its path")
            # a second subagent lands: it parses, the two cached files do not
            mt = os.path.getmtime(p)
            (sub / "agent-b2.jsonl").write_text(_asst({"input_tokens": 1, "output_tokens": 1}, iso(NOW - 10), mid="m4") + "\n")
            os.utime(p, (mt, mt))
            self.assertEqual(km._session_tokens(p, NOW - 3600)["in"], 111)
            self.assertIs(km._session_tok_cache[p][1], main_rows, "the main transcript was not re-parsed")
            self.assertIs(km._session_tok_cache[str(a1)][1], a1_rows, "the untouched subagent was not re-parsed")
            # the main transcript grows: it parses, the subagents' rows stay
            with open(p, "a") as f:
                f.write(_asst({"input_tokens": 1000, "output_tokens": 1}, iso(NOW - 5), mid="m8") + "\n")
            os.utime(p, (mt + 5, mt + 5))
            self.assertEqual(km._session_tokens(p, NOW - 3600)["in"], 1111)
            self.assertIsNot(km._session_tok_cache[p][1], main_rows, "the grown main transcript was re-parsed")
            self.assertIs(km._session_tok_cache[str(a1)][1], a1_rows, "…and the subagent's rows were not")
            # a same-mtime rewrite that changes the size still refreshes (the stamp is mtime AND size)
            b2_rows = km._session_tok_cache[str(sub / "agent-b2.jsonl")][1]
            bmt = os.path.getmtime(sub / "agent-b2.jsonl")
            with (sub / "agent-b2.jsonl").open("a") as f:
                f.write(_asst({"input_tokens": 1, "output_tokens": 1}, iso(NOW - 4), mid="m9") + "\n")
            os.utime(sub / "agent-b2.jsonl", (bmt, bmt))
            self.assertEqual(km._session_tokens(p, NOW - 3600)["in"], 1112)
            self.assertIsNot(km._session_tok_cache[str(sub / "agent-b2.jsonl")][1], b2_rows)

    def test_a_symlinked_subagents_directory_is_not_walked_either(self):
        """os.walk follows its TOP argument even when it is a symlink (followlinks governs the descent, not
        the root), so `<sid>/subagents` itself pointing elsewhere would read another tree wholesale."""
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "11111111-2222-3333-4444-555555555555.jsonl")
            with open(p, "w") as f:
                f.write(_asst({"input_tokens": 10, "output_tokens": 5}, iso(NOW - 100), mid="m1") + "\n")
            other = pathlib.Path(d) / "elsewhere"
            other.mkdir()
            (other / "agent-zz.jsonl").write_text(_asst({"input_tokens": 7777, "output_tokens": 7777}, iso(NOW - 70), mid="m6") + "\n")
            sid_dir = pathlib.Path(d) / "11111111-2222-3333-4444-555555555555"
            sid_dir.mkdir()
            os.symlink(other, sid_dir / "subagents")
            self.assertEqual(km._subagent_transcripts(p), [])
            self.assertEqual(km._session_tokens(p, NOW - 3600), {"in": 10, "out": 5, "cache_w": 0, "cache_r": 0})


class CodexEndRecordTokens(unittest.TestCase):
    """A Codex turn that completes with nothing held (here its last item is a command) now writes an empty end record
    that carries the turn's usage (2026-09-23, the post-merge review of the restart-cut fix); before it, that usage
    was dropped. The transcript's two token readers, the analytics sum (_session_tokens) and the spend guard's window
    rows (_spend_file_rows), must count it ONCE: Codex records carry no message id, so each record counts on its own,
    and a turn has at most one usage-bearing record: a completed turn's final reply or its end record (interrupted,
    failed and abandoned turns carry none). A completion delivered twice writes nothing the second time. The
    transcript is written by the real normalizer. Red on stock: the command-last turn's usage was missing from both
    readers."""

    TID = "01911111-2222-7333-8444-555555555555"

    def _frame(self, turn, inp, out, cached):
        return ("thread/tokenUsage/updated",
                {"threadId": self.TID, "turnId": turn,
                 "tokenUsage": {"last": {"inputTokens": inp, "outputTokens": out, "cachedInputTokens": cached,
                                         "reasoningOutputTokens": 0, "totalTokens": inp + out},
                                "modelContextWindow": 272000}})

    def test_each_turns_usage_counts_once_whether_it_ends_on_a_reply_or_on_a_command(self):
        n = cx.ThreadNormalizer(self.TID, cwd="/TESTDIR", model="gpt-5-test", clock=lambda: NOW)
        ms = NOW * 1000

        def item(turn, t, it, done=True):
            return ("item/completed" if done else "item/started",
                    {"threadId": self.TID, "turnId": turn, ("completedAtMs" if done else "startedAtMs"): t,
                     "item": it})
        cmd = {"type": "commandExecution", "id": "c1", "command": "make test"}
        done = {"id": "t1", "items": [], "status": "completed"}
        events = [("turn/started", {"threadId": self.TID, "turn": {"id": "t1", "items": []}}),
                  item("t1", ms - 120000, {"type": "userMessage", "id": "u1",
                                           "content": [{"type": "text", "text": "run the tests"}]}),
                  item("t1", ms - 119000, cmd, done=False),
                  item("t1", ms - 118000, dict(cmd, aggregatedOutput="ok", exitCode=0, status="completed")),
                  self._frame("t1", 1000, 50, 800),
                  ("turn/completed", {"threadId": self.TID, "turn": done}),
                  ("turn/completed", {"threadId": self.TID, "turn": done}),       # delivered twice
                  ("turn/started", {"threadId": self.TID, "turn": {"id": "t2", "items": []}}),
                  item("t2", ms + 1000, {"type": "userMessage", "id": "u2",
                                         "content": [{"type": "text", "text": "now lint"}]}),
                  item("t2", ms + 2000, {"type": "agentMessage", "id": "a2", "text": "Lint is clean."}),
                  self._frame("t2", 300, 20, 100),
                  ("turn/completed", {"threadId": self.TID, "turn": {"id": "t2", "items": [], "status": "completed"}})]
        recs = []
        for method, params in events:
            recs.extend(n.handle(method, params))
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "%s.jsonl" % self.TID)
            with open(p, "w") as f:
                f.write("".join(json.dumps(r) + "\n" for r in recs))
            self.assertEqual(km._session_tokens(p, NOW - 3600),
                             {"in": 400, "out": 70, "cache_w": 0, "cache_r": 900},
                             "both turns' usage, each once, and the cached part of Codex's input once (2026-12-28)")
            prices = {"gpt-5-test": {"in": 1e-6, "out": 1e-5, "cache_w": 0.0, "cache_r": 1e-7}}
            rows = km._spend_file_rows(p, NOW - 3600, prices, None)
            self.assertEqual(len(rows), 2, "one priced row per turn: %r" % rows)
            self.assertAlmostEqual(sum(c for _t, c in rows), 400 * 1e-6 + 70 * 1e-5 + 900 * 1e-7, places=12)


class SubagentDirectoryMemo(unittest.TestCase):
    """_subagent_transcripts memoises each directory's LISTING on the directory's own (mtime_ns, ino).
    Before it, every call read every directory of a session's subagents tree, and the analytics build
    calls it once per session discovered in its window, live or not, on the HTTP handler thread: five
    live sessions held 3,577 agent transcripts under 1,292 directories (one of them 326 past
    workflows' directories), every one read per pass. A directory's mtime moves when an entry is
    added, removed or renamed, not when a file under it grows, so the memo may skip only the LISTING,
    never the per-file stat (_transcript_tok_rows') that sees a subagent transcript grow. A directory
    changed within the last two seconds is listed but not served (git's racy-stamp rule: the
    filesystem's clock is coarser than the wall clock, and an entry landing in the listing's tick would
    carry the memoised stamp), so the tree here is SETTLED in setUp, every directory stamped a minute
    ago the way a session's past workflows' directories are, and a stamp a test moves goes to a later
    value that is still settled (_bump). Synthetic tree: a main transcript, one Task agent at the top
    of subagents/, two Workflow agents one level down each."""
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        d = self.td.name
        self.p = os.path.join(d, "11111111-2222-3333-4444-555555555555.jsonl")
        with open(self.p, "w") as f:
            f.write(_asst({"input_tokens": 10, "output_tokens": 5}, iso(NOW - 100), mid="m1") + "\n")
        self.sub = pathlib.Path(d) / "11111111-2222-3333-4444-555555555555" / "subagents"
        self.wfs = self.sub / "workflows"
        self.wf1, self.wf2 = self.wfs / "wf_1111-2222", self.wfs / "wf_3333-4444"
        self.wf1.mkdir(parents=True); self.wf2.mkdir()
        self.a1, self.c3, self.d4 = self.sub / "agent-a1.jsonl", self.wf1 / "agent-c3.jsonl", self.wf2 / "agent-d4.jsonl"
        self.a1.write_text(_asst({"input_tokens": 100, "output_tokens": 50}, iso(NOW - 90), mid="m2") + "\n")
        self.c3.write_text(_asst({"input_tokens": 1000, "output_tokens": 500}, iso(NOW - 80), mid="m3") + "\n")
        self.d4.write_text(_asst({"input_tokens": 10000, "output_tokens": 5000}, iso(NOW - 70), mid="m4") + "\n")
        self.dirs = sorted(str(x) for x in (self.sub, self.wfs, self.wf1, self.wf2))
        self.old, self.tick = time.time_ns() - 60 * 10**9, 0   # a minute ago: past the racy window, so the memo serves it
        for x in self.dirs:
            self._bump(x)

    def tearDown(self):
        self.td.cleanup()

    def _counted(self, path=None):
        """_session_tokens over the window for the main transcript `path` (the tree's by default), with the
        directory listings (os.scandir) and the transcript stats (os.stat on a .jsonl) it made:
        (totals, [directories listed], [files statted])."""
        listed, statted = [], []
        real_scandir, real_stat = os.scandir, os.stat

        def scandir(path=".", *a, **kw):
            listed.append(str(path))
            return real_scandir(path, *a, **kw)

        def stat(path, *a, **kw):
            if str(path).endswith(".jsonl"):
                statted.append(str(path))
            return real_stat(path, *a, **kw)
        with mock.patch.object(os, "scandir", scandir), mock.patch.object(os, "stat", stat):
            return km._session_tokens(path or self.p, NOW - 3600), sorted(listed), sorted(statted)

    def _bump(self, d):
        """`d`'s mtime moved to a later nanosecond value that is still a minute old: the memo sees the change,
        and the directory is settled, so it serves the new listing from then on; never the clock's tick."""
        self.tick += 1
        st = os.lstat(d)
        os.utime(d, ns=(st.st_atime_ns, self.old + self.tick * 1_000_000))

    def test_a_second_call_with_nothing_changed_lists_no_directory_and_still_stats_every_file(self):
        tot, listed, statted = self._counted()
        self.assertEqual(tot["in"], 11110)
        self.assertEqual(listed, self.dirs, "the first call lists every directory of the tree once")
        self.assertEqual(statted, sorted([self.p, str(self.a1), str(self.c3), str(self.d4)]))
        tot, listed, statted = self._counted()
        self.assertEqual(tot["in"], 11110)
        self.assertEqual(listed, [], "nothing changed: no directory is read again")
        self.assertEqual(statted, sorted([self.p, str(self.a1), str(self.c3), str(self.d4)]),
                         "…while every transcript is still statted, the stamp that sees one grow")

    def test_a_file_added_to_one_directory_relists_that_directory_alone_and_its_rows_count(self):
        self._counted()
        (self.wf2 / "agent-e5.jsonl").write_text(_asst({"input_tokens": 1, "output_tokens": 1}, iso(NOW - 10), mid="m5") + "\n")
        self._bump(self.wf2)
        tot, listed, _ = self._counted()
        self.assertEqual(listed, [str(self.wf2)], "the directory whose stamp moved is listed again, and only it")
        self.assertEqual(tot["in"], 11111, "the new subagent's rows count")
        _, listed, _ = self._counted()
        self.assertEqual(listed, [], "and the new listing is the memo's now")

    def test_a_directory_changed_within_two_seconds_is_listed_again_until_it_settles_so_a_same_tick_entry_is_seen(self):
        """The filesystem's clock is coarser than the wall clock, so a directory's stamp cannot tell the listing
        from an entry that landed in the same tick after it; a stamp that fresh is not trusted (git's racy-stamp
        rule) and the directory is listed on every call until it has been quiet for two seconds."""
        self._counted()
        (self.wf2 / "agent-e5.jsonl").write_text(_asst({"input_tokens": 1, "output_tokens": 1}, iso(NOW - 10), mid="m5") + "\n")
        tot, listed, _ = self._counted()                      # the write stamped wf2 with the clock's now
        self.assertEqual((listed, tot["in"]), ([str(self.wf2)], 11111), "the changed directory is listed, and only it")
        self.assertIsNone(km._subagent_dir_memo[str(self.wf2)][0], "changed just now: kept for its names, its stamp not trusted")
        _, listed, _ = self._counted()
        self.assertEqual(listed, [str(self.wf2)], "…and listed again while it is that fresh")
        # an entry landing in the listing's own tick: written, then the directory's stamp put back where the listing saw it
        st = os.lstat(self.wf2)
        (self.wf2 / "agent-f6.jsonl").write_text(_asst({"input_tokens": 1, "output_tokens": 1}, iso(NOW - 9), mid="m6") + "\n")
        os.utime(self.wf2, ns=(st.st_atime_ns, st.st_mtime_ns))
        tot, listed, _ = self._counted()
        self.assertEqual((listed, tot["in"]), ([str(self.wf2)], 11112), "seen: the directory was not being served from the memo")
        self._bump(self.wf2)                                   # quiet for a minute now
        _, listed, _ = self._counted()
        self.assertEqual(listed, [str(self.wf2)], "settled: listed once more on the moved stamp…")
        self.assertIsInstance(km._subagent_dir_memo[str(self.wf2)][0], int)
        _, listed, _ = self._counted()
        self.assertEqual(listed, [], "…and served from the memo after")

    def test_rows_appended_to_a_subagent_file_surface_with_its_directory_untouched(self):
        self._counted()
        dst = os.lstat(self.wf1)
        with self.c3.open("a") as f:
            f.write(_asst({"input_tokens": 1, "output_tokens": 1}, iso(NOW - 5), mid="m6") + "\n")
        os.utime(self.wf1, ns=(dst.st_atime_ns, dst.st_mtime_ns))    # a grown file leaves its directory's mtime where it was
        tot, listed, statted = self._counted()
        self.assertEqual(listed, [], "no directory changed, none is read")
        self.assertIn(str(self.c3), statted)
        self.assertEqual(tot["in"], 11111, "the grown transcript's new row surfaces through its own stat")

    def test_a_removed_directory_drops_from_the_memo_and_a_removed_root_empties_it(self):
        self._counted()
        self.assertEqual(sorted(k for k in km._subagent_dir_memo if k.startswith(str(self.sub))), self.dirs)
        shutil.rmtree(self.wf2)
        self._bump(self.wfs)
        tot, listed, _ = self._counted()
        self.assertEqual(listed, [str(self.wfs)], "the parent that lost an entry is listed again, alone")
        self.assertEqual(tot["in"], 1110, "the removed workflow's rows are gone")
        self.assertNotIn(str(self.wf2), km._subagent_dir_memo, "a removed directory leaves the memo")
        self.assertIn(str(self.wf1), km._subagent_dir_memo)
        shutil.rmtree(self.sub)
        tot, listed, _ = self._counted()
        self.assertEqual((tot["in"], listed), (10, []), "no subagents tree: the main transcript alone, as before")
        self.assertEqual([k for k in km._subagent_dir_memo if k.startswith(str(self.sub))], [],
                         "a removed root takes every directory under it out of the memo")

    def test_a_session_without_a_subagents_tree_makes_no_pass_over_the_memo(self):
        """The analytics build reaches every session in its window, most with no subagents tree at all: a root
        that was never in the memo has nothing under it there either, so forgetting it costs no pass over the
        memo's keys (the memo's size, per such session, before). A root that WAS in it pays the one pass."""
        class Counting(dict):
            passes = 0

            def __iter__(self):
                self.passes += 1
                return super().__iter__()
        foreign = "/TESTHOST/other/22222222-2222-3333-4444-666666666666/subagents"
        memo = Counting({foreign: (1, 1, [], [])})               # another session's directory, in the memo already
        lone = os.path.join(self.td.name, "33333333-2222-3333-4444-777777777777.jsonl")
        with open(lone, "w") as f:
            f.write(_asst({"input_tokens": 3, "output_tokens": 1}, iso(NOW - 50), mid="m9") + "\n")
        with mock.patch.object(km, "_subagent_dir_memo", memo):
            self._counted()                                        # the settled tree, memoised
            self.assertEqual(sorted(k for k in memo if k != foreign), self.dirs)
            memo.passes = 0
            for _ in range(2):
                tot, listed, _ = self._counted(lone)
                self.assertEqual((tot["in"], listed), (3, []), "the main transcript alone, nothing listed")
            self.assertEqual(memo.passes, 0, "a root never memoised is forgotten without a pass over the memo")
            shutil.rmtree(self.sub)
            self._counted()
            self.assertEqual(memo.passes, 1, "a memoised root gone: the one pass that drops what was under it")
            self.assertEqual(list(memo), [foreign], "…and only that: the other session's entry stands")

    def test_a_symlink_in_a_memoised_directory_s_place_is_not_followed(self):
        self._counted()
        other = pathlib.Path(self.td.name) / "elsewhere"
        other.mkdir()
        (other / "agent-zz.jsonl").write_text(_asst({"input_tokens": 7777, "output_tokens": 7777}, iso(NOW - 60), mid="m7") + "\n")
        shutil.rmtree(self.wf2)
        os.symlink(other, self.wf2)
        self._bump(self.wfs)
        tot, _, _ = self._counted()
        self.assertEqual(tot["in"], 1110, "the symlinked directory is neither followed nor kept")
        self.assertNotIn(str(self.wf2), km._subagent_dir_memo)


class JudgeUsageIncrementalCache(unittest.TestCase):
    """_judge_usage_rows (2026-08-13): the append-only, never-rotated judge-usage.jsonl used to be
    re-read and re-parsed IN FULL by both the analytics modal and every timeline build (38.7 MB
    measured) — the term that froze the dashboard as the log grew. Rows now parse once, appends parse
    from the last byte offset, and the cache is keyed on the PATH too (a test repointing jd.STATE must
    never inherit another dir's offset — the overrides-sandbox lesson)."""
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.saved = jd.STATE
        jd.STATE = pathlib.Path(self.td.name)
        km._JUDGE_USAGE_CACHE.update(path=None, size=-1, mtime=0.0, rows=[])

    def tearDown(self):
        jd.STATE = self.saved
        km._JUDGE_USAGE_CACHE.update(path=None, size=-1, mtime=0.0, rows=[])
        self.td.cleanup()

    def _row(self, t, judge="captioner", **kw):
        return json.dumps({"t": t, "judge": judge, "tier": kw.get("tier", "index"),
                           "in": kw.get("i", 10), "out": kw.get("o", 5),
                           "cost": kw.get("cost", 0.01), "ms": 100})

    def test_the_rows_share_their_field_names(self):
        for t in (NOW - 1800, NOW - 600):
            with open(jd.STATE / "judge-usage.jsonl", "a") as fh:
                fh.write(self._row(t) + "\n")
            rows = km._judge_usage_rows()                # each its own read: a live log grows a row at a time
        self.assertTrue(all(a is b for a, b in zip(*rows)), "one string a name, not one a row (2026-12-31)")

    def test_appends_parse_incrementally_and_rollup_reads_the_cache(self):
        p = jd.STATE / "judge-usage.jsonl"
        p.write_text(self._row(NOW - 1800) + "\n")
        self.assertEqual(len(km._judge_usage_rows()), 1)
        u = km._judge_usage(NOW - 3600)
        self.assertEqual(u["total"]["calls"], 1)
        with p.open("a") as fh:                          # an append parses from the offset, not from zero
            fh.write(self._row(NOW - 600, judge="planner", tier="triage", i=70, o=30) + "\n")
        rows = km._judge_usage_rows()
        self.assertEqual(len(rows), 2)
        u = km._judge_usage(NOW - 3600)
        self.assertEqual(u["total"]["calls"], 2)
        self.assertEqual(u["byJudge"]["planner"]["in"], 70)

    def test_a_mid_append_partial_line_waits_for_its_newline(self):
        p = jd.STATE / "judge-usage.jsonl"
        p.write_text(self._row(NOW - 1800) + "\n")
        self.assertEqual(len(km._judge_usage_rows()), 1)
        with p.open("a") as fh:
            fh.write('{"t": ')                           # the writer is mid-append
        self.assertEqual(len(km._judge_usage_rows()), 1, "the fragment is left for the next read")
        with p.open("a") as fh:
            fh.write(str(NOW - 60) + ', "judge": "closer", "in": 1, "out": 1, "cost": 0, "ms": 1}\n')
        self.assertEqual(len(km._judge_usage_rows()), 2, "…and picked up whole once complete")

    def test_repointing_state_never_inherits_an_offset(self):
        (jd.STATE / "judge-usage.jsonl").write_text(self._row(NOW - 1800) + "\n")
        self.assertEqual(len(km._judge_usage_rows()), 1)
        td2 = tempfile.TemporaryDirectory()
        try:
            jd.STATE = pathlib.Path(td2.name)            # a different state dir (the sandbox trap)
            (jd.STATE / "judge-usage.jsonl").write_text(
                self._row(NOW - 300, judge="grouper") + "\n")
            rows = km._judge_usage_rows()
            self.assertEqual([r["judge"] for r in rows], ["grouper"], "fresh path → fresh parse")
        finally:
            jd.STATE = pathlib.Path(self.td.name)
            td2.cleanup()

    def test_truncation_resets_cleanly(self):
        p = jd.STATE / "judge-usage.jsonl"
        p.write_text(self._row(NOW - 1800) + "\n" + self._row(NOW - 900) + "\n")
        self.assertEqual(len(km._judge_usage_rows()), 2)
        p.write_text(self._row(NOW - 60) + "\n")         # rotated/truncated
        self.assertEqual(len(km._judge_usage_rows()), 1)


class JudgeUsageRollup(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.saved = jd.STATE
        jd.STATE = pathlib.Path(self.td.name)

    def tearDown(self):
        jd.STATE = self.saved
        self.td.cleanup()

    def _write(self, rows):
        (jd.STATE / "judge-usage.jsonl").write_text("\n".join(json.dumps(r) for r in rows) + "\n")

    def test_empty_when_no_log(self):
        r = km._judge_usage(NOW - 3600)
        self.assertEqual(r["total"]["calls"], 0)
        self.assertEqual(r["byJudge"], {})
        self.assertEqual(r["byTier"], {})

    def test_rolls_up_total_byjudge_bytier_and_windows(self):
        self._write([
            {"t": NOW - 100, "judge": "captioner", "tier": "index", "in": 10, "out": 5, "cost": 0.01, "ms": 800},
            {"t": NOW - 50, "judge": "captioner", "tier": "index", "in": 20, "out": 8, "cost": 0.02, "ms": 900},
            {"t": NOW - 30, "judge": "planner", "tier": "triage", "in": 100, "out": 40, "cost": 0.3, "ms": 2500},
            {"t": NOW - 99999, "judge": "planner", "tier": "triage", "in": 999, "out": 999, "cost": 9.9, "ms": 9999},
        ])
        r = km._judge_usage(NOW - 3600)
        self.assertEqual(r["total"]["calls"], 3, "the out-of-window row is dropped")
        self.assertEqual(r["total"]["in"], 130)
        self.assertEqual(r["total"]["out"], 53)
        self.assertAlmostEqual(r["total"]["cost"], 0.33)
        self.assertEqual(r["byJudge"]["captioner"]["calls"], 2)
        self.assertEqual(r["byJudge"]["captioner"]["in"], 30)
        self.assertEqual(r["byJudge"]["planner"]["in"], 100)
        self.assertEqual(r["byTier"]["index"]["calls"], 2)
        self.assertEqual(r["byTier"]["triage"]["in"], 100)

    def test_garbled_lines_are_skipped(self):
        (jd.STATE / "judge-usage.jsonl").write_text(
            '{"t":%d,"judge":"closer","tier":"triage","in":5,"out":2}\nnot json\n' % NOW)
        r = km._judge_usage(NOW - 3600)
        self.assertEqual(r["total"]["calls"], 1)
        self.assertEqual(r["byJudge"]["closer"]["out"], 2)


class AttachRunUsage(unittest.TestCase):
    """_attach_run_usage greedily matches each judging mark to the judge's nearest real call in
    judge-usage.jsonl (same fsid+judge), so a band block's tooltip can sum members' ms + tokens."""
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.saved = jd.STATE
        jd.STATE = pathlib.Path(self.td.name)

    def tearDown(self):
        jd.STATE = self.saved
        self.td.cleanup()

    def test_matches_marks_to_nearest_runs_same_session(self):
        (jd.STATE / "judge-usage.jsonl").write_text("\n".join(json.dumps(r) for r in [
            {"t": NOW - 95, "judge": "captioner", "fsid": "S1", "ms": 800, "in": 10, "out": 5},
            {"t": NOW - 45, "judge": "captioner", "fsid": "S1", "ms": 900, "in": 20, "out": 8},
            {"t": NOW - 40, "judge": "captioner", "fsid": "S2", "ms": 700, "in": 30, "out": 9},
        ]) + "\n")
        judging = [
            {"judge": "captioner", "sid": "S1", "t": NOW - 100, "kind": "segment", "text": "a"},
            {"judge": "captioner", "sid": "S1", "t": NOW - 50, "kind": "turn", "text": "b"},
            {"judge": "planner", "sid": "S1", "t": NOW - 50, "kind": "mint", "text": "c"},
        ]
        km._attach_run_usage(judging, NOW - 3600, {"S1", "S2"})
        self.assertEqual((judging[0]["ms"], judging[0]["in"], judging[0]["out"]), (800, 10, 5))
        self.assertEqual((judging[1]["ms"], judging[1]["in"], judging[1]["out"]), (900, 20, 8), "each run consumed once")
        self.assertEqual((judging[2]["ms"], judging[2]["in"], judging[2]["out"]), (0, 0, 0), "planner mark unmatched → zeros")

    def test_no_log_leaves_zeros(self):
        judging = [{"judge": "captioner", "sid": "S1", "t": NOW, "kind": "segment", "text": "x"}]
        km._attach_run_usage(judging, NOW - 3600, {"S1"})
        self.assertEqual((judging[0]["ms"], judging[0]["in"], judging[0]["out"]), (0, 0, 0))
        self.assertEqual((judging[0]["sent"], judging[0]["recv"]), (None, None), "no log → no API times")

    def test_attaches_literal_api_sent_recv_to_the_matched_mark(self):
        # The literal API call window (the user 2026-06-19): each judge-usage row carries `sent`/`recv`
        # floats (when the prompt went out / the response came back). _attach_run_usage copies them onto the
        # matched mark so the band's hover can show the judge's REAL run interval, distinct from the
        # work-time the mark sits at. An unmatched mark keeps None.
        (jd.STATE / "judge-usage.jsonl").write_text("\n".join(json.dumps(r) for r in [
            {"t": NOW - 44, "judge": "distiller", "fsid": "S1", "ms": 4200, "in": 50, "out": 12,
             "sent": NOW - 48.6, "recv": NOW - 44.4},
        ]) + "\n")
        judging = [{"judge": "distiller", "sid": "S1", "t": NOW - 46, "kind": "distill", "text": "k"},
                   {"judge": "distiller", "sid": "S1", "t": NOW - 900, "kind": "distill", "text": "old"}]
        km._attach_run_usage(judging, NOW - 3600, {"S1"})
        self.assertEqual((judging[0]["sent"], judging[0]["recv"]), (NOW - 48.6, NOW - 44.4),
                         "the matched mark carries the literal API send/response wall-clock")
        self.assertEqual(judging[0]["ms"], 4200)
        self.assertEqual((judging[1]["sent"], judging[1]["recv"]), (None, None), "far-off mark unmatched → None")


class TokenAnalytics(unittest.TestCase):
    """_token_analytics: ONE arbitrary window (the analytics modal's period picker) → the coding
    SESSIONS total vs the judge pipeline broken out per judge AND per tier. discover() supplies the
    session fleet; jd.STATE points at a temp judge-usage.jsonl."""
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.saved_state, self.saved_discover = jd.STATE, jd.discover
        self.saved_cfg = km.PRICE_CONFIG
        jd.STATE = pathlib.Path(self.td.name)
        km.PRICE_CONFIG = pathlib.Path(self.td.name) / "no-prices.json"   # nonexistent → defaults only
        km._ANALYTICS_MEMO.clear()                                       # the TTL memo must not leak across tests
        km._JUDGE_USAGE_CACHE.update(path=None, size=-1, mtime=0.0, rows=[])

    def tearDown(self):
        jd.STATE, jd.discover = self.saved_state, self.saved_discover
        km.PRICE_CONFIG = self.saved_cfg
        self.td.cleanup()

    def test_window_splits_sessions_vs_per_judge_and_tier(self):
        p1 = pathlib.Path(self.td.name) / "s1.jsonl"
        p1.write_text(_asst({"input_tokens": 100, "output_tokens": 20}, iso(NOW - 1800)) + "\n" +     # in window
                      _asst({"input_tokens": 999, "output_tokens": 999}, iso(NOW - 99999)) + "\n")     # outside → dropped
        p2 = pathlib.Path(self.td.name) / "s2.jsonl"
        p2.write_text(_asst({"input_tokens": 30, "output_tokens": 8}, iso(NOW - 600)) + "\n")
        jd.discover = lambda now, window=None, forks=True: [("fs1", p1, "a1", "s1"), ("fs2", p2, "a2", "s2")]
        (jd.STATE / "judge-usage.jsonl").write_text("\n".join(json.dumps(r) for r in [
            {"t": NOW - 900, "judge": "captioner", "tier": "index", "in": 10, "out": 4, "cost": 0.01, "ms": 50},
            {"t": NOW - 800, "judge": "archiver", "tier": "index", "in": 6, "out": 2, "cost": 0.01, "ms": 40},
            {"t": NOW - 700, "judge": "planner", "tier": "triage", "in": 70, "out": 30, "cost": 0.2, "ms": 300},
            {"t": NOW - 50000, "judge": "planner", "tier": "triage", "in": 999, "out": 999, "cost": 9, "ms": 9},  # >1h → dropped
        ]) + "\n")
        a = km._token_analytics(NOW, 3600)
        self.assertEqual(a["window"], 3600)
        self.assertEqual((a["sessions"]["in"], a["sessions"]["out"]), (130, 28), "both sessions summed, windowed")
        self.assertEqual(a["judges"]["total"]["in"], 86, "10+6+70; the >1h planner call dropped")
        self.assertEqual(set(a["judges"]["byJudge"]), {"captioner", "archiver", "planner"})
        self.assertEqual(a["judges"]["byJudge"]["planner"]["out"], 30)
        self.assertEqual(a["judges"]["byTier"]["index"]["in"], 16, "captioner+archiver share the index tier")
        self.assertEqual(a["judges"]["byTier"]["triage"]["in"], 70)

    def test_empty_fleet_and_no_log_is_zero_but_shaped(self):
        jd.discover = lambda now, window=None, forks=True: []
        a = km._token_analytics(NOW, 86400)
        self.assertEqual((a["sessions"]["in"], a["sessions"]["out"], a["sessions"]["cost"]), (0, 0, 0.0))
        self.assertEqual(a["judges"]["total"]["calls"], 0)
        self.assertEqual(a["judges"]["byJudge"], {})


class CostWeighting(unittest.TestCase):
    """The cost-weighted analytics: SESSIONS priced per call, tokens × _model_prices (Claude Code's own table <
    ~/.config override) with the CLI's arithmetic; JUDGES use claude's exact logged cost."""
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.saved_cfg = km.PRICE_CONFIG
        self.saved_state, self.saved_discover = jd.STATE, jd.discover
        km.PRICE_CONFIG = pathlib.Path(self.td.name) / "model-prices.json"
        jd.STATE = pathlib.Path(self.td.name)
        km._ANALYTICS_MEMO.clear()                        # the TTL memo must not leak across tests
        km._JUDGE_USAGE_CACHE.update(path=None, size=-1, mtime=0.0, rows=[])

    def tearDown(self):
        km.PRICE_CONFIG = self.saved_cfg
        jd.STATE, jd.discover = self.saved_state, self.saved_discover
        self.td.cleanup()

    def test_price_for_exact_then_family_then_none(self):
        prices = {"claude-opus-4-8": {"in": 1, "out": 2, "cache_w": 3, "cache_r": 4}}
        self.assertEqual(km._price_for("claude-opus-4-8", prices)["out"], 2, "exact id")
        self.assertEqual(km._price_for("claude-opus-4-8-20990101", prices)["out"], 2, "same-family fallback")
        self.assertIsNone(km._price_for("some-other-model", prices), "unknown family → uncounted")

    def test_fable_and_sonnet5_are_priced_not_uncounted(self):
        # Regression: both signed as None AND matched no family, so their tokens costed $0 silently. Sonnet 5 at the rate
        # Claude Code bills it (its catalog's tier_2_10), the figure the ledger it is read beside holds.
        prices = km._model_prices()
        for mid, rate in (("claude-fable-5", 50e-6), ("claude-sonnet-5", 10e-6)):
            row = km._price_for(mid, prices)
            self.assertIsNotNone(row, mid + " must be priced, not uncounted")
            self.assertEqual(row["out"], rate, mid + " output rate")
        self.assertEqual(km._price_for("claude-fable-5", prices)["in"], 10e-6, "fable input is 2x opus")
        self.assertEqual(km._price_for("claude-opus-4-8", prices)["in"], 5e-6, "opus rate unchanged")

    def test_fable_5_1_has_its_own_row_with_the_quarter_rate_cache_read(self):
        # Before the row existed the family fallback handed Fable 5.1 Fable 5's $1/Mtok cache read — 4x
        # its list rate (Claude Code 2.1.261's catalog: tier_10_50_cache_read_0_25).
        prices = km._model_prices()
        row = km._price_for("claude-fable-5-1", prices)
        self.assertEqual((row["in"], row["out"], row["cache_w"], row["cache_r"]), (10e-6, 50e-6, 12.5e-6, 0.25e-6))
        self.assertEqual(km._price_for("claude-fable-5", prices)["cache_r"], 1e-6, "Fable 5 keeps its own rate")
        self.assertEqual(km._price_sig("claude-fable-5-1"), ("fable", "5", "1"), "signs distinctly")
        self.assertEqual(km._price_for("claude-fable-5-1-20261201", prices)["cache_r"], 0.25e-6,
                         "…and a dated id of the same model lands on the fable-5-1 row by signature, not on the first fable row")

    def test_price_sig_signs_single_number_ids_and_ignores_date_suffixes(self):
        self.assertEqual(km._price_sig("claude-opus-4-8"), ("opus", "4", "8"), "X-Y pair still signs")
        self.assertEqual(km._price_sig("claude-haiku-4-5-20251001"), ("haiku", "4", "5"), "date after a minor")
        self.assertEqual(km._price_sig("claude-sonnet-5"), ("sonnet", "5", None), "single-number id")
        self.assertEqual(km._price_sig("claude-fable-5"), ("fable", "5", None), "fable family")
        self.assertEqual(km._price_sig("claude-sonnet-5-20260101"), ("sonnet", "5", None), "date is not a minor")
        self.assertIsNone(km._price_sig("gpt-4o"), "non-Anthropic id")

    def test_config_overrides_default_price(self):
        km.PRICE_CONFIG.write_text(json.dumps(
            {"claude-opus-4-8": {"in": 9e-6, "out": 40e-6, "cache_w": 1e-6, "cache_r": 1e-7}}))
        pr = km._model_prices()
        self.assertEqual(pr["claude-opus-4-8"]["in"], 9e-6, "config overrides the baked-in default")
        self.assertEqual(pr["claude-opus-4-8"]["cache_w_1h"], 10e-6, "…and only the keys it names")
        self.assertEqual(pr["claude-opus-4-8"]["fast"]["in"], 10e-6, "the fast rates stay the CLI's unless configured")
        self.assertEqual(pr["claude-sonnet-4-6"]["out"], 15e-6, "an unconfigured model keeps its default")

    def test_session_cost_prices_per_message_model_and_all_token_classes(self):
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False, dir=self.td.name) as f:
            f.write(_asst({"input_tokens": 1000, "output_tokens": 500,
                           "cache_creation_input_tokens": 2000, "cache_read_input_tokens": 40000},
                          iso(NOW - 100), model="claude-opus-4-8") + "\n")
            f.write(_asst({"input_tokens": 9, "output_tokens": 9}, iso(NOW - 99999),
                          model="claude-opus-4-8") + "\n")     # outside the window → not priced
            path = f.name
        prices = {"claude-opus-4-8": {"in": 5e-6, "out": 25e-6, "cache_w": 6.25e-6, "cache_r": 0.5e-6}}
        cost = km._session_cost(path, NOW - 3600, prices)
        expected = 1000 * 5e-6 + 500 * 25e-6 + 2000 * 6.25e-6 + 40000 * 0.5e-6   # cache reads count too
        self.assertAlmostEqual(cost, expected, places=9)

    def test_session_cost_prices_each_call_as_claude_code_does_fast_mode_and_hour_long_cache_writes_included(self):
        """The spend audit (2026-10-08): the table had no Opus 5.5 row (a family fallback priced it as Opus 4.8) and no
        fast tier. Two synthetic Opus 5.5 calls, one standard with an hour-long cache write and one fast, which Claude
        Code's arithmetic at its list rates bills at $2.086; the old table read them as $2.015, and as the same figure
        whatever their speed."""
        path = pathlib.Path(self.td.name) / "opus55.jsonl"
        path.write_text(
            _asst({"input_tokens": 2000, "output_tokens": 10000, "cache_creation_input_tokens": 50000,
                   "cache_read_input_tokens": 1000000, "speed": "standard",
                   "cache_creation": {"ephemeral_1h_input_tokens": 40000, "ephemeral_5m_input_tokens": 10000}},
                  iso(NOW - 300), model="claude-opus-5-5", mid="msg_std") + "\n"
            + _asst({"input_tokens": 1000, "output_tokens": 20000, "cache_creation_input_tokens": 30000,
                     "cache_read_input_tokens": 500000, "speed": "fast",
                     "cache_creation": {"ephemeral_1h_input_tokens": 0, "ephemeral_5m_input_tokens": 30000}},
                    iso(NOW - 200), model="claude-opus-5-5", mid="msg_fast") + "\n")
        # $ per million tokens: 4 input, 20 output, 5 (5-minute) and 8 (1-hour) cache write, 0.2 cache read; fast twice each
        cli = ((2000 * 4 + 10000 * 20 + 10000 * 5 + 40000 * 8 + 1000000 * 0.2)
               + (1000 * 8 + 20000 * 40 + 30000 * 10 + 500000 * 0.4)) / 1e6
        self.assertAlmostEqual(cli, 2.086, places=9)
        self.assertAlmostEqual(km._session_cost(str(path), NOW - 3600, km._model_prices()), 2.086, places=9)

    def test_the_kernel_prices_with_claude_codes_table_and_a_dated_id_finds_its_own_row(self):
        """One table (kernel/cli_prices.py), shared with the spend repair: the kernel's baked-in prices are it, so a model
        Claude Code prices is never a family guess here, and a dated id of any model in it lands on that model's row."""
        cp = sys.modules["romp_cli_prices"]
        self.assertEqual(km.DEFAULT_MODEL_PRICES, cp.price_rows())
        prices = km._model_prices()
        for mid in cp.CLI_PRICES:
            self.assertIs(km._price_for(mid + "-20991231", prices), prices[mid], mid)
        self.assertEqual(km._price_for("claude-opus-5-5", prices)["fast"]["out"], 40e-6)

    def test_a_model_the_table_lacks_is_guessed_from_its_family_and_said_once(self):
        """A family guess priced Opus 5.5 as Opus 4.8 with no word anywhere; a model id Claude Code's table lacks is still
        priced (the newest model of its family), and named in the kernel log once per kernel life."""
        import io
        prices = km._model_prices()
        km._PRICE_UNKNOWN_SAID.discard("claude-opus-9")
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            self.assertIs(km._price_for("claude-opus-9", prices), prices["claude-opus-5-6"])
            self.assertIs(km._price_for("claude-opus-9", prices), prices["claude-opus-5-6"])
            self.assertIs(km._price_for("claude-opus-5-5-20991231", prices), prices["claude-opus-5-5"])
            self.assertIsNone(km._price_for("<synthetic>", prices))
        said = err.getvalue().splitlines()
        self.assertEqual(len(said), 1, said)
        self.assertIn("'claude-opus-9' is not in Claude Code's price table", said[0])
        self.assertIn("priced as claude-opus-5-6", said[0])

    def test_an_unknown_version_of_a_known_model_is_a_family_guess_said_once_never_a_neighbours_row(self):
        """Review of #170: the table's id match took any known id plus a dash, so a Sonnet version the table lacked priced
        silently as claude-sonnet-5 and a Fable version the table lacked as Fable 5 (four times Fable 5.1's cache-read
        rate). Only a date may follow a known id; an unknown version is a family guess, said. (The example was
        claude-sonnet-5-5 until it got its own row, 2026-11-12, and 5-6 until 2027-01-01; the version after it stands in.)"""
        import io
        cp = sys.modules["romp_cli_prices"]
        for mid in ("claude-sonnet-5-7", "claude-fable-5-3", "claude-opus-5-7"):
            self.assertIsNone(cp.model_id(mid), mid)
        self.assertEqual(cp.model_id("claude-opus-5-5-20261001"), "claude-opus-5-5", "a dated id is the model")
        self.assertEqual(cp.model_id("claude-opus-5-5[1m]"), "claude-opus-5-5")
        self.assertEqual(cp.model_id("claude-sonnet-5-5"), "claude-sonnet-5-5", "its own row, not claude-sonnet-5's")
        prices = km._model_prices()
        km._PRICE_UNKNOWN_SAID.difference_update({"claude-sonnet-5-7", "claude-fable-5-3"})
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err):
            self.assertIs(km._price_for("claude-sonnet-5-7", prices), prices["claude-sonnet-5-6"], "the newest Sonnet, guessed")
            self.assertIs(km._price_for("claude-sonnet-5-7", prices), prices["claude-sonnet-5-6"])
            self.assertIs(km._price_for("claude-fable-5-3", prices), prices["claude-fable-5-2"], "the newest Fable, not Fable 5")
        said = err.getvalue().splitlines()
        self.assertEqual(len(said), 2, said)
        self.assertIn("'claude-sonnet-5-7' is not in Claude Code's price table", said[0])
        self.assertIn("'claude-fable-5-3' is not in Claude Code's price table", said[1])

    def test_opus_and_sonnet_5_6_are_priced_as_their_5_5_fast_opus_too(self):
        """Anthropic's pricing page, 2027-01-01: Opus 5.6 $4/$20, writes $5 and $8, cache read $0.20, fast $8/$40; Sonnet 5.6 $2/$10,
        writes $2.50 and $4, cache read $0.10, no fast mode."""
        cp = sys.modules["romp_cli_prices"]
        use = {"input_tokens": 1e6, "output_tokens": 1e6, "cache_read_input_tokens": 1e6}
        for mid, usd, fast in (("claude-opus-5-6", 24.2, 48.4), ("claude-sonnet-5-6", 12.1, 12.1)):
            self.assertEqual(cp.model_id(mid), mid)
            self.assertAlmostEqual(cp.call_cost(mid, use), usd)
            self.assertAlmostEqual(cp.call_cost(mid, dict(use, speed="fast")), fast)

    def test_sonnet_and_haiku_5_5_have_their_own_rows_and_haiku_its_long_prompt_tier(self):
        """Claude Code 2.1.322 resolves `sonnet` to claude-sonnet-5-5 and `haiku` to claude-haiku-5-5, and the table had
        neither: Sonnet 5.5 fell to Sonnet 5's row (cache reads twice their price) and Haiku 5.5 to Haiku 4.5's (about ten
        times too high). Anthropic's pricing page and 2.1.322's catalog: Sonnet 5.5 $2/$10, writes $2.50 and $4, cache
        read $0.10; Haiku 5.5 $0.10/$0.50, writes $0.125 and $0.20, cache read $0.01, and five times that for a call whose
        prompt (input, cache reads and cache writes) is over 100,000 tokens, output included, call by call. No fast rows."""
        import io
        cp = sys.modules["romp_cli_prices"]
        prices = km._model_prices()
        km._PRICE_UNKNOWN_SAID.difference_update({"claude-sonnet-5-5", "claude-haiku-5-5"})
        err = io.StringIO()
        keys = ("in", "out", "cache_w", "cache_w_1h", "cache_r")
        with mock.patch.object(sys, "stderr", err):
            for mid, rates in (("claude-sonnet-5-5", [2, 10, 2.5, 4, 0.1]), ("claude-haiku-5-5", [0.1, 0.5, 0.125, 0.2, 0.01])):
                row = km._price_for(mid, prices)
                self.assertIs(row, prices[mid], mid + " is priced from its own row, not a family guess")
                self.assertEqual([round(row[k] * 1e6, 6) for k in keys], rates, mid)
                self.assertNotIn("fast", row, mid + " has no fast rates")
                self.assertIs(km._price_for(mid + "-20991231", prices), row, "a dated id")
        self.assertEqual(err.getvalue(), "", "nothing to say about a model the table has")
        self.assertEqual([round(prices["claude-haiku-5-5"]["long"][k] * 1e6, 6) for k in keys], [0.5, 2.5, 0.625, 1, 0.05])
        self.assertNotIn("long", prices["claude-sonnet-5-5"], "Sonnet 5.5 bills every prompt length alike")
        # the tier, call by call: a prompt of exactly 100,000 tokens is standard, one more is long, for every category
        at = {"input_tokens": 40000, "cache_read_input_tokens": 50000, "cache_creation_input_tokens": 10000,
              "output_tokens": 2000}
        std = (40000 * 0.1 + 50000 * 0.01 + 10000 * 0.125 + 2000 * 0.5) / 1e6
        self.assertAlmostEqual(cp.call_cost("claude-haiku-5-5", at), std, places=12)
        over = dict(at, input_tokens=40001)
        self.assertAlmostEqual(cp.call_cost("claude-haiku-5-5", over), (40001 * 0.5 + 50000 * 0.05 + 10000 * 0.625 + 2000 * 2.5) / 1e6,
                               places=12, msg="over the line: the long rates, output included")
        self.assertAlmostEqual(cp.call_cost("claude-haiku-5-5", dict(over, inference_geo="us")),
                               1.1 * (40001 * 0.5 + 50000 * 0.05 + 10000 * 0.625 + 2000 * 2.5) / 1e6, places=12,
                               msg="US inference multiplies the long rates too")
        self.assertAlmostEqual(cp.call_cost("claude-haiku-5-5", dict(over, speed="fast")),
                               cp.call_cost("claude-haiku-5-5", over), places=12, msg="no fast rates: a fast call at its tier")
        big = {"input_tokens": 1e6, "output_tokens": 1e6}
        self.assertAlmostEqual(cp.call_cost("claude-sonnet-5-5", big), 12.0, msg="Sonnet 5.5: no long tier")
        # the session cost view prices each call on its own: two calls under the line stay standard though they sum over it
        path = pathlib.Path(self.td.name) / "haiku55.jsonl"
        path.write_text(_asst({"input_tokens": 60000, "output_tokens": 1000}, iso(NOW - 300), model="claude-haiku-5-5", mid="m1") + "\n"
                        + _asst({"input_tokens": 60000, "output_tokens": 1000}, iso(NOW - 200), model="claude-haiku-5-5", mid="m2") + "\n"
                        + _asst({"input_tokens": 150000, "output_tokens": 1000}, iso(NOW - 100), model="claude-haiku-5-5", mid="m3") + "\n")
        expect = (2 * (60000 * 0.1 + 1000 * 0.5) + (150000 * 0.5 + 1000 * 2.5)) / 1e6
        self.assertAlmostEqual(km._session_cost(str(path), NOW - 3600, km._model_prices()), expect, places=12)
        # the drift check's bounds over a turn's totals: the low figure every call standard, the high one every call long
        lo, hi = cp.cost_bounds("claude-haiku-5-5", 270000, 3000, 0, 0)
        self.assertAlmostEqual(lo, (270000 * 0.1 + 3000 * 0.5) / 1e6, places=12)
        self.assertAlmostEqual(hi, 1.1 * (270000 * 0.5 + 3000 * 2.5) / 1e6, places=12)
        self.assertTrue(lo <= expect <= hi, "what Claude Code bills those calls lies within the bounds")

    def test_fable_and_mythos_5_2_have_their_own_rows_standard_and_fast(self):
        """Fable 5.2 had no row (2026-11-12, the review of #453): the family guess read it at Fable 5.1's rates ($10/$50,
        cache read $0.25), which have no fast row, so standard Fable 5.2 read 1.25 times too high and fast Fable 5.2 at
        0.625 times, and the spend guard's ceiling let a fast session spend 1.6 times what it said. Anthropic's pricing
        page and Claude Code 2.1.322's catalog and cost code: $8/$40, writes $10 (5 m) and $16 (1 h), cache read $0.20;
        fast twice each. Mythos 5.2 the same. Priced from their own rows, nothing said."""
        import io
        prices = km._model_prices()
        km._PRICE_UNKNOWN_SAID.difference_update({"claude-fable-5-2", "claude-mythos-5-2"})
        err = io.StringIO()
        before = list(km._SDK_BOOT_PROBLEMS)
        with mock.patch.object(sys, "stderr", err):
            for mid in ("claude-fable-5-2", "claude-mythos-5-2"):
                row = km._price_for(mid, prices)
                self.assertIs(row, prices[mid], mid + " is priced from its own row, not a family guess")
                self.assertEqual([round(row[k] * 1e6, 6) for k in ("in", "out", "cache_w", "cache_w_1h", "cache_r")],
                                 [8, 40, 10, 16, 0.2], mid)
                self.assertEqual([round(row["fast"][k] * 1e6, 6) for k in ("in", "out", "cache_w", "cache_w_1h", "cache_r")],
                                 [16, 80, 20, 32, 0.4], mid + " fast")
                self.assertIs(km._price_for(mid + "[1m]", prices), row, "the 1M spelling")
        self.assertEqual(err.getvalue(), "", "nothing to say about a model the table has")
        self.assertEqual(km._SDK_BOOT_PROBLEMS, before, "…and nothing in the error center")
        # one call each way, at Claude Code's arithmetic: a million input tokens and a million cache reads
        cp = sys.modules["romp_cli_prices"]
        u = {"input_tokens": 1e6, "cache_read_input_tokens": 1e6}
        self.assertAlmostEqual(cp.call_cost("claude-fable-5-2", u), 8.2)
        self.assertAlmostEqual(cp.call_cost("claude-fable-5-2", dict(u, speed="fast")), 16.4)
        self.assertEqual(cp.cost_bounds("claude-fable-5-2", 0, 1e6, 0, 0), (40.0, 88.0),
                         "the drift check's reach: standard to fast with US inference")

    def test_a_family_guess_lands_in_the_error_center_saying_what_it_priced_it_as(self):
        """CLAUDE.md, fail loudly: the guess was said only on stderr, a kernel log nobody tails, so a model priced at its
        neighbour's rates looked right in the spend guard and the cost view. Now it is said in the error center too, once
        per model per kernel life, naming the row the guess used and its rates, and saying when that row has no fast
        rates (a fast call is then priced at the standard ones)."""
        import io
        prices = km._model_prices()
        km._PRICE_UNKNOWN_SAID.difference_update({"claude-fable-5-3", "claude-sonnet-9", "claude-house-ghost"})
        before = km._SDK_PROBLEM_SEQ[0]   # the ring keeps 20; its sequence counts past that
        with mock.patch.object(sys, "stderr", io.StringIO()):
            km._price_for("claude-fable-5-3", prices)
            km._price_for("claude-fable-5-3", prices)
            km._price_for("claude-sonnet-9", prices)
            self.assertIsNone(km._price_for("claude-house-ghost", prices))
        rows = [r["text"] for r in km._SDK_BOOT_PROBLEMS if r["seq"] > before]
        self.assertEqual(len(rows), 3, rows)
        self.assertIn("'claude-fable-5-3' is not in Claude Code's price table", rows[0])
        self.assertIn("priced as claude-fable-5-2 ($8/$40 per MTok in/out, fast $16/$80)", rows[0])
        self.assertIn("priced as claude-sonnet-5-6 ($2/$10 per MTok in/out, no fast rates, so a fast call is priced at the "
                      "standard rates)", rows[1])
        self.assertIn("'claude-house-ghost'", rows[2])
        self.assertIn("dearest row", rows[2])
        self.assertTrue(any("claude-fable-5-3" in r["text"] for r in km._sdk_problem_rows(limit=50)),
                        "the feed's bell reads it")

    def test_a_partial_config_row_fills_from_the_right_rates(self):
        """A partial `fast` override fills its missing keys from Claude Code's fast rates, never the standard ones; a
        config-only model gets its 1-hour write rate from its own 5-minute rate when it names none, never 0."""
        km.PRICE_CONFIG.write_text(json.dumps({
            "claude-opus-5-5": {"fast": {"in": 7e-6}},
            "claude-house-1": {"in": 1e-6, "out": 2e-6, "cache_w": 3e-6, "cache_r": 0.1e-6, "fast": {"in": 2e-6}}}))
        pr = km._model_prices()
        fast = pr["claude-opus-5-5"]["fast"]
        self.assertEqual(fast["in"], 7e-6)
        cli_fast = sys.modules["romp_cli_prices"].price_rows()["claude-opus-5-5"]["fast"]
        self.assertEqual([fast[k] for k in ("out", "cache_w", "cache_w_1h", "cache_r")],
                         [cli_fast[k] for k in ("out", "cache_w", "cache_w_1h", "cache_r")],
                         "the rest of the fast row is Claude Code's fast rates")
        self.assertAlmostEqual(fast["out"], 40e-6, places=12)
        house = pr["claude-house-1"]
        self.assertEqual(house["cache_w_1h"], 3e-6, "no 1-hour rate named: the 5-minute rate, as the CLI does")
        self.assertEqual(house["fast"]["cache_w_1h"], 3e-6)
        self.assertEqual(house["fast"]["out"], 2e-6, "a config-only model's fast row fills from its own row")

    def test_analytics_carries_cost_both_sides(self):
        p1 = pathlib.Path(self.td.name) / "s1.jsonl"
        p1.write_text(_asst({"input_tokens": 1000, "output_tokens": 200, "cache_read_input_tokens": 100000},
                            iso(NOW - 600), model="claude-opus-4-8") + "\n")
        jd.discover = lambda now, window=None, forks=True: [("fs1", p1, "a", "s1")]
        (jd.STATE / "judge-usage.jsonl").write_text(json.dumps(
            {"t": NOW - 500, "judge": "captioner", "tier": "index", "in": 10, "out": 4,
             "cost": 0.0123, "ms": 50}) + "\n")
        a = km._token_analytics(NOW, 3600)
        # sessions: priced from defaults (opus $5/$25/Mtok + $0.5/Mtok cache read)
        exp_sess = 1000 * 5e-6 + 200 * 25e-6 + 100000 * 0.5e-6
        self.assertAlmostEqual(a["sessions"]["cost"], exp_sess, places=9)
        self.assertEqual(a["sessions"]["in"], 1000)
        # judges: the exact logged cost, not a token estimate
        self.assertAlmostEqual(a["judges"]["total"]["cost"], 0.0123, places=9)
        self.assertAlmostEqual(a["judges"]["byJudge"]["captioner"]["cost"], 0.0123, places=9)


if __name__ == "__main__":
    unittest.main()

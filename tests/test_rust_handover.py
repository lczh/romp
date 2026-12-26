#!/usr/bin/env python3
"""The hand-over to the Rust side (kernel/rust_shadow.py): what an independent review of the timeline's lanes and the chat's rows found
(2026-12-24), each a test that failed before. Several threads ask, files and trees move between two reads, and what is written down is not free."""
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from romp_load import load_source

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
D = os.path.dirname(os.path.realpath(__file__))
rows = load_source("rust_rows_for_the_handover", os.path.join(D, "test_rust_chat_rows.py"))
ts, km, jd, fm, rsh, NOW, T0, REAL, until = rows.ts, rows.km, rows.jd, rows.fm, rows.rsh, rows.NOW, rows.T0, rows.REAL, rows.until


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class HandOver(ts._Shadowed):
    def real(self, word="on"):
        for q in (mock.patch.dict(os.environ, {"ROMP_READ_BIN": str(REAL)}), mock.patch.object(rsh, "ROWS_S", -1.0), mock.patch.object(rsh, "LANE_S", -1.0),
                  mock.patch.object(km, "_live_map", lambda: self.live)):
            q.start(); self.addCleanup(q.stop)
        (jd.STATE / "states").mkdir(exist_ok=True); jd.CAPDIR.mkdir(parents=True, exist_ok=True)
        self.word(word)

    def rest(self):
        self.assertTrue(until(lambda: self.sh.q.empty() and not self.sh.busy, 30), self.sh.report())

    def add(self, sid, *recs):
        with open(self.tpath[sid], "a") as f:
            f.write("".join(json.dumps(x) + "\n" for x in recs))

    def lane(self, sid, since=None, goals=None, now=NOW):
        path = str(self.tpath[sid]); p = km._parse(path, sid, now)
        g = goals if goals is not None else jd.load_goals_shared_or_fault(sid)[0]
        return km._lane_memo(sid, p, km._merge_live_atoms(p, sid), g, km._captions(sid), None, True, None, True, {}, head=None, seen=(path, since or time.time()))

    def boards(self):
        return {k: v for k, v in self.sh.n.items() if k.startswith("board")}, dict(self.sh.reasons)

    def test_the_whole_frame_is_made_there_too_from_the_parts_this_build_folded(self):
        """Bells of all kinds, a notice, a session whose build raises with nothing to serve and one that is hidden: the frame the Rust
        side makes of the very parts and board this build had is Python's to the byte, at each build it is asked."""
        self.real()
        with mock.patch.object(rsh, "BOARD_S", -1.0):
            first = json.loads(self.feed()); self.rest()
            ids = [c["itemId"] for c in first["asks"]]
            self.assertGreater(len(ids), 1)
            km._atomic_write(jd.STATE / "notify-cards.json", json.dumps({ids[0]: False, ids[-1]: True}))
            self.feed(); self.rest()
            with mock.patch.object(km, "_notice_cards", return_value=[{"itemId": "notice:x", "sid": fm.WEB, "t": T0, "text": "é", "f": 0.5}]):
                noticed = json.loads(self.feed()); self.rest()
            self.assertIn("notifyRaw", noticed["asks"][-1])
            real = km._feed_session_entry

            def entry(s, ctx):
                if s["sid"] == fm.API:
                    raise ValueError("no luck")
                return None if s["sid"] == fm.WEB else real(s, ctx)
            with mock.patch.object(km, "_feed_session_entry", entry), mock.patch.object(sys, "stderr", io.StringIO()):
                km._feed_memo.clear()
                left = json.loads(self.feed()); self.rest()
            self.assertEqual(left["absentSids"], [fm.API])
        self.assertEqual(self.boards(), ({"board same": 4}, {"skipped: hidden": 1}))

    def test_a_bell_clicked_while_a_build_runs_is_the_next_builds_on_both_sides(self):
        self.real()

        def clicked(now, cleared, alive):
            km._set_session_flag(fm.WEB, "notify", True)
            return [{"itemId": "notice:x", "sid": fm.WEB, "t": T0, "text": "held"}]
        with mock.patch.object(rsh, "BOARD_S", -1.0), mock.patch.object(km, "_notice_cards", side_effect=clicked):
            first = json.loads(self.feed()); self.rest()
            second = json.loads(self.feed()); self.rest()
        self.assertEqual([f["asks"][-1]["notifyRaw"] for f in (first, second)], [None, True])
        self.assertEqual(self.boards()[0], {"board same": 2})

    def test_a_frame_that_differs_is_logged_by_its_place_and_changes_nothing(self):
        self.real()
        plain = self.feed(); self.rest()
        real = rsh.Shadow.board

        def other(sh, parts, now, cmap, bells, raw, after, frame):
            return real(sh, parts, now, cmap, {**bells, km.NOTIFY_ALL_KEY: not bells.get(km.NOTIFY_ALL_KEY)}, raw, after, frame)
        with mock.patch.object(rsh, "BOARD_S", -1.0), mock.patch.object(rsh.Shadow, "board", other):
            self.assertEqual(self.feed(), plain); self.rest()
        self.assertEqual(self.boards()[0], {"board diff": 1})
        row = json.loads((jd.STATE / rsh.LOG).read_text().splitlines()[-1])
        self.assertEqual(row["board"], "diff"); self.assertIn("notify", row["why"])

    def test_the_frame_is_asked_about_now_and_then_and_never_while_the_process_is_busy(self):
        self.real()
        with mock.patch.object(rsh, "BOARD_S", 600.0):
            self.sh.boarded = -9e9
            for _ in range(4):
                self.feed(); self.rest()
            self.assertEqual(self.boards()[0].get("board same", 0), 1, "once in BOARD_S seconds")
            self.sh.boarded = -9e9; self.sh.busy = True
            self.assertIsNone(self.sh.board_begin())
            self.sh.busy = False
            self.assertEqual(self.sh.board_begin(), [])

    def test_a_lane_handed_over_while_a_part_is_written_down_loses_no_process(self):
        """self.seq is taken twice (the line's id, the queue's) with the dump between: another thread's += 1 makes the two differ."""
        self.fake("same"); self.word("on")
        with mock.patch.object(rsh, "LANE_S", -1.0), mock.patch.object(km, "_live_map", lambda: self.live):
            for sid in fm.SIDS:
                km._parse(str(self.tpath[sid]), sid, NOW)
            real = self.sh.share

            def share(ctx):                                  # offer() is between its two readings of self.seq here
                th = threading.Thread(target=self.lane, args=(fm.API,)); th.start(); th.join()
                return real(ctx)
            with mock.patch.object(self.sh, "share", side_effect=share):
                self.feed()
            until(lambda: self.sh.q.empty() and not self.sh.busy)
        self.assertEqual((self.sh.n["lost"], dict(self.sh.reasons)), (0, {}))

    def behind(self):
        """Idle since T0+45; the CLI writes a prompt at T0+100 on its own, and the build whose clock is T0+99 reads it before the
        states log says `working`."""
        sid = fm.WEB
        (jd.STATE / "states" / (sid + ".jsonl")).write_text(json.dumps({"t": T0 + 45, "state": "waiting"}) + "\n")
        self.add(sid, fm.uline(T0 + 100, "a task is done", "late", "a1"), fm.aline(T0 + 101, "Seen.", "late2", "late"))
        return sid, km._parse(str(self.tpath[sid]), sid, T0 + 99)

    def test_a_build_whose_clock_is_behind_the_transcript_is_no_difference(self):
        self.real(); sid, _ = self.behind()
        self.lane(sid, now=T0 + 99); km.build_session(sid, T0 + 99, self.live); self.rest()
        self.assertEqual({k: v for k, v in self.sh.n.items() if k.endswith("diff")}, {}, self.sh.report())

    def test_nor_does_it_end_the_feeds_serving(self):
        self.real("serve"); self.feed(); self.ready(); self.behind()
        self.feed(); self.rest()
        self.assertEqual((self.sh.distrust, self.sh.n["tree diff"]), (False, 0), self.sh.report())

    def test_a_record_landing_during_the_build_does_not_send_the_whole_transcript(self):
        self.real(); sid, n, prev, recs = fm.WEB, 1500, "a1", []
        for i in range(n):
            recs += [fm.uline(T0 + 60 + i, "ask %d" % i, "u%d" % i, prev), fm.aline(T0 + 60 + i, "reply %d %s" % (i, "word " * 400), "b%d" % i, "u%d" % i)]; prev = "b%d" % i
        self.add(sid, *recs); path = str(self.tpath[sid]); sent, put = [], self.sh.q.put_nowait
        self.sh.enabled()
        with mock.patch.object(self.sh.q, "put_nowait", side_effect=lambda x: sent.append(len(x[3])) or put(x)):
            km.build_session(sid, NOW, self.live, page=(0, 5)); alone = sent[-1]
            real, look, took = self.sh.tree, jd.parse_entry_for_leaf, []

            def entry(leaf):                                 # another thread parsed the grown file after this build's own parse
                if not took:
                    self.add(sid, fm.uline(T0 + 60 + n, "one more", "more", prev)); km._parse(path, sid, NOW)
                return look(leaf)

            def tree(*a):
                t = time.perf_counter(); m = real(*a); took.append(time.perf_counter() - t); return m
            with mock.patch.object(jd, "parse_entry_for_leaf", side_effect=entry), mock.patch.object(self.sh, "tree", side_effect=tree):
                km.build_session(sid, NOW, self.live, page=(0, 5))
        self.rest()
        self.assertLess(sent[-1], 3 * alone, "%d bytes against %d, tree() took %.0f ms on the build's thread" % (sent[-1], alone, took[-1] * 1e3))

    def test_a_store_published_between_the_two_reads_is_raced_not_different(self):
        """The judge writes its temp file, then renames it: the store that appears is older, by its mtime, than the lane's `since`."""
        self.real(); sid = fm.WEB; km._parse(str(self.tpath[sid]), sid, NOW)
        old = jd.load_goals_shared_or_fault(sid)[0]; p = jd.GOALDIR / (sid + ".json")
        st = json.loads(p.read_text()); next(iter(st["nodes"].values()))["text"] = "another title"
        tmp = p.with_suffix(".tmp"); tmp.write_text(json.dumps(st)); time.sleep(0.02)      # the writer has not renamed yet
        since = time.time(); time.sleep(0.02); os.replace(tmp, p)                          # now it has; the lane still holds `old`
        self.lane(sid, since=since, goals=old); self.rest()
        self.assertEqual(self.sh.n["lane diff"], 0, self.sh.report())

    def test_turning_it_on_never_fails_the_build_it_is_asked_from(self):
        self.real(); sid = fm.WEB; km._parse(str(self.tpath[sid]), sid, NOW)
        with mock.patch.object(self.sh, "install", side_effect=RuntimeError("can't start new thread")):
            m = km.build_session(sid, NOW, self.live)
        self.assertTrue(m["events"])

    def test_a_session_whose_trees_differ_is_pythons_and_the_others_are_served(self):
        """What is made over two trees says nothing of how it is made: only that session's parts stop coming from there."""
        self.real("serve"); self.feed(); self.ready()
        self.sh.take_made(fm.WEB, {"tree": "diff", "entry": "given", "part": "[]", "why": "the turns, 2 here"}, "rows", "[]")
        self.assertEqual((self.sh.distrust, self.sh.warm), (False, {fm.API, fm.TESTS}))
        real = self.sh.message
        with mock.patch.object(self.sh, "message", side_effect=lambda *a: (lambda m: dict(m, digest="0" * 40) if isinstance(m, dict) else m)(real(*a))):
            self.feed(); self.rest()
        self.assertEqual((self.sh.n["served"], self.sh.distrust, self.sh.n["entry diff"]), (0, False, 0), self.sh.report())

    def test_a_tab_of_screenshots_is_not_written_down_whole(self):
        self.real(); sid, prev = fm.WEB, "a1"
        for i in range(30):
            self.add(sid, fm.uline(T0 + 60 + i, [{"type": "text", "text": "see"}, {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "QUJD" * 250000}}], "i%d" % i, prev)); prev = "i%d" % i
        km._parse(str(self.tpath[sid]), sid, NOW); self.sh.enabled(); real, took, sent = self.sh.rows, [], []

        def timed(*a):
            t = time.perf_counter(); real(*a); took.append(time.perf_counter() - t)
        put = self.sh.q.put_nowait
        with mock.patch.object(self.sh, "rows", side_effect=timed), mock.patch.object(self.sh.q, "put_nowait", side_effect=lambda x: sent.append(len(x[4].want)) or put(x)):
            km.build_session(sid, NOW, self.live)
        self.rest()
        self.assertLess(sum(sent), 4e6, "%.0f MB of rows written down on the build's thread in %.0f ms; %r" % (sum(sent) / 1e6, took[0] * 1e3, dict(self.sh.n)))

    def test_a_note_marked_between_the_loop_and_the_hand_over_is_no_difference(self):
        self.real(); sid = fm.WEB; marks = {}
        self.add(sid, fm.uline(T0 + 60, "go", "p", "a1"), dict(fm.aline(T0 + 61, "", "th", "p"), message={"role": "assistant", "content": [{"type": "thinking", "thinking": "a note", "signature": "s"}], "stop_reason": "tool_use"}))
        real = self.sh.tree

        def tree(*a):                                        # the stream's thread files the mark now: the store's dict is live
            marks["th"] = {0}; return real(*a)
        with mock.patch.object(km.nar, "narration_marks", lambda *_: marks), mock.patch.object(self.sh, "tree", side_effect=tree):
            km.build_session(sid, NOW, self.live)
        self.rest()
        self.assertEqual(self.sh.n["rows diff"], 0, self.sh.report())

    def test_a_letter_newer_than_pythons_tables(self):
        self.real(); sid = fm.WEB
        self.add(sid, fm.uline(T0 + 60, "\u1c89x \u1c8ax", "p", "a1"))      # a pair added in Unicode 16; Python 3.12 has 15
        self.lane(sid); self.rest()
        self.assertEqual(self.sh.n["lane diff"], 0, self.sh.report())

    def restored(self):
        """The document of a parse made while the last state row was an idle one holds that parse's clock as the span's end, in a turn before
        its cut; a later row ends the span for whoever reads the files whole, never for the tree restored from the document."""
        em = km.em; em.set_checkpoint_dir(lambda: jd.STATE / "checkpoints"); self.addCleanup(em.set_checkpoint_dir, None); (jd.STATE / "checkpoints").mkdir(exist_ok=True)
        self.real(); sid, path, log = fm.WEB, str(self.tpath[fm.WEB]), jd.STATE / "states" / (fm.WEB + ".jsonl")
        log.write_text(json.dumps({"t": T0 + 45, "state": "waiting"}) + "\n")
        self.add(sid, {"type": "system", "subtype": "compact_boundary", "timestamp": fm.iso(T0 + 100), "uuid": "c", "parentUuid": "a1", "content": "Conversation compacted"},
                 dict(fm.uline(T0 + 100, "This session is being continued: so far", "cs", "c"), isCompactSummary=True), fm.uline(T0 + 105, "go on", "u2", "cs"), fm.aline(T0 + 109, "Going on.", "b2", "u2"),
                 fm.uline(T0 + 205, "and on", "u3", "b2"), fm.aline(T0 + 209, "Done.", "b3", "u3"))
        self.assertTrue(em.asm_checkpoint_write(path, sid, tree=km._parse(path, sid, NOW)))
        with open(log, "a") as f:
            f.write(json.dumps({"t": T0 + 300, "state": "working"}) + "\n")
        for c in (em._JSONL_CACHE, em._ASM_CACHE, em._TRAILING_CACHE, em._LAZY_FILES, jd._PARSE_CACHE, km._parse_mode):      # a restart
            c.clear()
        tree = km._parse(path, sid, NOW + 60); self.assertTrue(any(t.get("pre") for t in tree["turns"]))
        return sid, [t["end"] - T0 for t in tree["turns"]]

    def test_a_lane_over_a_restored_tree_is_no_difference(self):
        sid, ends = self.restored(); self.lane(sid); self.rest()
        self.assertEqual(self.sh.n["lane diff"], 0, "%r; the ends: %r" % (dict(self.sh.reasons), ends))

    def test_what_the_process_keeps_is_what_its_limit_counts(self):
        """KEEP_BYTES (400 MB) is held against the transcripts' bytes still in memory, 256 KB each after an answer: the trees are not counted."""
        d = self.td.name; p = subprocess.Popen([str(REAL)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True); self.addCleanup(p.stdout.close); self.addCleanup(p.stdin.close); self.addCleanup(p.wait); self.addCleanup(p.kill)
        resident = lambda: int(subprocess.run(["ps", "-o", "rss=", "-p", str(p.pid)], capture_output=True, text=True).stdout) * 1024      # noqa: E731
        start = resident()
        for k in range(6):
            sid, prev, recs = "%08d-0000-4000-8000-000000000000" % k, None, []; f = os.path.join(d, sid + ".jsonl")
            for i in range(5000):
                recs += [fm.uline(T0 + i, "ask %d" % i, "u%d" % i, prev), fm.aline(T0 + i, "reply %d " % i + "word " * 60, "b%d" % i, "u%d" % i)]; prev = "b%d" % i
            with open(f, "w") as o:
                o.write("".join(json.dumps(x) + "\n" for x in recs))
            st = os.stat(f)
            q = {"id": k, "sid": sid, "leaf": f, "files": [f], "sdk": False, "cut": None, "now": None, "states": d + "/none", "postal": d + "/mail", "seen": [[f, st.st_mtime, st.st_size], [d + "/none", None, None]],
                 "turns": None, "shown": None, "case": None, "want": None, "ask": True, "rows": {"lo": 0, "hi": 3, "ext": 3, "cursors": [0] * 5, "last_t": None, "last_model": "", "notes": {}, "afterInterrupt": False, "openSkill": False, "narration": {}}}
            p.stdin.write(json.dumps(q) + "\n"); p.stdin.flush(); a = json.loads(p.stdout.readline()); self.assertEqual(a["entry"], "given", a)
        grown = resident() - start
        self.assertGreater(a["held"], grown / 3, "it counts %.1f MB held of %.0f MB it grew by, over 6 sessions" % (a["held"] / 1e6, grown / 1e6))


if __name__ == "__main__":
    unittest.main()

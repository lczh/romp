#!/usr/bin/env python3
"""The Outline's rows jump to their message after a restart (2027-01-01), through the pusher's own cycle.

A chat is built before the feed, and from its render floor on: the goals of its older turns have no place in it. The feed finds them from the
whole transcript, a moment later in the same push. The Outline's list took the chat's word for as long as the chat stood: 649 of 729 rows had
no place, 565 of them placed on the feed, and a click went by time. The list takes the feed's places as it is sent. No chat is built for it:
the first cut built each again, and the rest gate took a tab nobody watches for one that had moved, and put its rows away altogether.
Synthetic sessions, the real _push, build_session and build_feed."""
import collections
import json
import os
import re
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from romp_load import load_source

BIN = os.path.join(os.path.dirname(os.path.dirname(os.path.realpath(__file__))), "bin")
os.environ["ROMP_KERNEL_NO_OPEN"] = "1"
os.environ.setdefault("ROMP_SERVE_TOKEN", "testtok")
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
km = load_source("romp_kernel_outline_places", os.path.join(BIN, "romp-kernel"))
jd = km.jd
SIDS = ["66666666-7777-8888-9999-bbbbbbbbbb%02d" % i for i in range(1, 8)]
TURNS, ABOVE = 8, 2                                          # of each session's turns, and how many of them lie above its render floor


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")


class Board(unittest.TestCase):
    def setUp(self):
        td = Path(tempfile.mkdtemp()); self.now = int(time.time()); self.path, self.nodes = {}, {}
        was = (jd.STATE, jd.PROJECTS, km.NAMES); self.addCleanup(lambda: (jd._rebind_state(was[0]), setattr(jd, "PROJECTS", was[1]), setattr(km, "NAMES", was[2])))
        jd._rebind_state(td / "state")
        for d in (jd.NAMES, jd.GOALDIR, jd.STATESDIR):
            d.mkdir(parents=True, exist_ok=True)
        (td / "state" / "session-hosts").write_text("off"); jd.PROJECTS, km.NAMES = td / "projects", jd.NAMES
        self.live = {s: {"state": "idle", "since": self.now - 100, "model": "", "effort": "", "context": None, "compactPct": None, "color": None, "backend": "sdk"} for s in SIDS}
        self.builds = collections.Counter(); build = km.build_session

        def counted(sid, *a, **k):
            self.builds[sid] += 1; return build(sid, *a, **k)
        for q in (mock.patch.object(km, "_msg_summaries", lambda: {}), mock.patch.object(km, "_sdk", lambda: None), mock.patch.object(km, "_live_map", lambda: dict(self.live)),
                  mock.patch.object(km, "_chat_tab_sessions", lambda *a: [{"sid": s, "name": "s%d" % i, "path": str(self.path[s]), "anchor": s} for i, s in enumerate(SIDS)]),
                  mock.patch.object(km, "_asm_cut_turn", lambda session: max(0, len(session.get("turns") or []) - ABOVE)), mock.patch.object(km, "_paced", lambda *a: False),
                  mock.patch.object(km, "_comments_frame", lambda *a: None), mock.patch.object(km, "build_session", counted), mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": str(td / "claude")})):
            q.start(); self.addCleanup(q.stop)
        for i, sid in enumerate(SIDS):
            cwd = td / ("launch%d" % i); cwd.mkdir(); proj = jd.PROJECTS / re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(str(cwd))); proj.mkdir(parents=True)
            self.path[sid] = proj / (sid + ".jsonl"); (jd.NAMES / sid).write_text("s%d\t%s\t#abcdef\n" % (i, cwd)); last, recs = None, []
            for n in range(TURNS * 2):
                u = "bbbbbbbb-0000-0000-%04d-%012d" % (i, n); role = "assistant" if n % 2 else "user"
                recs.append({"type": role, "timestamp": iso(self.now - 86400 + 30 * n), "uuid": u, "parentUuid": last, "promptSource": "typed", "cwd": str(cwd), "version": "2",
                             "message": {"role": role, **({"model": "m", "stop_reason": "end_turn", "content": [{"type": "text", "text": "done %d" % n}]} if n % 2 else {"content": "step %d please" % n})}}); last = u
            self.path[sid].write_text("".join(json.dumps(r) + "\n" for r in recs))
            self.mint(sid)
        self.restart()

    def segs(self, sid):
        return [km._segs_seam(t, None)[0] for t in km._parse(str(self.path[sid]), sid, self.now)["turns"]]

    def mint(self, sid, **first):
        """One goal a turn, each in its turn's segment; `first`: fields of the oldest."""
        nodes = {}
        for i, g in enumerate(self.segs(sid), 1):
            gid = "%s:g%d" % (sid, i)
            nodes[gid] = {"id": gid, "text": "goal %d" % i, "t": self.now - 1000 + i, "mt": self.now - 1000 + i, "parentId": None, "trail": [g["id"]], "log": [], "nodeComplete": False, "blocked": False,
                          "cleared": False, "promptUuid": g.get("trigger"), **(first if i == 1 else {})}
        self.nodes[sid] = nodes; tmp = jd.GOALDIR / (sid + ".tmp")
        tmp.write_text(json.dumps({"rompUuid": sid, "seq": len(nodes), "rev": 1, "placementsV": jd.PLACEMENTS_V, "placements": {}, "nodes": nodes, "status": {g: "working" for g in nodes}, "lastNode": None, "seams": []}))
        os.replace(tmp, jd.GOALDIR / (sid + ".json"))

    def restart(self):
        for d in (km._node_anchor_last, km._node_anchor_rev, km._node_anchor_cold, km._ledger_placed_memo, km._ledger_memo, km._chat_fold, km._built_chat, km._prev_chat_events, km._prev_chat_ledger, km._feed_memo, km._parse_cache):
            d.clear()
        km._built_feed[:] = [None, None, 0, 0]

    def page(self, app, **k):
        frames = []; return dict({"app": app, "alive": True, "sent": {}, "send": lambda s: frames.append(json.loads(s)), "frames": frames}, **k)

    def push(self, clients):
        self.builds.clear(); km._views_dirty[0] = time.time(); time.sleep(.002); km._clients[:] = clients; km._live_scope.names = km._names_snapshot()
        try:
            km._push(list(clients), live_map=km._live_map())
        finally:
            km._live_scope.names = None
        return dict(self.builds)

    def rows(self):
        """What the Outline was handed by this push: for each chat whether its row is a built one, and its goals' places."""
        return {r["sid"]: (not r.get("provisional"), {n["id"]: (n.get("promptAnchorUuid"), n.get("anchorUuid")) for n in (r.get("ledger") or {}).get("tree") or []}) for r in (km._LEDGER_ROWS[0] or [()])[0]}

    def redial(self):
        """After a restart a page redials: it watches the tab in front, and its idle prefetch asks for each of the others. An Outline is open."""
        self.restart(); outline = self.page("fleet", provRows=True)
        chat = self.page("chat", ready=True, proto=2, restTabs=True, active=SIDS[0], recent=(SIDS[0],), skeleton=set(SIDS[1:]), skeletonOrder=SIDS[1:])

        class Conn:
            def _push_one(self, client, only=None):
                km._live_scope.names = None; km._push([client], connect=True, only=only)
        self.assertIn(SIDS[0], self.push([chat, outline]))
        for sid in SIDS[1:]:
            km.Handler._dispatch_ws(Conn(), {"type": "needFull", "id": sid, "why": "prefetch"}, chat)
        return chat, outline

    def places(self, sid, trails=None):
        """Where each goal belongs, off the transcript: the message its first turn began with, and its last turn's reply."""
        g = self.segs(sid); work = lambda x: km._seg_anchors(x["atoms"])[1] or km._seg_jump(x["atoms"])      # noqa: E731
        return {"%s:g%d" % (sid, i): (x.get("trigger"), work(g[-1] if trails and i == 1 else x)) for i, x in enumerate(g, 1)}

    def test_every_row_has_its_place_once_the_feed_has_been_built(self):
        chat, outline = self.redial()
        for i in range(6):
            built = self.push([chat, outline]); self.assertLessEqual(max(built.values(), default=0), 1)
        self.assertEqual(self.push([chat, outline]), {}, "a quiet board builds nothing")
        for sid in SIDS:
            self.assertEqual(self.rows()[sid], (True, self.places(sid)), "the row of a built chat, each goal at its own turn's message and reply")
        self.assertEqual([f for f in chat["frames"] if f.get("rest")], [], "and no tab was put to rest for it")
        self.assertGreater(sum(not n["anchorUuid"] for r in km._built_chat.values() for n in r[1]["ledger"]["tree"]), 20, "what the chats themselves know is as before")

    def test_a_walk_after_the_feed_does_not_take_them_away(self):
        """The tree that is sent may be an earlier walk's: one that passes the ledger's memo by (a message not taken yet, a rewind armed) is
        not kept, and the tab goes back to the one that was."""
        chat, outline = self.redial(); self.push([chat, outline]); self.push([chat, outline]); sid = SIDS[2]
        with mock.patch.object(km, "_rewind_hold_get", lambda s: {"cutT": 10 ** 11, "leaf": "", "at": 1}):
            km.build_session(sid, self.now, self.live)
        km._built_chat.pop(sid, None)
        for _ in range(3):
            self.push([chat, outline]); self.assertEqual(self.rows()[sid], (True, self.places(sid)))

    def test_what_is_filled_in(self):
        sid = SIDS[0]; ids = ["%s:g%d" % (sid, i) for i in range(1, 6)]; row = lambda i, p=None, a=None: {"id": i, "text": "x", "promptAnchorUuid": p, "anchorUuid": a}      # noqa: E731
        led = {"tree": [row(ids[0], "own"), row(ids[1]), row(ids[2], "p", "warm"), row(ids[3], None, "warm"), row(ids[4], "q", "summary")], "summary": "s"}
        km._node_anchor_cold[sid] = {ids[0]: False, ids[1]: False, ids[3]: True, ids[4]: False}
        self.assertIs(km._ledger_placed(sid, led), led, "the feed knows nothing yet")
        km._node_anchor_last.update({ids[0]: ("p1", "a1"), ids[1]: ("p2", "a2"), ids[2]: ("p3", "a3"), ids[3]: ("p4", "a4"), ids[4]: (None, "a5")})
        got = km._ledger_placed(sid, led)
        self.assertEqual([(r["promptAnchorUuid"], r["anchorUuid"]) for r in got["tree"]], [("own", "a1"), ("p2", "a2"), ("p", "warm"), ("p4", "warm"), ("q", "a5")], "what the chat's own turns name is the chat's")
        self.assertEqual((got["summary"], led["tree"][0]["anchorUuid"]), ("s", None)); self.assertIs(km._ledger_placed(sid, led)["tree"], got["tree"], "made once")
        km._node_anchor_last[ids[1]] = ("p2", "a6"); self.assertEqual(km._ledger_placed(sid, led)["tree"][1]["anchorUuid"], "a6")
        self.assertIs(km._ledger_placed("another", led), led); self.assertIsNone(km._ledger_placed(sid, None))

    def test_a_goal_that_began_below_the_floor_and_moved_above_it_settles_and_keeps_its_message(self):
        """A chat's turns place it and do not know its message; the feed knows both. Each wrote its own, and made the other derive for ever."""
        for sid in SIDS:
            g = self.segs(sid); self.mint(sid, promptUuid=None, trail=[g[0]["id"], g[-1]["id"]])
        for watched in (True, False):
            with self.subTest(watched=watched):
                chat, outline = self.redial()
                if watched:
                    chat["recent"] = tuple(SIDS)
                for _ in range(5):
                    built = self.push([chat, outline])
                self.assertEqual(built, {})
                for sid in SIDS:
                    self.assertEqual(self.rows()[sid], (True, self.places(sid, trails=True)))
        # one more reply moves its place: the message it began with is the same one
        gid = "%s:g1" % SIDS[0]; was = km._node_anchor_last[gid]; g = self.segs(SIDS[0])
        got = km._node_anchor_uuids(self.nodes[SIDS[0]][gid], {}, {km._seg_key(g[-1]["id"]): "later"}, sid=SIDS[0]); self.assertEqual(got, (was[0], "later"))
        junk = dict(self.nodes[SIDS[0]][gid], quote="retry"); self.assertTrue(km.jd.junk_quote("retry"))
        self.assertEqual(km._node_anchor_uuids(junk, {}, {km._seg_key(g[-1]["id"]): "later"}, sid=SIDS[0]), (None, "later"), "a first message that says nothing of the goal stays none")
        self.assertEqual(km._node_anchor_uuids(self.nodes[SIDS[0]][gid], {}, {km._seg_key(g[-1]["id"]): "later"}), (None, "later"), "the feed says what it reads: the Rust side says the same of it")

    def test_what_is_noted_goes_with_its_tab(self):
        chat, outline = self.redial(); self.push([chat, outline]); km._node_anchor_cold["a thread that is gone"] = {}
        self.push([chat, outline]); self.assertEqual(set(km._node_anchor_cold), set(SIDS))

if __name__ == "__main__":
    unittest.main()

#!/usr/bin/env python3
"""The chat's rows finished by the Rust side (rust/crates/romp-read/src/chat/finish.rs) against build_session's own: agents' stamps, mail
cards, why a stop came, each row's bar and turn, and a page's end. Over the random sessions of test_rust_chat_rows.py with mail in every
form it takes, cuts, forks and seams added; and the mail patterns alone, over random texts."""
import collections
import json
import os
import random
import subprocess
import tempfile
import unittest
from unittest import mock

from romp_load import load_source

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
crows = load_source("rust_chat_rows_for_finish", os.path.join(os.path.dirname(os.path.realpath(__file__)), "test_rust_chat_rows.py"))
fm, km, jd, NOW, T0, REAL, until = crows.fm, crows.km, crows.jd, crows.NOW, crows.T0, crows.REAL, crows.until

ID, KIND = "<!-- romp-" + "msg-id: %s -->", "<!-- romp-" + "msg-kind: %s -->"        # apart: a whole one here would be read as mail
BODIES = ("ok", "please look at the parser", "it's $HOME `now`", "two\nlines é", "asked " + KIND % "question", "said \"hi\"")
PEERS = ("api", "web", "nobody", fm.SIDS[1], fm.SIDS[2][:13], "testhost:web", "host:far", "far:api")


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class Finished(crows.ChatRows):
    test_the_rows_are_pythons = None                                                  # its own file's

    def mail(self, r):
        """The mail log: messages to and from everyone, some with what came of them."""
        rows = []
        for i in range(24):
            rows.append({"ev": "sent", "id": "m%d" % i, "from": r.choice(("api", "?", "", "unknown", "web")), "from_id": r.choice((*fm.SIDS, "0123456789ab", "")),
                         "to_id": r.choice((*fm.SIDS, "", "peer:far")), "body": r.choice(BODIES), "kind": r.choice(("question", " Delegate ", "", "other")),
                         "t": r.choice((T0 + r.randrange(2000), T0 + r.random() * 2000, 0)), "park": r.random() < .3})
            if r.random() < .5:
                rows[-1]["from_host"] = r.choice(("", "far"))
            if rows[-1]["to_id"] == "peer:far":
                rows[-1]["toName"] = r.choice(PEERS[-2:])
            for ev in ("exec", "relayed", "bounced", "recall"):
                if r.random() < .2:
                    rows.append({"ev": ev, "id": "m%d" % i, "t": T0 + 9, "why": r.choice(("", "no such session"))})
        (jd.STATE / "timeline").mkdir(exist_ok=True)
        (jd.STATE / "timeline" / "messages.jsonl").write_text("".join(json.dumps(x) + "\n" for x in rows))
        (jd.STATE / "msg-summaries.jsonl").write_text("")

    def session(self, r, sid):
        ids = lambda: "\n\n".join("#### mail\n%s\n%s" % (r.choice(BODIES), ID % ("m%d" % r.randrange(27))) for _ in range(r.choice((1, 1, 2, 3))))      # noqa: E731
        prompts = (*crows.PROMPTS[:5], "[Request interrupted by user]", "[Request interrupted by user]", ids(), ids(), ids(),
                   "<!-- romp-injected --><!-- romp-system --> the kernel restarted and cut this turn", "<!-- romp-injected --><!-- romp-system --> the session died mid-turn")
        with mock.patch.object(crows, "PROMPTS", prompts):
            t, uuids = super().session(r, sid)
        out, prev = [], uuids[-1]

        def add(o):
            nonlocal prev
            u = "z%d" % len(out)
            out.append(dict(o, uuid=u, parentUuid=prev, timestamp=fm.iso(t))); prev = u
        for i in range(r.randrange(9)):
            t += r.choice((0, 3, 60)); body, to, tid = r.choice(BODIES), r.choice(PEERS), "mail%d" % i
            name, inp = r.choice((
                ("mcp__romp-postal-service__send_message", {"to": to, "body": body, "kind": r.choice(("question", "delegate", None, "x"))}), ("send_message", {"to": to}),
                ("Bash", "romp mail send %s%s %s" % (r.choice(("", "--kind question ", "--kind other ")), to, r.choice(("hello there", '"%s"' % body, "a && b")))),
                ("Bash", {"command": "cd x; romp mail inbox"}), ("Bash", {"command": "grep 'romp mail inbox' x"}), ("mcp__romp-postal-service__check_inbox", {}), ("Read", {"file_path": "/a"})))
            add({"type": "assistant", "message": {"id": "z%d" % i, "role": "assistant", "model": "m1", "content": [{"type": "text", "text": "Mailing."}] * r.randrange(2) + [
                {"type": "tool_use", "id": tid, "name": name, "input": inp}], "stop_reason": "tool_use"}})
            if r.random() < .9:
                add({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tid, "is_error": r.random() < .1, "content": r.choice((
                    "Delivered to api.", "Parked as a handoff", "sent", ids(), "delivered to api\n" + ids()))}]}})
        with open(self.tpath[sid], "a") as f:
            f.write("".join(json.dumps(x) + "\n" for x in out))
        with open(jd.STATE / "states" / (sid + ".jsonl"), "a") as f:
            for _ in range(r.randrange(3)):
                f.write(json.dumps({"t": T0 + r.randrange(max(1, t - T0)), "spendCut": {"rate": "1,240", "ceiling": r.choice(("1,000", ""))}}) + "\n")
        return t, uuids + [x["uuid"] for x in out]

    def tail(self, r, sid, t):
        """With messages lost long ago: placed among the turns, some as a turn of their own."""
        lost = [{"uuid": "old%d" % i, "session_id": sid, "t": r.randrange(T0 - 40, t + 1), "fsid": sid, "parentUuid": None, "type": "user", "author": "human", "_echo_text": "lost %d" % i,
                 "dropped": True, "message": {"role": "user", "content": [{"type": "text", "text": "lost %d" % i}]}} for i in range(r.randrange(5))]
        return lost + super().tail(r, sid, t)

    def test_the_finished_rows_are_pythons(self):
        seen, real = collections.Counter(), km._thread_reg

        def each(r, sid, t, uuids):
            self.mail(r)
            self.assertTrue(self.sh.enabled()); store_of = jd.load_goals_shared_or_fault      # its own wrappers first: put back last, they would leave the ones below
            turns = km._parse(str(self.tpath[sid]), sid, NOW)["turns"]
            ids = [g["id"] for x in turns for g in km._segs_seam(x, {})]
            seams = [{"segs": [jd._seg_key(i) for i in r.sample(ids, min(len(ids), 2))], "t": T0 + r.randrange(max(1, t - T0)), "top": "g", "text": ""} for _ in range(r.randrange(3))]
            fork = r.choice((None, {"sid": fm.SIDS[0], "cut": r.choice((*uuids, "")), "t": r.choice((0, T0 + 5)), "name": "old"}))

            def store(s, *a, **k):
                got, fault = store_of(s, *a, **k)
                return (dict(got, seams=seams) if got is not None else got), fault
            with mock.patch.object(jd, "load_goals_shared_or_fault", store), mock.patch.object(km, "_thread_reg", lambda s: dict(real(s), **({"forkedFrom": fork} if fork else {}))), \
                    mock.patch.object(km, "_msg_summaries", lambda: {"m%d" % i: "about %d" % i for i in range(0, 27, 2)}):
                km._chat_fold.pop(sid, None)
                if r.random() < .5:                          # a tab that grew: what was closed is kept, and only the rows after it are made
                    text = self.tpath[sid].read_text(); lines = text.splitlines(True); cut = r.randrange(2, len(lines) + 1)
                    self.tpath[sid].write_text("".join(lines[:cut])); km.build_session(sid, NOW, self.live)
                    self.assertTrue(until(lambda: self.sh.q.empty() and not self.sh.busy))
                    with open(self.tpath[sid], "a") as f:
                        f.write("".join(lines[cut:]))
                if r.random() < .7:
                    self.tails[sid] = self.tail(r, sid, t)
                lists = [km.build_session(sid, NOW, self.live)["events"]]
                seen["from a later turn"] += (km._chat_fold_last_info().get("k") or 0) > 0
                with mock.patch.object(jd, "load_goals_shared_or_fault", store_of), mock.patch.object(self.sh, "rows", lambda *a: None):
                    page = lambda: km.build_session(sid, NOW, self.live, page=(0, len(turns)))["events"]      # noqa: E731
                    plain = page()
                    with mock.patch.object(jd, "load_goals_shared_or_fault", store):
                        seen["cut by seams"] += [e.get("tlId") for e in page()] != [e.get("tlId") for e in plain]
                for _ in range(2):
                    lo = r.randrange(len(turns)); lists.append(km.build_session(sid, NOW, self.live, page=(lo, r.randrange(lo, len(turns)) + 1))["events"])
            for e in (e for rows in lists for e in rows):
                seen["%s %s" % (e["kind"], e.get("direction") or "")] += 1
                seen.update(k for k in ("tlId", "turn", "running", "key", "mids", "receipt", "summary", "peerHost", "settleUuids", "streamed", "agentRunning", "t") if e.get(k))
                seen["cause %s" % e.get("interruptCause")] += 1; seen["not its own bar"] += bool(e.get("tlId") and e["tlId"] != e.get("uuid"))
        self.chats(11, 90, each)
        n = self.sh.n
        self.assertEqual({k: v for k, v in n.items() if k.startswith("rows") and k != "rows same"}, {}, self.sh.report())
        self.assertGreater(n["rows same"], 800, self.sh.report())
        self.assertEqual([k for k in self.sh.reasons if "unsent" in k], [], self.sh.report())
        for k in ("postal-service in", "postal-service out", "branch ", "tlId", "turn", "running", "key", "mids", "receipt", "summary", "peerHost", "settleUuids", "t",
                  "from a later turn", "cut by seams", "cause restart", "cause crash", "cause spend", "not its own bar"):
            self.assertGreater(seen[k], 9, (k, seen))


    def test_a_quoted_marker_does_not_load_the_captions(self):
        """The caption map is read for a card alone, compared or not: a tool's output that quotes an id makes none."""
        loads = []

        def each(r, sid, t, uuids):
            self.mail(r)
            with open(self.tpath[sid], "a") as f:
                for i, (role, block) in enumerate((("assistant", {"type": "tool_use", "id": "q1", "name": "Read", "input": {"file_path": "/a"}}),
                                                   ("user", {"type": "tool_result", "tool_use_id": "q1", "content": "x " + ID % "m1"}))):
                    f.write(json.dumps({"type": role, "uuid": "q%d" % i, "parentUuid": "q0" if i else uuids[-1], "timestamp": fm.iso(t + 1 + i),
                                        "message": {"role": role, "id": "q", "model": "m1", "content": [block], "stop_reason": "tool_use"}}) + "\n")
            with mock.patch.object(km, "_msg_summaries", lambda: loads.append(1) or {}):
                rows = km.build_session(sid, NOW, self.live)["events"]
            self.assertTrue(any(ID % "m1" in str(e.get("output")) for e in rows)); self.assertFalse([e for e in rows if e["kind"] == "postal-service"])
        with mock.patch.object(Finished, "session", crows.ChatRows.session):
            self.chats(3, 4, each)
        self.assertEqual(loads, []); self.assertGreater(self.sh.n["rows same"], 9, self.sh.report())


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class Patterns(unittest.TestCase):
    """The mail patterns, piece by piece out of what they are made of."""

    def ask(self, asks):
        got = subprocess.run([str(REAL), "--fn"], input="".join(json.dumps({"fn": f, "args": a}) + "\n" for f, a in asks), capture_output=True, text=True, timeout=60).stdout
        return [json.loads(x) for x in got.split("\n") if x]

    def test_they_find_what_pythons_do(self):
        r = random.Random(5); sp = lambda: r.choice(("", " ", " ", "  ", "\n", "\t", "\x1c", "\u2003", "\u200b"))      # noqa: E731
        bits = ("romp", "mail", "send", "--mail", "--", "--kind", "delegate", "question", "api", "a.b-c_d", "é", ";", "&&", "|", "\n", "inbox", "recv", "peek", "drain", "inboxes", "-postal-service",
                "xromp", "_romp", "\"it \\\" is\"", "'one two'", "\\n", "$x", "\\$", "\"", "'", "word", "\u0345", "\u093e")
        marks = ("<!--", "-->", "romp-" + "msg-id:", "romp-" + "msg-kind:", "question", "delegate", "m1", "m-->", "<!--x", "ﬁ")
        asks, want = [], []

        def put(fn, args, py):
            asks.append((fn, args)); want.append(py)
        lead = lambda: r.choice(("romp%smail%ssend%s", "romp %s--mail%ssend %s", "x;romp%smail%sinbox%s", "a\nromp%s-postal-service%speek%s", "%s%s%s")) % (sp(), sp(), sp())      # noqa: E731
        for _ in range(6000):
            t = lead() + "".join(r.choice(bits) + sp() for _ in range(r.randrange(7)))
            m = km._CLI_SEND_RE.search(t); put("cli_send", [t], list(m.groups()) if m else None)
            put("shell_unquote", [t], km._shell_unquote(t)); q = r.choice("\"'") + "".join(r.choice(bits) + sp() for _ in range(3)) + r.choice(("\"", "'", "\" ", "' x"))
            put("shell_unquote", [q], km._shell_unquote(q))
            row = {"kind": r.choice(("tool", "tool", "tool", "user")), "name": r.choice(("Bash", "Bash", "Bash", "check_inbox", "a__check_inbox", "xcheck_inbox", "check_inbox2", None)),
                   "input": r.choice((t, json.dumps({"command": t}), json.dumps([t]), None))}
            put("reads_mail", [row], km._reads_mail(row))
            t = "".join(r.choice(marks) + sp() for _ in range(r.randrange(12)))
            if r.random() < .3:
                t += "".join(("<!--", sp(), r.choice(marks[2:4]), sp(), r.choice(marks[4:]), sp(), "-->", t))
            put("mail_ids", [t], km.em.POSTAL_RE.findall(t)); put("postal_intent", [r.choice((None, "", "Question ", "x")), t], None)
            want[-1] = km._postal_intent(*asks[-1][1])
        got, kinds = self.ask(asks), collections.Counter()
        self.assertEqual(len(got), len(asks))
        for (fn, args), w, g in zip(asks, want, got):
            self.assertEqual(g, {"ok": w}, (fn, args)); kinds[fn, bool(w)] += 1
        for fn in ("cli_send", "shell_unquote", "reads_mail", "mail_ids", "postal_intent"):
            self.assertGreater(min(kinds[fn, True], kinds[fn, False]), 100, kinds)


if __name__ == "__main__":
    unittest.main()

"""An OUTGOING postal card gets the judge's gist too (the user 2026-07-25): the sender's chat card used
to show a raw body prefix while the timeline showed a real gist for the same message. The caption exists
— the RECIPIENT session's judge captions the message it received, keyed by msg id — but the out-card
never joined it (the send tool's output carries no id). _hydrate_postal now joins the sent card to the
postal log row wearing the same body (closest in time when the same text went out twice) and fills
`mid` + `summary`; with no caption yet (the recipient hasn't landed/judged the message), the card keeps
no summary and the client clamps the raw body to two lines until a later render fills the gist in.
SYNTHETIC fixtures only."""
import json
import os
import unittest
from romp_load import load_source
import tempfile

HERE = os.path.dirname(os.path.realpath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin")
os.environ["ROMP_KERNEL_NO_OPEN"] = "1"
os.environ.setdefault("ROMP_SERVE_TOKEN", "testtok")
# Hermetic state BEFORE the loads — they resolve their state root at import time, and only
# pytest runs conftest's floor (a bare unittest or script run otherwise writes REAL state).
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()
os.environ.pop("ROMP_STATE_DIR", None)  # a live kernel's export outranks the XDG floor
km = load_source("romp_kernel_outgist", os.path.join(BIN, "romp-kernel"))

BODY = "Please pick up the notes-api deploy: tests are green, only the changelog is left."


def _send_ev(ts=None, uuid="u1"):
    return {"kind": "tool", "name": "mcp__romp-postal__send_message",
            "input": json.dumps({"to": "api", "body": BODY}),
            "output": "Delivered to 'api'.", "isError": False, "uuid": uuid, "ts": ts}


def _row(mid, t, body=BODY):
    return {"id": mid, "from": "web", "fromId": "", "toId": "", "body": body,
            "kind": "coordinate", "t": t, "park": False}


class OutgoingGist(unittest.TestCase):
    def _hydrate(self, events, index, summaries):
        saved = km._msg_summaries
        km._msg_summaries = lambda: summaries
        try:
            return km._hydrate_postal(events, index)
        finally:
            km._msg_summaries = saved

    def test_out_card_joins_the_log_row_and_wears_the_caption(self):
        out = self._hydrate([_send_ev()], {"m1": _row("m1", 100)},
                            {"m1": "hand off the deploy; changelog still owed"})
        self.assertEqual(len(out), 1)
        card = out[0]
        self.assertEqual(card["kind"], "postal-service")
        self.assertEqual(card["mid"], "m1")
        self.assertEqual(card["summary"], "hand off the deploy; changelog still owed")

    def test_no_caption_yet_leaves_summary_unset_but_still_joins_the_mid(self):
        out = self._hydrate([_send_ev()], {"m1": _row("m1", 100)}, {})
        self.assertEqual(out[0]["mid"], "m1")
        self.assertNotIn("summary", out[0], "no gist yet → the client's two-line clamp fallback")

    def test_same_body_sent_twice_joins_the_row_closest_in_time(self):
        idx = {"m1": _row("m1", 100), "m2": _row("m2", 5000)}
        ts = "1970-01-01T01:23:00.000Z"                   # epoch 4980 — nearest m2
        out = self._hydrate([_send_ev(ts=ts)], idx, {"m2": "the later send's gist"})
        self.assertEqual(out[0]["mid"], "m2")
        self.assertEqual(out[0]["summary"], "the later send's gist")

    def test_the_same_words_to_several_sessions_join_each_its_own_letter(self):
        # a manager's broadcast: calls of one message, so every letter is as near in time; one of them was read (2026-12-28)
        ids = {"web": "11111111-2222-3333-4444-00000000000a", "api": "11111111-2222-3333-4444-00000000000b"}
        km.NAMES.mkdir(parents=True, exist_ok=True)
        for name, sid in ids.items():
            (km.NAMES / sid).write_text(name + "\t/tmp\t#9cd2ff\t#0c1a2e\n")
        idx = {"m1": dict(_row("m1", 100), toId=ids["web"], read=101), "m2": dict(_row("m2", 100), toId=ids["api"]),
               "m3": dict(_row("m3", 100), toId="peer:TESTHOST", toName="TESTHOST:web", relayed=102)}
        def card(to, ts="1970-01-01T00:01:40.000Z"):
            ev = dict(_send_ev(ts=ts), input=json.dumps({"to": to, "body": BODY}))
            c = self._hydrate([ev], idx, {})[0]
            return c["mid"], c.get("receipt")
        self.assertEqual(card("web"), ("m1", {"read": 101}))
        self.assertEqual(card("api"), ("m2", None), "nobody has read api's letter: web's receipt is not its own")
        self.assertEqual(card(ids["api"]), ("m2", None), "a peer named by its id")
        self.assertEqual(card("TESTHOST:web"), ("m3", {"relayed": 102, "remote": True}), "a session on another host")
        self.assertEqual(card("renamed-since")[0], "m1", "no letter is to that name now: the nearest, as before")
        idx.update(m4=dict(_row("m4", 100), toId="peer:TESTHOST", toName="TESTHOST:db"), m5=dict(_row("m5", 100), toId="22222222-2222-3333-4444-00000000000c"))
        for to, mid in (("22222222-2222", "m5"), ("thishost:api", "m2"), ("db", "m4")):
            self.assertEqual(card(to)[0], mid, "a short id, this host's name in front, another host's session by its bare name: %s" % to)
        # the names are today's: an old card joins the letter of its own time, whoever has that name since
        idx = {"m1": dict(_row("m1", 100), toId=ids["api"], read=101), "m2": dict(_row("m2", 9000), toId=ids["web"])}
        self.assertEqual(card("web"), ("m1", {"read": 101}))
        self.assertEqual(card("api", "1970-01-01T02:30:00.000Z"), ("m2", None))

    def test_no_matching_row_leaves_the_card_plain(self):
        out = self._hydrate([_send_ev()], {"m9": _row("m9", 100, body="a different message")}, {})
        self.assertNotIn("mid", out[0])
        self.assertNotIn("summary", out[0])


if __name__ == "__main__":
    unittest.main()

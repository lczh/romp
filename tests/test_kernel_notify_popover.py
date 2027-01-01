#!/usr/bin/env python3
"""The bell popover (2026-09-05): the bell's tap opens a small anchored card whose rows are the
switches ONE tap used to flip together, plus the turn-finished switch and a test button.

What these pin, by layer:

  * the store — "*turns" is a second reserved key in notify-cards.json: GET/POST /notify-turns
    read and flip it, its own shell push repaints every dashboard, and the prune that drops ids
    whose card left the feed keeps BOTH reserved keys.
  * the test button — POST /push/test sends ONE notification to the asking device's subscription
    and returns the push service's answer {ok, status, detail}; an unknown endpoint says so; a
    dead one (404/410) is pruned exactly like the fan-out prunes it; missing crypto is the same
    loud 500 the subscribe route gives. _push_post is the one HTTP path under both; _push_send_one
    keeps its prune semantics (False on 404/410 ONLY) on top of it. Since 2026-09-06 the test is
    ADDRESSED to the session the shell had in front (sid + host, the chat pane's active tab): the
    payload carries it under kind test so the tap comes back there like a turn's, the body names
    it, and the answer echoes sid + name for the popover's result line; no sid is the old probe.
  * the turn-finished push — _turn_notify_tick fires on a session's turn-end KEY moving (the Stop
    hook's lastStopAt, or a STOPPED states/ transition), only with the master AND the switch on
    and the session unmuted, with a silent first-sight baseline; the event travels to trusted
    peers the bell-event way. Since 2026-09-10 it fires for the HUMAN's turns only: the Stop hook
    stamps who opened the turn beside the settle (lastTurnOpener, sdk_backend) and an end the CLI
    or romp opened by itself (a subagent's task notification, a scheduled prompt, a peer's message,
    a nudge) is skipped without spending the buzz claim. Since 2026-10-11 the opener is decided at
    the turn's OPEN (a turn the CLI opens with nothing romp fed is never the human's) and anything but
    "human" on an SDK registry buzzes nothing; an explicit session "on" beats both switches.
  * the one-buzz-per-turn-end rule — _buzz_claim: the bell event and the turn push both claim
    (sid, turn-end key); the first to file buzzes and the other yields; bell events never
    suppress each other; a sid-less event always passes.
  * the shell — the popover markup (four rows), the menu TOKENS with their dark fallbacks, the
    theme blocks that define them, the Escape chain, the WS repaint, and the bell glyph reading
    THIS device (master AND subscribed).

Synthetic only: placeholder sids, the notes-api demo sessions (web/api), invented reply text.
"""
import asyncio
import io
import json
import os
import threading
import time
import unittest
from unittest import mock
from romp_load import load_source
import tempfile

HERE = os.path.dirname(os.path.realpath(__file__))
BIN = os.path.join(os.path.dirname(HERE), "bin")

# Hermetic state BEFORE the loads (the webpush test's 2026-08-08 lesson: a raw run must never
# touch the live push store or rotate the real VAPID key).
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()
os.environ.pop("ROMP_STATE_DIR", None)
load_source("romp_event_model", os.path.join(BIN, "romp-event-model"))
jd = load_source("romp_judge", os.path.join(BIN, "romp-judge"))
from pathlib import Path
_STATE_TD = tempfile.TemporaryDirectory()
jd.STATE = Path(_STATE_TD.name)
os.environ["ROMP_KERNEL_NO_OPEN"] = "1"
os.environ.setdefault("ROMP_SERVE_TOKEN", "test-token-DO-NOT-USE")
km = load_source("romp_kernel_notify_popover", os.path.join(BIN, "romp-kernel"))
# the SDK backend, for the Stop hook's half of the turn-opener stamp (TurnOpenerStamp)
sb = load_source("romp_sdk_backend_turn_opener", os.path.join(BIN, "romp_sdk_backend.py"))

SID_WEB = "11111111-2222-4333-8444-555555555501"
SID_API = "11111111-2222-4333-8444-555555555502"


def _serve_get(path, headers=None):
    h = km.Handler.__new__(km.Handler)
    h.client_address = ("127.0.0.1", 0)
    h.headers = dict(headers or {})
    h.path = path
    h.command = "GET"
    h.request_version = "HTTP/1.1"
    h.wfile = io.BytesIO()
    h.rfile = io.BytesIO()
    h.close_connection = True
    captured = {}
    h.send_response = lambda code, *a: captured.__setitem__("status", code)
    h.send_header = lambda k, v: None
    h.end_headers = lambda: None
    h.log_message = lambda *a: None
    h.do_GET()
    return captured.get("status"), h.wfile.getvalue()


def _reset_store():
    for name in ("notify-cards.json", "push-subscriptions.json", "session-flags.json"):
        try:
            (jd.STATE / name).unlink()
        except OSError:
            pass
    km._notify_cards_cache.clear()
    km._TURN_PREV.clear()
    km._PUSH_BUZZED.clear()


class _LoopbackMixin:
    @classmethod
    def setUpClass(cls):
        from http.server import ThreadingHTTPServer
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), km.Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def _post(self, path, body, token=True, raw=None):
        import urllib.request, urllib.error
        headers = {"Content-Type": "application/json"}
        if token:
            headers["X-Romp-Token"] = km.TOKEN
        data = raw if raw is not None else json.dumps(body).encode()
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path),
                                     method="POST", data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()


class TurnSwitchStore(_LoopbackMixin, unittest.TestCase):
    """GET/POST /notify-turns — the turn-finished switch's kernel half, a second reserved key
    beside the master in notify-cards.json."""

    def setUp(self):
        _reset_store()

    def test_default_off_and_gated(self):
        status, _ = _serve_get("/notify-turns")
        self.assertEqual(status, 403, "behind the serve token like every page")
        status, body = _serve_get("/notify-turns", headers={"X-Romp-Token": km.TOKEN})
        self.assertEqual((status, json.loads(body)), (200, {"on": False}))
        self.assertFalse(km._notify_turns_on())

    def test_post_flips_persists_and_broadcasts_its_own_message(self):
        sent = []
        with mock.patch.object(km, "_send_to_app", side_effect=lambda app, m: sent.append((app, m))):
            code, body = self._post("/notify-turns", {"on": True})
        self.assertEqual((code, json.loads(body)), (200, {"ok": True, "on": True}))
        self.assertTrue(km._notify_turns_on())
        self.assertEqual(json.loads((jd.STATE / "notify-cards.json").read_text()), {"*turns": True},
                         "persisted beside the master, as its own key")
        self.assertIn(("shell", {"type": "notifyTurns", "on": True}), sent,
                      "every open dashboard's row repaints — a distinct message, so the master's stays as it was")
        # the master is untouched by the turn switch, in both directions
        self.assertFalse(km._notify_all_on())
        code, _ = self._post("/notify-turns", {"on": False})
        self.assertEqual(code, 200)
        self.assertFalse(km._notify_turns_on())
        self.assertEqual(km._notify_cards(), {}, "off deletes the key rather than pinning False")

    def test_post_requires_token_and_refuses_garbage(self):
        code, _ = self._post("/notify-turns", {"on": True}, token=False)
        self.assertEqual(code, 403)
        code, _ = self._post("/notify-turns", None, raw=b"not json")
        self.assertEqual(code, 400)
        self.assertFalse(km._notify_turns_on())

    def test_prune_keeps_both_reserved_keys(self):
        km._set_notify_all(True)
        km._set_notify_turns(True)
        km._set_notify_card("%s:g1" % SID_WEB, False, SID_WEB)     # a mute, kept while its card lives
        km._prune_notify_cards({"%s:g1" % SID_WEB})
        self.assertEqual(km._notify_cards(), {"*": True, "*turns": True, "%s:g1" % SID_WEB: False})
        km._prune_notify_cards(set())                              # the card left the feed
        self.assertEqual(km._notify_cards(), {"*": True, "*turns": True},
                         "neither reserved key is a card; only card ids prune")

    def test_the_turn_key_never_reads_as_a_card(self):
        km._set_notify_turns(True)
        cards = km._notify_cards()
        # the master is off, so no card is effectively armed — the turn key must not leak into that
        self.assertFalse(km._notify_card_effective(cards, "%s:g1" % SID_WEB, SID_WEB))


class PushPost(unittest.TestCase):
    """_push_post against a real loopback push service double — status and detail as the caller
    would see them; _push_send_one's prune rule on top."""

    @classmethod
    def setUpClass(cls):
        from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
        cls.script = {"status": 201, "body": b""}

        class Svc(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self.rfile.read(n)
                self.send_response(cls.script["status"])
                self.send_header("Content-Length", str(len(cls.script["body"])))
                self.end_headers()
                self.wfile.write(cls.script["body"])

            def log_message(self, *a):
                pass

        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), Svc)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def _sub(self):
        return {"endpoint": "http://127.0.0.1:%d/send/dev-1" % self.port,
                "keys": {"p256dh": "k", "auth": "a"}}

    def _post(self, status, body=b""):
        type(self).script = {"status": status, "body": body}
        with mock.patch.object(km, "_webpush_encrypt", return_value=b"ciphertext"), \
             mock.patch.object(km, "_vapid_auth", return_value="vapid t=x, k=y"):
            return km._push_post(self._sub(), b"{}")

    def test_accepted_reports_the_2xx(self):
        status, detail = self._post(201)
        self.assertEqual(status, 201)
        self.assertTrue(detail)

    def test_a_refusal_carries_status_and_the_services_reason(self):
        status, detail = self._post(403, b'{"reason":"BadJwtToken"}')
        self.assertEqual(status, 403)
        self.assertIn("BadJwtToken", detail, "the service's own reason reaches the user")

    def test_no_answer_is_status_zero_with_the_error(self):
        with mock.patch.object(km, "_webpush_encrypt", return_value=b"x"), \
             mock.patch.object(km, "_vapid_auth", return_value="vapid t=x, k=y"):
            status, detail = km._push_post({"endpoint": "http://127.0.0.1:1/x",
                                            "keys": {"p256dh": "k", "auth": "a"}}, b"{}")
        self.assertEqual(status, 0)
        self.assertTrue(detail)

    def test_send_one_prunes_on_404_and_410_only(self):
        # the fan-out's contract, unchanged by the refactor: False = dead subscription, and NOTHING
        # else — a 5xx, a 403, a timeout all keep the subscription
        outcomes = {404: False, 410: False, 201: True, 403: True, 500: True, 0: True}
        for status, keep in outcomes.items():
            with mock.patch.object(km, "_push_post", return_value=(status, "x")):
                self.assertEqual(km._push_send_one(self._sub(), b"{}"), keep, status)


class PushTestRoute(_LoopbackMixin, unittest.TestCase):
    """POST /push/test over the real handler: one notification to the asking device, the push
    service's answer back."""

    def setUp(self):
        _reset_store()
        self.ep = "https://push.example.net/send/dev-test"
        km._save_push_subs({self.ep: {"endpoint": self.ep, "keys": {"p256dh": "k", "auth": "a"}}})

    def _test(self, outcome):
        with mock.patch.object(km, "_vapid_keys", return_value=(None, "pub")), \
             mock.patch.object(km, "_push_post", return_value=outcome) as pp:
            code, body = self._post("/push/test", {"endpoint": self.ep})
        return code, json.loads(body), pp

    def test_accepted(self):
        code, res, pp = self._test((201, "Created"))
        self.assertEqual(code, 200)
        self.assertEqual(res, {"ok": True, "status": 201, "detail": "Created"})
        # ONE send, to THIS subscription, a plain title and one sentence
        (sub, payload), _ = pp.call_args
        self.assertEqual(sub["endpoint"], self.ep)
        d = json.loads(payload.decode())
        # ONE title rule (the user 2026-09-09): "Romp: <session>" with a session in front, a bare
        # "Romp" without one; the body stays what it was. Was the lowercase "romp" for both.
        self.assertEqual(d["title"], "Romp")
        self.assertEqual(d["body"], "Test notification — this device is set up.")
        # preview reconciliation with #940: the tap payload rides `data` (kind test, no sid) and a tag
        self.assertLessEqual(set(d), {"title", "body", "tag", "data", "sid"}, "a test carries no sid to jump to and no badge")
        self.assertFalse(d.get("sid"))
        self.assertEqual(d["data"]["kind"], "test")
        self.assertFalse(d["data"].get("sid"))
        self.assertNotIn("badge", d)

    def test_addressed_to_the_session_you_were_looking_at(self):
        # the user 2026-09-06: press the button on one session, switch away, tap, come back to it.
        # The shell sends the chat pane's active tab; the payload carries it under kind test, the
        # body names it, and the answer echoes sid + name for the popover's result line
        with mock.patch.object(km, "_vapid_keys", return_value=(None, "pub")), \
             mock.patch.object(km, "_push_post", return_value=(201, "Created")) as pp, \
             mock.patch.object(km, "_name_of", side_effect=lambda s: "web" if s == SID_WEB else None):
            code, body = self._post("/push/test", {"endpoint": self.ep, "sid": SID_WEB, "host": ""})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body), {"ok": True, "status": 201, "detail": "Created", "sid": SID_WEB, "name": "web"})
        (sub, payload), _ = pp.call_args
        self.assertEqual(sub["endpoint"], self.ep)
        d = json.loads(payload.decode())
        self.assertEqual(d["title"], "Romp: web", "the session the tap comes back to, in the title too")
        self.assertEqual(d["body"], "Test notification — tap to come back to web.")
        self.assertEqual(d["sid"], SID_WEB)
        self.assertEqual(d["tag"], "romp:" + SID_WEB)
        # a turn's routing shape under kind test: the shell POSTs /reveal for the sid, no card to scroll to
        pid = d["data"].pop("pid")   # the kernel's handle on this push to this device (2026-09-09, the ledger — test_kernel_webpush's PushLedger): minted per send, so checked by shape and against the row it filed
        self.assertRegex(pid, r"^[A-Za-z0-9_-]{22}$")
        self.assertEqual([r["sid"] for r in km._push_ledger() if r["pid"] == pid], [SID_WEB], "the row the pid names is this push's")
        self.assertEqual(d["data"], {"sid": SID_WEB, "host": "", "kind": "test", "cardId": "",
                                     "url": "/?push-reveal=%s&push-pid=%s" % (SID_WEB, pid),   # the deep link carries the pid (2026-09-10): on Apple the link IS the tap, and the page settles the row it lands
                                     "name": "web"})   # the same name the answer carries (2026-09-09: the ledger row files it, so the kernel's lines can name the session)
        self.assertNotIn("badge", d, "the count rides its own push")

    def test_every_test_push_leaves_a_line_in_the_kernel_log(self):
        # 2026-09-08: a phone's test tap brought romp forward and nothing more, and the journal could not say
        # whether the test had carried a session — this route logged nothing. One stderr line per test push: the
        # session clipped (none when the shell attached none; a federated one keeps its host prefix), the
        # endpoint's host only, and the push service's answer; an unsubscribed endpoint logs too
        import contextlib
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf), \
             mock.patch.object(km, "_vapid_keys", return_value=(None, "pub")), \
             mock.patch.object(km, "_push_post", return_value=(201, "Created")), \
             mock.patch.object(km, "_name_of", return_value=None):
            self._post("/push/test", {"endpoint": self.ep})
            self._post("/push/test", {"endpoint": self.ep, "sid": SID_WEB, "host": ""})
            self._post("/push/test", {"endpoint": self.ep, "sid": "boxa:" + SID_API, "host": "boxa"})
            self._post("/push/test", {"endpoint": "https://push.example.net/send/nobody"})
        lines = [l for l in buf.getvalue().splitlines() if l.startswith("[push] test")]
        self.assertEqual(lines, ["[push] test sid=none endpoint=push.example.net: 201",
                                 "[push] test sid=%s endpoint=push.example.net: 201" % SID_WEB[:8],
                                 "[push] test sid=boxa:%s endpoint=push.example.net: 201" % SID_API[:8],
                                 "[push] test sid=none endpoint=push.example.net: not subscribed"])
        self.assertNotIn(SID_WEB, buf.getvalue(), "ids clipped: enough to match rows, never the whole id")

    def test_a_federated_session_keeps_its_prefix_and_falls_back_to_the_short_id(self):
        # a remote session's name lives at its origin kernel; with no snapshot of that kernel's
        # list and no label from the shell, ours knows only the id and says so rather than
        # inventing one — the prefixed id and the host ride the routing block as-is
        with mock.patch.object(km, "_vapid_keys", return_value=(None, "pub")), \
             mock.patch.object(km, "_push_post", return_value=(201, "Created")) as pp, \
             mock.patch.object(km, "_name_of", return_value=None):
            code, body = self._post("/push/test", {"endpoint": self.ep, "sid": "boxa:" + SID_API, "host": "boxa"})
        self.assertEqual(code, 200)
        res = json.loads(body)
        self.assertEqual((res["sid"], res["name"]), ("boxa:" + SID_API, SID_API[:8]))
        d = json.loads(pp.call_args[0][1].decode())
        self.assertEqual(d["body"], "Test notification — tap to come back to %s." % SID_API[:8])
        self.assertEqual(d["title"], "Romp: " + SID_API[:8], "the title wears the same stand-in the body does")
        self.assertEqual((d["data"]["sid"], d["data"]["host"], d["data"]["kind"]), ("boxa:" + SID_API, "boxa", "test"))

    def _snapshot(self, host, names):
        """Seed the supervisor's per-host snapshot the way its poll files it (sids + names)."""
        with km._remotes_lock:
            km._remotes[host] = {"host": host, "kernel_port": 1, "local_port": 1, "status": "up",
                                 "sids": list(names), "names": dict(names)}
        self.addCleanup(lambda: km._remotes.pop(host, None))

    def test_a_remote_sessions_name_comes_from_the_kernels_own_snapshot_of_that_host(self):
        # the user 2026-09-06, whose test notification for a session on another machine named its
        # short id: the kernel DOES know that name — the tunnel supervisor polls every attached
        # host's /sessions (id + name) for the wake-router's map — so the notification and the
        # popover's result line read it from there, host-prefixed the way the dashboard shows it.
        # The shell's label is display text of last resort and loses to the kernel's own copy.
        self._snapshot("boxa", {SID_API: "api"})
        with mock.patch.object(km, "_vapid_keys", return_value=(None, "pub")), \
             mock.patch.object(km, "_push_post", return_value=(201, "Created")) as pp, \
             mock.patch.object(km, "_name_of", return_value=None):
            code, body = self._post("/push/test", {"endpoint": self.ep, "sid": "boxa:" + SID_API, "host": "boxa",
                                                   "label": "boxa:stale-label"})
        self.assertEqual(code, 200)
        res = json.loads(body)
        self.assertEqual((res["sid"], res["name"]), ("boxa:" + SID_API, "boxa:api"))
        d = json.loads(pp.call_args[0][1].decode())
        self.assertEqual(d["body"], "Test notification — tap to come back to boxa:api.")
        # the TITLE wears the session name alone (the user 2026-09-09: the host is not their
        # concern — the tap carries the routing in `data`); the body and the popover's result
        # line keep the host-prefixed name the merged dashboard shows
        self.assertEqual(d["title"], "Romp: api")
        self.assertNotIn("boxa", d["title"])
        self.assertEqual(d["data"]["name"], "boxa:api", "the routing block (#1157) carries the form the body and the popover echo wear")

    def test_the_shells_label_stands_in_when_the_kernel_has_no_name_for_the_id(self):
        # no snapshot for that host (never polled, or a kernel too old to file names): the tab's own
        # label — the user's UI text, display-only — beats a bare short id
        with mock.patch.object(km, "_vapid_keys", return_value=(None, "pub")), \
             mock.patch.object(km, "_push_post", return_value=(201, "Created")) as pp, \
             mock.patch.object(km, "_name_of", return_value=None):
            code, body = self._post("/push/test", {"endpoint": self.ep, "sid": "boxa:" + SID_API, "host": "boxa",
                                                   "label": "  boxa:api\n(paused) "})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["name"], "boxa:api (paused)", "trimmed and flattened, otherwise verbatim")
        d = json.loads(pp.call_args[0][1].decode())
        self.assertEqual(d["body"], "Test notification — tap to come back to boxa:api (paused).")
        # the title takes the label WHOLE: it is the user's own tab text, not a host:name the kernel composed,
        # so there is no host to strip from it (only a snapshot-resolved remote name loses its prefix in the title)
        self.assertEqual(d["title"], "Romp: boxa:api (paused)")
        self.assertEqual(d["data"]["name"], "boxa:api (paused)", "the routing block carries the same stand-in")
        # a local session keeps the registry's name even when the label disagrees (the registry is authoritative)
        with mock.patch.object(km, "_vapid_keys", return_value=(None, "pub")), \
             mock.patch.object(km, "_push_post", return_value=(201, "Created")), \
             mock.patch.object(km, "_name_of", side_effect=lambda s: "web" if s == SID_WEB else None):
            code, body = self._post("/push/test", {"endpoint": self.ep, "sid": SID_WEB, "host": "", "label": "renamed"})
        self.assertEqual(json.loads(body)["name"], "web")

    def test_the_label_is_a_capped_string_or_a_400(self):
        with mock.patch.object(km, "_vapid_keys", return_value=(None, "pub")), \
             mock.patch.object(km, "_push_post", return_value=(201, "Created")) as pp, \
             mock.patch.object(km, "_name_of", return_value=None):
            code, _ = self._post("/push/test", {"endpoint": self.ep, "sid": "boxa:" + SID_API, "label": 5})
            self.assertEqual(code, 400)
            code, _ = self._post("/push/test", {"endpoint": self.ep, "sid": "boxa:" + SID_API, "label": ["x"]})
            self.assertEqual(code, 400)
            code, body = self._post("/push/test", {"endpoint": self.ep, "sid": "boxa:" + SID_API, "label": "x" * 500})
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(body)["name"], "x" * km.PUSH_LABEL_MAX, "long UI text is clipped, not refused")
        self.assertLessEqual(km.PUSH_LABEL_MAX, 80)
        # the title wears the SAME clipped stand-in (#1157's clip meets #1155's title rule through one lookup,
        # _push_session_names): an unclipped 500-char title over a clipped body would be two names for one session
        d = json.loads(pp.call_args[0][1].decode())
        self.assertEqual(d["title"], "Romp: " + "x" * km.PUSH_LABEL_MAX)
        self.assertEqual(d["data"]["name"], "x" * km.PUSH_LABEL_MAX, "the routing block carries the name the body wears")

    def test_without_a_sid_the_probe_is_what_it_was(self):
        code, res, pp = self._test((201, "Created"))
        self.assertEqual(res, {"ok": True, "status": 201, "detail": "Created"}, "no session, no sid or name echoed")
        d = json.loads(pp.call_args[0][1].decode())
        self.assertEqual(d["body"], "Test notification — this device is set up.")
        self.assertEqual(d["data"]["url"], "/", "nowhere to land: the tap just brings romp forward")

    def test_a_sid_or_host_that_is_not_a_string_is_a_400(self):
        code, _ = self._post("/push/test", {"endpoint": self.ep, "sid": 5})
        self.assertEqual(code, 400)
        code, _ = self._post("/push/test", {"endpoint": self.ep, "sid": SID_WEB, "host": ["boxa"]})
        self.assertEqual(code, 400)

    def test_a_refusal_comes_back_verbatim(self):
        code, res, _ = self._test((403, "Forbidden: {\"reason\":\"BadJwtToken\"}"))
        self.assertEqual(code, 200)
        self.assertEqual(res["ok"], False)
        self.assertEqual(res["status"], 403)
        self.assertIn("BadJwtToken", res["detail"])
        self.assertIn(self.ep, km._push_subs(), "a refusal short of dead keeps the subscription")

    def test_a_dead_subscription_is_pruned_and_says_so(self):
        code, res, _ = self._test((410, "Gone"))
        self.assertEqual((code, res["ok"], res["status"]), (200, False, 410))
        self.assertIn("removed", res["detail"])
        self.assertNotIn(self.ep, km._push_subs(), "the same prune the fan-out applies")

    def test_no_answer_is_status_zero(self):
        _, res, _ = self._test((0, "URLError: timed out"))
        self.assertEqual((res["ok"], res["status"]), (False, 0))
        self.assertIn("timed out", res["detail"])

    def test_an_unknown_endpoint_says_not_subscribed(self):
        with mock.patch.object(km, "_push_post") as pp:
            code, body = self._post("/push/test", {"endpoint": "https://push.example.net/send/other"})
        self.assertEqual(code, 200)
        res = json.loads(body)
        self.assertEqual((res["ok"], res["status"]), (False, 0))
        self.assertIn("isn't subscribed", res["detail"])
        pp.assert_not_called()

    def test_missing_crypto_is_the_loud_500(self):
        # the package really unimportable (None in sys.modules for every cryptography module, the
        # kernel's cache reset), not a sentinel: the body is the one message every push route answers,
        # with the package and the command for this checkout (test_kernel_webpush pins the rest)
        import sys
        hidden = {k: None for k in list(sys.modules) if k == "cryptography" or k.startswith("cryptography.")}
        hidden["cryptography"] = None
        km._PUSH_CRYPTO[0] = None
        try:
            with mock.patch.dict(sys.modules, hidden):
                code, body = self._post("/push/test", {"endpoint": self.ep})
        finally:
            km._PUSH_CRYPTO[0] = None
        self.assertEqual(code, 500)
        self.assertIn("'cryptography'", body)
        self.assertIn(str(km.ROOT / "bin" / "romp-sdk-setup"), body)
        self.assertEqual(body, km._push_crypto_missing())

    def test_gated_and_validated(self):
        code, _ = self._post("/push/test", {"endpoint": self.ep}, token=False)
        self.assertEqual(code, 403)
        code, _ = self._post("/push/test", {})
        self.assertEqual(code, 400)
        code, _ = self._post("/push/test", None, raw=b"nope")
        self.assertEqual(code, 400)


class RemoteNames(unittest.TestCase):
    """Where the kernel's copy of a remote session's name comes from (2026-09-06): the tunnel
    supervisor already GETs each attached host's /sessions through the -L tunnel every pass for the
    wake-router's host↔sid map; the same rows carry `name`, so the poll files both beside each
    other on the host's row and _remote_name_of reads that snapshot."""

    def _serve_rows(self, rows):
        from http.server import HTTPServer, BaseHTTPRequestHandler
        body = json.dumps(rows).encode()

        class Svc(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), Svc)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.shutdown)
        return srv.server_address[1]

    def test_the_poll_returns_the_rows_and_the_ids_are_read_off_them(self):
        port = self._serve_rows([{"id": SID_API, "name": "api", "state": "ready"},
                                 {"id": SID_WEB, "name": "web"}, {"nope": 1}, "junk"])
        r = {"host": "boxa", "local_port": port, "token": ""}
        rows = km._poll_remote_sessions(r)
        self.assertEqual([x["id"] for x in rows], [SID_API, SID_WEB], "id-bearing dict rows only")
        self.assertEqual(r["_probe"], "ok")
        self.assertEqual(km._poll_remote_sids(r), [SID_API, SID_WEB], "the sid list is unchanged for its callers")
        self.assertEqual(km._remote_names(rows), {SID_API: "api", SID_WEB: "web"})
        self.assertEqual(km._remote_names([{"id": SID_API, "name": 7}, {"id": SID_WEB}]), {},
                         "a row without a string name files nothing — never a coined one")

    def test_the_supervisor_files_names_beside_sids(self):
        import inspect
        src = inspect.getsource(km._tunnel_supervisor)
        self.assertIn('r["sids"] = sids', src)
        self.assertIn('r["names"] = _remote_names(rows)', src, "same poll, same locked write as the sids")
        self.assertIn("rows = _poll_remote_sessions(r) if up else None", src, "ONE GET per pass, not a second one for names")

    def test_remote_name_of_reads_the_snapshot_and_says_nothing_otherwise(self):
        with km._remotes_lock:
            km._remotes["boxa"] = {"host": "boxa", "sids": [SID_API], "names": {SID_API: "api"}}
            km._remotes["boxb"] = {"host": "boxb", "sids": [SID_WEB]}          # an older row: no names filed
        self.addCleanup(lambda: (km._remotes.pop("boxa", None), km._remotes.pop("boxb", None)))
        self.assertEqual(km._remote_name_of("boxa", SID_API), "api")
        self.assertIsNone(km._remote_name_of("boxa", SID_WEB))
        self.assertIsNone(km._remote_name_of("boxb", SID_WEB))
        self.assertIsNone(km._remote_name_of("nohost", SID_WEB))


def _stamp_stop(sid, t, opener="human"):
    """The Stop hook's ledger stamp — the SDK session's authoritative turn-end fact. `opener` is the
    lastTurnOpener the hook stamps beside it (2026-09-10; a human's turn unless a test says otherwise);
    None leaves the field off, an older ledger's shape."""
    d = jd.STATE / "sdk"
    d.mkdir(parents=True, exist_ok=True)
    reg = {"lastStopAt": int(t)}
    if opener is not None:
        reg["lastTurnOpener"] = opener
    (d / (sid + ".json")).write_text(json.dumps(reg))


def _append_state(sid, state, t):
    d = jd.STATE / "states"
    d.mkdir(parents=True, exist_ok=True)
    with open(d / (sid + ".jsonl"), "a") as f:
        f.write(json.dumps({"t": int(t), "state": state}) + "\n")


def _transcript(sid, text):
    p = jd.STATE / ("transcript-%s.jsonl" % sid[-2:])
    rec = {"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}}
    p.write_text(json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n" + json.dumps(rec) + "\n")
    return str(p)


class TurnFinishedPush(unittest.TestCase):
    """_turn_notify_tick: a session's turn-end key moving is the event; both switches gate it."""

    def setUp(self):
        _reset_store()
        for p in (jd.STATE / "sdk", jd.STATE / "states"):
            for f in p.glob("*") if p.exists() else []:
                f.unlink()
        self.path = _transcript(SID_WEB, "Done: the login flow now redirects to the notes list.\n\nDetails below.")
        self.alive = [{"sid": SID_WEB, "name": "web", "path": self.path}]
        self.live = {SID_WEB: {"state": "waiting"}}

    def _tick(self):
        pushed, fwd = [], []
        with mock.patch.object(km, "_alive_sessions", return_value=self.alive), \
             mock.patch.object(km, "_push_notify", side_effect=lambda *a, **k: pushed.append((a, k))), \
             mock.patch.object(km, "_push_forward", side_effect=lambda evs: fwd.append(evs)):
            fired = km._turn_notify_tick(time.time(), self.live)
        return fired, pushed, fwd

    def test_first_sight_is_a_silent_baseline_then_a_new_end_fires(self):
        km._set_notify_all(True)
        km._set_notify_turns(True)
        _stamp_stop(SID_WEB, 1000)
        fired, pushed, fwd = self._tick()
        self.assertEqual((fired, pushed, fwd), ([], [], []), "existing state is status, not news")
        _stamp_stop(SID_WEB, 1001)
        fired, pushed, fwd = self._tick()
        # the title is "Romp: <session>" (the user 2026-09-09: one title rule for every kind; a turn end
        # is not a needs-you) — was the bare session name. The body stays the first line it said.
        self.assertEqual(fired, [{"title": "Romp: web", "body": "Done: the login flow now redirects to the notes list.",
                                  "sid": SID_WEB, "kind": "turn"}])   # preview reconciliation with #940: the kind rides to peers
        (args, kw), = pushed
        self.assertEqual(args, ("Romp: web", "Done: the login flow now redirects to the notes list.", SID_WEB))
        self.assertNotIn("badge", kw, "the count rides its own push")
        # the routing block's `name` (the ledger row files it, so the kernel's lines can name the session) is the session name
        # the title was built from — NOT the title: "Romp: web" is not a session
        self.assertEqual(kw, {"kind": "turn", "name": "web"})
        self.assertEqual(fwd, [fired], "the same event travels to trusted peers, the bell-event way")
        # the same key again is nothing new
        self.assertEqual(self._tick()[0], [])

    def test_both_switches_must_be_on(self):
        _stamp_stop(SID_WEB, 1000)
        self._tick()                                       # baseline
        for master, turns in ((False, False), (True, False), (False, True)):
            km._set_notify_all(master)
            km._set_notify_turns(turns)
            _stamp_stop(SID_WEB, 1001 + int(master) + 2 * int(turns))
            self.assertEqual(self._tick()[0], [], (master, turns))
        km._set_notify_all(True)
        km._set_notify_turns(True)
        _stamp_stop(SID_WEB, 1010)
        self.assertEqual(len(self._tick()[0]), 1, "…and with both on the next end fires")

    def test_an_interrupt_settle_is_not_a_finished_turn(self):
        # a Stop press writes an idle row (romp's _record_idle, tagged by:interrupt) — the user's own
        # act, not a turn the session finished, so the fallback key must skip it (#937 fold). A session
        # with no lastStopAt in its ledger leaves the fallback to decide.
        km._set_notify_all(True)
        km._set_notify_turns(True)
        _append_state(SID_WEB, "working", 1000)
        self._tick()                                       # baseline
        d = jd.STATE / "states"
        with open(d / (SID_WEB + ".jsonl"), "a") as f:
            f.write(json.dumps({"t": 1001, "state": "idle", "by": "interrupt"}) + "\n")
        self.assertEqual(self._tick()[0], [], "the interrupt's settle is not a turn end")
        # a genuine stop the SESSION wrote (no `by`) does fire
        with open(d / (SID_WEB + ".jsonl"), "a") as f:
            f.write(json.dumps({"t": 1002, "state": "waiting"}) + "\n")
        self.assertEqual(len(self._tick()[0]), 1, "a real stopped transition still fires")

    def test_a_states_log_that_has_not_moved_is_not_reread(self):
        # the tick asks _turn_end_key for every alive session every pusher cycle; a states log whose
        # (mtime, size) is unchanged is answered from the memo, not re-scanned (#937 fold)
        km._set_notify_all(True); km._set_notify_turns(True)
        _append_state(SID_WEB, "waiting", 1000)
        self._tick()
        opens = {"n": 0}
        import builtins
        real_open = builtins.open
        target = str(jd.STATE / "states" / (SID_WEB + ".jsonl"))
        def counting_open(f, *a, **k):
            if str(f) == target:
                opens["n"] += 1
            return real_open(f, *a, **k)
        with mock.patch.object(builtins, "open", counting_open):
            for _ in range(5):
                self._tick()
        self.assertEqual(opens["n"], 0, "the unchanged states log is served from the memo, never re-opened")

    def test_switching_on_later_never_replays_old_ends(self):
        _stamp_stop(SID_WEB, 1000)
        self._tick()
        _stamp_stop(SID_WEB, 1001)                          # an end that happened while off
        self._tick()
        km._set_notify_all(True)
        km._set_notify_turns(True)
        self.assertEqual(self._tick()[0], [], "the memo advanced while off; nothing to replay")

    def test_an_explicit_on_beats_both_switches_off(self):
        # the user 2026-10-11: the turn switch is the default; a session set to Notify me notifies whatever it says
        km._set_notify_session(SID_WEB, True)
        _stamp_stop(SID_WEB, 1000)
        self._tick()
        for master, turns in ((False, False), (True, False), (False, True)):
            km._set_notify_all(master)
            km._set_notify_turns(turns)
            _stamp_stop(SID_WEB, 1001 + int(master) + 2 * int(turns))
            self.assertEqual(len(self._tick()[0]), 1, (master, turns))

    def test_no_choice_follows_the_switches_and_an_explicit_off_mutes_with_both_on(self):
        km._set_notify_all(True)
        _stamp_stop(SID_WEB, 1000)
        self._tick()
        _stamp_stop(SID_WEB, 1001)
        self.assertEqual(self._tick()[0], [], "no choice, the turn switch off: silent")
        km._set_notify_turns(True)
        km._set_notify_session(SID_WEB, False)
        _stamp_stop(SID_WEB, 1002)
        self.assertEqual(self._tick()[0], [], "an explicit Stop notifying mutes with both switches on")

    def test_a_muted_session_stays_quiet(self):
        km._set_notify_all(True)
        km._set_notify_turns(True)
        km._set_notify_session(SID_WEB, False)              # its own bell off = a mute under the master
        _stamp_stop(SID_WEB, 1000)
        self._tick()
        _stamp_stop(SID_WEB, 1001)
        self.assertEqual(self._tick()[0], [])

    def test_an_empty_reply_gets_a_plain_body(self):
        km._set_notify_all(True)
        km._set_notify_turns(True)
        self.alive[0]["path"] = str(jd.STATE / "no-such-transcript.jsonl")
        _stamp_stop(SID_WEB, 1000)
        self._tick()
        _stamp_stop(SID_WEB, 1001)
        self.assertEqual(self._tick()[0][0]["body"], "finished a turn")

    def test_the_fallback_key_counts_only_stopped_transitions(self):
        # a session without a Stop-hook ledger: states/ is the record — and a turn STARTING (working)
        # must never read as an end
        km._set_notify_all(True)
        km._set_notify_turns(True)
        _append_state(SID_WEB, "waiting", 1000)
        self.assertEqual(km._turn_end_key(SID_WEB), 1000)
        self._tick()                                        # baseline
        _append_state(SID_WEB, "working", 1001)
        self.assertEqual(km._turn_end_key(SID_WEB), 0, "a start is not an end")
        self.assertEqual(self._tick()[0], [])
        _append_state(SID_WEB, "waiting", 1002)
        self.assertEqual(len(self._tick()[0]), 1, "the stop after it is")

    def test_wired_into_the_pusher_cycle_after_the_feed_build(self):
        import inspect
        src = inspect.getsource(km._pusher_cycle_jobs)
        self.assertIn("_turn_notify_tick(now, live_map)", src)
        self.assertLess(src.index("_push_all(live_map=live_map)"), src.index("_turn_notify_tick(now, live_map)"),
                        "the feed builds first, so a same-settle bell event files its buzz first")


class TurnOpenerGate(unittest.TestCase):
    """The turn-finished push buzzes for the HUMAN's turns only (2026-09-10). A session running background
    subagents gets a harness-injected user-role turn per completion (the task notification), reacts to it,
    and that reaction's Stop stamped lastStopAt like any other end: ten buzzes in fifty minutes from one
    coordinating session, none about anything the user had asked at that moment. The Stop hook now stamps
    WHO opened the turn beside the settle (lastTurnOpener, sdk_backend) and the tick skips an end whose
    opener is not the human — without spending the buzz claim, so a bell event that turn raises keeps its
    buzz. Since 2026-10-11 only "human" buzzes: an SDK registry without the field, or with "unknown" (no
    open seen), buzzes nothing; a session with no SDK registry at all is a Codex session, whose every turn
    is a send through romp."""

    def setUp(self):
        _reset_store()
        for p in (jd.STATE / "sdk", jd.STATE / "states"):
            for f in p.glob("*") if p.exists() else []:
                f.unlink()
        km._set_notify_all(True)
        km._set_notify_turns(True)
        self.path = _transcript(SID_WEB, "The report is in; folding it into the plan.")
        self.alive = [{"sid": SID_WEB, "name": "web", "path": self.path}]

    def tearDown(self):
        km._set_notify_all(False)
        km._set_notify_turns(False)

    def _tick(self):
        pushed = []
        with mock.patch.object(km, "_alive_sessions", return_value=self.alive), \
             mock.patch.object(km, "_push_notify", side_effect=lambda *a, **k: pushed.append((a, k))), \
             mock.patch.object(km, "_push_forward"):
            fired = km._turn_notify_tick(time.time(), {SID_WEB: {"state": "waiting"}})
        return fired, pushed

    def test_a_turn_the_human_opened_buzzes_as_before(self):
        _stamp_stop(SID_WEB, 1000, opener="human")
        self._tick()                                                   # the baseline sighting
        _stamp_stop(SID_WEB, 1001, opener="human")
        fired, pushed = self._tick()
        self.assertEqual(len(fired), 1)
        self.assertEqual(pushed[0][0], ("Romp: web", "The report is in; folding it into the plan.", SID_WEB))

    def test_a_turn_a_task_notification_opened_is_silent_and_spends_no_claim(self):
        _stamp_stop(SID_WEB, 1000, opener="human")
        self._tick()
        _stamp_stop(SID_WEB, 1001, opener="injected")             # a subagent's completion, reacted to
        fired, pushed = self._tick()
        self.assertEqual((fired, pushed), ([], []), "nobody asked the user anything: no buzz")
        self.assertNotIn(SID_WEB, km._PUSH_BUZZED, "the claim is untouched…")
        self.assertTrue(km._buzz_claim(SID_WEB, 1001, "bell"), "…so a bell event that turn raises still buzzes")

    def test_the_memo_advances_past_silent_ends_and_the_next_human_end_fires_once(self):
        _stamp_stop(SID_WEB, 1000, opener="human")
        self._tick()
        for t in (1001, 1002, 1003):                                   # three completions, three reactions
            _stamp_stop(SID_WEB, t, opener="injected")
            self.assertEqual(self._tick()[0], [], t)
        _stamp_stop(SID_WEB, 1004, opener="human")
        self.assertEqual(len(self._tick()[0]), 1, "the human's next turn buzzes once; the silent ends never replay")
        self.assertEqual(self._tick()[0], [])

    def test_a_registry_without_the_field_or_an_unknown_open_buzzes_nothing(self):
        # only a turn a human opened may buzz (2026-10-11): before, a missing fact read as the human's, and so did a
        # turn the CLI opened by itself, since the label was never set for it
        _stamp_stop(SID_WEB, 1000, opener=None)
        self._tick()
        _stamp_stop(SID_WEB, 1001, opener=None)                        # a pre-field ledger: lastStopAt alone
        self.assertNotIn("lastTurnOpener", km._thread_reg(SID_WEB))
        self.assertEqual(self._tick()[0], [])
        _stamp_stop(SID_WEB, 1002, opener="unknown")                   # the hook saw no open (sdk_backend's stamp)
        self.assertEqual(self._tick()[0], [])

    def test_only_human_buzzes_and_a_session_without_an_sdk_registry_is_a_codex_sessions(self):
        _stamp_stop(SID_WEB, 1000, opener="human")
        self._tick()
        _stamp_stop(SID_WEB, 1001, opener=7)
        self.assertEqual(self._tick()[0], [])
        self.assertEqual(km._turn_opener({"lastTurnOpener": "injected"}), "injected")
        self.assertEqual(km._turn_opener({"lastTurnOpener": "human"}), "human")
        for junk in ({"lastStopAt": 5}, {"lastTurnOpener": None}, {"lastTurnOpener": "peer"}, {"lastTurnOpener": "unknown"}):
            self.assertEqual(km._turn_opener(junk), "unknown", junk)
        for none in ({}, None):                                        # no SDK registry: a Codex session, every turn a send
            self.assertEqual(km._turn_opener(none), "human", none)

    def test_a_codex_sessions_own_turns_buzz_and_a_letters_do_not(self):
        # it has no SDK registry entry and no states log: its backend keeps the end (CodexBackend.turn_end); without it none buzzed
        end, be = {}, type("Codex", (), {"turn_end": lambda self, sid: dict(end) if sid == SID_WEB else {}})()
        with mock.patch.object(km.Sessions, "backend_for", lambda sid: be):
            def at(t, opener):
                end.update(lastStopAt=t, lastTurnOpener=opener, lastHumanStopAt=t if opener == "human" else end.get("lastHumanStopAt", 0))
                return [e["sid"] for e in self._tick()[0]]
            self.assertEqual(self._tick()[0], [], "no turn yet")
            self.assertEqual(at(2000, "human"), [SID_WEB], "the first one is news too: nothing stood before it")
            self.assertEqual(self._tick()[0], [], "once")
            self.assertEqual(at(2001, "injected"), [], "a letter from another session opened it")
            self.assertEqual(at(2002, "human"), [SID_WEB])
            with mock.patch.object(be.__class__, "turn_end", side_effect=RuntimeError):
                self.assertEqual(self._tick()[0], [], "a backend that cannot say costs this session's word, not the pass")

    def test_one_codex_turn_end_is_one_sound_and_is_news_to_a_linked_machine(self):
        # the tick, a card's claim and the verdict on the filed event name the end by one key (review: the last two read 0)
        end = {"lastTurnOpener": "human"}
        be = type("Codex", (), {"turn_end": lambda self, sid: dict(end) if end.get("lastStopAt") else {}})()
        with mock.patch.object(km.Sessions, "backend_for", lambda sid: be):
            self._tick()
            end.update(lastStopAt=3000, lastHumanStopAt=3000)
            self.assertEqual(len(self._tick()[0]), 1)
            self.assertFalse(km._card_buzz_claim(SID_WEB, km._turn_end_key(SID_WEB)), "the card the same end completed comes without a sound")
            ev = [e for e in km._PUSH_RING if e.get("kind") == "turn"][-1]
            self.assertEqual(ev["turnKey"], 3000)
            self.assertEqual(km._push_event_verdict(ev), "current")
            end.update(lastStopAt=3001, lastHumanStopAt=3001)
            self.assertEqual(km._push_event_verdict(ev), "stale", "a newer end stands")
            self.assertTrue(km._card_buzz_claim(SID_WEB, km._turn_end_key(SID_WEB)))
            self.assertEqual(self._tick()[0], [], "and the other way round: the card rang for it")
            self.assertEqual(km._ckpt_settle_key(SID_WEB)[0], 0, "the checkpoints of a session without a Stop hook keep their own pace")

    def test_the_opener_and_the_settle_come_off_one_registry_read_and_the_gate_precedes_the_claim(self):
        # the pair is ONE Stop-hook write; reading the file twice could pair an older settle with a
        # newer turn's opener (a lost buzz on the race)
        import inspect
        src = inspect.getsource(km._turn_notify_tick)
        self.assertIn("reg = _thread_reg(sid)", src)
        self.assertIn("_turn_end_key(sid, reg)", src)
        self.assertLess(src.index("_turn_opener(reg)"), src.index('_buzz_claim(sid, key, "turn")'),
                        "the gate sits before the claim, so a silent end spends nothing")


class TurnOpenerStamp(unittest.TestCase):
    """The backend's half of the gate: who opened the turn is decided at the moment the turn OPENS, from the event that
    opened it (2026-10-11), never left over from an earlier turn. The feeder's POP from idle labels the turn by the text
    it fed (the human's words, or romp's own marker-carrying nudge / follow-up / notice / relayed mail). A turn frame the
    CLI streams while nothing romp fed is in flight is a turn the CLI opened itself: injected, unless it is the drain of
    a text romp fed (which the CLI took after the turn it was fed into ended), whose speaker it takes. A human text the
    CLI takes into a turn already running claims it at the take. Persisted in the registry (turnOpener), so a session
    object born mid-turn reads it back; the Stop hook stamps it beside lastStopAt, "unknown" when no open was seen.
    Until this, a turn the CLI opened kept the previous turn's label (the streamed-record mark it relied on never fired:
    the CLI does not stream the prompt record of a turn it opens itself), and on one machine in one day 237 of 524
    "human" turn ends had no text fed by romp: 222 opened by a background task's notification, 15 by a peer's message.
    Synthetic throughout: the notes-api demo session, invented prompt text."""

    NUDGE = "Where does this stand?\n\n<!-- romp-injected --><!-- romp-auto -->"
    MAIL = "<!-- romp-injected -->A message from api: the schema is merged."

    class AssistantMessage:
        def __init__(self):
            self.content, self.model, self.parent_tool_use_id, self.uuid = [], "claude-x", None, "a-1"
            self.error, self.usage = None, None

    class ResultMessage:
        pass

    class SystemMessage:
        def __init__(self, subtype, data=None):
            self.subtype, self.data = subtype, data or {}

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.be, self.sess = self._session(self.d)

    def _session(self, state_dir):
        be = sb.SdkBackend(state_dir, "/bin/true", lambda *a, **k: None, log=lambda *a, **k: None)
        sb.write_reg(Path(state_dir), SID_WEB, {"sid": SID_WEB, "name": "web", "cwd": "/tmp", "alive": True})
        return be, sb.SdkSession(be, sb.read_reg(Path(state_dir), SID_WEB))

    def _frame(self, msg, sess=None):
        sess = sess or self.sess
        sess._on_message(msg, self.AssistantMessage, self.ResultMessage, self.SystemMessage)

    def _cli_opens_a_turn(self, sess=None):
        """The CLI starts a turn of its own: its first streamed frame (an assistant message) with nothing romp fed in flight."""
        self._frame(self.AssistantMessage(), sess)

    def _settle(self, sess=None):
        """A turn's result, as far as the opener cares: nothing in flight, the twin cleared, a held text marked settled."""
        sess = sess or self.sess
        sess.inflight = 0
        sess._inflight_texts.clear()
        if sess._untaken is not None:
            sess._untaken["settled"] = True

    def _feed_mid_turn(self, text, cu="c-1", sess=None):
        """A text the feeder pops while a turn runs: held (untaken) and in the twin, as the pop leaves it."""
        sess = sess or self.sess
        sess._untaken = {"text": text, "item": text, "fresh": False, "settled": False, "qid": None, "cu": cu,
                         "t": int(time.time()), "off": None, "fsid": None}
        sess._inflight_texts.append(text)

    def _started(self, cu="c-1", sess=None):
        self._frame(sb.CommandLifecycle({"command_uuid": cu, "state": "started"}), sess)

    def _stop(self, sess=None):
        asyncio.run((sess or self.sess)._stop_hook({}, None, None))
        return sb.read_reg(Path(self.d), SID_WEB) or {}

    def test_fed_text_opener_reads_the_marker_in_its_comment_form_only(self):
        self.assertEqual(sb.fed_text_opener("fix the login redirect"), "human")
        self.assertEqual(sb.fed_text_opener("/compact"), "human")                 # the user's own button
        self.assertEqual(sb.fed_text_opener(self.NUDGE), "injected")
        self.assertEqual(sb.fed_text_opener(sb.RENAME_PING_HEAD + " to x"), "injected")
        self.assertEqual(sb.fed_text_opener("a typed note that mentions romp-injected in prose"), "human",
                         "the comment form only, the rule send()'s echo authoring follows")
        self.assertEqual(sb.fed_text_opener(""), "human")

    def test_the_humans_text_fed_from_idle_opens_the_turn_as_theirs_and_the_stop_stamps_it(self):
        self.sess._note_turn_opener(sb.fed_text_opener("fix the login redirect"), True)
        reg = self._stop()
        self.assertEqual(reg["lastTurnOpener"], "human")
        self.assertAlmostEqual(reg["lastStopAt"], time.time(), delta=30)
        self.assertEqual(reg["lastHumanStopAt"], reg["lastStopAt"], "the newest end of a turn a human opened, beside it")

    def test_a_nudge_fed_from_idle_opens_an_injected_turn(self):
        self.sess._note_turn_opener(sb.fed_text_opener(self.NUDGE), True)
        reg = self._stop()
        self.assertEqual(reg["lastTurnOpener"], "injected")
        self.assertNotIn("lastHumanStopAt", reg)

    def test_a_turn_the_cli_opens_itself_is_never_the_humans(self):
        # the bug: the previous turn was the human's, the CLI then opened one of its own (a background task finished, a
        # peer's message arrived, a scheduled prompt fired: the same event, a turn frame with nothing romp fed), and the
        # label stayed "human", so its end buzzed the phone
        for first in ("assistant", "init"):
            with self.subTest(first_frame=first):
                self.sess._note_turn_opener("human", True)
                self.assertEqual(self._stop()["lastTurnOpener"], "human")
                self._settle()
                with mock.patch.object(sb.asyncio, "ensure_future", side_effect=lambda c: c.close()):   # init's refreshes
                    self._frame(self.AssistantMessage() if first == "assistant" else self.SystemMessage("init"))
                self.assertEqual(self.sess.inflight, 1, "the CLI's own turn is counted, as before")
                self.assertEqual(self.sess._turn_opener, "injected")
                self.assertEqual(self._stop()["lastTurnOpener"], "injected")
                self._settle()

    def test_a_romp_injected_text_the_cli_runs_as_its_own_turn_is_injected(self):
        # relayed mail fed while the human's turn ran; that turn ended before the CLI took it, so the CLI ran it as a
        # turn of its own. Both roads to the take: the lifecycle `started` (then the turn frame) and, on a CLI without
        # lifecycle frames, the turn frame alone
        for lifecycle in (True, False):
            with self.subTest(lifecycle=lifecycle):
                self.sess._lifecycle = lifecycle
                self.sess._note_turn_opener("human", True)
                self.sess.inflight = 1
                self._feed_mid_turn(self.MAIL)
                self.assertEqual(self._stop()["lastTurnOpener"], "human", "the human's turn ends as theirs")
                self._settle()
                if lifecycle:
                    self._started()
                self._cli_opens_a_turn()
                self.assertEqual(self._stop()["lastTurnOpener"], "injected", "the mail's own turn is not")
                self.sess._untaken = None
                self._settle()

    def test_a_humans_text_the_cli_runs_as_its_own_turn_is_theirs(self):
        for lifecycle in (True, False):
            with self.subTest(lifecycle=lifecycle):
                self.sess._lifecycle = lifecycle
                self.sess._note_turn_opener("injected", True)              # a notification's turn is running
                self.sess.inflight = 1
                self._feed_mid_turn("and the tests?")
                self.assertEqual(self._stop()["lastTurnOpener"], "injected",
                                 "the text was not taken before that turn ended: it does not claim it")
                self._settle()
                if lifecycle:
                    self._started()
                self._cli_opens_a_turn()
                self.assertEqual(self._stop()["lastTurnOpener"], "human", "the turn that answers it is the human's")
                self.sess._untaken = None
                self._settle()

    def test_the_humans_text_spliced_into_a_cli_turn_makes_it_theirs(self):
        # the person asked during it and is answered in it, so its end IS news to them
        self.sess._lifecycle = True
        self._cli_opens_a_turn()
        self.assertEqual(self.sess._turn_opener, "injected")
        self._feed_mid_turn("and the tests?", cu="c-2")
        self.assertEqual(self.sess._turn_opener, "injected", "fed, not yet taken: nothing claimed at the pop")
        self._started(cu="c-2")
        self.assertEqual(self._stop()["lastTurnOpener"], "human")

    def test_a_nudge_spliced_into_the_humans_turn_leaves_it_theirs(self):
        self.sess._lifecycle = True
        self.sess._note_turn_opener("human", True)
        self.sess.inflight = 1
        self._feed_mid_turn(self.NUDGE)
        self._started()
        self.assertEqual(self._stop()["lastTurnOpener"], "human")

    def test_a_session_born_mid_turn_reads_the_opener_back(self):
        # a kernel restart while a hosted CLI runs the turn: the new session object never saw the open
        self.sess._note_turn_opener("human", True)
        self.assertEqual(sb.read_reg(Path(self.d), SID_WEB)["turnOpener"], "human", "persisted at the open")
        reborn = sb.SdkSession(self.be, sb.read_reg(Path(self.d), SID_WEB))
        self.assertEqual(reborn._turn_opener, "human")
        self.assertEqual(self._stop(reborn)["lastTurnOpener"], "human")

    def test_no_open_seen_stamps_unknown(self):
        self.assertIsNone(self.sess._turn_opener)
        reg = self._stop()
        self.assertEqual(reg["lastTurnOpener"], "unknown")
        self.assertEqual(km._turn_opener(reg), "unknown", "which buzzes nothing")

    def test_the_feeder_labels_only_a_text_fed_from_idle(self):
        import inspect
        src = inspect.getsource(sb.SdkSession._amain)
        i = src.index("self._note_turn_opener(fed_text_opener(item), True)")
        self.assertIn("if fresh:", src[i - 400:i])
        self.assertLess(src.index("fresh = item is not None"), i, "fresh (from idle, not mid-turn) is decided under the lock first")
        self.assertNotIn("_note_turn_opener", inspect.getsource(sb.SdkBackend._forward),
                         "the streamed record no longer labels a turn: the turn's own open does")

    def test_end_to_end_the_kernel_buzzes_for_the_humans_turns_only(self):
        # the backend's Stop hook writes the same STATE/sdk/<sid>.json the kernel's tick reads
        _reset_store()
        for p in (jd.STATE / "sdk", jd.STATE / "states"):
            for f in p.glob("*") if p.exists() else []:
                f.unlink()
        km._set_notify_all(True)
        km._set_notify_turns(True)
        self.addCleanup(lambda: (km._set_notify_all(False), km._set_notify_turns(False)))
        be, sess = self._session(str(jd.STATE))
        alive = [{"sid": SID_WEB, "name": "web", "path": _transcript(SID_WEB, "Folded the report in.")}]

        def stop_at(t):
            with mock.patch("time.time", return_value=float(t)):
                asyncio.run(sess._stop_hook({}, None, None))
            sess._mark("waiting")                                      # the settle that follows the Stop
            self._settle(sess)

        def tick():
            with mock.patch.object(km, "_alive_sessions", return_value=alive), \
                 mock.patch.object(km, "_push_notify"), mock.patch.object(km, "_push_forward"):
                return km._turn_notify_tick(time.time(), {SID_WEB: {"state": "waiting"}})

        sess._note_turn_opener(sb.fed_text_opener("start on the login flow"), True)
        stop_at(2000)
        tick()                                                         # the baseline sighting
        self.assertEqual(km._thread_reg(SID_WEB)["lastTurnOpener"], "human")
        # a subagent finished (or a peer wrote, or a scheduled prompt fired): the CLI opens the turn itself
        self._cli_opens_a_turn(sess)
        stop_at(2001)
        self.assertEqual(tick(), [], "the reaction's end is not news to the user")
        # romp's own nudge, fed from idle
        sess._note_turn_opener(sb.fed_text_opener(self.NUDGE), True)
        stop_at(2002)
        self.assertEqual(tick(), [])
        # relayed mail fed mid-turn and run by the CLI as its own turn
        self._cli_opens_a_turn(sess)
        self._feed_mid_turn(self.MAIL, sess=sess)
        stop_at(2003)
        tick()
        sess._lifecycle = True
        self._started(sess=sess)
        self._cli_opens_a_turn(sess)
        stop_at(2004)
        self.assertEqual(tick(), [], "a message the CLI ran as its own turn is not the human's")
        sess._untaken = None
        # the human's next message
        sess._note_turn_opener(sb.fed_text_opener("ship it"), True)
        stop_at(2005)
        self.assertEqual([f["body"] for f in tick()], ["Folded the report in."])


def _kill_quietly(pid):
    try:
        os.kill(pid, 9)
    except OSError:
        pass


class UnwatchedTurnEnd(unittest.TestCase):
    """A turn that ended while no kernel was listening (2026-10-14; plans/federated-push.md, "The feed across a restart").
    A hosted CLI keeps running across a kernel restart; the Stop hook of a turn it ends meanwhile waits at its host, and the
    host's hello names it among the requests still open when the restarted kernel attaches. The first hello of a session
    object hands those ids to the transport (which marks the Stop among them), the hook stamps the settle as unwatched
    (lastStopUnwatched beside lastStopAt) and retires the id, and the backend reports how many sessions still hold one
    (unwatched_pending: the kernel's restart catch-up waits on zero). The kernel's tick then counts that turn end into its
    restart's summary and files it as a gap event for a kernel pulling from it; before, it read as a fresh turn end and
    buzzed late. Synthetic: the notes-api demo session, invented reply text."""

    def setUp(self):
        _reset_store()
        for p in (jd.STATE / "sdk", jd.STATE / "states"):
            for f in p.glob("*") if p.exists() else []:
                f.unlink()
        self.be = sb.SdkBackend(str(jd.STATE), "/bin/true", lambda *a, **k: None, log=lambda *a, **k: None)
        sb.write_reg(jd.STATE, SID_WEB, {"sid": SID_WEB, "name": "web", "cwd": "/tmp", "alive": True})
        self.sess = sb.SdkSession(self.be, sb.read_reg(jd.STATE, SID_WEB))
        self.be.sessions[SID_WEB] = self.sess
        km._TURN_MISSED.clear()                              # nothing another case's restart left for the summary

    def hello(self, parked, told=()):
        """A host's hello for this session (an attach to the CLI it kept), naming the requests still open and the finished
        turns it answered itself (`told`; None: a host older than that report says nothing of them)."""
        import types
        self.sess._host_is_attach = True
        self.sess._host = types.SimpleNamespace(exit_info=None, ack_offset=0, end_grace=120.0, hello=None,
                                                _init_pending=False, detach_mode=False, unwatched=None)
        hello = {"host": {"pid": 9000, "start": "1.0", "version": self.be.code_version},
                 "cli": {"pid": 11, "start": "c", "fsid": SID_WEB}, "journal": {"next": 0},
                 "parked": list(parked), "inflight": 1}
        if told is not None:
            hello["selfAnswered"] = list(told)
        self.be._on_host_hello(self.sess, hello)

    def stop_at(self, t, rid=None):
        inp = {sb.UNWATCHED_STOP_KEY: rid} if rid else {}
        with mock.patch("time.time", return_value=float(t)):
            asyncio.run(self.sess._stop_hook(inp, None, None))
        return sb.read_reg(jd.STATE, SID_WEB) or {}

    def test_the_first_attach_watches_what_its_cli_held_and_the_stop_hook_stamps_it(self):
        self.hello(["req-held", "req-perm"])
        self.assertIs(self.sess._host.unwatched, self.sess._unwatched_rids, "one set, shared with the transport")
        self.assertEqual(self.be.unwatched_pending(), 1)
        self.sess._unwatched_rids.discard("req-perm")        # the transport handed the prompt over
        self.sess._note_turn_opener("human", True)
        reg = self.stop_at(3000, "req-held")
        self.assertEqual((reg["lastStopAt"], reg["lastStopUnwatched"], reg["lastHumanStopAt"]), (3000, 3000, 3000))
        self.assertEqual(self.be.unwatched_pending(), 0, "stamped: the restart's catch-up no longer waits on it")
        reg = self.stop_at(3009)
        self.assertEqual((reg["lastStopAt"], reg["lastStopUnwatched"]), (3009, 3000),
                         "the next turn's settle is an ordinary one: the mark names the settle it was stamped with")

    def test_only_the_first_attach_of_a_life_watches(self):
        self.hello(["req-held"])
        self.hello(["req-held"])                             # a reconnect before the catch-up finished: still watched
        self.assertEqual(self.sess._unwatched_rids, {"req-held"})
        self.sess._unwatched_rids.clear()                    # handed over and stamped
        self.hello(["req-new"])                              # a later attach (a host's re-exec): a request held a moment
        self.assertEqual(self.sess._unwatched_rids, set())   # by a handover is not one the restart missed
        self.assertEqual(self.be.unwatched_pending(), 0)

    def test_a_session_object_rebuilt_mid_life_is_no_restarts(self):
        # the review of #230: "first attach" was per session OBJECT, so a session rebuilt mid-run (its thread ended, a new
        # object attached to the same host) took a Stop the host held for those seconds for a turn that ended during a
        # restart, and the summary said "restarted" with no restart. It is per session for the kernel's life now
        self.hello([])                                       # this life's first hello for the session
        self.sess = sb.SdkSession(self.be, sb.read_reg(jd.STATE, SID_WEB))
        self.be.sessions[SID_WEB] = self.sess
        self.hello(["req-held"])
        self.assertEqual((self.sess._unwatched_rids, self.be.unwatched_pending()), (set(), 0),
                         "an ordinary turn end, a few seconds late, as before")

    def test_a_finished_turn_its_host_answered_itself_is_stamped_from_the_hello(self):
        # the host answers a Stop hook it held past its bound with no kernel attached, so no kernel ran that hook and the
        # turn end was never stamped; the first cut compared clocks (the old exit against the new process's start) to
        # guess whether that could have happened. The host now reports each in its hello, and the attach stamps it
        self.sess._note_turn_opener("human", True)
        self.stop_at(5000)
        told = [{"rid": "req-1", "event": "Stop", "t": 5400.5}, {"rid": "req-0", "event": "SubagentStop", "t": 5500}]
        self.hello([], told=told)
        reg = sb.read_reg(jd.STATE, SID_WEB)
        self.assertEqual((reg["lastStopAt"], reg["lastStopUnwatched"], reg["lastHumanStopAt"], reg["lastTurnOpener"]),
                         (5400, 5400, 5400, "human"), "the Stop's own moment, as a turn that ended while no kernel listened")
        self.stop_at(5600)
        self.hello([], told=told)                            # every hello repeats the report
        self.assertEqual(sb.read_reg(jd.STATE, SID_WEB)["lastStopAt"], 5600, "a moment the settle has passed stamps nothing")
        self.assertEqual(self.be.catchup_unreported(), {}, "a host that reports needs no clock")

    def test_a_host_too_old_to_report_is_named_for_the_kernel_to_judge(self):
        with mock.patch("time.time", return_value=7000.0):
            self.hello([], told=None)
        self.assertEqual(self.be.catchup_unreported(), {SID_WEB: 7000.0})

    def test_a_reattach_that_ends_without_a_hello_or_a_session_that_ends_holding_one_is_lost(self):
        self.be._boot_attach_set = {SID_WEB, SID_API}
        self.hello(["req-held"])
        self.assertEqual(self.be.catchup_lost(), {SID_API: "its session could not be reconnected after the restart"})
        self.assertEqual(self.be.unwatched_pending(), 1)

        async def ends():
            raise RuntimeError("the connection dropped")
        with mock.patch.object(self.sess, "_amain", ends), mock.patch.object(self.sess, "_release_hold_at_exit"), \
             mock.patch.object(self.be, "_on_session_gone"):
            self.sess._run()                                 # its thread ends before the held Stop was answered
        self.assertEqual(self.be.unwatched_pending(), 0, "the catch-up does not wait on a session that is gone")
        self.assertEqual(self.be.catchup_lost()[SID_WEB],
                         "its session ended before this kernel had recorded a finished turn its host held")

    def test_a_held_turn_ends_hook_that_fails_before_recording_it_is_uncountable_loudly(self):
        # the review of #233: the hook raising before its stamp (here: the awaiting overlay's write) left the id held, so
        # the restart's catch-up waited on it for good, with no line anywhere
        self.hello(["req-held"])
        logged = []
        with mock.patch.object(sb, "append_awaiting", side_effect=OSError(28, "No space left on device")), \
             mock.patch.object(self.be, "_log", side_effect=lambda m, **k: logged.append((m, k))):
            with self.assertRaises(OSError):
                asyncio.run(self.sess._stop_hook({sb.UNWATCHED_STOP_KEY: "req-held"}, None, None))
        self.assertEqual(self.be.unwatched_pending(), 0, "the catch-up does not wait on it")
        self.assertEqual(self.be.catchup_lost()[SID_WEB], "a finished turn its host held could not be recorded (its hook "
                                                          "failed, or its registry would not read)")
        self.assertTrue(any("was not recorded; its count is unknown" in m and k.get("problem") for m, k in logged), logged)

    def test_a_session_that_gave_up_reconnecting_owes_its_held_turn_end_to_the_next_attach(self):
        # the review of #233: an attach that reached the host and then gave up (its initialize never answered, or its
        # thread ended) left the session's first hello spent, so the attach a later send makes read the same held Stop
        # as an ordinary one and buzzed that downtime turn end late. The held ids are owed to the next attach of the life
        self.hello(["req-held", "req-perm"])

        async def ends():
            raise RuntimeError("the initialize was never answered")
        with mock.patch.object(self.sess, "_amain", ends), mock.patch.object(self.sess, "_release_hold_at_exit"), \
             mock.patch.object(self.be, "_on_session_gone"):
            self.sess._run()
        self.assertIn(SID_WEB, self.be.catchup_lost(), "this restart's count is unknown for it")
        self.sess = sb.SdkSession(self.be, sb.read_reg(jd.STATE, SID_WEB))   # a send revives it
        self.be.sessions[SID_WEB] = self.sess
        self.hello(["req-held", "req-perm", "req-new"])
        self.assertEqual(self.sess._unwatched_rids, {"req-held", "req-perm"},
                         "still owed: the Stop among them is counted into a summary, never delivered late")
        self.assertIs(self.sess._host.unwatched, self.sess._unwatched_rids)

    def test_a_failed_boot_reconcile_closes_the_catch_up_at_once(self):
        # the review of #233: the reconcile failing before its re-attach phase left nothing to settle, and the catch-up
        # waited for attaches that never started
        self.assertIsNone(self.be.catchup_failed())
        with mock.patch.object(sb, "_OurIds", side_effect=RuntimeError("the census fell over")), \
             mock.patch.object(self.be, "_lease_watch_start"), mock.patch.object(self.be, "_start_test_root_sweep"):
            self.be._boot_reconcile([sb.read_reg(jd.STATE, SID_WEB)])
        self.assertEqual(self.be.catchup_failed(), "the boot reconcile failed (RuntimeError)")

    def test_ending_a_session_interrupts_an_attach_still_waiting_for_its_hello(self):
        # the review of #233: the kill shut the session down but never interrupted its hung connect, and the host kept the
        # CLI the user was ending
        import types
        aborted = []
        self.sess._host = types.SimpleNamespace(hello=None, abort_connect=lambda why: aborted.append(why), end_grace=120.0)
        self.sess.loop = types.SimpleNamespace(call_soon_threadsafe=lambda f, *a: f(*a))
        with mock.patch.object(self.be, "_end_host_by_lease") as end:
            self.be.kill(SID_WEB)
        self.assertEqual(aborted, ["the session was ended"])
        end.assert_called_once_with(SID_WEB)

    def test_a_reattach_stuck_on_a_live_silent_host_is_named(self):
        import types
        self.be._boot_attach_set = {SID_WEB}
        self.sess._host = types.SimpleNamespace(hello=None, hello_probes=1)
        self.assertEqual(self.be.catchup_stuck(), [], "one probe: an answer may still come")
        self.sess._host.hello_probes = 2
        self.assertEqual(self.be.catchup_stuck(), [SID_WEB])

    def _cli_and_lease(self, start=None, tag=None, argv=None):
        """A stand-in CLI (a process of its own, carrying a state tag in its environment as every session CLI does: this
        kernel's unless `tag` says otherwise) and a host lease naming it by pid and start time, held by a live, beating host
        (this process). The default stand-in is this Python, not /bin/sleep: on macOS `ps -E` shows no environment for a
        system binary (SIP), so a `sleep` stand-in's tag could not be read, the kernel rightly refused to end it, and
        the tests that must see it ended failed there while the ones that must see it spared passed for the wrong reason
        (2026-11-25). The tag is checked readable before the test leans on it, after a bounded wait: Popen returns once
        the child's exec has closed its descriptors, which on Linux is before the new image's environment is set up, so
        /proc/<pid>/environ can read empty for a moment (CI, 2026-11-25)."""
        import subprocess
        import sys
        env = dict(os.environ, **{sb.STATE_TAG_ENV: tag or sb.state_tag_of(jd.STATE)})
        cli = subprocess.Popen(argv or [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True,
                               env=env)
        self.addCleanup(lambda: (cli.poll() is None and cli.kill(), cli.wait()))
        deadline = time.monotonic() + 5
        while sb.proc_env_value(cli.pid, sb.STATE_TAG_ENV) is None and time.monotonic() < deadline:  # loop-ok: bounded test wait
            time.sleep(0.02)
        self.assertEqual(sb.proc_env_value(cli.pid, sb.STATE_TAG_ENV), env[sb.STATE_TAG_ENV],
                         "the stand-in's environment reads back")
        lease = {"sid": SID_WEB, "fsid": SID_WEB, "name": "web", "pid": cli.pid,
                 "start": start or sb.proc_start(cli.pid),
                 "holder": {"pid": os.getpid(), "start": sb.proc_start(os.getpid()), "kind": "host"}, "t": time.time()}
        sb.write_lease(jd.STATE, lease)
        self.addCleanup(lambda: sb.lease_path(jd.STATE, SID_WEB).unlink(missing_ok=True))
        return cli, lease

    def _host(self, answer):
        """The session's host socket, served on a thread: `answer(conn)` is what the host does with one connection."""
        import socket
        import threading as th
        path = str(sb._ht().host_sock(jd.STATE, SID_WEB))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen(4)
        self.addCleanup(lambda: (srv.close(), os.path.exists(path) and os.unlink(path)))

        def serve():
            try:
                while True:
                    c, _ = srv.accept()
                    answer(c)
            except OSError:
                return
        th.Thread(target=serve, daemon=True).start()

    def _end(self):
        said = []
        with mock.patch.object(self.be, "_log", side_effect=lambda m, **k: said.append(m)):
            self.be._end_host_or_cli(SID_WEB)
            self.be._end_threads[SID_WEB].join(30)
        return said

    def test_an_end_its_host_cannot_confirm_ends_the_cli_itself_by_its_exact_identity(self):
        # the review of #235: ending a session whose host stayed stalled past the 5 s bound left the CLI running, still
        # spending if mid-turn, until the host's idle bound
        cli, lease = self._cli_and_lease()
        self._host(lambda c: c.recv(65536))              # takes the attach, never answers
        said = self._end()
        self.assertIsNotNone(cli.wait(10), "the CLI is ended")
        self.assertTrue(any("did not confirm the end" in m and "was ended directly" in m for m in said), said)

    def test_a_copied_state_kernels_end_kills_nothing_and_refuses_loudly(self):
        # the review of #238: a lab kernel over a COPIED state directory holds the live session's lease, pid and start time
        # included, so the lease alone would have it end the live kernel's CLI (the 2026-09-23 incident class). The CLI's
        # own state tag must be this kernel's, the rule every reaper keeps
        for tag in ("0123456789abcdef", None):
            with self.subTest(tag=tag):
                cli, lease = self._cli_and_lease(tag=tag or "not-a-tag")
                said = []
                with mock.patch.object(self.be, "_log", side_effect=lambda m, **k: said.append(m)):
                    self.assertFalse(self.be._end_cli_directly(SID_WEB, lease, "no answer within 5 s"))
                self.assertIsNone(cli.poll(), "never signaled")
                self.assertTrue(any("was NOT ended" in m and "cannot prove it started it" in m for m in said), said)

    def test_a_direct_end_never_hits_a_process_the_lease_does_not_name_exactly(self):
        cli, lease = self._cli_and_lease(start="not its start time")   # a reused pid: the start time differs
        with mock.patch.object(self.be, "_log"):
            self.assertFalse(self.be._end_cli_directly(SID_WEB, lease, "no answer within 5 s"))
        self.assertIsNone(cli.poll(), "never signaled")

    def test_a_second_end_waits_for_this_kernels_own_instead_of_forcing(self):
        # the review of #238: a thread resolved and its parent ended within the first end's grace (or two end requests)
        # met a host still attached to THIS kernel's own ending connection: its `busy` was taken for a host that could not
        # confirm the end, and the CLI's tree was killed mid-shutdown with a false host.end-forced row
        import threading as th
        cli, lease = self._cli_and_lease()
        me = self.be._kernel_identity()
        self._host(lambda c: (c.recv(65536), c.sendall(sb._ht().sh.encode_frame({"t": "busy", "kernel": me})), c.close()))

        def own_end():                                   # this kernel's first end, under way: the host ends its CLI
            time.sleep(0.5)
            sb.lease_path(jd.STATE, SID_WEB).unlink(missing_ok=True)
        first = th.Thread(target=own_end, daemon=True)
        first.start()
        self.be._ending_threads = {SID_WEB: first}
        said = self._end()
        self.assertIsNone(cli.poll(), "nothing forced: the first end carries it")
        self.assertTrue(any("this kernel's own end of the session carried it" in m for m in said), said)
        self.assertFalse(any("was ended directly" in m for m in said), said)

    def test_a_host_held_by_another_kernel_is_never_forced(self):
        cli, lease = self._cli_and_lease()
        self._host(lambda c: (c.recv(65536), c.sendall(sb._ht().sh.encode_frame({"t": "busy", "kernel": {"pid": 7}})),
                              c.close()))
        said = self._end()
        self.assertIsNone(cli.poll(), "another kernel's session: its own end applies")
        self.assertTrue(any("another kernel (pid 7) is attached" in m for m in said), said)

    def test_a_forced_end_ends_exactly_the_cli_as_a_normal_end_would(self):
        # the review of #238: the forced end reused the orphan reaper, which stops the CLI's whole scope and tree, so a job
        # the session had started with nohup or setsid died with it, which a normal end (stdin closed, the CLI killed after
        # its grace) never does
        import sys
        kid = os.path.join(str(jd.STATE), "kid.pid")
        code = ("import os, subprocess, sys, time\n"
                "p = subprocess.Popen(['sleep', '60'], start_new_session=True)\n"
                "open(sys.argv[1], 'w').write(str(p.pid))\n"
                "time.sleep(60)\n")
        cli, lease = self._cli_and_lease(argv=[sys.executable, "-c", code, kid])
        for _ in range(200):                             # loop-ok: the stand-in writes its child's pid once it has one
            if os.path.exists(kid) and open(kid).read().strip():
                break
            time.sleep(0.02)
        child = int(open(kid).read())
        self.addCleanup(lambda: _kill_quietly(child))
        with mock.patch.object(self.be, "_log"):
            self.assertTrue(self.be._end_cli_directly(SID_WEB, lease, "no answer within 5 s"))
        self.assertIsNotNone(cli.wait(10), "the CLI is ended")
        os.kill(child, 0)                                # raises if the setsid job was killed with it

    def test_a_held_turn_end_the_registry_would_not_take_is_uncountable(self):
        # the review of #235: a registry that would not read made the stamp a silent skip, and the held id was retired
        # as if the turn end were on record
        self.hello(["req-held"])
        sb._reg_path(jd.STATE, SID_WEB).write_text("{ torn")
        with mock.patch.object(self.be, "_log"):
            asyncio.run(self.sess._stop_hook({sb.UNWATCHED_STOP_KEY: "req-held"}, None, None))
        self.assertEqual(self.be.unwatched_pending(), 0)
        self.assertIn("could not be recorded", self.be.catchup_lost()[SID_WEB])

    def test_a_comment_thread_is_left_out_of_the_catch_up(self):
        # it notifies nothing (the kernel's turn tick and card diff never read one): its re-attach is not waited on, its
        # held requests hold nothing, and its loss is not a "may have been missed" (the review of #235)
        thread = "11111111-2222-4333-8444-555555555577"
        sb.write_reg(jd.STATE, thread, {"sid": thread, "name": "web: a comment", "cwd": "/tmp", "alive": True,
                                        "threadOf": SID_WEB})
        t = sb.SdkSession(self.be, sb.read_reg(jd.STATE, thread))
        t._unwatched_rids = {"req-thread"}
        self.be.sessions[thread] = t
        self.be._boot_attach_set = {SID_WEB, thread}
        self.be._boot_attach_frozen = True
        self.be._catchup_lost[thread] = "its session ended before this kernel had recorded a finished turn its host held"
        self.assertEqual(self.be.unwatched_pending(), 0)
        self.assertEqual(sorted(self.be.catchup_lost()), [SID_WEB])
        self.assertEqual(self.be.catchup_attaching(), [SID_WEB])
        self.be._boot_attach_settled_sids.add(SID_WEB)
        self.assertEqual(self.be.catchup_attaching(), [], "the thread's re-attach holds nothing")

    def test_end_to_end_the_kernel_never_buzzes_it_late_and_files_it_as_a_gap_event(self):
        km._set_notify_all(True)
        km._set_notify_turns(True)
        self.addCleanup(lambda: (km._set_notify_all(False), km._set_notify_turns(False)))
        alive = [{"sid": SID_WEB, "name": "web", "path": _transcript(SID_WEB, "Folded the report in.")}]

        def tick():
            pushed = []
            with mock.patch.object(km, "_alive_sessions", return_value=alive), \
                 mock.patch.object(km, "_push_notify", side_effect=lambda *a, **k: pushed.append((a, k))), \
                 mock.patch.object(km, "_push_forward"), mock.patch.object(km, "_self_host", return_value="boxa"), \
                 mock.patch.dict(km._PUSH_CATCHUP, {"done": True}), io.StringIO() as sink, \
                 mock.patch.object(km.sys, "stderr", sink):
                return km._turn_notify_tick(time.time(), {SID_WEB: {"state": "waiting"}}), pushed

        self.sess._note_turn_opener("human", True)
        self.stop_at(4000)
        tick()                                               # the baseline sighting
        self.hello(["req-held"])                             # the restarted kernel attaches; the host held a finished turn
        self.stop_at(4007, "req-held")
        fired, pushed = tick()
        self.assertEqual(fired, [], "not buzzed one by one, late")
        self.assertEqual(pushed, [(("Romp: missed notifications", "boxa restarted · 1 session finished a turn", ""),
                                   {"kind": "missed"})])
        with km._push_ring_cond:
            ev = dict(km._PUSH_RING[-1])
        self.assertEqual((ev["kind"], ev["sid"], ev["turnKey"], ev.get("gap")), ("turn", SID_WEB, 4007, True))

    def test_the_constants_shared_across_modules_agree(self):
        ht = sb._ht()
        self.assertEqual(sb.UNWATCHED_STOP_KEY, ht.UNWATCHED_STOP_KEY)
        self.assertEqual(km.UNWATCHED_SELF_ANSWER_S, ht.sh.HOOK_SELF_ANSWER_S,
                         "the kernel vouches for a restart's count only within the bound after which a host answers a "
                         "held Stop hook itself")


class FirstLine(unittest.TestCase):
    def test_first_non_empty_line_clipped(self):
        self.assertEqual(km._first_line("\n\n  Shipped it.  \nmore"), "Shipped it.")
        self.assertEqual(km._first_line(""), "")
        long = "x" * 200
        out = km._first_line(long)
        self.assertEqual(len(out), 120)
        self.assertTrue(out.endswith("…"))


class OneBuzzPerTurnEnd(unittest.TestCase):
    """The no-double-buzz rule, both orders."""

    def setUp(self):
        _reset_store()
        for f in (jd.STATE / "sdk").glob("*") if (jd.STATE / "sdk").exists() else []:
            f.unlink()

    def test_turn_first_then_the_bell_event_yields(self):
        self.assertTrue(km._buzz_claim(SID_WEB, 1001, "turn"))
        self.assertFalse(km._buzz_claim(SID_WEB, 1001, "bell"), "the phone already buzzed for this stop")
        self.assertTrue(km._buzz_claim(SID_WEB, 1002, "bell"), "a later turn end is new information")

    def test_bell_first_then_the_turn_push_yields(self):
        self.assertTrue(km._buzz_claim(SID_WEB, 1001, "bell"))
        self.assertFalse(km._buzz_claim(SID_WEB, 1001, "turn"))
        self.assertTrue(km._buzz_claim(SID_WEB, 1002, "turn"))

    def test_bell_events_never_suppress_each_other(self):
        # two cards of one session moving in one build buzz twice — exactly as before the rule
        self.assertTrue(km._buzz_claim(SID_WEB, 1001, "bell"))
        self.assertTrue(km._buzz_claim(SID_WEB, 1001, "bell"))
        self.assertFalse(km._buzz_claim(SID_WEB, 1001, "turn"), "…and the turn push still yields to them")

    def test_sessions_are_independent_and_sidless_always_passes(self):
        self.assertTrue(km._buzz_claim(SID_WEB, 1001, "turn"))
        self.assertTrue(km._buzz_claim(SID_API, 1001, "bell"))
        self.assertTrue(km._buzz_claim("", 0, "bell"))
        self.assertTrue(km._buzz_claim("", 0, "bell"))

    def test_the_tick_yields_to_a_bell_claim(self):
        km._set_notify_all(True)
        km._set_notify_turns(True)
        path = _transcript(SID_WEB, "Which migration should I keep?")
        alive = [{"sid": SID_WEB, "name": "web", "path": path}]
        with mock.patch.object(km, "_alive_sessions", return_value=alive), \
             mock.patch.object(km, "_push_notify") as pn, \
             mock.patch.object(km, "_push_forward") as pf:
            _stamp_stop(SID_WEB, 1000)
            km._turn_notify_tick(time.time(), {SID_WEB: {}})            # baseline
            _stamp_stop(SID_WEB, 1001)
            # the judges ruled inside the same cycle: the card moved and its bell event filed first
            self.assertTrue(km._buzz_claim(SID_WEB, km._turn_end_key(SID_WEB), "bell"))
            self.assertEqual(km._turn_notify_tick(time.time(), {SID_WEB: {}}), [])
            pn.assert_not_called()
            pf.assert_not_called()

    def test_the_yielding_bell_push_still_carries_the_badge_quietly(self):
        # a card push that yields the BUZZ to an already-fired turn push must still deliver the badge,
        # QUIET: a closed installed app learns the needs-you count only from a push (#937 fold)
        import inspect
        src = inspect.getsource(km._build_feed_locked)   # the build body, under the single-flight lock (2026-09-14)
        self.assertIn('_push_notify(_t, _b, _sid, _badge, kind="card", card_id=_iid, quiet=True)', src,
                      "the yielding branch still pushes, with the badge, quiet")
        self.assertLess(src.index('quiet=True'), src.index('_push_notify(_t, _b, _sid, _badge, kind="card", card_id=_iid)'),
                        "the quiet yield sits in the claim-failed branch, above the normal push")

    def test_the_feed_path_claims_before_it_pushes(self):
        import inspect
        src = inspect.getsource(km._build_feed_locked)   # the build body, under the single-flight lock (2026-09-14)
        self.assertLess(src.index("_buzz_claim("), src.index('_push_notify(_t, _b, _sid, _badge, kind="card", card_id=_iid)'))
        self.assertLess(src.index("_system_notify(_t, _b)"), src.index("_buzz_claim("),
                        "the desktop notice is not the buzz and never yields")


class RelayOfTurnEvents(unittest.TestCase):
    def setUp(self):
        km._set_notify_all(True)                 # the receiver's switches must be on for a relay to land (#937 fold)
        km._set_notify_turns(True)

    def tearDown(self):
        km._set_notify_all(False)
        km._set_notify_turns(False)

    def test_a_turn_shaped_event_mirrors_with_the_origin_on_its_sid(self):
        # the relay touches the SID only (the federation test's contract): the title passes as the
        # origin composed it, the sid gains the origin so a tap routes through the merged dashboard
        with km._remotes_lock:
            km._remotes["boxa"] = {"host": "boxa", "kernel_port": 1, "local_port": 1, "token": "tok",
                                   "proc": None, "status": "up", "trust": "trusted"}
        try:
            raw = json.dumps({"origin": "boxa", "events": [{"title": "Romp: web", "body": "Done: shipped.", "sid": SID_WEB}]}).encode()
            h = km.Handler.__new__(km.Handler)
            h.client_address = ("127.0.0.1", 0)
            h.headers = {"X-Romp-Token": km.TOKEN, "Content-Length": str(len(raw))}
            h.path = "/push/relay"
            h.command = "POST"
            h.request_version = "HTTP/1.1"
            h.wfile = io.BytesIO()
            h.rfile = io.BytesIO(raw)
            h.close_connection = True
            h.send_response = lambda code, *a: None
            h.send_header = lambda k, v: None
            h.end_headers = lambda: None
            h.log_message = lambda *a: None
            with mock.patch.object(km, "_push_notify") as pn:
                h.do_POST()
            pn.assert_called_once()   # preview reconciliation with #940: kind/host ride as kwargs
            args, kw = pn.call_args
            self.assertEqual(args, ("Romp: web", "Done: shipped.", "boxa:" + SID_WEB))
            self.assertEqual(kw.get("host"), "boxa")
            self.assertNotIn("boxa", args[0] + args[1], "the host rides the routing, never the words")
        finally:
            with km._remotes_lock:
                km._remotes.pop("boxa", None)


class ShellPopover(unittest.TestCase):
    """The rendered landing: the popover's markup and skin, the wiring around it."""

    @classmethod
    def setUpClass(cls):
        cls.html = km._landing()

    def test_the_four_rows(self):
        h = self.html
        self.assertIn("id=rbell-back hidden", h)
        self.assertIn("id=rbell-pop role=dialog", h)
        for act in ("data-act=all", "data-act=dev", "data-act=turns"):
            self.assertIn("class=rbp-row %s role=switch" % act, h)
        # the master is labelled as the master (was "All devices", which beside "This device" read as
        # a scope choice rather than the switch the other two sit under — the user 2026-09-05)
        self.assertIn(">Notifications<", h)
        self.assertNotIn(">All devices<", h)
        self.assertIn(">This device<", h)
        self.assertIn(">Also when a turn finishes<", h)
        self.assertIn("id=rbp-test data-act=test>Send a test notification<", h)
        # the "why" under each switch — the master's: what off does, and that a bell set to Notify me beats it (2026-10-11)
        self.assertIn("The main switch: off silences every device subscribed to this romp, and this desktop, "
                      "except for sessions and cards you set to Notify me.", h)
        self.assertIn("Buzzes every time any session finishes a turn you started. With many sessions running, that is a "
                      "lot of buzzing; to hear only some, set those sessions to Notify me.", h)
        self.assertIn("id=rbp-test-out", h)

    def test_the_device_and_turn_rows_nest_under_the_master(self):
        h = self.html
        pop = h[h.index("<div id=rbell-pop"):h.index("<div class=rbp-div>")]
        # the nest opens right after the master row and closes right before the divider, holding
        # exactly the device and turns rows — a visible hierarchy, not three peers
        self.assertIn("</div></div><div class=rbp-nest><div class=rbp-row data-act=dev", pop)
        self.assertTrue(pop.endswith("</div></div></div>"), "the nest closes before the divider")
        self.assertEqual(pop.count("<div class=rbp-nest>"), 1)
        self.assertLess(pop.index("data-act=all"), pop.index("<div class=rbp-nest>"))
        self.assertLess(pop.index("<div class=rbp-nest>"), pop.index("data-act=dev"))
        self.assertLess(pop.index("data-act=dev"), pop.index("data-act=turns"))
        # one indent + one hairline, the popover's own hairline token (with its dark fallback, as
        # every token in this block carries — the token test below sweeps the same slice)
        self.assertIn(".rbp-nest{margin-left:10px;padding-left:4px;border-left:1px solid var(--menu-border,rgba(255,255,255,0.12))}", h)

    def test_master_off_dims_the_nested_rows_but_leaves_them_operable(self):
        js, h = km._LANDING_PUSH_JS, self.html
        # the class the JS toggles, from INSIDE paint() — the one function the boot fetch and the
        # kernel's notifyAll push both run, so the dim follows the master's live state with no
        # polling and no second source of truth
        paint = js[js.index("function paint(){"):js.index("window.__rompNotifyAllPaint=")]
        self.assertIn("pop.classList.toggle('master-off',!isOn)", paint)
        self.assertIn("window.__rompNotifyAllPaint=function(on){isOn=!!on;paint();}", js)
        # …and the rule it drives: the nested rows wear the wash .off and .busy already wear
        self.assertIn("#rbell-pop.master-off .rbp-nest>.rbp-row{opacity:.55}", h)
        self.assertIn(".rbp-row.off{opacity:.55;", h)
        self.assertIn(".rbp-row.busy{opacity:.55}", h)
        # dimmed is not disabled: no cursor or hover suppression on the dimmed rows, and no tap guard
        # reads master-off — a phone can be set up before the main switch goes on
        self.assertNotIn("master-off .rbp-nest>.rbp-row:hover", h)
        self.assertNotIn("master-off .rbp-nest>.rbp-row{opacity:.55;cursor", h)
        self.assertNotIn("master-off", js.replace("pop.classList.toggle('master-off',!isOn)", ""))
        # the device sub-line says the device is set up but nothing arrives — the devOn-and-master-off
        # branch, ahead of the plain devOn line so it wins while the master is off
        self.assertIn('else if(devOn&&!isOn)sub="This device is set up, but nothing arrives until the main switch is on.";', js)
        self.assertLess(js.index("else if(devOn&&!isOn)sub="), js.index('else if(devOn)sub="This browser gets a notification'))

    def test_the_test_result_adds_that_the_master_is_off(self):
        js = km._LANDING_PUSH_JS
        # the test ignores the switches on purpose (it asks "is this phone wired up?"); with the master
        # off, ONE sentence rides the result so a working test is not read as notifications working
        handler = js[js.index("if(act==='test')"):]
        line = "if(!isOn)testOut.textContent+=\" Real notifications won't arrive until the main switch is on.\";"
        self.assertIn(line, handler)
        self.assertEqual(js.count("Real notifications won't arrive"), 1, "one sentence, appended once")
        # appended AFTER the result line, inside the same then-handler, so every answer the push
        # service can give carries it
        self.assertLess(handler.index("'The push service accepted it.'"), handler.index(line))
        self.assertLess(handler.index(line), handler.index("},function(e){testOut.classList.add('bad')"))

    def test_the_test_is_addressed_to_the_session_in_front(self):
        js = km._LANDING_PUSH_JS
        # the shell reads the chat pane's ACTIVE TAB off the same-origin iframe's own DOM — the nodes
        # the mobile header's #mcur chip mirrors — rather than growing a second channel for one fact
        self.assertIn("function activeSession(){", js)
        self.assertIn("document.getElementById('f-chat')", js)
        self.assertIn("tb=d&&d.querySelector('#tabs')", js)
        self.assertIn("t=tb.querySelector('.tab.active[data-id]')", js)
        # a federated tab's id is host:sid, so the host is its prefix; a bare local id has none.
        # The tab's LABEL rides along too (2026-09-06): the kernel names the session from its own
        # registry or its snapshot of the owning host, and falls back to this — the user's own UI
        # text, display-only, clipped here as well as there
        self.assertIn("var i=id.indexOf(':');\nvar lab=t&&t.querySelector('.tab-label');\nreturn {sid:id,host:i>0?id.slice(0,i):'',label:", js)
        self.assertIn(".replace(/\\s+/g,' ').trim().slice(0,80),why:why,tabs:n}", js)   # flattened + clipped at the same cap the kernel applies; plus why an empty read is empty (2026-09-08)
        self.assertEqual(km.PUSH_LABEL_MAX, 80)
        # WHY an empty read is empty (2026-09-08): each miss has a name, and the chip's own first-tab
        # fallback is NOT taken here — the test attaches the session in front or none, never a guess
        for why in ("why='no-frame'", "why='no-doc'", "why='no-tabs'", "why='none-active'", "why='threw'"):
            self.assertIn(why, js)
        handler = js[js.index("if(act==='test')"):]
        # read AT the press, before the subscription lookup's await: the session you were looking
        # at, not the one you switch to while it sends — and filed at once as the trail's first row
        self.assertLess(handler.index("var at=activeSession();"), handler.index("sub().then("))
        self.assertLess(handler.index("diag('push-test',{sidAttached:!!at.sid,host:at.host,why:at.why,tabs:at.tabs});"), handler.index("sub().then("))
        self.assertIn("post('/push/test',{endpoint:s.endpoint,sid:at.sid,host:at.host,label:at.label})", handler)
        # on success with a session, ONE sentence says where the tap goes — in the kernel's words
        # (d.name, the name the notification body carries) — after the outcome, before the master-off note;
        # on success WITHOUT one, the line says so (2026-09-08): a plain probe must never pass for a landing test
        line = "if(ok&&d.name)testOut.textContent+=' Tapping it brings you back to '+d.name+'.';"
        none = "else if(ok)testOut.textContent+=' No session was attached — the tap will only bring romp forward.';"
        self.assertIn(line, handler)
        self.assertIn(none, handler)
        self.assertEqual(js.count("Tapping it brings you back to"), 1, "one sentence, appended once")
        self.assertEqual(js.count("No session was attached"), 1)
        self.assertLess(handler.index("'The push service accepted it.'"), handler.index(line))
        self.assertLess(handler.index(line), handler.index(none))
        self.assertLess(handler.index(none), handler.index("if(!isOn)testOut.textContent+="))

    def test_the_bell_opens_it_and_the_rows_are_the_switches(self):
        js = km._LANDING_PUSH_JS
        self.assertIn("open(bl)", js)
        self.assertNotIn("post('/notify-all',{on:want}).then(function(){\nisOn=want;paint();                       // the master flipped", js,
                         "the bell's own tap no longer flips the master")
        self.assertIn("if(act==='all')", js)
        self.assertIn("post('/notify-all',{on:want})", js)
        self.assertIn("if(act==='dev')", js)
        self.assertIn("Notification.requestPermission():null", js)      # still inside the tap's own stack
        self.assertIn("devSubscribe(perm0):devUnsubscribe()", js)
        self.assertIn("if(act==='turns')", js)
        self.assertIn("post('/notify-turns',{on:wantT})", js)
        self.assertIn("if(act==='test')", js)
        # the test is addressed to the session in front (2026-09-06): the endpoint AND the active
        # tab's sid/host ride the POST, so its tap comes back to that session — plus the tab's label,
        # the fallback name when the kernel holds none for the id
        self.assertIn("post('/push/test',{endpoint:s.endpoint,sid:at.sid,host:at.host,label:at.label})", js)
        # the test button acknowledges at once and self-restores; the answer lands under it
        self.assertIn("testBtn.disabled=true", js)
        self.assertIn("testBtn.textContent='Sending…'", js)
        self.assertIn("testBtn.disabled=false;testBtn.textContent=label", js)
        self.assertIn("'The push service accepted it.'", js)
        self.assertIn("This device isn't subscribed yet.", js)
        self.assertIn("'The push service refused it: '+d.status", js)

    def test_the_glyph_reflects_this_device_and_the_tooltip_names_the_off_half(self):
        js = km._LANDING_PUSH_JS
        self.assertIn("var lit=isOn&&(canPush?devOn:true)", js)
        self.assertIn("b.classList.toggle('on',lit)", js)
        self.assertIn("'Notifications off for all devices'", js)
        self.assertIn("'Notifications off on this device'", js)
        self.assertIn("'Notifications off — for all devices, and on this device'", js)
        # blocked / unavailable push is SAID, in the row, with the way back
        self.assertIn("perm()==='denied'", js)
        self.assertIn("Notifications are blocked for this site.", js)
        self.assertIn("add romp to the Home Screen first", js)
        self.assertIn("el.classList.contains('off'))return", js, "a blocked row does not fire the request")

    def test_dismissal_and_repaint_wiring(self):
        h = self.html
        self.assertIn("window.__rompCloseBellPop=close", h)
        self.assertIn("if(bp&&!bp.hidden&&window.__rompCloseBellPop){window.__rompCloseBellPop();closed=true;}", h,
                      "Escape closes it through the shell's shared chain")
        self.assertIn("if(e.target===back)close()", h, "an outside tap lands on the backdrop and closes")
        self.assertIn("m.type==='notifyTurns'&&window.__rompNotifyTurnsPaint", h)
        self.assertIn("readSwitch('/notify-turns',function(on){turnsOn=on;},3);", h, "the switch is read through readSwitch: a status check, a bounded retry")
        self.assertIn("z-index:205", h)

    def test_the_menu_tokens_with_their_dark_fallbacks(self):
        h = self.html
        # the shell defines the tokens (it loads no sheet) — dark byte-equal to styles.css's :root,
        # the light block in the light palette
        self.assertIn(":root{--menu-bg:#252526;--menu-fg:#cccccc;--menu-border:rgba(255,255,255,0.12);"
                      "--menu-hover:rgba(255,255,255,0.09);--radius-menu:6px;--shadow-menu:0 4px 12px rgba(0,0,0,0.35);"
                      "--check-bg:#1EA1EB}", h)
        self.assertIn("body.theme-light{--menu-bg:#FBF6EF;--menu-fg:#1F1E1D;--menu-border:rgba(0,0,0,0.12);"
                      "--menu-hover:rgba(0,0,0,0.06);--shadow-menu:0 4px 12px rgba(31,26,20,0.16);--check-bg:#C2410C}", h)
        pop = h[h.index("#rbell-pop{"):h.index("#rbp-test-out{")]
        self.assertIn("background:var(--menu-bg,#252526)", pop)
        self.assertIn("color:var(--menu-fg,#cccccc)", pop)
        self.assertIn("border:1px solid var(--menu-border,rgba(255,255,255,0.12))", pop)
        self.assertIn("border-radius:var(--radius-menu,6px)", pop)
        self.assertIn("box-shadow:var(--shadow-menu,0 4px 12px rgba(0,0,0,0.35))", pop)
        self.assertIn("background:var(--menu-hover,rgba(255,255,255,0.09))", pop)
        self.assertIn("font:12px/1.45 'Inter'", pop)
        self.assertIn(".rbp-sub{font-size:0.82em;opacity:.6}", pop)
        # no raw dark literal outside a var() fallback slot
        import re
        bare = re.sub(r"var\((--[\w-]+)\s*,\s*(?:[^()]|\([^()]*\))*\)", r"var(\1)", pop)
        for lit in ("#252526", "#cccccc", "rgba(255,255,255", "rgba(0,0,0,0.35)", "#1EA1EB"):
            self.assertNotIn(lit, bare, lit)
        self.assertIn("background:var(--accent)", pop, "the on-state pill is accent chrome")


# The bell's script, EXECUTED (the test_error_center.py pattern): node runs _LANDING_PUSH_JS against a
# hand-rolled DOM — the popover's nodes, the bells, and a chat iframe whose document is swapped per
# scenario — and presses the test button on each shape the phone can present. Pins what the press
# ATTACHES and what it SAYS, not the words of the popover: the active tab's id when the strip has one;
# none — filed with why — when the strip is still the boot window's placeholders (none active yet:
# the mobile chip shows the first tab then, its own fallback, and the test must not guess that one),
# when the chat frame has no document yet, no frame, or no strip; and the result line then says so.
_PUSH_HARNESS = r"""
'use strict';
const DIAG = [], FETCHES = [], NOTES = [];
function node(attrs) {
  attrs = Object.assign({}, attrs || {});
  const n = { hidden: false, disabled: false, textContent: '', className: '', style: {}, _h: {}, _cls: new Set(), parentNode: null,
    classList: { toggle: (c, on) => { if (on === undefined) on = !n._cls.has(c); if (on) n._cls.add(c); else n._cls.delete(c); },
                 add: (c) => n._cls.add(c), remove: (c) => n._cls.delete(c), contains: (c) => n._cls.has(c) },
    setAttribute: (k, v) => { attrs[k] = String(v); }, getAttribute: (k) => (k in attrs ? attrs[k] : null),
    querySelector: (sel) => (n._q && sel in n._q ? n._q[sel] : null),
    querySelectorAll: (sel) => (n._qa && n._qa[sel]) || [],
    addEventListener: (k, f) => { n._h[k] = f; },
    getBoundingClientRect: () => ({ top: 700, right: 380 }) };
  return n;
}
const bell = node(), back = node(), pop = node(), devSub = node(), testBtn = node({ 'data-act': 'test' }), testOut = node();
testBtn.textContent = 'Send a test notification'; testBtn.parentNode = pop;
const devRow = node({ 'data-act': 'dev' }); devRow.parentNode = pop;   // the This-device switch, tappable by a driver
pop._q = { '[data-act=all]': node(), '[data-act=dev]': devRow, '[data-act=turns]': node() };
const frame = { contentDocument: null };      // the chat iframe: its document is the scenario
let hasFrame = true;
global.window = global;
global.innerHeight = 800; global.innerWidth = 390;
global.document = {
  querySelectorAll: (sel) => (sel === '#mbell,#rail-bell' ? [bell] : []),
  getElementById: (id) => ({ 'rbell-back': back, 'rbell-pop': pop, 'rbp-dev-sub': devSub, 'rbp-test': testBtn,
                             'rbp-test-out': testOut, 'f-chat': hasFrame ? frame : null })[id] || null,
};
global.Notification = { permission: 'granted', requestPermission: () => Promise.resolve('granted') };
global.PushManager = function () {};
// this device's subscription: on file unless ROMP_TEST_NOSUB (a device that never opted in), reassignable by a driver
let SUB = process.env.ROMP_TEST_NOSUB ? null : { endpoint: 'https://push.example.net/send/dev-1' };
// the kernel's GET /push/vapid-key: the key, or (VAPID_FAIL, from ROMP_TEST_VAPID_500) the missing-package 500 whose
// plain-text body is ROMP_TEST_VAPID_MSG — the kernel's own _push_crypto_missing text, handed in by the test
let VAPID_FAIL = !!process.env.ROMP_TEST_VAPID_500;
const VAPID_MSG = process.env.ROMP_TEST_VAPID_MSG || '';
const GETS = [];
const NEWSUB = { endpoint: 'https://push.example.net/send/dev-2', keys: { p256dh: 'p', auth: 'a' } };
Object.defineProperty(global, 'navigator', { configurable: true,
  value: { serviceWorker: { getRegistration: () => Promise.resolve({ pushManager: { getSubscription: () => Promise.resolve(SUB) } }),
                            register: () => Promise.resolve({}),
                            ready: Promise.resolve({ pushManager: { subscribe: () => { SUB = NEWSUB; return Promise.resolve({ toJSON: () => NEWSUB }); } } }) } } });
global.location = { origin: 'https://romp.example.net' };
global.atob = global.atob || ((s) => Buffer.from(s, 'base64').toString('binary'));
global.fetch = (path, init) => {
  if (path === '/push/vapid-key') {
    GETS.push(path);
    if (VAPID_FAIL) return Promise.resolve({ ok: false, status: 500, text: () => Promise.resolve(VAPID_MSG) });
    return Promise.resolve({ ok: true, json: () => Promise.resolve({ key: 'AAAA' }) });
  }
  if (init && init.method === 'POST') {
    const b = JSON.parse(init.body); FETCHES.push([path, b]);
    const res = { ok: true, status: 201, detail: 'Created' };
    if (b.sid) { res.sid = b.sid; res.name = b.sid.indexOf(':') > 0 ? b.sid.split(':')[0] + ':api' : 'web'; }   // the kernel names every sid it is handed
    return Promise.resolve({ ok: true, json: () => Promise.resolve(res) });
  }
  return Promise.resolve({ ok: true, json: () => Promise.resolve({ on: true }) });   // /notify-all, /notify-turns: the master on, so no master-off sentence rides the result
};
global.__rompShellDiag = (what, data) => DIAG.push([what, data]);
global.__rompNotify = (kind, text) => NOTES.push([kind, text]);
"""
_PUSH_DRIVER = r"""
const tick = () => new Promise((r) => setTimeout(r, 0));
// a chat document whose strip holds `ids`, with the tab at `active` active (-1: none — the boot window)
function chatDoc(ids, active, label) {
  const tabs = ids.map((id, i) => { const t = node({ 'data-id': id });
    const lab = node(); lab.textContent = label || ('  s' + i + '  '); t._q = { '.tab-label': lab }; return t; });
  const strip = node(); strip._qa = { '.tab[data-id]': tabs }; strip._q = { '.tab.active[data-id]': active >= 0 ? tabs[active] : null };
  return { querySelector: (sel) => (sel === '#tabs' ? strip : null) };
}
async function press() {
  DIAG.length = 0; FETCHES.length = 0; NOTES.length = 0; testOut.textContent = ''; testOut._cls.clear();
  pop._h.click({ target: testBtn });
  const pressed = { disabled: testBtn.disabled, label: testBtn.textContent, diag: DIAG.slice(), fetches: FETCHES.length };
  await tick(); await tick();
  return { pressed, fetches: FETCHES.slice(), out: testOut.textContent, bad: testOut._cls.has('bad'), notes: NOTES.slice(),
           restored: { disabled: testBtn.disabled, label: testBtn.textContent } };
}
(async () => {
  await tick();                                                  // the boot fetches settle (master on, device subscribed)
  const out = {};
  frame.contentDocument = chatDoc(['S1', 'S2'], -1);            // the phone's boot window: two placeholders, none active yet
  out.noneActive = await press();
  frame.contentDocument = chatDoc(['S1', 'boxa:S2'], 1, ' boxa:api ');   // a federated tab in front, its label padded the way text nodes are
  out.active = await press();
  frame.contentDocument = chatDoc(['S1'], 0);
  out.local = await press();
  frame.contentDocument = null;                                  // a chat frame mid-load: no document yet
  out.noDoc = await press();
  hasFrame = false;
  out.noFrame = await press();
  hasFrame = true;
  frame.contentDocument = { querySelector: () => null };         // a chat page without a strip at all
  out.noTabs = await press();
  frame.contentDocument = { querySelector: () => { throw new Error('cross-origin'); } };   // a document the shell may not read
  out.threw = await press();
  console.log(JSON.stringify(out));
})();
"""


class LandingPushExecutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import subprocess
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(_PUSH_HARNESS + km._LANDING_PUSH_JS + _PUSH_DRIVER)
            path = f.name
        try:
            r = subprocess.run(["node", path], capture_output=True, text=True, timeout=30)
        finally:
            os.unlink(path)
        assert r.returncode == 0, "the bell's script threw: " + r.stderr[:800]
        cls.out = json.loads(r.stdout.strip().splitlines()[-1])

    EP = "https://push.example.net/send/dev-1"

    def test_the_boot_windows_strip_attaches_no_session_and_the_line_says_so(self):
        # the phone (2026-09-08): the strip holds the kernel's placeholders before the first session payload
        # names an active one; the mobile chip shows the FIRST tab then (its own fallback), and the test must
        # attach none rather than guess that one — filed as a row with the why, said in the result line
        r = self.out["noneActive"]
        self.assertEqual(r["pressed"]["diag"], [["push-test", {"sidAttached": False, "host": "", "why": "none-active", "tabs": 2}]])
        self.assertEqual(r["pressed"]["fetches"], 0, "the row is filed at the press, before the subscription lookup")
        self.assertEqual(r["fetches"], [["/push/test", {"endpoint": self.EP, "sid": "", "host": "", "label": ""}]])
        self.assertEqual(r["out"], "The push service accepted it. No session was attached — the tap will only bring romp forward.")
        self.assertFalse(r["bad"])

    def test_the_session_in_front_is_attached_and_named(self):
        r = self.out["active"]
        self.assertEqual(r["pressed"]["diag"], [["push-test", {"sidAttached": True, "host": "boxa", "why": "", "tabs": 2}]])
        self.assertEqual(r["fetches"], [["/push/test", {"endpoint": self.EP, "sid": "boxa:S2", "host": "boxa", "label": "boxa:api"}]])
        self.assertEqual(r["out"], "The push service accepted it. Tapping it brings you back to boxa:api.")
        r = self.out["local"]
        self.assertEqual(r["pressed"]["diag"], [["push-test", {"sidAttached": True, "host": "", "why": "", "tabs": 1}]])
        self.assertEqual(r["fetches"][0][1]["sid"], "S1")
        self.assertEqual(r["out"], "The push service accepted it. Tapping it brings you back to web.")
        for k in ("noneActive", "active", "local"):
            self.assertNotIn("sid", self.out[k]["pressed"]["diag"][0][1], "the row is structure only: attached or not, never which")

    def test_every_other_empty_read_names_its_reason(self):
        # a frame mid-load (no document yet), no frame, a page without a strip, a document the shell may not
        # read: each attaches nothing, files its reason, and the line says no session was attached
        for key, why in (("noDoc", "no-doc"), ("noFrame", "no-frame"), ("noTabs", "no-tabs"), ("threw", "threw")):
            r = self.out[key]
            self.assertEqual(r["pressed"]["diag"], [["push-test", {"sidAttached": False, "host": "", "why": why, "tabs": 0}]], key)
            self.assertEqual(r["fetches"][0][1]["sid"], "", key)
            self.assertIn("No session was attached", r["out"], key)
            self.assertFalse(r["bad"], key)

    def test_the_button_acknowledges_and_restores(self):
        for key in ("noneActive", "active", "noFrame"):
            r = self.out[key]
            self.assertEqual((r["pressed"]["disabled"], r["pressed"]["label"]), (True, "Sending…"), key)
            self.assertEqual(r["restored"], {"disabled": False, "label": "Send a test notification"}, key)
            self.assertEqual(r["notes"], [], key)


# The This-device switch on a kernel without the `cryptography` package (2026-09-14): the bell's first
# fetch, GET /push/vapid-key, answers the kernel's 500 whose body names the package and the command
# (_push_crypto_missing). Before this the sub-line fell back to the generic invitation, "Turn on to get
# them on this device", over a tap that had just been refused for a reason the kernel had spelled out;
# only a toast carried it. Pins: the row's sub-line shows the kernel's text verbatim and wears the
# status red; the toast still fires; nothing is posted to /push/subscribe. Then the package is in
# (bin/romp-sdk-setup; the kernel retries on the next tap) and the same tap subscribes: the sub-line
# is the subscribed line again and the red is gone.
_DEV_DRIVER = r"""
const tick = () => new Promise((r) => setTimeout(r, 0));
async function tapDev() {
  NOTES.length = 0; FETCHES.length = 0; GETS.length = 0;
  pop._h.click({ target: devRow });
  for (let i = 0; i < 4; i++) await tick();
  return { sub: devSub.textContent, bad: devSub._cls.has('bad'), notes: NOTES.slice(), gets: GETS.slice(),
           posts: FETCHES.map((f) => f[0]), checked: devRow.getAttribute('aria-checked') };
}
(async () => {
  await tick(); await tick();                                    // boot: the switches read, this device unsubscribed
  const out = { boot: { sub: devSub.textContent, bad: devSub._cls.has('bad'), checked: devRow.getAttribute('aria-checked') } };
  out.missing = await tapDev();                                  // the kernel has no cryptography: the key fetch is the 500
  VAPID_FAIL = false;                                            // the package installed since; the kernel finds it on this tap
  out.again = await tapDev();
  console.log(JSON.stringify(out));
})();
"""


class LandingPushDeviceRowExecutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import subprocess
        cls.msg = km._push_crypto_missing()
        env = dict(os.environ, ROMP_TEST_NOSUB="1", ROMP_TEST_VAPID_500="1", ROMP_TEST_VAPID_MSG=cls.msg)
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(_PUSH_HARNESS + km._LANDING_PUSH_JS + _DEV_DRIVER)
            path = f.name
        try:
            r = subprocess.run(["node", path], capture_output=True, text=True, timeout=30, env=env)
        finally:
            os.unlink(path)
        assert r.returncode == 0, "the bell's script threw: " + r.stderr[:800]
        cls.out = json.loads(r.stdout.strip().splitlines()[-1])

    def test_the_kernels_message_names_the_package_and_the_command(self):
        self.assertIn("'cryptography'", self.msg)
        self.assertIn(str(km.ROOT / "bin" / "romp-sdk-setup"), self.msg)

    def test_before_the_tap_the_row_is_the_plain_invitation(self):
        self.assertEqual(self.out["boot"], {"sub": "Turn on to get them on this device.", "bad": False, "checked": "false"})

    def test_a_refused_tap_leaves_the_kernels_reason_on_the_row_not_the_generic_line(self):
        r = self.out["missing"]
        self.assertEqual(r["gets"], ["/push/vapid-key"], "the key fetch is where the kernel refuses")
        self.assertEqual(r["posts"], [], "nothing is subscribed or posted on a refusal")
        self.assertEqual(r["sub"], self.msg, "the sub-line shows the kernel's text, verbatim")
        self.assertTrue(r["bad"], "and wears the status red, as the test button's refusals do")
        self.assertEqual(r["checked"], "false")
        self.assertEqual(r["notes"], [["error", "Notifications: " + self.msg]], "the toast still fires")

    def test_the_same_tap_once_the_package_is_in_subscribes_and_clears_the_reason(self):
        r = self.out["again"]
        self.assertEqual(r["gets"], ["/push/vapid-key"])
        self.assertEqual(r["posts"], ["/push/subscribe"])
        self.assertEqual(r["sub"], "This browser gets a notification when a session needs you or finishes.")
        self.assertFalse(r["bad"])
        self.assertEqual(r["checked"], "true")
        self.assertEqual(r["notes"], [])


# Turning This device off (the review of #222): the subscription's record went with it, so what the device was still owed
# by the missed-notification summaries was dropped unsaid, and turning it back on (a new subscription) could not bring it
# back. The page asks the kernel to hand it over (missed:2, as GET /push/pending does: the value that says this page
# acknowledges, the review of #225), puts each in the Log as a "missed" entry, and then says it drew them (POST
# /push/missed-logged), the word the kernel waits for before it lets go.
_DEV_OFF_DRIVER = r"""
const tick = () => new Promise((r) => setTimeout(r, 0));
const base = global.fetch;
let UNSUB_ANSWER = { ok: true, missed: [{ host: 'TESTHOST', text: 'TESTHOST restarted - 1 session finished a turn', id: 'MISSED-id-000000000009' }, { host: 'boxb', text: '' }, 'junk'] };
global.fetch = (path, init) => {
  if (path === '/push/unsubscribe') { FETCHES.push([path, JSON.parse(init.body)]); return Promise.resolve({ ok: true, json: () => Promise.resolve(UNSUB_ANSWER) }); }
  return base(path, init);
};
const UNSUBBED = [];
SUB = { endpoint: 'https://push.example.net/send/dev-1', unsubscribe: () => { UNSUBBED.push(1); SUB = null; return Promise.resolve(true); } };
async function tapDev() {
  NOTES.length = 0; FETCHES.length = 0;
  pop._h.click({ target: devRow });
  for (let i = 0; i < 8; i++) await tick();
  return { fetches: FETCHES.slice(), notes: NOTES.slice(), checked: devRow.getAttribute('aria-checked') };
}
(async () => {
  await tick(); await tick();                                    // boot: the switches read, this device subscribed
  const out = { boot: devRow.getAttribute('aria-checked') };
  out.off = await tapDev();
  out.unsubscribed = UNSUBBED.length;
  console.log(JSON.stringify(out));
})();
"""


class LandingPushDeviceOffSaysWhatItWasOwed(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import subprocess
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as f:
            f.write(_PUSH_HARNESS + km._LANDING_PUSH_JS + _DEV_OFF_DRIVER)
            path = f.name
        try:
            r = subprocess.run(["node", path], capture_output=True, text=True, timeout=30)
        finally:
            os.unlink(path)
        assert r.returncode == 0, "the bell's script threw: " + r.stderr[:800]
        cls.out = json.loads(r.stdout.strip().splitlines()[-1])

    EP = "https://push.example.net/send/dev-1"

    def test_turning_this_device_off_puts_what_it_was_owed_in_the_log_and_says_so(self):
        r = self.out["off"]
        self.assertEqual((self.out["boot"], r["checked"], self.out["unsubscribed"]), ("true", "false", 1))
        self.assertEqual(r["fetches"], [["/push/unsubscribe", {"endpoint": self.EP, "missed": 2}],
                                        ["/push/missed-logged", {"endpoint": self.EP, "ids": ["MISSED-id-000000000009"]}]],
                         "the page asks for what the device was owed, draws it, then says it did")
        self.assertEqual(r["notes"], [["missed", "TESTHOST restarted - 1 session finished a turn"]], "an entry without words is nobody's")


if __name__ == "__main__":
    unittest.main()

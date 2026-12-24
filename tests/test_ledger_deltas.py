#!/usr/bin/env python3
"""The Outline's ledgers by session (2026-12-24, _DELTA_LED): to a page that dials with led=1 a changed ledger crosses alone and an
unchanged one not at all. They were remainder, which crosses whole when any of it moves, so a change of the working dots carried
every session's ledger to both feed panes. Every stream here is applied by the page's own decoder, in node."""
import json
import os
import random
import shutil
import subprocess
import tempfile
import unittest
from unittest import mock
from romp_load import load_source

HERE = os.path.dirname(os.path.realpath(__file__))
os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
os.environ["ROMP_KERNEL_NO_OPEN"] = "1"
os.environ.setdefault("ROMP_SERVE_TOKEN", "test-token-DO-NOT-USE")
km = load_source("romp_kernel_ledger_deltas", os.path.join(os.path.dirname(HERE), "bin", "romp-kernel"))
SIDS = ["%08d-1111-2222-3333-444444444444" % n for n in range(6)]
RUN = """
var msgs=JSON.parse(require("fs").readFileSync(0,"utf8")),out=[];
for(var i=0;i<msgs.length;i++){var msg=msgs[i];
if(msg.type==="delta"){msg=applyDelta(msg);if(!msg){out.push(null);continue;}}else LAST[msg.type]={rev:0,msg:msg,maps:buildMaps(msg)};
out.push(JSON.parse(JSON.stringify(msg)));}
process.stdout.write(JSON.stringify(out));"""


def row(sid, n=0, size=0):
    return {"sid": sid, "name": "s" + sid[7], "ledger": {"n": n, "text": "x" * size}}


def feed(ledgers=None, cards=(), working=(), now=1):
    f = {"type": "feed", "asks": [{"itemId": c, "text": c} for c in cards], "working": list(working), "now": now, "buildId": now}
    if ledgers is not None:
        f["ledgers"] = ledgers
    return f


class Page(dict):
    def __init__(self, led):
        super().__init__(app="fleet", wid="w", alive=True, delta=True, sock=object())
        if led is not None:
            self["ledgers"] = led
        self.frames = []
        self["send"] = lambda s: self.frames.append(s)

    def push(self, payload):
        """The frames one payload made, as the pusher sends it: one split and signature for every page."""
        n = len(self.frames)
        parts = km._delta_parts("feed", payload)
        km._send_slot(self, "feed", payload, json.dumps(payload), km._parts_sig(parts), parts)
        return [json.loads(s) for s in self.frames[n:]]


def decoded(frames):
    js = km._shim("fleet", 1)
    a = js.index("\n", js.index("// BEGIN VIEW DELTA DECODER:")); b = js.index("// END VIEW DELTA DECODER", a)
    r = subprocess.run([shutil.which("node"), "-e", js[a:b] + RUN], input="[%s]" % ",".join(frames), capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-800:]
    return json.loads(r.stdout)


class Ledgers(unittest.TestCase):
    def setUp(self):
        km._delta_parts_cache.clear(); km._LEDGER_ROWS[0] = ()

    def test_the_working_dots_carry_no_ledger_and_a_changed_ledger_goes_alone(self):
        p = Page(True)
        rows = [row(s, size=5000) for s in SIDS]
        p.push(feed(rows, ["a"]))
        d, = p.push(feed(rows, ["a"], ["s1"], now=2))
        self.assertEqual((d["type"], d["restAll"], d["coll"], "ledgers" in d["rest"]), ("delta", 2, {}, False))
        self.assertLess(len(p.frames[-1]), 400)
        d, = p.push(feed([row(s, int(s == SIDS[2]), 5000) for s in SIDS], ["a"], ["s1"], now=3))
        self.assertEqual((list(d["coll"]["ledgers"]["set"]), "restAll" in d), ([SIDS[2]], False))

    def test_a_page_that_does_not_ask_gets_the_form_it_knows(self):
        for led in (None, False):
            p = Page(led)
            rows = [row(s) for s in SIDS]
            with mock.patch.object(km, "_DELTA_MAX_FRACTION", 10.0):
                p.push(feed(rows, ["a"])); d, = p.push(feed(rows, ["a"], ["s1"], now=2))
            self.assertEqual((d["restAll"], d["rest"]["ledgers"], d["coll"]), (1, rows, {}))

    def test_no_ledgers_and_an_empty_list_stay_two_things(self):
        p = Page(True)
        with mock.patch.object(km, "_DELTA_MAX_FRACTION", 10.0):
            kinds = [p.push(feed(x, ["a", "b"], now=n))[0]["type"] for n, x in
                     enumerate((None, [], [row(SIDS[0])], [], None, [row(SIDS[1])]))]
        self.assertEqual(kinds, ["feed", "feed", "delta", "delta", "feed", "delta"])
        if shutil.which("node"):
            self.assertEqual([m.get("ledgers", "none") for m in decoded(p.frames)], ["none", [], [row(SIDS[0])], [], "none", [row(SIDS[1])]])

    def test_an_equal_row_is_the_same_object_and_is_not_encoded_again(self):
        a = km._ledgers_held([row(s) for s in SIDS])
        self.assertIs(km._ledgers_held([row(s) for s in SIDS]), a)
        b = km._ledgers_held([row(s, int(s == SIDS[3])) for s in SIDS])
        self.assertEqual([x is y for x, y in zip(a, b)], [True, True, True, False, True, True])
        self.assertEqual(km._ledgers_held([]), [])
        km._delta_parts("feed", feed(a)); e0 = km._delta_entry_stats["feed"][0]
        km._delta_parts("feed", feed(b, now=2))
        self.assertEqual(km._delta_entry_stats["feed"][0] - e0, 1)

    @unittest.skipUnless(shutil.which("node"), "node not installed")
    def test_any_stream_assembles_to_what_was_built_on_every_page(self):
        r = random.Random(7)
        for led in (True, False):                        # False is also what a page of this kernel hears from an older one
            for frac in (10.0, km._DELTA_MAX_FRACTION):
                p, want = Page(led), []
                rows, cards = [], ["c1", "c2"]
                with mock.patch.object(km, "_DELTA_MAX_FRACTION", frac):
                    for now in range(1, 160):
                        k = r.randrange(8)
                        if k == 0:
                            rows = None if r.random() < .3 else [row(s, r.randrange(4), 60) for s in r.sample(SIDS, r.randrange(len(SIDS) + 1))]
                        elif k < 3 and rows:
                            i = r.randrange(len(rows)); rows = rows[:i] + [row(rows[i]["sid"], now, r.randrange(200))] + rows[i + 1:]
                        elif k == 3 and rows:
                            rows = r.sample(rows, len(rows))
                        elif k < 6:
                            cards = r.sample(["c%d" % i for i in range(9)], r.randrange(9))
                        held = None if rows is None else km._ledgers_held(rows)
                        pay = feed(held, cards, r.sample(["s1", "s2"], r.randrange(3)), now)
                        if p.push(pay):
                            want.append(json.loads(json.dumps(pay)))
                got = decoded(p.frames)
                self.assertEqual(len(got), len(want))
                for g, w in zip(got, want):
                    self.assertEqual(g, w)
                self.assertGreater(frac < 10 or sum('"type": "delta"' in f[:40] for f in p.frames), 40 if frac >= 10 else 0)


if __name__ == "__main__":
    unittest.main()

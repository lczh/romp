#!/usr/bin/env python3
"""What crosses to a browser of the feed and the timeline (rust/crates/romp-views/src/wire.rs) against kernel._send_slot: random pages
that change step by step, shown to browsers of every kind, each frame the same text and at the same time. One process (`romp-read --fn`)
answers; skipped where it is not built (scripts/build-rust-ext.sh; ROMP_READ_BIN names another)."""
import copy
import json
import os
import random
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from romp_load import load_source

os.environ["XDG_STATE_HOME"] = tempfile.mkdtemp()   # before the load: the kernel resolves its state root at import time
os.environ.pop("ROMP_STATE_DIR", None)
ROOT = Path(__file__).resolve().parent.parent
km = load_source("romp_kernel", str(ROOT / "bin" / "romp-kernel"))
REAL = Path(os.environ.get("ROMP_READ_BIN") or ROOT / "rust" / "target" / "ext" / "romp-read")
STEPS = int(os.environ.get("ROMP_FUZZ_STEPS", "1500"))
IDS = ["a", "b", "10", "2", "007", "4294967294", "4294967295", "#0", "#1", "x y", "é🎈", "s:g1", "s:g2", "s:g3", "s:g4", "s:g5"] + ["card-%d" % i for i in range(60)]


class Pages:
    """A page of one kind, changed a little at each step."""

    def __init__(self, r, slot):
        self.r, self.slot, self.n = r, slot, 0
        self.page = {"type": slot, "now": 1000, "warming": False}
        if slot == "feed":
            self.page.update(asks=[], working={}, buildId=1)
        else:
            self.page.update(turns={}, judging={}, messages=[])

    def item(self, field):
        r = self.r
        self.n += 1
        it = {field: r.choice(IDS if r.random() < 0.7 else IDS[:7]), "text": r.choice(["", "words " * r.randrange(1, 9), "é\u2028\""]), "n": r.choice([self.n, 1.5, None, True])}
        if r.random() < 0.06:
            it[field] = r.choice(["", None, 7])
        elif r.random() < 0.03:
            del it[field]
        return it if r.random() < 0.985 else r.choice([None, "bare", 3])

    def turn(self, items, field):
        """The list anew: an item more, less, another, moved, or all of it."""
        r, items = self.r, list(items) if isinstance(items, list) else []
        if not items and r.random() < 0.7:
            items = [self.item(field) for _ in range(r.choice([1, 2, 3, r.randrange(40)]))]
        for _ in range(r.choice([0, 1, 1, 2, 5])):
            op = r.choice([0, 0, 3, 3, 4, 4, 4, 4]) if r.random() < 0.95 else r.choice([5, 6])
            if op < 3 or not items:
                items.insert(r.choice([len(items), len(items), r.randrange(len(items) + 1)]), self.item(field))
            elif op == 3:
                items.pop(r.randrange(len(items)))
            elif op == 4 and isinstance(items[-1], dict):
                i = r.randrange(len(items))
                if isinstance(items[i], dict):
                    items[i] = {**items[i], "text": "now %d" % self.n}
            elif op == 5:
                r.shuffle(items)
            else:
                items = [self.item(field) for _ in range(r.randrange(12))]
        return items

    def lanes(self, was, field):
        r, lanes = self.r, {k: v for k, v in was.items() if km._DELTA_SEP not in k}      # an unkeyable lane passes
        for _ in range(r.choice([0, 1, 2])):
            k = r.choice(["lane-1", "lane-2", "3", "12", "é"])
            op = r.randrange(6) if r.random() < 0.3 else 0
            if op < 4:
                lanes[k] = self.turn(lanes.get(k), field)
            elif op == 4:
                lanes.pop(k, None)
            else:
                lanes = dict(sorted(lanes.items(), key=lambda _: r.random()))
        if r.random() < 0.02:
            lanes[r.choice(["odd" + km._DELTA_SEP, "none"])] = r.choice([None, [], [{field: "a"}]])
        return lanes

    def step(self):
        """The page as made next: a new dict, what did not change of it the same objects, as a build leaves them."""
        r, p = self.r, dict(self.page)
        p["now"] += r.choice([0, 1, 5])
        if self.slot == "feed":
            p["buildId"] += 1
            if r.random() < 0.7:
                p["asks"] = self.turn(p["asks"], "itemId")
            if r.random() < 0.4:
                p["ledgers"] = self.turn(p.get("ledgers"), "sid")
            elif r.random() < 0.1:
                p.pop("ledgers", None)
        else:
            for k, f in (("turns", "id"), ("judging", "k")):
                if r.random() < 0.6:
                    p[k] = self.lanes(p[k], f)
            if r.random() < 0.3:
                p["messages"] = self.turn(p["messages"], "id")
        if r.random() < 0.15:
            p[r.choice(["working", "extra", "é"])] = r.choice([{"b": 1, "a": {"d": 2, "c": [1, {"z": 0, "y": 1}]}}, {"a": {"c": [1, {"y": 1, "z": 0}], "d": 2}, "b": 1}, 3, None, "t"])
        if r.random() < 0.05:
            p.pop("extra", None)
        kept = self.page = p
        if r.random() < 0.02:                              # a shape no browser can key: the page goes whole
            p = dict(p); p[r.choice(["asks"] if self.slot == "feed" else ["turns", "messages"])] = r.choice([None, "x"])
        assert kept is self.page
        return p


@unittest.skipUnless(REAL.exists(), "scripts/build-rust-ext.sh was not run")
class Wire(unittest.TestCase):
    def setUp(self):
        self.p = subprocess.Popen([str(REAL), "--fn"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (self.p.stdin.close(), self.p.wait(), self.p.stdout.close()))
        self.went, self.now = [], 5000.0
        for q in (mock.patch.object(km, "_client_send", lambda c, s, key=None: self.went.append(s) or True), mock.patch.object(km.time, "time", lambda: self.now),
                  mock.patch.object(km.sys, "stderr")):
            q.start(); self.addCleanup(q.stop)
        for memo in (km._delta_parts_cache, km._delta_split_memo, km._delta_entry_memo):
            memo.clear()
        self.kinds = {"nothing": 0, "whole": 0, "delta": 0}

    def rust(self, who, of):
        self.p.stdin.write(json.dumps({"fn": "wire", "args": [who, of, self.now]}) + "\n"); self.p.stdin.flush()
        return json.loads(self.p.stdout.readline())

    def client(self, n, delta, led):
        return {"n": n, "alive": True, "delta": delta, "ledgers": led, "app": "feed", "lock": km.threading.RLock(), "send": lambda s: None}

    def show(self, slot, page, clients):
        """One build to every browser: Python's frame and Rust's."""
        parts = km._delta_parts(slot, page)
        text = json.dumps(page)
        pre = km._LazyWire(lambda: text, km._parts_est(parts)) if parts is not None else km._LazyWire(None, len(text), text=text)
        sig = km._parts_sig(parts) if parts is not None else km._dedup_sig(page, text)
        for i, c in enumerate(clients):
            of = {"slot": slot, "page": page if i == 0 else None, "delta": c["delta"], "led": c["ledgers"], "resync": slot in c.get("resync", ()), "floor": c.get("floorPending")}
            del self.went[:]
            km._send_slot(c, slot, page, pre, sig, parts)
            got = self.rust([slot, c["n"]], of)
            self.assertIn("ok", got, got)
            (went, floor), mine = got["ok"], self.went[-1] if self.went else None
            self.assertEqual(None if went is None else went[1], mine)
            self.assertEqual(floor, c.get("floorPending") is not None)
            kind = "nothing" if mine is None else "delta" if mine.startswith('{"type": "delta"') else "whole"
            self.assertEqual(went and went[0], None if mine is None else kind)
            self.kinds[kind] += 1

    def run_slot(self, slot, seed):
        r = random.Random(seed); pages = Pages(r, slot)
        clients = [self.client(0, True, True), self.client(1, True, False), self.client(2, False, False)]
        page = pages.step()
        for _ in range(STEPS):
            self.now += r.choice([0.2, 1, 3, 3, 29, 31, 60, 61])
            if r.random() < 0.8:
                page = pages.step()
            elif r.random() < 0.3:
                page = copy.deepcopy(page)                     # made again, and the same
            for c in clients:
                if r.random() < 0.02:
                    c.setdefault("resync", set()).add(slot)
                if slot == "feed" and r.random() < 0.02:
                    c["floorPending"] = page.get("buildId", 0) + r.choice([-1, 0, 2])
            self.show(slot, page, [c for c in clients if r.random() < 0.9] or clients[:1])
        self.assertTrue(all(n > STEPS // 4 for n in self.kinds.values()), self.kinds)

    def test_new_ids_that_look_like_numbers_come_in_the_browsers_order(self):
        """JavaScript lists a dict's array indices first and by size: where that is not the page's order, the order goes along."""
        c, cards = self.client(0, True, True), [{"itemId": "card-%d" % i, "text": "words " * 9} for i in range(40)]
        page = {"type": "feed", "asks": cards, "now": 1}
        self.show("feed", page, [c])
        for new, told in ((["2", "10"], False), (["30", "4"], True), (["x", "5"], True), (["007", "6"], True), (["0071", "y"], False)):
            page = {**page, "asks": page["asks"] + [{"itemId": i, "text": "new"} for i in new]}
            self.show("feed", page, [c])
            self.assertEqual("order" in json.loads(self.went[-1])["coll"]["asks"], told, new)

    def test_the_feed(self):
        self.run_slot("feed", int(os.environ.get("ROMP_FUZZ_SEED", "3")))

    def test_the_timelines_bars(self):
        self.run_slot("bars", int(os.environ.get("ROMP_FUZZ_SEED", "4")))


if __name__ == "__main__":
    unittest.main()

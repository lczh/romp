#!/usr/bin/env python3
"""The conversation graph's oracle (rust/SPIKE.md, M2.1): Python's FileAdapter over transcripts, as cases romp-spike graph
answers and compares.

    ROMP_GRAPH_CASES=DIR PYTHONPATH=tools/rust-spike python3 -m pytest -p dump_graph tests/test_event_model_golden.py …
        every graph the suite builds, its files copied to DIR, one JSON line a case in DIR/cases.jsonl
    dump_graph.py --fuzz OUT [--seed S] [--count N]     random and damaged graphs
    dump_graph.py --files OUT FILE…                     one case a transcript file (paths kept, nothing copied)

A case: {"files", "leaf", "override", "links", "want"}, `want` the answer (Graph::answer builds the same value) or
{"raises": the exception's type}."""
import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
import random
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def answer(em, ad):
    v = ad.chain_verdicts()
    return {"rows": [[u, ad.fsid_of[u], ad.seq_of[u], ad.ts_of[u], ad.parent_of.get(u), v[u]] for u in ad.by_uuid],
            "leaf": ad.leaf_uuid, "seq": ad._seq, "lastTs": ad._last_ts, "active": sorted(ad.active_path()),
            "adopted": [[b, s] for b, s in ad._adopted.items()], "seqTs": [list(x) for x in ad._seq_ts],
            "promptIds": sorted(ad.prompt_ids), "boundaryPids": sorted(ad.boundary_pids),
            "summaryPids": [[p, l] for p, l in ad.summary_pids.items()], "skillUseIds": sorted(ad.skill_use_ids),
            "srcToolLinks": sorted(ad.src_tool_links), "dangling": sorted(ad.dangling),
            "qatts": [[q["uuid"], q["ts"], q["text"], q["seq"]] for q in ad.qatts]}


def case(em, files, leaf, override, links, base=None):
    rel = (lambda p: os.path.relpath(p, base)) if base else str
    c = {"files": [rel(f) for f in files], "leaf": rel(leaf), "override": override, "links": [[a, b] for a, b in links.items()]}
    try:
        c["want"] = answer(em, em.FileAdapter(files, leaf, leaf_override=override, resume_links=links))
    except Exception as e:                               # noqa: BLE001 - what Python raises, the port must refuse
        c["want"] = {"raises": type(e).__name__}
    return c


# ── the capture ──────────────────────────────────────────────────────────────────────────────────────────────────────
class Capture:
    def __init__(self, out):
        self.out, self.seen, self.n = Path(out), set(), 0
        self.out.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.out / "cases.jsonl", "a")

    def wrap(self, em):
        orig, cap = em.FileAdapter.__init__, self

        def init(ad, candidate_files, leaf_path, leaf_override=None, resume_links=None, seed=None, records=None):
            orig(ad, candidate_files, leaf_path, leaf_override=leaf_override, resume_links=resume_links, seed=seed, records=records)
            if seed is None and records is None:
                cap.take(em, ad, candidate_files, leaf_path, leaf_override, dict(resume_links or {}))
        em.FileAdapter.__init__ = init

    def take(self, em, ad, files, leaf, override, links):
        try:
            data = {str(f): (Path(f).read_bytes() if Path(f).is_file() else None) for f in [*files, leaf]}
        except OSError:
            return
        if any(d is not None and ad._src_stat.get(f, (len(d),))[0] != len(d) for f, d in data.items()):
            return                                       # the file moved on since the adapter read it
        h = hashlib.sha256(repr((sorted(data.items()), [str(f) for f in files], str(leaf), override, links)).encode()).hexdigest()
        if h in self.seen or sum(len(d or b"") for d in data.values()) > 8 << 20:
            return
        self.seen.add(h)
        name = h[:16]
        put = {}
        for i, (f, d) in enumerate(data.items()):        # a directory each: two files can share a name
            put[f] = os.path.join(name, str(i), Path(f).name)
            (self.out / name / str(i)).mkdir(parents=True, exist_ok=True)
            if d is not None:
                (self.out / put[f]).write_bytes(d)
        want = answer(em, ad)
        self.fh.write(json.dumps({"files": [put[str(f)] for f in files], "leaf": put[str(leaf)], "override": override,
                                  "links": [[a, b] for a, b in links.items()], "want": want}) + "\n")
        self.fh.flush()
        self.n += 1


if os.environ.get("ROMP_GRAPH_CASES") and __name__ != "__main__":        # loaded as a pytest plugin
    import importlib.machinery as _m
    _CAP = Capture(os.environ["ROMP_GRAPH_CASES"])
    _exec = _m.SourceFileLoader.exec_module

    def _exec_and_wrap(self, module):
        _exec(self, module)
        if hasattr(module, "FileAdapter") and hasattr(module, "chain_membership"):
            _CAP.wrap(module)
    _m.SourceFileLoader.exec_module = _exec_and_wrap

    def pytest_terminal_summary(terminalreporter):
        terminalreporter.write_line("graph cases: %d" % _CAP.n)


# ── the random graphs ────────────────────────────────────────────────────────────────────────────────────────────────
class World:
    """A transcript grown record by record the way the CLI writes one, with the shapes the walks rule on (parallel tool
    batches, retry storms, rewinds, compactions attached and detached, resume forks), then damaged."""

    def __init__(self, rng):
        self.rng, self.n, self.t = rng, 0, 1_790_000_000
        self.recs, self.tip, self.pid = [], None, 0

    def add(self, typ, parent="tip", move=True, **kw):
        self.n += 1
        self.t += self.rng.choice([0, 1, 1, 5, 60])
        u = "u%d" % self.n
        frac = self.rng.choice(["", ".%03d" % self.rng.randrange(1000)])
        r = {"type": typ, "uuid": u, "parentUuid": self.tip if parent == "tip" else parent,
             "timestamp": __import__("datetime").datetime.fromtimestamp(self.t, __import__("datetime").timezone.utc).strftime("%Y-%m-%dT%H:%M:%S") + frac + "Z"}
        r.update(kw)
        self.recs.append(r)
        if move:
            self.tip = u
        return u

    def some(self):
        have = [r["uuid"] for r in self.recs if r.get("uuid")]
        return self.rng.choice(have) if have else None

    def text(self):
        return self.rng.choice(["go on", "", "  ", "\u001c", "do it", "caf\u00e9", "<command-name>/usage</command-name>"])

    def prompt(self, **kw):
        self.pid += 1
        c = self.rng.choice([self.text(), [{"type": "text", "text": self.text()}], [{"type": "image"}], [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]])
        return self.add("user", promptId="p%d" % self.pid, message={"role": "user", "content": c}, **kw)

    def reply(self, **kw):
        return self.add("assistant", message={"id": "m%d" % self.n, "role": "assistant", "content": [{"type": "text", "text": self.text()}]}, **kw)

    def batch(self):
        rng, mid, calls = self.rng, "m%d" % self.n, []
        k = rng.randrange(1, 4)
        for i in range(k):
            tid = "t%d_%d" % (self.n, i)
            name = rng.choice(["Bash", "Skill"])
            calls.append((self.add("assistant", message={"id": mid, "role": "assistant", "content": [{"type": "tool_use", "id": tid, "name": name}]}), tid))
        rng.shuffle(calls)
        for u, tid in calls[:rng.choice([k, k, rng.randrange(k + 1)])]:
            self.add("user", parent=u, message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": rng.choice([tid, tid, tid, "tx", None])}]}, sourceToolUseID=tid)
            if rng.random() < .3:
                self.add("attachment", attachment={"type": "hook"})
            if rng.random() < .15:
                keep = self.tip
                self.prompt(); self.reply()
                self.tip = rng.choice([keep, self.tip])

    def storm(self):
        fork = self.tip
        if self.rng.random() < .7:
            for _ in range(self.rng.randrange(1, 4)):
                self.rng.choice([self.reply, self.batch, self.prompt])()
        self.tip = fork
        for _ in range(self.rng.randrange(1, 3)):
            self.add("system", subtype="api_error")
        if self.rng.random() < .3:
            tip = self.tip
            self.tip = fork
            self.add("assistant", isApiErrorMessage=True, message={"content": [{"type": "text", "text": "API Error"}]})
            self.tip = tip
        if self.rng.random() < .7:
            self.prompt()

    def compact(self):
        rng = self.rng
        anchor, pid, attached = self.tip, "c%d" % self.n, rng.random() < .3
        ghost = rng.random() < .2
        meta = {"preservedSegment": {rng.choice(["tailUuid", "anchorUuid", "headUuid"]): rng.choice([self.some(), "nowhere"])}}
        b = self.add("system", parent=None, move=attached, subtype="compact_boundary", logicalParentUuid="ghost%d" % self.n if ghost else anchor,
                     compactMetadata=rng.choice([meta, meta, None, {}]))
        kw = {"promptId": pid} if rng.random() < .8 else {}
        if rng.random() < .9:
            self.add("user", parent=b, move=attached, isCompactSummary=True, message={"content": "This session is being continued"}, **kw)
        if attached:
            return
        if rng.random() < .2:
            self.tip = rng.choice([anchor, self.some()])       # the /compact was rewound away
        said = [("/compact", "compact", "/other", " /compact ")[min(3, int(rng.expovariate(1.2)))], None]
        self.add("user", promptId=pid, isMeta=True, message={"content": "Caveat"})
        self.add("user", promptId=pid, message={"content": "<command-name>%s</command-name>" % said[0]})
        for _ in range(rng.choice([0, 1, 1, 1, 2])):
            self.add("user", promptId=pid, message={"content": "<local-command-stdout>Compacted</local-command-stdout>"})

    def step(self):
        rng, x = self.rng, self.rng.random()
        if x < .3:
            self.prompt()
        elif x < .5:
            self.reply()
        elif x < .65:
            self.batch()
        elif x < .73:
            self.storm()
        elif x < .8:
            self.compact()
        elif x < .88 and self.recs:
            self.tip = self.some()                             # a rewind
        elif x < .92:
            q = rng.choice(["queued words", "", [{"type": "text", "text": "listed"}], [{"type": "image"}]])
            self.add("attachment", move=rng.random() < .5, attachment={"type": "queued_command", "prompt": q})
        elif x < .95:
            self.tip = None                                    # a /clear
        else:
            self.recs.append({"type": rng.choice(["mode", "queue-operation", "summary"])})

    def damage(self):
        rng = self.rng
        for _ in range(rng.choice([0, 0, 0, 1, 2, 5])):
            r = rng.choice([r for r in self.recs if r] or [{}])
            if not r:
                return
            k = rng.randrange(12)
            if k == 0:
                r["parentUuid"] = self.some()                  # any link, cycles included
            elif k == 1:
                r["parentUuid"] = rng.choice(["gone", "", r.get("uuid")])
            elif k == 2:
                r["timestamp"] = rng.choice(["garbage", None, "", "2026-02-30T00:00:00Z", 5, "2026-01-02T03:04:05"])
            elif k == 3:
                r["uuid"] = self.some()                        # a repeated uuid
            elif k == 4:
                self.recs.insert(rng.randrange(len(self.recs)), dict(r))
            elif k == 5:
                r.pop(rng.choice(sorted(r)), None)
            elif k == 6:
                r[rng.choice(["uuid", "parentUuid", "promptId", "message", "logicalParentUuid", "isMeta", "isCompactSummary", "type"])] = \
                    rng.choice([0, 1, True, False, [], {}, ["x"], {"a": 1}, None, 1.5])
            elif k == 7:
                self.recs.remove(r)
                if not self.recs:
                    self.prompt()
            elif k == 8 and isinstance(r.get("message"), dict):
                r["message"]["content"] = rng.choice([None, 3, "text", ["s", 1], [{"type": "text", "text": None}], [{"type": "tool_use", "id": 4}],
                                                      [{"type": "tool_result", "tool_use_id": 7}]])
            elif k == 9:
                r["isCompactSummary"] = rng.choice([True, 1, False])
            elif k == 10:
                i = rng.randrange(len(self.recs))              # written out of order
                self.recs.insert(i, self.recs.pop(rng.randrange(len(self.recs))))
            elif k == 11:
                r["logicalParentUuid"] = rng.choice([self.some(), "", "gone2"])


def fuzz(em, out, seed, count):
    out = Path(out)
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    with open(out / "cases.jsonl", "w") as fh:
        for i in range(count):
            rng = random.Random("%s/%d" % (seed, i))
            w = World(rng)
            for _ in range(rng.choice([2, 5, 12, 30, 60])):
                w.step()
            if not w.recs:
                w.prompt()
            w.damage()
            d = out / ("w%d" % i)
            d.mkdir()
            k = rng.choice([1, 1, 2, 3])                       # cut into files: a resumed session's chain crosses them
            cuts = sorted(rng.randrange(len(w.recs) + 1) for _ in range(k - 1))
            parts = [w.recs[a:b] for a, b in zip([0, *cuts], [*cuts, len(w.recs)])]
            files, links = [], {}
            for j, p in enumerate(parts):
                if j and p and rng.random() < .5:
                    p[0]["parentUuid"] = None                  # a fresh head, recorded or not
                    if rng.random() < .8:
                        links["s%d" % j] = "s%d" % rng.choice([j - 1, j - 1, 9])
                f = d / ("s%d.jsonl" % j)
                f.write_text("".join(json.dumps(r) + "\n" for r in p))
                files.append(str(f))
            leaf = files[-1] if rng.random() < .9 else rng.choice(files)
            rng.shuffle(files)
            override = rng.choice([None, None, None, w.some(), "nowhere", ""])
            em._JSONL_CACHE.clear()
            fh.write(json.dumps(case(em, files, leaf, override, links, out)) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fuzz"); ap.add_argument("--seed", default="0"); ap.add_argument("--count", type=int, default=2000)
    ap.add_argument("--files", nargs="+")
    a = ap.parse_args()
    os.environ["ROMP_RECORD_STORE"] = "off"
    sys.path.insert(0, str(ROOT / "kernel"))
    spec = importlib.util.spec_from_file_location("romp_em_graph", ROOT / "kernel" / "event_model.py")
    em = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(em)
    if a.fuzz:
        with contextlib.redirect_stderr(open(os.devnull, "w")):      # one notice per damaged stamp's file
            fuzz(em, a.fuzz, a.seed, a.count)
    elif a.files:
        out = Path(a.files[0])
        out.mkdir(parents=True, exist_ok=True)
        with open(out / "cases.jsonl", "w") as fh:
            for f in a.files[1:]:
                em._JSONL_CACHE.clear()
                fh.write(json.dumps(case(em, [os.path.abspath(f)], os.path.abspath(f), None, {})) + "\n")
    else:
        ap.error("one of --fuzz, --files")


if __name__ == "__main__":
    main()

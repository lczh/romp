#!/usr/bin/env python3
"""The conversation graph's oracle (rust/SPIKE.md, M2.1): Python's FileAdapter over transcripts, as cases romp-spike graph
answers and compares.

    ROMP_GRAPH_CASES=DIR PYTHONPATH=tools/rust-spike python3 -m pytest -p dump_graph tests/test_event_model_golden.py …
        every graph the suite builds, its files copied to DIR, one JSON line a case in DIR/cases.jsonl
    dump_graph.py --fuzz OUT [--seed S] [--count N]     random and damaged graphs
    dump_graph.py --files OUT FILE…                     one case a transcript file (paths kept, nothing copied)
    dump_graph.py --atoms DIR                           the cases of DIR again from their files, each with its atoms (M2.2)
                                                        and, for a captured parse_session call, its tree (M2.3)

A case: {"files", "leaf", "override", "links", "want"}, `want` the answer (Graph::answer builds the same value) or
{"raises": the exception's type}; with atoms also "ask" (the session, whether it is SDK-backed, a postal index made up from the
message ids in the files) and "atoms": {"atoms": every atom in order, a large one by the SHA-1 of its json.dumps, "carry"}. A case with "parse" (parse_session's other arguments; states and postal as rows) has
"tree": {"head": the tree without its turns, "turns": as the atoms}, or {"raises"}."""
import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
import random
import re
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


BIG = 20000


def ask_of(files):
    """The parse's other inputs, made up from the files: half the message ids resolve, one in eight to an empty peer."""
    mids = sorted({m.decode("utf-8", "replace") for f in files if os.path.isfile(f)
                   for m in re.findall(rb"romp-msg-id:\s*([^\s\\\"<>]+)", Path(f).read_bytes())})
    h = lambda m: hashlib.sha1(m.encode()).digest()[0]       # noqa: E731
    return {"session": "11111111-2222-3333-4444-555555555555", "sdk": sum(map(len, map(os.path.basename, files))) % 2 == 0,
            "postal": {m: "" if h(m) % 8 == 0 else "peer-" + m[:4] for m in mids if h(m) % 2 == 0}}


def atoms_answer(em, ad, ask):
    ad.sdk_human = ask["sdk"]
    st, keep = {}, em._emit_state
    em._emit_state = lambda: st.setdefault("st", keep())      # the carry atoms() leaves is its own local
    try:
        out = ad.atoms(ask["session"], ask["postal"])
    finally:
        em._emit_state = keep
    st = st["st"]
    rows = []
    for a in out:
        d = json.dumps(a)
        rows.append(a if len(d) <= BIG else {"sha1": hashlib.sha1(d.encode()).hexdigest(), "uuid": a["uuid"]})
    return {"atoms": rows,
            "carry": {"replay": sorted(st["replay"]), "skillLoads": [[u, n] for u, n in st["skill_loads"].items()],
                      "missRec": sorted(st["postal_miss_rec"]), "missAtt": sorted([t, h] for t, h in st["postal_miss_att"]),
                      "maxPpt": int(st["max_ppt"]), "lastBoundary": st["last_boundary"]}}


def case(em, files, leaf, override, links, base=None, atoms=True):
    rel = (lambda p: os.path.relpath(p, base)) if base else str
    c = {"files": [rel(f) for f in files], "leaf": rel(leaf), "override": override, "links": [[a, b] for a, b in links.items()]}
    try:
        c["want"] = answer(em, em.FileAdapter(files, leaf, leaf_override=override, resume_links=links))
    except Exception as e:                               # noqa: BLE001 - what Python raises, the port must refuse
        c["want"] = {"raises": type(e).__name__}
        return c
    if atoms:
        c["ask"] = ask_of([*files, leaf])
        try:
            c["atoms"] = atoms_answer(em, em.FileAdapter(files, leaf, leaf_override=override, resume_links=links), c["ask"])
        except Exception as e:                           # noqa: BLE001
            c["atoms"] = {"raises": type(e).__name__}
    return c


def tree_answer(em, files, leaf, override, p):
    for c in (em._JSONL_CACHE, em._ASM_CACHE, em._FILE_HEAD_T):
        c.clear()
    t = em.plain_tree(em.parse_session(leaf, p["rompuuid"], name=p["name"], color="#123456", dir=p["dir"], candidate_files=files, states=list(p["states"]),
                                       postal_log=list(p["postal"]), now=p["now"], sdk_human=p["sdk"], leaf_override=override))
    turns = [(u, json.dumps(u)) for u in t["turns"]]
    return {"head": {k: v for k, v in t.items() if k != "turns"},
            "turns": [u if len(d) <= BIG else {"sha1": hashlib.sha1(d.encode()).hexdigest(), "id": u["id"]} for u, d in turns]}


def with_tree(em, c, p, base=None):
    """The case with parse_session's answer for its files; the resume links come from the rows, as the parse reads them."""
    at = lambda f: str(Path(base) / f) if base else f        # noqa: E731
    c["parse"] = p
    try:
        c["tree"] = tree_answer(em, None if p["alone"] else [at(f) for f in c["files"]], at(c["leaf"]), c["override"], p)
    except Exception as e:                                   # noqa: BLE001
        c["tree"] = {"raises": type(e).__name__}
    return c


def redo(em, d):
    d = Path(d)
    rows = [json.loads(ln) for ln in open(d / "cases.jsonl")]
    with open(d / "cases.jsonl.new", "w") as fh:
        for c in rows:
            em._JSONL_CACHE.clear()
            at = lambda f: str(d / f)                    # noqa: E731
            new = case(em, [at(f) for f in c["files"]], at(c["leaf"]), c["override"], dict(c["links"]), d)
            fh.write(json.dumps(with_tree(em, new, c["parse"], d) if "parse" in c else new) + "\n")
    os.replace(d / "cases.jsonl.new", d / "cases.jsonl")


# ── the capture ──────────────────────────────────────────────────────────────────────────────────────────────────────
class Capture:
    def __init__(self, out):
        self.out, self.seen, self.n, self.lost = Path(out), set(), 0, 0
        self.out.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.out / "cases.jsonl", "a")

    def wrap(self, em):
        orig, cap = em.FileAdapter.__init__, self

        def init(ad, candidate_files, leaf_path, leaf_override=None, resume_links=None, seed=None, records=None):
            orig(ad, candidate_files, leaf_path, leaf_override=leaf_override, resume_links=resume_links, seed=seed, records=records)
            if seed is None and records is None:
                cap.take(em, ad, candidate_files, leaf_path, leaf_override, dict(resume_links or {}))
        em.FileAdapter.__init__ = init
        parse = em.parse_session

        def parse_session(leaf_path, rompuuid=None, name=None, color="#888888", dir=None, candidate_files=None, states=None,
                          postal_log=None, now=None, sdk_human=False, leaf_override=None, **kw):
            if not kw.get("tail_records"):
                try:
                    cap.take_parse(em, leaf_path, rompuuid, name, candidate_files, states, postal_log, now, sdk_human, leaf_override)
                except Exception:                            # noqa: BLE001 - the capture must not fail the suite's own call
                    cap.lost += 1
            return parse(leaf_path, rompuuid, name, color, dir, candidate_files, states, postal_log, now, sdk_human, leaf_override, **kw)
        em.parse_session = parse_session

    def rows(self, src):
        """The rows of a states or postal argument, read here and not through the module's cache."""
        if src is None or isinstance(src, list):
            return list(src or [])
        out = []
        for ln in (Path(src).read_text(errors="replace").splitlines() if Path(src).is_file() else []):
            try:
                out.append(json.loads(ln))
            except ValueError:
                pass
        return out

    def take_parse(self, em, leaf, rompuuid, name, files, states, postal, now, sdk, override):
        srows = self.rows(states)
        given = [str(f) for f in (files if files is not None else [leaf])]
        all_files = em._lineage_closure(Path(leaf), given, em.resume_fork_links(srows))
        data = {f: (Path(f).read_bytes() if Path(f).is_file() else None) for f in dict.fromkeys([*map(str, all_files), str(leaf)])}
        p = {"alone": files is None, "rompuuid": rompuuid, "name": name, "dir": "/w", "states": srows, "postal": self.rows(postal),
             "now": now, "sdk": bool(sdk)}
        h = hashlib.sha256(repr((sorted(data.items()), given, str(leaf), override, json.dumps(p))).encode()).hexdigest()
        if h in self.seen or sum(len(d or b"") for d in data.values()) > 8 << 20:
            return
        self.seen.add(h)
        put, dirs = {}, {}
        for f, d in data.items():                        # files of one directory stay together: the lineage is found by name
            k = dirs.setdefault(os.path.dirname(f), str(len(dirs)))
            put[f] = os.path.join("p" + h[:16], k, Path(f).name)
            (self.out / put[f]).parent.mkdir(parents=True, exist_ok=True)
            if d is not None:
                (self.out / put[f]).write_bytes(d)
        self.fh.write(json.dumps({"files": [put[f] for f in given], "leaf": put[str(leaf)], "override": override,
                                  "links": [[a, b] for a, b in em.resume_fork_links(srows).items()], "parse": p}) + "\n")
        self.fh.flush()
        self.n += 1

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
        terminalreporter.write_line("graph cases: %d, calls not captured: %d" % (_CAP.n, _CAP.lost))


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
        rng = self.rng
        if rng.random() < .4:
            return rng.choice(["go on", "", "  ", "\u001c", "do it", "caf\u00e9", "go  on\n", "[Request interrupted by user]"])
        name = rng.choice(["/usage", "usage", "", " /jld ", "jld", "a<b"])
        mid = "m-%d" % rng.randrange(12)
        post = "<!-- romp-msg-id: %s -->" % mid + rng.choice(["", "<!-- romp-msg-kind: question -->", "\n<!--romp-msg-kind:other-->", " <!-- romp-msg-kind: delegate-->"])
        t = rng.choice([
            "<command-name>%s</command-name>" % name, "<command-message>x</command-message>\n<command-name>%s</command-name>" % name,
            "<command-name>%s</command-name><command-args> a b </command-args>" % name, "%s now" % name, name, "<command-args>x</command-args>",
            "<command-message>x</command-message><command-name>%s</command-name><skill-format>true</skill-format>" % name,
            "<local-command-stdout>\u001b[38;5;114mgreen\u001b[39m \u001b[</local-command-stdout>", "<local-command-stderr>no</local-command-stderr>",
            "<local-command-stdout>unclosed", "<local-command-caveat>c</local-command-caveat>",
            "Base directory for this skill: /x\n# Skill", "S" * 16001, "[Image: a.png]", "[Image: a] b", "[Image #1]",
            "<task-notification>done</task-notification>", "<task-notifications>", "[SYSTEM NOTIFICATION - NOT USER INPUT]\nx",
            " <system-reminder>r</system-reminder>", "[SCHEDULED TASK - AUTOMATED FIRING OF A CONFIGURED PROMPT] go",
            "Another Claude session sent a message: hi", "<prompt> a peer \u017fe\u017f\u017fion sent a message while you were working: hi",
            "A peer session sent a message, hi", "<cross-session-message from=\"a\">b</cross-session-message>", "<cross-session-messages>",
            "mail " + post, post + " then " + post.replace("m-", "m-1"), "<!-- romp-msg-id: a b -->", "<!-- romp-msg-id:x-->y -->",
            "nudge <!-- romp-injected -->", "nudge <!--romp-auto--> <!-- romp-injected-->", "<!-- romp-auto x -->"])
        return rng.choice([t, t, t, " \n" + t, t + " tail"])

    def prompt(self, **kw):
        rng = self.rng
        self.pid += rng.random() < .8                                  # a prompt id can be shared (a command's twins)
        for k, p, v in (("promptSource", .4, ["typed", "queued", "sdk", "system", "x", ""]), ("isMeta", .15, [True, False]),
                        ("origin", .25, [{"kind": k, "subkind": b, "name": "n", "body": "b" * rng.choice([1, 16001])} for k in
                                         ("human", "peer", "task-notification", "channel", "") for b in ("scheduled-trigger", "peer-send-message", None)]),
                        ("sourceToolUseID", .1, ["t%d_0" % i for i in range(self.n)] or ["t"])):
            if rng.random() < p:
                kw.setdefault(k, rng.choice(v))
        c = self.rng.choice([self.text(), self.text(), [{"type": "text", "text": self.text()}], [{"type": "image"}], [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]])
        return self.add("user", promptId="p%d" % self.pid, message={"role": "user", "content": c}, **kw)

    def reply(self, **kw):
        rng = self.rng
        if rng.random() < .1:
            kw.update(isApiErrorMessage=True, apiErrorStatus=rng.choice([529, "529", True, None]))
        if rng.random() < .06:
            self.add("system", subtype="model_refusal_fallback", content=rng.choice(["why", None]), originalModel="a", fallbackModel=rng.choice(["b", ""]),
                     **rng.choice([{}, {"scope": "local", "apiRefusalCategory": "c"}, {"scope": None}]))
        m = {"id": "m%d" % self.n, "role": "assistant", "content": [{"type": "text", "text": self.text()}], "stop_reason": rng.choice([None, "end_turn"]),
             "model": "x", "usage": {"output_tokens": 3, "rate": 0.1}, "type": "message"}
        return self.add("assistant", message=dict(rng.sample(list(m.items()), len(m))), **kw)

    def result(self):
        """What a tool gave back: nothing said, words, blocks, a structure, with mail in it now and then."""
        rng = self.rng
        post = "mail <!-- romp-msg-id: %s --> read" % rng.choice(["m-%d" % rng.randrange(12), "m-\u00e9"])
        return rng.choice([{}, {}, {"content": None}, {"content": "done"}, {"content": post}, {"content": [{"type": "text", "text": post}, {"type": "text", "text": "\u00e9 " + post}]},
                           {"content": [{"type": "image"}, post]}, {"content": {post: 1, "b": [post, 2]}}])

    def batch(self):
        rng, mid, calls = self.rng, "m%d" % self.n, []
        k = rng.randrange(1, 4)
        for i in range(k):
            tid = "t%d_%d" % (self.n, i)
            name = rng.choice(["Bash", "Skill"])
            calls.append((self.add("assistant", message={"id": mid, "role": "assistant", "content": [{"type": "tool_use", "id": tid, "name": name}]}), tid))
        rng.shuffle(calls)
        for u, tid in calls[:rng.choice([k, k, rng.randrange(k + 1)])]:
            self.add("user", parent=u, message={"role": "user", "content": [{"type": "tool_result", "tool_use_id": rng.choice([tid, tid, tid, "tx", None]), **self.result()},
                                                                         *rng.choice([[], [], [{"type": "text", "text": self.text()}]])]}, sourceToolUseID=tid,
                     **rng.choice([{}, {"toolUseResult": {"answers": {"q": 1.5}}}, {"toolUseResult": {"file": "x"}}, {"toolUseResult": "error"}]))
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

    def command(self):
        """A typed slash command: the raw prompt and its wrapper, one prompt id, either order; sometimes near misses."""
        rng, pid = self.rng, "k%d" % self.n
        name = rng.choice(["/usage", "/jld"])
        raw = rng.choice([name, name + " a b", name + "x", " " + name, "go " + name, name + "\nmore"])
        wrap = rng.choice(["<command-name>%s</command-name>", "<command-message>m</command-message><command-name>%s</command-name>",
                           "<command-name>%s</command-name><command-args>a b</command-args>", "<command-message>%s</command-message>"])
        said = [raw, wrap % rng.choice([name, name[1:]])]
        rng.shuffle(said)
        for t in said:
            self.add("user", promptId=pid if rng.random() < .9 else "other", message={"content": rng.choice([t, [{"type": "text", "text": t}]])})
        if rng.random() < .5:
            self.add("user", message={"content": "<local-command-stdout>out</local-command-stdout>"})

    def compact(self):
        rng = self.rng
        anchor, pid, attached = self.tip, "c%d" % self.n, rng.random() < .3
        ghost = rng.random() < .2
        meta = {"preservedSegment": {rng.choice(["tailUuid", "anchorUuid", "headUuid"]): rng.choice([self.some(), "nowhere"])}}
        b = self.add("system", parent=None, move=attached, subtype="compact_boundary", logicalParentUuid="ghost%d" % self.n if ghost else anchor,
                     compactMetadata=rng.choice([meta, meta, None, {}]))
        kw = {"promptId": pid} if rng.random() < .8 else {}
        if rng.random() < .9:
            if attached and rng.random() < .4:
                b = self.add("attachment", parent=b, attachment={"type": "hook"})
            self.add("user", parent=b, move=attached, isCompactSummary=True, message={"content": rng.choice(["This session is being continued", "S" * 8001])}, **kw)
        if attached and rng.random() < .6:                     # the restored tail, or the person repeating themselves
            for r in [r for r in self.recs if r.get("type") == "user" and not r.get("isCompactSummary")][-3:]:
                self.add("user", message=r.get("message"), **({"timestamp": r["timestamp"]} if rng.random() < .3 and r.get("timestamp") else {}))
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
        elif x < .69:
            self.command()
        elif x < .75:
            self.storm()
        elif x < .81:
            self.compact()
        elif x < .88 and self.recs:
            self.tip = self.some()                             # a rewind
        elif x < .92:
            q = rng.choice(["queued words", self.text(), [{"type": "text", "text": self.text()}], [{"type": "image"}]])
            for _ in range(rng.choice([1, 1, 2])):
                self.add("attachment", move=rng.random() < .5, attachment={"type": "queued_command", "prompt": q, **rng.choice(
                    [{}, {}, {"commandMode": "task-notification"}, {"origin": {"kind": "peer", "from": "z"}}])})
                if rng.random() < .5:                          # sent earlier than it landed, or a verbatim copy
                    self.recs[-1]["timestamp"] = rng.choice(self.recs).get("timestamp", "2026-09-21T00:00:00Z")
        elif x < .95:
            self.tip = None                                    # a /clear
        else:
            self.recs.append({"type": rng.choice(["mode", "queue-operation", "summary"])})

    def arguments(self, links):
        """parse_session's other arguments: a states log with idle spans, salvaged replies and the resumes, and a postal log."""
        rng, t0 = self.rng, 1_790_000_000
        at = lambda: rng.choice([rng.randrange(t0 - 50, self.t + 100), rng.randrange(t0, self.t + 1), rng.randrange(t0, self.t + 1) + 0.5])   # noqa: E731
        said = [b.get("text") for r in self.recs if r.get("type") == "assistant" and isinstance(r.get("message"), dict)
                for b in (r["message"].get("content") if isinstance(r["message"].get("content"), list) else []) if isinstance(b, dict)]
        said = [t for t in said if isinstance(t, str) and t.strip()] or ["none said"]
        rows = [{"t": at(), "state": rng.choice(["idle", "waiting", "working"])} for _ in range(rng.choice([0, 1, 4, 12]))]
        for _ in range(rng.choice([0, 0, 1, 3, 6])):
            t = rng.choice([rng.choice(said), rng.choice(said)[:3], rng.choice(said) + " more", "never kept", "never kept, longer", "API Error: 529", "", "(no content)"])
            rows.append({"t": rng.choice([at(), at(), at(), 0, None]), "orphanReply": rng.choice([{"text": t}, {"text": t, "uuid": rng.choice(["o1", "o2", self.some()])}, None])})
        rng.shuffle(rows)
        rows += [{"t": self.t, "resumeFork": {"from": b, "to": a}} for a, b in links.items()]
        if rng.random() < .06:
            rows.append(rng.choice([{"t": "soon", "state": "idle"}, {"t": at(), "state": 3}, {"resumeFork": {"from": 1, "to": "s0"}}, {"resumeFork": {"from": "a/b", "to": "s0"}},
                                    {"resumeFork": {"from": "x" * 300, "to": "s0"}}, {"t": 1e20, "orphanReply": {"text": "lost"}}, {"t": 2**62, "state": "idle"}, {"t": at(), "orphanReply": {"text": 4}}]))
        return {"alone": rng.random() < .1, "rompuuid": rng.choice([None, "sess"]), "name": rng.choice([None, "n", ""]), "dir": "/w", "states": rows,
                "postal": [{"id": "m-%d" % i, "from_id": rng.choice(["p%d" % i, ""])} for i in range(12) for _ in range(2) if rng.random() < .4],
                "now": rng.choice([None, self.t + 30, t0 + 5, self.t + 0.25]), "sdk": rng.random() < .5}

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
                r[rng.choice(["uuid", "parentUuid", "promptId", "message", "logicalParentUuid", "isMeta", "isCompactSummary", "type", "sourceToolUseID",
                              "origin", "toolUseResult", "promptSource", "attachment", "isApiErrorMessage"])] = \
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
                odd = rng.choice(['{"k":"\\ud800\\uZZZZ","k":1,"uuid":"zz","timestamp":"2026-09-01T09:00:00Z"}\n', '{"k":"\\ud800\\x","k":1,"uuid":"zz"}\n',
                                  "[" * 9998 + "]" * 9998 + "\n", "[1]\n", "torn {\n"]) if rng.random() < .04 else ""
                f.write_text(odd + "".join(json.dumps(r) + "\n" for r in p))
                files.append(str(f))
            leaf = files[-1] if rng.random() < .9 else rng.choice(files)
            rng.shuffle(files)
            override = rng.choice([None, None, None, w.some(), "nowhere", ""])
            em._JSONL_CACHE.clear()
            c = case(em, files, leaf, override, links, out)
            fh.write(json.dumps(with_tree(em, c, w.arguments(links), out)) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--fuzz"); ap.add_argument("--seed", default="0"); ap.add_argument("--count", type=int, default=2000)
    ap.add_argument("--files", nargs="+")
    ap.add_argument("--atoms", metavar="DIR")
    ap.add_argument("--state", metavar="DIR", help="with --files: a romp state directory, for each file's states rows and the postal log")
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
                c = case(em, [os.path.abspath(f)], os.path.abspath(f), None, {})
                if a.state:                              # a real session's own states rows and postal log
                    rows = lambda p: list(em._read_jsonl(p)) if p.is_file() else []    # noqa: E731
                    states = rows(Path(a.state) / "states" / (Path(f).stem + ".jsonl"))
                    c = with_tree(em, c, {"alone": True, "rompuuid": None, "name": None, "dir": None, "states": states,
                                          "postal": rows(Path(a.state) / "timeline" / "messages.jsonl") if states else [], "now": 1_798_000_000, "sdk": True})
                fh.write(json.dumps(c) + "\n")
    elif a.atoms:
        with contextlib.redirect_stderr(open(os.devnull, "w")):
            redo(em, a.atoms)
    else:
        ap.error("one of --fuzz, --files, --atoms")


if __name__ == "__main__":
    main()

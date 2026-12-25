#!/usr/bin/env python3
"""The parsed transcript as romp-read gives it (rust/SPIKE.md, M3.1), against the document Python's own writer makes of the same files
(em.asm_build_document) row by row, against Python's whole tree past the document's cut, and against the kernel's running parse as the
glue compares it live (kernel/rust_tree.py).

    check_tree.py --state COPY [--claude-dir DIR]     every living session of a private copy of a state directory, transcripts cloned first
    check_tree.py --cases DIR [--every N/K]           dump_graph.py's cases (random, or captured from romp's tests), as files that grow in nine steps
    check_tree.py --fuzz N [--seed S]                 the same over N new random ones

Needs rust/target/ext/romp-read (scripts/build-rust-ext.sh). Prints counts and places, never a text."""
import argparse
import collections
import contextlib
import gzip
import importlib.util
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
BIN = Path(os.environ.get("ROMP_READ_BIN") or ROOT / "rust" / "target" / "ext" / "romp-read")
SID = "11111111-2222-3333-4444-555555555555"


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = sys.modules[name] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Reader:
    """romp-read itself, asked as the kernel asks it."""

    def __init__(self):
        self.p = subprocess.Popen([str(BIN)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.n = 0

    def ask(self, **msg):
        self.n += 1
        self.p.stdin.write(json.dumps(dict(msg, id=self.n, tree=True, ask=True)).encode() + b"\n"); self.p.stdin.flush()
        a = json.loads(self.p.stdout.readline())
        assert a["id"] == self.n
        if a["light"] is not None:
            a["rows"] = self.p.stdout.read(a["light"]["bytes"])
        return a

    def close(self):
        self.p.kill(); self.p.wait(); self.p.stdin.close(); self.p.stdout.close()


class Kept:
    """What a kernel that used the answers would hold: the turns that stand, and the later ones as they come."""

    def __init__(self):
        self.version, self.turns, self.landed, self.kept = None, [], [], 0

    def take(self, a):
        said, rows, at = a["light"], a["rows"].split(b"\n"), 0
        new = []
        for t in said["turns"]:
            new.append((t, rows[at:at + len(t["uuids"])])); at += len(t["uuids"])
        assert rows[at:] == [b""], "rows left over"
        self.kept = said["keep"]
        self.turns = self.turns[:said["keep"]] + new
        stand, more = said["landed"]
        assert stand in (0, len(self.landed))
        self.landed = sorted((self.landed if stand else []) + more)
        self.version, self.said = said["version"], said


def head_first(em_head, s):
    return {**{k: s[k] for k in em_head if k in s}, **s}


def against_document(em, rt, doc, kept):
    """The first place a document and the rows part, or None: every row, turn and the cut. A document keeps in its record rows what a
    light row says itself: that is taken out by the writer's own rule, and what is left must be the document's to the letter."""
    turns, fsids = doc["turns"], doc["fsids"]
    want = {"seq": doc["cutSeq"], "turns": len(turns) if turns is not None else None, "at": doc["files"][Path(doc["path"]).stem]["cut"][0]}
    if kept.said["cut"] != want:
        return "cut: %s, the document's %s" % (kept.said["cut"], want)
    for i, td in enumerate(turns or ()):
        row, atoms = kept.turns[i]
        if json.dumps({k: v for k, v in td.items() if k != "atoms"}) != json.dumps(row):
            return "turns[%d].%s" % (i, next((k for k in row if json.dumps(row[k]) != json.dumps(td.get(k))), "keys"))
        if len(td["atoms"]) != len(atoms):
            return "turns[%d].atoms" % i
        for j, k in enumerate(td["atoms"]):
            want, got = json.loads(doc["atoms"][k]), json.loads(atoms[j])
            rr = doc["records"][want.pop("r")] if "r" in want else None
            if rr is not None:
                s = got["s"]
                for f, v in (("uuid", rr[0]), ("fsid", fsids[rr[6]]), ("session_id", doc["rompuuid"]), ("t", rr[5]), ("parentUuid", rr[9])):
                    if s.get(f) == v:
                        s.pop(f)
                if s.get("type") == {"u": "user", "a": "assistant", "s": "system"}.get(rr[2]):
                    s.pop("type")
                if not s:
                    got.pop("s")
                if "s" in want:
                    want["s"] = head_first(rt.HEAD, want["s"])
            if json.dumps(want) != json.dumps(got):
                bad = next((f for f in {**want, **got} if json.dumps(want.get(f)) != json.dumps(got.get(f))), "keys")
                deep = [f for f in {**want.get(bad, {}), **got.get(bad, {})} if want[bad].get(f) != got[bad].get(f)] if isinstance(want.get(bad), dict) and isinstance(got.get(bad), dict) else ""
                return "turns[%d].atoms[%d].%s %s" % (i, j, bad, deep)
    return None


def places(em, files, leaf):
    """uuid -> [its record's number in its file, [offset, length]], from Python's own reader: the last record of a uuid stands."""
    out = {}
    stem = Path(leaf).stem
    for f in [f for f in files if Path(f).stem != stem] + [leaf]:
        ent = em._read_jsonl_entry(str(f))
        if ent is None:
            continue
        offs = ent[7]
        for i, r in enumerate(ent[4]):
            if isinstance(r, dict) and r.get("uuid"):
                out[r["uuid"]] = [i, [offs[2 * i], offs[2 * i + 1]]]
    return out


def against_tree(em, rt, tree, where, seqs, kept):
    """Every turn of Python's whole tree, those past the cut too, made into rows here."""
    if len(tree["turns"]) != len(kept.turns):
        return "turns: %d against %d" % (len(tree["turns"]), len(kept.turns))
    for i, (t, (row, atoms)) in enumerate(zip(tree["turns"], kept.turns)):
        mine = json.dumps(rt.turn_row(em, t))
        if mine != json.dumps(row):
            mine = json.loads(mine)
            return "tree.turns[%d].%s" % (i, next((k for k in row if json.dumps(row[k]) != json.dumps(mine.get(k))), "keys"))
        for j, a in enumerate(t["atoms"]):
            r, got = rt.atom_row(em, a), json.loads(atoms[j])
            own = "lz" in r or (a.get("uuid") and not a.get("orphaned"))
            want = {**dict(zip(("i", "at"), where[a["uuid"]] if own else [-1])), **r}
            seq = got.pop("seq", None)
            if seqs is not None and own and seq != seqs[a["uuid"]].pop(0):
                return "tree.turns[%d].atoms[%d].seq" % (i, j)
            if json.dumps(want) != json.dumps(got):
                bad = [f for f in {**want, **got} if json.dumps(want.get(f)) != json.dumps(got.get(f))]
                return "tree.turns[%d].atoms[%d].%s" % (i, j, bad)
    if tree["landedTextUuids"] != kept.landed:
        return "landedTextUuids"
    if [list(x) for x in tree["skillLoads"].items()] != kept.said["skillLoads"]:
        return "skillLoads"
    return None


class Python:
    """The event model's side for one session: the private whole parse with its document, and the kernel's running one."""

    def __init__(self, em, root):
        self.em, self.docs = em, Path(root) / "docs"
        self.docs.mkdir(parents=True, exist_ok=True)

    def document(self, leaf, sid, **kw):
        """(the document or None with the writer's word for why, the tree, its private entry): em.asm_build_document's own."""
        em, seen, parse = self.em, [], self.em.parse_session

        def kept(*a, private_entry_out=None, **k):
            tree = parse(*a, private_entry_out=private_entry_out, **k)
            seen.append((tree, private_entry_out[0]))
            return tree
        was, em.parse_session = em._CKPT_DIR_FN, kept
        em._CKPT_DIR_FN = lambda: self.docs
        try:
            cp = em._asm_ckpt_file(leaf)
            cp.unlink(missing_ok=True); cp.with_name(cp.name + ".meta").unlink(missing_ok=True)
            em._ASM_OVERSIZE.clear()
            res = em.asm_build_document(leaf, sid, **kw)
            doc = json.loads(gzip.decompress(cp.read_bytes())) if res["wrote"] else None
        finally:
            em.parse_session, em._CKPT_DIR_FN = parse, was
        return doc, res["reason"], *(seen[0] if seen else (None, None))


def seqs_of(entry):
    """Each uuid's atoms' order in the tree, None where it is their record's: an adopted compaction's is not, nor a message's written twice."""
    ad, out = entry["ad"], collections.defaultdict(list)
    for a in sorted(entry["atoms"], key=lambda a: (a["t"], a["_seq"])):
        if a.get("uuid") in ad.seq_of:
            out[a["uuid"]].append(a["_seq"] if a["_seq"] != ad.seq_of[a["uuid"]] else None)
    return out


# ── the real sessions ──
def real(state, claude, work):
    import check_shadow as cs                                  # its loader: the real kernel over the copy, nothing written outside it
    dw = cs.dw
    pb = dw.load_bcp().load_bench_tools()
    private = tempfile.mkdtemp(prefix="p-", dir=work)
    pb.prepare_env(state, claude, private)
    rec = pb.new_recorder()
    shadow = pb.StateShadow(state, os.path.join(private, "writes"), rec["refused_writes"])
    km, sbmod = pb.load_kernel(dw.REPO, shadow)
    km._sdk_backend = pb.make_backend(sbmod, state, False, True)
    km._sdk_backend.__dict__["login_ok"] = lambda *a, **k: True
    km._codex_backend = False
    pb.install_guards(km, sbmod, shadow, rec, no_git=True)
    live, now = km.Sessions.live(), int(time.time())
    km._live_scope.snapshot, km._live_scope.paths, km._live_scope.sessions, km._live_scope.names = live, {}, {}, km._names_snapshot()
    calls, em = [], km.em
    parse = em.parse_session
    em.parse_session = lambda leaf, **k: calls.append((str(leaf), k)) or parse(leaf, **k)
    for s in km._alive_sessions(now, live):
        km._parse(s["path"], s["sid"], now)
    em.parse_session = parse
    out, seen = [], set()
    for n, (leaf, k) in enumerate(calls):
        if k["rompuuid"] in seen:
            continue
        seen.add(k["rompuuid"])
        links = em.resume_fork_links(em._load_states(k["states"]))
        files = em._lineage_closure(leaf, k["candidate_files"], links)
        d = Path(work) / ("s%d" % n); d.mkdir()
        at = {}
        for f in dict.fromkeys([*map(str, files), leaf]):      # a clone: the running session writes on
            if Path(f).exists():
                at[f] = str(d / Path(f).name)
                subprocess.run(["cp", "-c", f, at[f]], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        out.append({"leaf": at[leaf], "sid": k["rompuuid"], "files": [at[str(f)] for f in k["candidate_files"]], "states": k["states"], "postal": k["postal_log"],
                    "now": now, "sdk": k["sdk_human"], "cut": k.get("leaf_override")})
    return km, out


def question(s):
    return {"sid": s["sid"], "leaf": s["leaf"], "files": s["files"], "sdk": s["sdk"], "cut": s["cut"], "now": s["now"], "states": s["states"], "postal": s["postal"], "seen": []}


def one(em, rt, py, reader, s, kept, n, held=True):
    """One state of one session's files, asked once: the count is added to, and the place of a difference returned. `held` False: the
    answer is taken in and not looked at."""
    def python():
        kw = dict(candidate_files=s["files"], states=s["states"], postal_log=s["postal"], now=s["now"], sdk_human=s["sdk"])
        if s["cut"]:
            return None, "a pending cut", em.parse_session(s["leaf"], rompuuid=s["sid"], leaf_override=s["cut"], **kw), None
        return py.document(s["leaf"], s["sid"], **kw)
    raised = None
    try:
        doc, why, tree, entry = python()
    except Exception as e:                                     # noqa: BLE001 - where Python raises the port must refuse
        raised = e
        tree = None
    a = kept.answer = reader.ask(**question(s), have=kept.version)
    if a["light"] is None:
        n["refused"] += 1
        n["refused where python answers" if tree is not None else "refused where python raises"] += 1
        n["why: " + a["why"]] += 1
        kept.version = None
        return None
    kept.take(a)
    kept.tree = tree
    if tree is None:
        n["python raised, rust answers"] += 1
        return "raised: %s" % type(raised).__name__ if raised is not None else "no tree"
    n["trees"] += 1; n["turns"] += len(tree["turns"]); n["atoms"] += sum(len(t["atoms"]) for t in tree["turns"]); n["turns kept"] += kept.kept
    n["sdk"] += bool(s["sdk"]); n["bytes"] += len(a["rows"]); n["ms"] += sum(a["ms"])
    if not held:
        return None
    if doc is not None:
        n["documents"] += 1; n["documents with turns"] += doc["turns"] is not None; n["document rows"] += len(doc["atoms"])
        bad = against_document(em, rt, doc, kept)
        if bad:
            return bad
    else:
        n["no document: %s" % why] += 1
        cut = kept.said["cut"]
        if why in ("noCut", "unsplittable", "reuse", "closure") and cut != why:
            return "cut: %s, the writer's word %s" % (cut if isinstance(cut, str) else "a cut", why)
    return against_tree(em, rt, tree, places(em, em._lineage_closure(s["leaf"], s["files"], em.resume_fork_links(em._load_states(s["states"]))), s["leaf"]),
                        seqs_of(entry) if entry is not None else None, kept)


# ── files that grow ──
def grow(em, rt, cases, root, n, bad, every=(0, 1), sides=("rows", "glue"), reader=None, most=None):
    """Each case's files written step by step, every state of them compared: by `rows`, against the document and the whole tree, and by
    the `glue`, as the kernel does it. Ends after `most` differences."""
    rsh = load("romp_rust_shadow_for_trees", ROOT / "kernel" / "rust_shadow.py")
    reader, py, d = reader or Reader(), Python(em, root), None
    try:
        for k, (base, c) in enumerate(cases):
            if most is not None and len(bad) >= most:
                break
            if "parse" not in c or k % every[1] != every[0]:
                continue
            p, rng = c["parse"], random.Random(k)
            if d is not None:
                shutil.rmtree(d, ignore_errors=True)
            d = Path(root) / ("w%d" % k)                       # its own: a log put in another's place with the same last bytes reads as that one grown
            shutil.rmtree(d, ignore_errors=True); d.mkdir(parents=True)
            body, at = {}, {}
            for f in dict.fromkeys([*c["files"], c["leaf"]]):
                src = Path(base) / f
                if src.is_file():
                    body[f] = src.read_bytes(); (d / f).parent.mkdir(parents=True, exist_ok=True)
                    at[f] = rng.randrange(len(body[f]) // 2 + 1) if f == c["leaf"] else len(body[f]) - (rng.randrange(len(body[f]) + 1) if rng.random() < .25 else 0)
                    (d / f).write_bytes(body[f][:at[f]])
            leaf, sid = c["leaf"], "%s-%d" % (SID, k)
            real = rng.random() < .5                           # as it happens: the logs beside a transcript are written as time goes, and the clock with them
            when = lambda r: r["t"] if isinstance(r.get("t"), (int, float)) else 0    # noqa: E731
            if real:
                p["states"].sort(key=when)
            states, postal, st, ml = p["states"], p["postal"], rng.randrange(len(p["states"]) + 1), rng.randrange(len(p["postal"]) + 1)
            kept, sh = Kept(), types.SimpleNamespace(em=em, jd=types.SimpleNamespace(STATE=d), km=types.SimpleNamespace(rsh=rsh), n=collections.Counter())
            trees = rt.Trees(sh)
            em._ASM_CACHE.clear(); em._JSONL_CACHE.clear(); em._FILE_HEAD_T.clear()
            em._CKPT_DIR_FN = lambda: d / "ck"
            (d / "ck").mkdir()
            sdk = p["sdk"]
            for step in range(9):
                now = p["now"] + step if isinstance(p["now"], int) else p["now"]
                if real:
                    now = max((em.parse_z(t.decode()) or 0 for f in body for t in re.findall(rb'"timestamp": "([^"]*)"', body[f][:at[f]])), default=0) + 3
                    st = max(st, sum(when(r) <= now for r in states)) if step else sum(when(r) <= now for r in states)
                (d / "states.jsonl").write_text("".join(json.dumps(r) + "\n" for r in states[:st])); (d / "mail.jsonl").write_text("".join(json.dumps(r) + "\n" for r in postal[:ml]))
                s = {"leaf": str(d / leaf), "sid": sid, "files": [str(d / f) for f in ([leaf] if p.get("alone") else c["files"])], "states": str(d / "states.jsonl"), "postal": str(d / "mail.jsonl"),
                     "now": now, "sdk": sdk, "cut": c["override"] if step % 3 != 1 and isinstance(c["override"], str) else None, "real": real}
                n["steps"] += 1
                where = one(em, rt, py, reader, s, kept, n, "rows" in sides)
                if "glue" in sides and where is None and kept.version is not None:
                    where = running(em, rt, trees, reader, kept, s, n)
                    if rng.random() < .3:
                        em._ASM_CACHE.clear()                  # as after an eviction: the next parse restores from the document, where there is one
                if where:
                    n["different"] += 1
                    bad.append("case %d step %d: %s" % (k, step, where))
                    kept.version = None
                if kept.version is None or ("glue" in sides and s["sid"] not in trees.held):
                    trees.held.clear(); kept.version = None    # the two hold the same version or none
                x = rng.randrange(20)
                if x == 0 and at.get(leaf):
                    at[leaf] = rng.randrange(at[leaf]); (d / leaf).write_bytes(body[leaf][:at[leaf]]); n["cut back"] += 1
                    em._FILE_HEAD_T.clear()                    # python remembers a file's first stamp for good: transcripts are not cut back
                elif x == 1:
                    for f in body:
                        if f != leaf and at[f] < len(body[f]):
                            at[f] += 1 + rng.randrange(len(body[f]) - at[f]); (d / f).write_bytes(body[f][:at[f]]); n["another file grew"] += 1
                            break
                elif x == 2:
                    n["only the clock"] += 1
                    continue
                elif x == 3:
                    sdk = not sdk; n["who types flipped"] += 1
                elif leaf in body:
                    to = len(body[leaf]) if step == 7 else min(len(body[leaf]), at[leaf] + rng.randrange(len(body[leaf]) // 5 + 2))
                    with open(d / leaf, "ab") as fh:
                        fh.write(body[leaf][at[leaf]:to])
                    at[leaf] = to
                st, ml = min(len(states), st + (0 if real else rng.randrange(3))), min(len(postal), ml + rng.randrange(3))
    finally:
        reader.close()


def running(em, rt, trees, reader, kept, s, n):
    """The parse as the kernel makes it (folded, or restored from a document it wrote), as the glue compares it with the same answer. Where that
    is not Python's whole parse of the files the glue has to name each turn that differs, and no other."""
    def again():
        a = reader.ask(**question(s), have=None)
        kept.take(a)
        n["asked for whole again"] += 1
        return a
    whole = kept.tree
    out = []
    try:
        tree = em.parse_session(s["leaf"], rompuuid=s["sid"], candidate_files=s["files"], states=s["states"], postal_log=s["postal"], now=s["now"], sdk_human=s["sdk"],
                                leaf_override=s["cut"], asm_mode_out=out)
    except Exception:                                          # noqa: BLE001 - the whole parse did not raise: another step says more
        return "the running parse raised"
    n["running: " + out[-1]] += 1
    keep = kept.kept
    found = trees.settle(s["sid"], s["leaf"], tree, kept.answer, again)
    if not s["cut"]:                                           # as a settle does: the next parse restores from it
        with contextlib.suppress(TypeError):                   # a record whose type is no word
            em.asm_checkpoint_write(s["leaf"], s["sid"], s["sdk"], tree=tree)
    mine, theirs = [rt.light(em, t) for t in tree["turns"]], [rt.light(em, t) for t in whole["turns"]]
    even, by = len(mine) == len(theirs), {t["id"]: i for i, t in enumerate(tree["turns"])}
    of = {i: i if even else by.get(t["id"]) for i, t in enumerate(whole["turns"])}      # which of them the glue holds against which
    want = {i for i, j in of.items() if j is not None and mine[j] != theirs[i]} | (set() if even else {"turns"})
    want |= {k for k in ("landedTextUuids", "skillLoads") if json.dumps(tree[k]) != json.dumps(whole[k])}
    got = {f[1] if f[1] is not None else re.split(r"[:.\[]", f[2])[0]: f for f in found}
    wrong = [f[2] or "turns[%d]: as it was" % f[1] for k, f in got.items() if k not in want]
    # an old turn that stands is looked at now and then only, all but its times and uuids; where the numbers of turns part, by those alone
    old = {k for k in want - set(got) if isinstance(k, int) and k < keep and (not even or sum(len(t["atoms"]) for t in tree["turns"][k + 1:keep]) >= rt.DEPTH)}
    n["apart in an old turn, not looked at this time"] += len(old)
    wrong += ["%s: not seen" % k for k in want - set(got) - old]
    for v, i, place in found:
        if v == "restored" and not (tree["turns"][of[i]].get("pre") and spanless(json.loads(mine[of[i]])) == spanless(json.loads(theirs[i]))):
            wrong.append("%s: taken for an idle span" % place)
    if wrong:
        return "running (%s): %s" % (out[-1], wrong[0])
    if not found:
        n["running same"] += 1
        return None
    kind = "restored" if all(f[0] == "restored" for f in found) else "diff"
    n["python's running parse is not its whole one: " + kind] += 1
    n["the same, logs written as time goes: " + kind] += s["real"]
    for v, _i, place in found:                                 # python's own two part: said as the glue would
        n["%s: %s" % (v, "as it was" if place is None else re.sub(r"\[[^]]*\]", "[]", re.sub(r"\d+", "#", place)))] += 1
    return None


def spanless(turn):
    """A turn's id and its atoms' rows without the idle spans."""
    return turn[0]["id"], turn[0]["t"], turn[0]["ended"], [a for a in turn[1] if a["s"]["type"] != "idle"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--state"); ap.add_argument("--claude-dir", default=os.path.expanduser("~/.claude"))
    ap.add_argument("--cases"); ap.add_argument("--every", default="0/1"); ap.add_argument("--fuzz", type=int); ap.add_argument("--seed", default="t1")
    ap.add_argument("--most", type=int, help="stop after so many differences")
    a = ap.parse_args()
    os.environ["ROMP_RECORD_STORE"] = "off"
    work = tempfile.mkdtemp(prefix="check-tree-")
    n, bad = collections.Counter(), []
    try:
        if a.state:
            sys.path.insert(0, str(HERE))
            km, sessions = real(os.path.realpath(a.state), a.claude_dir, work)
            em, rt = km.em, km.rtr
            em._ASM_FIRST_DOC_MIN = 0
            reader, py = Reader(), Python(em, work)
            for i, s in enumerate(sessions):
                where = one(em, rt, py, reader, s, Kept(), n)
                n["sessions"] += 1; n["MB"] += sum(os.path.getsize(f) for f in s["files"]) // 10 ** 6
                if where:
                    n["different"] += 1; bad.append("session %d: %s" % (i, where))
            reader.close()
        else:
            em, rt = load("romp_em_tree", ROOT / "kernel" / "event_model.py"), load("romp_rust_tree_check", ROOT / "kernel" / "rust_tree.py")
            em._ASM_FIRST_DOC_MIN = 0
            base = a.cases
            with contextlib.redirect_stderr(open(os.devnull, "w")):
                if a.fuzz:
                    base = os.path.join(work, "cases")
                    load("dump_graph_for_trees", HERE / "dump_graph.py").fuzz(em, base, a.seed, a.fuzz)
                k, m = map(int, a.every.split("/"))
                cases = ((base, json.loads(ln)) for ln in open(Path(base) / "cases.jsonl"))
                grow(em, rt, cases, work, n, bad, (k, m), most=a.most)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    kinds = {}
    for b in bad:                                              # one of each cause, with how many there are
        kinds.setdefault(re.sub(r"\d+", "#", b.split(": ", 1)[1]), []).append(b)
    for l in sorted(kinds.values(), key=len, reverse=True)[:20]:
        print("%5d  %s" % (len(l), l[0]))
    print(json.dumps(dict(sorted(n.items())), indent=1))
    ok = not bad and n["trees"] > 0
    print("check_tree: %s, %d different" % ("OK" if ok else "FAILED", len(bad)))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()

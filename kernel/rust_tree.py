"""The parsed transcript from the Rust side, compared and never used (rust/SPIKE.md, M3.1). While STATE/rust-tree says `on`, beside
STATE/rust-shadow, a parse the kernel has just made (judge.parsed_session, on a miss) is asked of romp-read too: the tree as light rows, in
the shape of the event model's assembly document, bodies left in the file. The answer has the turns that changed since the one before, so
what is held here between two is two numbers a turn.

The thread that parsed hands over references and goes on; the rest is this module's own thread's. One tree a second at most. Counted under
memos.rustShadow as `treeRows same/restored/diff/refused/raced/skipped`; a difference is written down by its place, never by a text, an id or a
name, and once. One turn that differs hides no other: a turn restored from a document keeps the idle span that stood when that was written, for
as long as the document stands, and a tree with nothing else apart counts as `restored`."""
import itertools
import json
import os
import threading
import time
from pathlib import Path

SETTING = "rust-tree"
TREE_S = 1.0
REST_S = 0.5            # after a parse, while parts are served: those that follow it are asked for first
MAIL_S = 2.0            # mail this new may have been read by one side and not by the other
SLICE_S = 0.002         # the comparing lets the other threads have the interpreter this often, for as long
HELD = 64               # sessions whose numbers are held
ROWS = 4                # places written down of one comparison
DEPTH, DEEP = 1000, 32  # of the turns said to stand the newest are made into rows again, up to so many atoms; one time in so many, all
STOOD, RESTORED = ": said to stand", " (a restored turn)"
HEAD = ("type", "uuid", "session_id", "t", "fsid", "parentUuid")


def atom_row(em, a):
    """An atom as a light row, less where its record is. `a`: a whole one, or one restored from a document."""
    s = {k: v for k, v in em._atom_scalars(a).items() if k != "lazy"}
    if not a.get("uuid") or a.get("orphaned"):              # an idle span, a salvaged reply, a message absorbed under no id: no record
        return {**({} if a.get("absorbed") else {"syn": 1}), "s": s, **({"m": a["message"]} if "message" in a else {})}
    kind = em._atom_kind(a)
    return {"s": {**{k: s.get(k) for k in HEAD}, **s}, **({"lz": em._lazy_of(a, kind, 0)} if kind in em._LAZY_KINDS else {})}


def turn_row(em, t):
    """A turn's row, as asm_checkpoint_write makes it, less its atoms."""
    head, atoms = {k: t[k] for k in ("id", "t", "end", "ended")}, t["atoms"]
    trig = (t["trigger"] or {}).get("uuid")
    if t.get("pre"):
        return {**head, "segs": t["segs"], "uuids": t["uuids"], "triggerAt": t["uuids"].index(trig) if t["trigger"] is not None else None, "lastT": t["lastT"],
                "maxT": t["maxT"], "lastModel": t["lastModel"], "tools": t["tools"], "pcs": list(t["pcs"].items()), "hT": t["hT"]}
    segs, at = [], 0
    for g in em.segments(t):
        said = em.seg_prompt_atom(g)
        segs.append([g["id"], g["trigger"], g["t"], g["end"], at, len(g["atoms"]), int(any(map(em.atom_has_work, g["atoms"]))),
                     [m for a in g["atoms"] for m in em.atom_mids(a)], int(said is not None and said.get("author") == "human")])
        at += len(g["atoms"])
    uuids, times = [a.get("uuid") for a in atoms], [a["t"] for a in atoms if a.get("t")]
    by = [a for a in atoms if a["type"] == "assistant"]
    models = [m for m in map(em.atom_model, by) if m]
    return {**head, "segs": segs, "uuids": uuids, "triggerAt": uuids.index(trig) if t["trigger"] is not None else None, "lastT": times[-1] if times else None,
            "maxT": max(times, default=None), "lastModel": models[-1] if models else None, "tools": [x for a in by for x in em.atom_tool_uses(a)],
            "pcs": [[a["uuid"], n] for a in atoms if a.get("uuid") and (n := em.atom_prose_chars(a)) > 0],
            "hT": max((a["t"] for a in atoms if a["type"] == "user" and a.get("author") == "human" and not em.is_interrupt_record(a)), default=None)}


def light(em, t):
    """[the turn's row, its atoms'] as text. A restored turn's are read off its document, which builds no atom of it."""
    a = t["atoms"]
    return json.dumps([turn_row(em, t), [atom_row(em, x) for x in (map(a._index.build, a._rows) if t.get("pre") else a)]])


def glance(t):
    """A turn, or its row, by its times and its atoms' uuids alone."""
    return hash((t["id"], t["t"], t["end"], t["ended"], tuple(t["uuids"] if "uuids" in t else [a.get("uuid") for a in t["atoms"]])))


def busy(turn):
    """[a turn's row, its atoms'] without its idle spans and what hangs on them."""
    head, atoms = turn
    real = [a["s"].get("type") != "idle" for a in atoms]
    n = [0, *itertools.accumulate(real)]
    return [{**head, "end": 0, "lastT": 0, "maxT": 0, "uuids": list(itertools.compress(head["uuids"], real)), "triggerAt": None if head["triggerAt"] is None else n[head["triggerAt"]],
             "segs": [[*g[:3], 0, n[g[4]], n[g[4] + g[5]] - n[g[4]], *g[6:]] for g in head["segs"]]}, list(itertools.compress(atoms, real))]


def apart(differ, mine, theirs, at, restored):
    """How two turns' rows that are not the same differ: the verdict and the first place. Of a restored one its idle spans are left out first,
    so that they stand for nothing else that differs in it."""
    def place(a, b):
        return None if json.dumps(a) == json.dumps(b) else differ(a[0], b[0], at) or differ(a[1], b[1], at + ".atoms") or at + ": the text alone"
    first = place(mine, theirs) or at + ": the text alone"
    if not restored:
        return "diff", first
    try:
        more = place(busy(mine), busy(theirs))
    except (IndexError, KeyError, TypeError):               # a row of another shape
        more = first
    return ("diff" if more else "restored"), (more or first) + RESTORED


class Trees:
    def __init__(self, sh):
        self.sh, self.on, self.key, self.word = sh, False, (), ""
        self.slot, self.wake, self.asked = None, threading.Event(), -9.0
        self.forget()
        self.ms, self.size = [0.0, 0.0], [0, 0]

    def forget(self):
        self.held = {}      # session -> (version, the numbers of each turn's row, how many texts landed, their number, how often it was compared)
        self.told = {}      # session -> what was written down of it since it was last the same
        self.missed = {}    # session -> [its parses since the last one compared, whether one ever was]

    # ── the setting, looked at with the shadow's ──
    def look(self, shadow):
        if shadow:
            p = self.sh.jd.STATE / SETTING
            try:
                st = os.stat(p)
                key = (st.st_mtime_ns, st.st_size, st.st_ino)
                self.word = self.word if key == self.key else p.read_text().strip().lower()
            except (OSError, ValueError):
                key, self.word = None, ""
            self.key = key
        want = shadow and self.word == "on"
        if want != self.on:
            was, self.wake = self.wake, threading.Event()
            self.on, self.slot, self.sh.jd._PARSED_FN = False, None, None
            self.forget()
            was.set()                                       # its thread sees another event in its place, and ends
            if want:
                threading.Thread(target=self.loop, args=(self.wake,), daemon=True, name="rust-tree").start()
                self.on, self.sh.jd._PARSED_FN = True, self.offer

    # ── the thread that parsed ──
    def offer(self, sid, leaf, files, key, sdk, session):
        self.missed.setdefault(sid, [0, False])[0] += 1
        if key is None or self.slot is not None or not self.sh.turn_for(sid, self.asked, TREE_S):
            self.sh.n["treeRows skipped"] += 1
            return
        self.asked = time.monotonic()
        self.slot = (sid, leaf, files, key, sdk, session, time.time())
        self.wake.set()

    # ── this module's own ──
    def loop(self, wake):
        while wake.wait() and self.wake is wake:
            wake.clear()
            asked = self.slot
            if asked is None:
                continue
            sid = asked[0]
            try:
                verdict, why = self.one(*asked)
            except Exception as e:                          # noqa: BLE001 - counted, never the kernel's problem
                verdict, why = "skipped", "raised %s" % type(e).__name__
            if self.wake is not wake:
                return                                      # the setting changed meanwhile: the slot is another thread's
            if verdict in ("same", "restored", "diff"):
                self.missed[sid] = [0, True]
            self.slot = asked = None                        # the parse is let go of: the kernel may have dropped it by now
            self.sh.n["treeRows " + verdict] += 1
            if why:
                self.sh.reasons["treeRows %s: %s" % (verdict, why)] += 1

    def one(self, sid, leaf, files, key, sdk, session, since):
        sh, wake, mail = self.sh, self.wake, str(self.sh.jd.MESSAGES)
        if sh.mode == "serve":
            time.sleep(REST_S)
            if sh.busy or not sh.q.empty():
                return "skipped", "a part is being made"
        msg = sh.about(sid, leaf, files, key, sdk, session)
        if isinstance(msg, str):
            return "skipped", msg
        try:                                                # the parse's key does not name the mail log, which says who wrote a message
            st = os.stat(mail)
            if st.st_mtime > since - MAIL_S:
                return "raced", ""
            msg["seen"].append([mail, st.st_mtime, st.st_size])
        except OSError:
            msg["seen"].append([mail, None, None])

        def ask(have):
            a = sh.ask_now(sid, dict(msg, tree=True, have=have), lambda: self.wake is not wake)
            if a is not None:
                self.ms[0] += sum(a.get("ms") or ())
            if a is not None and a.get("light") is not None:
                self.size = [self.size[0] + len(a["rows"]), max(self.size[1], len(a["rows"]))]
            return a
        a = ask(self.held.get(sid, (None,))[0])             # one that raced, or was never asked, takes nothing back of what is held
        if a is None:
            return "skipped", "no answer"
        if a.get("light") is None:
            if a.get("tree") == "raced":
                return "raced", ""
            self.write(sid, [("refused", None, str(a.get("why") or ""))], session)
            return "refused", ""
        t = time.thread_time()
        try:
            found = self.settle(sid, leaf, session, a, lambda: ask(None))
        except Exception as e:                              # noqa: BLE001 - an answer of another shape than it should have is a difference
            found = [("diff", None, "the answer: raised %s" % type(e).__name__)]
        self.ms[1] += (time.thread_time() - t) * 1e3
        if found is None:
            return "raced", ""
        self.write(sid, found, session)
        return next((v for v in ("diff", "restored") if any(f[0] == v for f in found)), "same"), ""

    def write(self, sid, found, session):
        """The places not yet written down of this session, the first few of them; all count among the reasons."""
        generic = self.sh.km.rsh.generic
        if not found:
            self.told.pop(sid, None)
            return
        told, new = self.told.setdefault(sid, set()), []
        for verdict, i, place in found:
            if place is None:                               # a turn that differs as it did
                continue
            if (i, generic(place)) not in told and len(new) < ROWS:
                new.append((verdict, place))
            else:
                self.sh.reasons[generic(place)] += 1
            told.add((i, generic(place)))
        cut = {"cutTurn": session["cutTurn"]} if session.get("cutTurn") else {}   # a restored tree's later turns can differ from a whole one's too
        for verdict, place in new:
            self.sh.log(sid, {"treeRows": verdict, **cut, "apart": len(found)}, place)
        while len(self.told) > HELD:
            self.told.pop(next(iter(self.told)))

    def settle(self, sid, leaf, session, a, whole):
        """What the parse and the other side's answer say apart: (the verdict, the turn or None, the place or None where it is as it was), each. A
        turn said to stand that is not what it was is asked for again (`whole`), with all others: its row alone tells one wrongly said to stand
        from one the kernel has taken from a document since. None: there was no such answer, and nothing else to say."""
        found = self.compare(sid, leaf, session, a["light"], a["rows"])
        stood = {f[1]: f for f in found if f[2] and STOOD in f[2]}
        if not stood:
            return found
        a = whole()
        if a is None or a.get("light") is None:             # it is held to the same numbers the next time
            return [f for f in found if f[1] not in stood] or None
        found = self.compare(sid, leaf, session, a["light"], a["rows"])
        named = {f[1] for f in found}
        return found + [f for i, f in stood.items() if i not in named]

    def compare(self, sid, leaf, session, said, rows):
        """The same, of one answer. What the other side says is held after it, whatever this one says: the numbers of its rows, and beside those
        of a turn that differs the number of this one's and the verdict."""
        em, differ, turns = self.sh.em, self.sh.km.rsh.differ, session["turns"]
        _v, marks, landed, texts, nth = self.held.pop(sid, None) or (None, [], 0, 0, 0)
        keep, rows, at, found, due = said["keep"], rows.split(b"\n"), 0, [], time.monotonic() + SLICE_S
        atoms = sum(len(r["uuids"]) for r in said["turns"])
        if keep > len(marks) or keep + len(said["turns"]) != said["count"] or atoms != len(rows) - 1:
            return [("diff", None, "the answer: %d turns, %d kept of %d, %d said; %d rows for %d atoms" % (said["count"], keep, len(marks), len(said["turns"]), len(rows) - 1, atoms))]
        marks, nth, even = marks[:keep], nth + 1, len(turns) == said["count"]
        left = DEPTH if nth % DEEP else float("inf")
        # a turn more or less, as where a document was cut inside what is one turn now, moves the others: they are found by what they are
        by = {} if even else {k: t for t in turns for k in (t["id"], glance(t))}
        for i in (*reversed(range(keep)), *range(keep, said["count"])):
            if time.monotonic() > due:
                time.sleep(SLICE_S); due = time.monotonic() + SLICE_S
            t = turns[i] if even else by.get(marks[i][0] if i < keep else said["turns"][i - keep]["id"])
            pre = t if t is not None and t.get("pre") else None     # a restored turn is one object for as long as its document stands
            if i < keep:
                if t is None:
                    continue
                was, mark = marks[i], getattr(pre, "_light", None)
                if mark is None and (left > 0 or len(was) > 2 or glance(t) != was[0]):
                    mark, left = hash(light(em, t)), left - len(t["atoms"])
                    if pre is not None:
                        pre._light = mark
                if len(was) > 2 and mark == was[2]:
                    found.append((was[3], i, None))
                elif mark not in (None, was[1]):
                    found.append(("diff", i, "turns[%d]" % i + STOOD + (RESTORED if pre is not None else "")))
                continue
            row = said["turns"][i - keep]
            theirs = [json.loads(r) for r in rows[at:at + len(row["uuids"])]]
            at += len(theirs)
            where = [(r.pop("i"), r.pop("at", None), r.pop("seq", None)) for r in theirs]
            text = json.dumps([row, theirs])
            marks.append((glance(row), hash(text)))
            if t is None:
                continue
            mine = light(em, t)
            mark = hash(mine)
            if pre is not None:
                pre._light = mark
            verdict, place, js = None, None, range(len(where))    # js: the atoms `where` is of
            if mine != text:
                mine = json.loads(mine)
                verdict, place = apart(differ, mine, [row, theirs], "turns[%d]" % i, pre is not None)
            if verdict == "restored":                       # its other atoms are the same ones
                js = [j for j, r in enumerate(mine[1]) if r["s"]["type"] != "idle"]
                where = [w for w, r in zip(where, theirs) if r["s"]["type"] != "idle"]
            bad = misplaced(t, zip(js, where), leaf) if verdict != "diff" else None
            if bad:
                verdict, place = "diff", "turns[%d].atoms%s%s" % (i, bad, RESTORED if pre is not None else "")
            if verdict:
                marks[i] += (mark, verdict)
                found.append((verdict, i, place))
        if not even:
            n = next((i for i, (t, m) in enumerate(zip(turns, marks)) if glance(t) != m[0]), min(len(turns), len(marks)))
            found.append(("diff", None, "turns: %d items against %d, the same as far as turns[%d]" % (len(turns), len(marks), n)))
        stand, new = said["landed"]
        if stand not in (0, landed):
            found.append(("diff", None, "landedTextUuids: %d said to stand, of %d" % (stand, landed)))
        stand, texts = stand + len(new), number(new) ^ (texts if stand else 0)
        if (stand, texts) != (len(session["landedTextUuids"]), number(session["landedTextUuids"])):
            found.append(("diff", None, "landedTextUuids: %d items against %d" % (len(session["landedTextUuids"]), stand)))
        cut = said["cut"]["turns"] if isinstance(said["cut"], dict) else 0
        if cut is not None and cut < session.get("cutTurn", 0):
            self.sh.n["treeRows cut behind"] += 1           # no difference: turns were taken back since python's document was written
        for a, k in (([list(x) for x in session["skillLoads"].items()], "skillLoads"), (session.get("_readFailed"), "readFailed")):
            place = differ(a, said[k], k)
            if place:
                found.append(("diff", None, place))
        self.held[sid] = (said["version"], marks, stand, texts, nth)
        while len(self.held) > HELD:
            self.held.pop(next(iter(self.held)))
        return found

    def report(self):
        n, missed = sum(self.sh.n["treeRows " + v] for v in ("same", "restored", "diff")), list(self.missed.values())
        return {"on": self.on, "thereMs": round(self.ms[0], 1), "hereMs": round(self.ms[1], 1), "meanBytes": self.size[0] // n if n else 0, "mostBytes": self.size[1],
                "sessions": len(missed), "neverCompared": sum(not ever for _, ever in missed), "mostMissed": max((k for k, _ in missed), default=0)}


def number(ids):
    """One number for a set of ids, whatever their order."""
    out = 0
    for u in ids:
        out ^= hash(u)
    return out


def misplaced(t, where, leaf):
    """The first atom whose record is not where the other side says (`where`: the atom, and the record's number, place and order): a restored one
    names them itself, for a whole one the file is read, and nothing here knows its number or its order."""
    atoms, opened = t["atoms"], {}
    try:
        for j, (i, at, seq) in where:
            if t.get("pre"):
                r = atoms._index._row(atoms._rows[j])
                if (r["i"], r.get("at"), r.get("seq")) != (i, at, seq):
                    return "[%d]: its record's %s" % (j, "place" if (r["i"], r.get("at")) != (i, at) else "order")
                continue
            a = atoms[j]
            if a.get("lazy") is not None:
                if (a["lazy"]["i"], list(a["lazy"]["at"] or ())) != (i, at):
                    return "[%d]: its record's place" % j
                continue
            if not a.get("uuid") or a.get("orphaned"):
                if i != -1 or at is not None:
                    return "[%d]: a record it has not" % j
                continue
            fh = opened.get(a["fsid"]) or opened.setdefault(a["fsid"], open(leaf if Path(leaf).stem == a["fsid"] else Path(leaf).with_name(a["fsid"] + ".jsonl"), "rb"))
            off, n = at or (0, 0)
            fh.seek(max(0, off - 1))
            raw = b"\n" + fh.read(n) if not off else fh.read(n + 1)
            line, id_ = raw[1:], a["uuid"].encode()
            if raw[:1] not in b"\r\n" or line[-1:] not in b"\r\n" or not line.strip() or b"\n" in line[:-1] or (
                    b'"uuid":"%s"' % id_ not in line and json.loads(line.decode("utf-8", "replace")).get("uuid") != a["uuid"]):
                return "[%d]: another line than its record's" % j
    finally:
        for fh in opened.values():
            fh.close()

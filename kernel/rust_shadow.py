"""The Rust read side's shadow (rust/SPIKE.md, M2.5). While STATE/rust-shadow says `on`, each session part of the feed the kernel
derives (_feed_session_entry, on a memo miss) is handed to a small Rust process, rust/crates/romp-read, with the versions of the
files it was derived from and the inputs that process does not read itself yet. It parses the transcript, derives the same part and
says whether the two are the same. Nothing it answers is served: it is counted on /perf (memos.rustShadow), and a difference is
written to STATE/rust-shadow.jsonl by its place, never by its text.

Off (no file, or anything but `on`) nothing here runs but one stat a second. On, the feed's thread pays for the recording and one
JSON dump per derived part; the process runs at the lowest priority, one part at a time, behind a short queue that drops the oldest."""
import collections
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

SETTING = "rust-shadow"
LOG = "rust-shadow.jsonl"
LOG_MAX = 1 << 20
QUEUE = 32
ANSWER_S = 60.0
SINCE_S = 5.0
# the kernel's helpers whose answers the port reads from the snapshot: name -> (its key there, where its session id stands:
# an argument's index, "path" for a transcript path, "row" for a session row). tools/rust-spike/dump_world.py has the same table.
RECORDED = {"_closer_pending": ("closerPending", 0), "_interrupting": ("interrupting", 0), "_session_retrying": ("sessionRetrying", 0),
            "_session_awaiting": ("sessionAwaiting", 0), "_bg_live_norm": ("bgLive", 0), "_api_error": ("apiError", "path"),
            "_interrupted_by": ("interruptedBy", 1), "_peer_answered": ("peerAnswered", 0), "_heal_session_tops": ("healSessionTops", "path"),
            "_awaiting_task_descs": ("awaitingTaskDescs", 0), "_warm_wanted": ("warmWanted", "row"), "_cap_switch_offer": ("capSwitchOffer", 0),
            "_bg_owner_tops": ("bgOwnerTops", 0), "_bg_service_descs": ("bgServiceDescs", 0)}
STORE_TRANSIENT = ("_unread", "_relayPending")


def _plain(o):
    if isinstance(o, (set, frozenset)):
        return sorted(o)
    return str(o)


class Shadow:
    def __init__(self, km):
        self.km, self.jd, self.em = km, km.jd, km.em
        self.key, self.on, self.looked = (), False, -9.0
        self.tl = threading.local()
        self.saved = []
        self.q = queue.Queue(QUEUE)                         # a fresh one per install: its thread ends with it
        self.stopped = False                                # its thread gave up: the next look removes the recorders
        self.why = ""
        self.n = collections.Counter()
        self.reasons = collections.Counter()
        self.ms = [0.0, 0.0]
        self.held = 0
        self.seq = 0
        self.ask = True                                     # hand over only what this process's memory has, and compare the part that
        #                                                     comes back; False hands over every input too, to find where they part
    # ── the setting ──
    def binary(self):
        over = os.environ.get("ROMP_READ_BIN")
        return Path(over) if over else Path(__file__).resolve().parent.parent / "rust" / "target" / "ext" / "romp-read"

    def enabled(self):
        """Read at most once a second; a flip installs or removes the recorders."""
        if time.monotonic() - self.looked < 1.0:
            return self.on
        self.looked = time.monotonic()
        if self.stopped and self.on:
            self.uninstall()
        p = self.jd.STATE / SETTING
        try:
            st = os.stat(p)
            key = (st.st_mtime_ns, st.st_size, st.st_ino)
        except OSError:
            key = None
        if key != self.key:
            self.key = key
            try:
                want = key is not None and p.read_text().strip().lower() == "on"
            except (OSError, ValueError):
                want = False
            if want and not self.binary().exists():
                self.why = "no romp-read: scripts/build-rust-ext.sh builds it"
                want = False
            elif want:
                self.why = ""
            self.stopped = False
            if want != self.on:
                self.install() if want else self.uninstall()
        return self.on

    def install(self):
        km, jd, tl = self.km, self.jd, self.tl

        def patch(mod, name, make):
            real = getattr(mod, name)
            self.saved.append((mod, name, real))
            setattr(mod, name, make(real))

        def recorder(name, key, where):
            def make(real):
                def call(*a, **k):
                    r = real(*a, **k)
                    rec = getattr(tl, "rec", None)
                    if rec is not None:
                        try:
                            rec.answer(name, key, where, a, k, r)
                        except Exception:                # noqa: BLE001 - what is recorded never changes what is answered
                            rec.bad = "recording " + name
                    return r
                return call
            return make
        for name, (key, where) in RECORDED.items():
            patch(km, name, recorder(name, key, where))

        def reader(real):
            def call(sid, *a, **k):
                r = real(sid, *a, **k)
                rec = getattr(tl, "rec", None)
                if rec is not None and rec.body:
                    rec.peers.setdefault(str(sid), r[0] if isinstance(r, tuple) else r)
                return r
            return call
        for name in ("load_goals_shared_or_fault", "load_goals_shared", "load_goals"):
            patch(jd, name, reader)

        def caps(real):
            def call(fsid, *a, **k):
                r = real(fsid, *a, **k)
                rec = getattr(tl, "rec", None)
                if rec is not None and rec.body and str(fsid) == rec.sid:
                    rec.captions = dict(r) if r is not None else None
                return r
            return call
        patch(km, "_captions", caps)
        self.on, self.q = True, queue.Queue(QUEUE)
        threading.Thread(target=self.loop, args=(self.q,), daemon=True, name="rust-shadow").start()

    def uninstall(self):
        self.on = False
        for mod, name, real in reversed(self.saved):
            setattr(mod, name, real)
        self.saved = []
        q, self.q = self.q, queue.Queue(QUEUE)              # the thread sees its queue replaced, or this word if it is waiting
        try:
            q.put_nowait(None)
        except queue.Full:
            pass

    # ── one session's derivation, on the feed's thread ──
    def begin(self, s):
        self.tl.rec = Record(s) if self.enabled() else None
        if self.tl.rec is not None:                          # before the key asks: _interrupting forgets a click it finds settled
            self.tl.rec.clicked = self.km._interrupt_clicked.get(self.tl.rec.sid)
            self.tl.rec.anchors = dict(self.km._node_anchor_last)            # and the derivation adds to it

    def body(self):
        """The key is taken and a derivation follows: from here the stores read are the body's."""
        rec = getattr(self.tl, "rec", None)
        if rec is not None:
            rec.body = True

    def end(self):
        self.tl.rec = None

    def offer(self, s, ctx, entry):
        rec = getattr(self.tl, "rec", None)
        if rec is None:
            return
        self.tl.rec = None                                  # what follows reads for itself
        self.n["derived"] += 1
        try:
            msg = self.message(rec, s, ctx, entry)
        except Exception as e:                              # noqa: BLE001 - counted, never the feed's problem
            self.n["unsent"] += 1
            self.reasons["unsent: %s" % type(e).__name__] += 1
            return
        if isinstance(msg, str):
            self.n["skipped"] += 1
            self.reasons["skipped: " + msg] += 1
            return
        self.seq += 1
        msg["id"] = self.seq
        want = (msg["want"], json.loads(json.dumps(msg.pop("moved"))))
        if self.ask:
            msg["want"], msg["ask"] = None, True
        line = json.dumps(msg, default=_plain)
        while True:
            try:
                return self.q.put_nowait((self.seq, rec.sid, line, want))
            except queue.Full:
                try:
                    self.q.get_nowait()
                    self.n["dropped"] += 1
                except queue.Empty:
                    pass

    def message(self, rec, s, ctx, entry):
        """The line for romp-read, or a word for why this derivation is not one it can be asked."""
        km, jd = self.km, self.jd
        if rec.bad:
            return rec.bad
        if entry is None:
            return "hidden"
        if (entry or {}).get("faults"):
            return "a faulted derivation"
        sid, ps, path = rec.sid, ctx["ps"], str(s.get("path") or "")
        ent = jd.parse_entry_for_leaf(path) if path else None
        if ps is None or ent is None or len(ent) < 5 or not isinstance(ent[0], (tuple, list)):
            return "no parse"
        merged = ps is not ent[1]                           # live messages merged ahead of the disk: this side has no such tree
        (fileset, cut), sdk = ent[0], ent[3]
        states = str(jd.STATE / "states" / (sid + ".jsonl"))
        files = jd._judge_candidates(sid, [path])
        here = len(fileset) == len(files) + 1               # the key names the states log only where there is one (jd._parse_key_files)
        if not here and len(fileset) != len(files):
            return "another file set"
        rows = [[p, m, n] for p, (m, n) in zip(sorted([*files, states] if here else files), fileset)]
        if not here:
            rows.append([states, None, None])               # and it must still be absent over there
        shown = overlay(ent[1]["turns"], ps["turns"]) if merged else None
        if isinstance(shown, str):
            return shown
        if merged:
            self.n["live"] += 1
        turns = [[t["id"], t["t"], t["end"], t["ended"], len(t["atoms"])] for t in ps["turns"]]
        # the clock the tree was parsed at: it shows only as the end of an idle span still open then, and that end is the latest of all
        now = max((t.get("end") or 0 for t in ent[1].get("turns") or ()), default=0) or None
        msg = {"sid": sid, "leaf": path, "files": files, "sdk": bool(sdk), "cut": cut or None, "now": now, "states": states,
               "postal": str(jd.MESSAGES), "seen": rows, "turns": turns, "shown": shown, "case": None, "want": None}
        peers = {}
        for p, st in rec.peers.items():
            if p != sid and not self.ask:
                peers[p] = {"names": km._names_parts(p), "flags": km._session_flags().get(p), "store": strip(st)}
        for p in (entry.get("peers") or ()) if not self.ask else ():
            if p not in peers and p != sid:
                peers[p] = {"names": km._names_parts(p), "flags": km._session_flags().get(p), "store": strip(jd.load_goals_shared(p))}
        dbg = ctx["dbg_rows"]
        if self.ask:
            peers = {}
        snap = {"schema": "romp-spike-snapshot/1", "world": {"now": ctx["now"]},
                "alive": [{"sid": sid, "name": s["name"], "anchor": s.get("anchor"), "mtime": s.get("mtime"), "tree": "sent apart", "transcript": ""}],
                "liveMap": {k: v for k, v in ctx["live_map"].items() if v is not None},
                "board": {"cleared": sorted(ctx["cleared"] or ()), "jactive": sorted(x for x in ctx["jactive"] or () if x), "jauth": ctx["jauth_map"],
                          "wmap": ctx["wmap"], "stalls": ctx["stalls"], "nudgeRecords": ctx.get("nudge_records"), "nudgeTimes": ctx.get("nudge_times"),
                          "debug": dbg is not None, "debugRows": dbg, "notifyCards": {}, "downtime": list(km._downtime)},
                "sessions": {sid: {"leafOk": ctx["leaf_ok"]} if self.ask else
                             {"names": km._names_parts(sid), "flags": km._session_flags().get(sid), "leafOk": ctx["leaf_ok"],
                              "store": strip(ctx["store"]), "captions": rec.captions, "recorded": rec.answers}},
                "peers": peers, "frameKeys": [], "frame": {}}
        # the files behind the stores, captions, names and flags above, for that side to read too. One changed after this session's
        # derivation began (or in the seconds before, the names being the cycle's own snapshot) may be another version than Python's
        msg["own"] = {"goals": str(jd.GOALDIR), "overrides": str(jd._overrides_dir()), "captions": str(jd.CAPDIR), "names": str(km.NAMES),
                      "flags": str(jd.STATE / "session-flags.json"), "since": rec.since - (0 if self.ask else SINCE_S)}
        # what the helpers know that no file says (helpers.rs)
        msg["mem"] = {"clicked": rec.clicked, "boot": km._STARTED, "closerOn": bool(jd.CLOSER_ON), "keyPresent": bool(km._auth_key_present()),
                      "usage": str(jd.STATE / "usage.json"), "state": str(jd.STATE),
                      "watches": [dict(w) for w in list(km._watches) if str(w.get("sid")) == sid],
                      "prWatches": [dict(w) for w in list(km._pr_watches) if str(w.get("sid")) == sid]}
        ids = [i for nd in (ctx["store"].get("nodes") or {}).values() if (i := nd.get("id")) in km._node_anchor_last]
        msg["mem"]["anchors"] = {i: rec.anchors[i] for i in ids if i in rec.anchors}
        msg["case"], msg["want"] = {"snapshot": snap}, json.dumps(entry, default=str)
        msg["moved"] = {i: v for i in ids if (v := km._node_anchor_last.get(i)) != rec.anchors.get(i)}
        return msg

    # ── the process, on its own thread ──
    def spawn(self):
        argv = [str(self.binary())]
        if os.path.exists("/usr/bin/nice"):
            argv = ["/usr/bin/nice", "-n", "19"] + argv
        self.n["spawned"] += 1
        return subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)

    def loop(self, q):
        proc, fails = None, 0
        try:
            while self.q is q:
                item = q.get()
                if item is None or self.q is not q:
                    break
                seq, sid, line, want = item
                try:
                    if proc is None or proc.poll() is not None:
                        proc = self.spawn()
                    watch = threading.Timer(ANSWER_S, proc.kill)       # an answer that never comes ends the process, not this thread
                    watch.start()
                    try:
                        proc.stdin.write(line.encode() + b"\n"); proc.stdin.flush()
                        back = proc.stdout.readline()
                    finally:
                        watch.cancel()
                    if not back:
                        raise OSError("the process ended")
                    self.take(sid, json.loads(back), want)
                    fails = 0
                except Exception as e:                      # noqa: BLE001 - counted; the next part starts a fresh process
                    self.n["lost"] += 1
                    self.reasons["lost: %s" % type(e).__name__] += 1
                    if proc is not None:
                        proc.kill(); proc.wait()
                    proc, fails = None, fails + 1
                    if fails >= 5:
                        self.why, self.stopped = "stopped after five failures in a row; write the setting again to retry", True
                        break
        finally:
            if proc is not None:
                proc.kill(); proc.wait()

    def take(self, sid, a, want=None):
        self.n["answered"] += 1
        if a.get("entry") == "given":                       # the part itself: held against this kernel's own, to the letter
            text, moved = want
            a["entry"] = "same" if a.get("part") == text and a.get("anchors") == moved else "diff"
            if a["entry"] == "diff":
                place = differ(json.loads(text), json.loads(a["part"]), "$") if a.get("part") != text else "the places remembered"
                a["why"] = "; ".join(x for x in (a.get("why"), place or "the text alone") if x)
        parts = [p for p in ("tree", "inputs", "entry") if a.get(p)]
        for part in parts:
            self.n["%s %s" % (part, a[part])] += 1
        helped = a.get("helpers") or {}
        for key, verdict in helped.items():
            self.n["%s %s" % (key, verdict)] += 1
        self.ms[0] += (a.get("ms") or [0, 0])[0]; self.ms[1] += (a.get("ms") or [0, 0])[1]
        self.held = a.get("held") or 0
        if any(v in ("diff", "refused") for v in [*(a[p] for p in parts), *helped.values()]):
            why = str(a.get("why") or "")
            self.reasons[generic(why)] += 1
            p = self.jd.STATE / LOG
            try:
                if p.exists() and p.stat().st_size > LOG_MAX:
                    os.replace(p, str(p) + ".1")
                with open(p, "a", encoding="utf-8") as f:
                    f.write(json.dumps({"t": int(time.time()), "sid": sid, **{p: a[p] for p in parts}, **{k: v for k, v in helped.items() if v != "same"},
                                        "why": why}) + "\n")
            except OSError:
                pass

    def report(self):
        return {"on": self.on, "why": self.why, "queued": self.q.qsize(), "parseMs": round(self.ms[0], 1), "deriveMs": round(self.ms[1], 1),
                "heldBytes": self.held, "counts": dict(self.n), "reasons": dict(self.reasons.most_common(12))}


def differ(a, b, at):
    """The first place two JSON values part, by keys and indexes alone, never by what stands there; None when equal."""
    if isinstance(a, dict) and isinstance(b, dict):
        if list(a) != list(b):
            return "%s: keys, python alone %s rust alone %s" % (at, [k for k in a if k not in b][:3], [k for k in b if k not in a][:3])
        return next((d for k in a if (d := differ(a[k], b[k], "%s.%s" % (at, k)))), None)
    if isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            return "%s: %d items against %d" % (at, len(a), len(b))
        return next((d for i, (x, y) in enumerate(zip(a, b)) if (d := differ(x, y, "%s[%d]" % (at, i)))), None)
    return None if type(a) is type(b) and a == b else "%s: a %s against a %s" % (at, type(a).__name__, type(b).__name__)


def generic(why):
    """A reason without its indexes and ids, so equal causes count together."""
    out, depth = [], 0
    for ch in why:
        if ch == "[":
            depth += 1
            out.append("[")
        elif ch == "]":
            depth = max(0, depth - 1)
            out.append("]")
        elif not depth:
            out.append("#" if ch.isdigit() else ch)
    s = "".join(out)
    while "##" in s:
        s = s.replace("##", "#")
    return s[:160]


_TURN = {"id", "trigger", "t", "end", "ended", "atoms", "placedEchoes", "echoTurn"}


def overlay(disk, shown):
    """The turns the kernel shows, over the ones on disk, when live messages stand ahead of the transcript (kernel._merge_live_atoms):
    a run of turns that are the disk's own is [first, past the last]; any other turn is its fields, with its atoms as runs of the disk
    turn's (named by "of") and, where a live one stands, the atom itself. A word instead, for a shape this does not say."""
    at, out = {id(t["atoms"]): i for i, t in enumerate(disk)}, []
    for t in shown:
        i = at.get(id(t["atoms"]))
        if i is not None and all(t.get(k) == disk[i].get(k) for k in _TURN - {"atoms"}):
            if out and isinstance(out[-1], list) and out[-1][1] == i:
                out[-1][1] = i + 1
            else:
                out.append([i, i + 1])
            continue
        if set(t) - _TURN and any(t.get(k) for k in set(t) - _TURN):
            return "a turn this side has no word for"
        of = next((j for j, d in enumerate(disk) if d["id"] == t["id"]), None)
        place = {id(a): j for j, a in enumerate(disk[of]["atoms"])} if of is not None else {}
        atoms = []
        for a in t["atoms"]:
            j = place.get(id(a))
            if j is None:
                if a.get("lazy") is not None:
                    return "a live turn over a message read from a checkpoint"
                atoms.append(a)
            elif atoms and isinstance(atoms[-1], list) and atoms[-1][1] == j:
                atoms[-1][1] = j + 1
            else:
                atoms.append([j, j + 1])
        out.append({"id": t["id"], "t": t["t"], "end": t["end"], "ended": t["ended"], "of": of, "atoms": atoms,
                    "placedEchoes": t.get("placedEchoes"), "echoTurn": t.get("echoTurn"),
                    "trigger": {"uuid": (t["trigger"] or {}).get("uuid")} if t.get("trigger") is not None else None})
    return out


def strip(st):
    return None if st is None else {k: v for k, v in dict(st).items() if not str(k).startswith("_base") and k not in STORE_TRANSIENT}


class Record:
    """What one session's key and body asked the helpers, and which stores they read."""

    def __init__(self, s):
        self.sid, self.path = str(s["sid"]), str(s.get("path") or "")
        self.answers, self.peers, self.captions, self.body, self.bad = {}, {}, None, False, ""
        self.since, self.clicked, self.anchors = time.time(), None, {}

    def answer(self, name, key, where, a, k, r):
        if where == "path":
            mine = str(a[0]) == self.path
        elif where == "row":
            mine = str(a[0]["sid"]) == self.sid
        else:
            mine = str(a[where]) == self.sid
        if not mine:
            return
        if name == "_session_awaiting":
            idle = a[2] if len(a) > 2 else k.get("idle")
            stamp = a[3] if len(a) > 3 else k.get("stamp", False)
            self.answers.setdefault(key, {})["idle=%s%s" % (json.dumps(bool(idle)), ",stamp=true" if stamp else "")] = r
        else:
            self.answers[key] = r

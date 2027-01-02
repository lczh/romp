"""The Rust read side's shadow (rust/SPIKE.md, M2.5). While STATE/rust-shadow says `on`, each session part of the feed the kernel
derives (_feed_session_entry, on a memo miss) is handed to a small Rust process, rust/crates/romp-read, with the versions of the
files it was derived from and the inputs that process does not read itself yet. It parses the transcript, derives the same part and
says whether the two are the same. Nothing it answers is served: it is counted on /perf (memos.rustShadow), and a difference is
written to STATE/rust-shadow.jsonl by its place, never by its text.

With the word `serve` the parts themselves come from that process (Shadow.serve). Python makes a part whenever the process has not
yet made this session's right once, says no, or takes longer than SERVE_S; and one part in CHECK all the same, to hold the two
together: the first difference ends the serving until the setting is written again.

Off (no file, or another word) nothing here runs but one stat a second. On, the feed's thread pays for the recording and one
JSON dump per derived part; the process runs at the lowest priority, one part at a time, behind a short queue that drops the oldest."""
import collections
import hashlib
import itertools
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
SERVE_S = 0.25
DRAW_S = 0.5                # a whole page's: past it Python makes it
CHAT_EVERY = 10             # of the pages of older chat turns made there, one in so many is made here too; and while none is, one a minute
CHAT_S = 60.0
LIVE_S, LIVE_ROWS, HEAL_S = 30.0, 3000, 600.0      # between two open chats' rows compared; of more rows none is; and between two times one is drawn anew
BEGIN_S = 0.05              # so long a page of them waits for its question's turn: past it the process is at something long, a session read anew
FETCH_S = 120.0             # between two times a session is read for the timeline alone, or tried again once refused
FETCH_AGAIN_S = 4 * 3600.0  # held for longer than that since: it begins anew
READ_S = 10.0               # and no page is asked for so long while it is
RACED_MOST = 8
CHECK = 16
LANE_S = 1.0
ROW_S = 1.0                 # between two of a timeline's session rows, the living sessions in turn
BOARD_S = 10.0              # between two whole feed frames compared, and two whole timeline frames
UNITS_S = 1.0
ROWS_S, ROWS_MOST, ROWS_BYTES = 1.0, 400, 2 << 20
FRAME_CHARS = 4 << 20       # a timeline whose prompts are longer is not written down: it would hold the building thread
WHILE_SERVING = 10          # so many times rarer are lanes and rows compared while parts are served, by the same process
# what the kernel adds to a chat row from the disk or from its backend: no part of what the other side makes
ROW_EXTRAS = frozenset(("spacePaths", "pathLinks", "pathPreview", "pathPreviewWhy", "pathPins", "taskOutputs", "pending", "qid", "qids"))
AGENT_STAMPS = frozenset(("agentId", "agentSteps", "stepsTotal", "agentGist", "agentRunning", "output", "isError"))      # of an agent's call, by _stamp_agents
# of a timeline row: what the kernel's memory or another lane has, and what the lane's own part (`lane`) made already
ROW_GIVEN = frozenset(("id", "name", "live", "color", "backend", "modelPending", "compactions", "branch", "hideFromFeed", "postalServiceOff", "notify", "notifyRaw"))
# the cards under an open chat's rows that its status decides, in their order; and of the status what only the kernel or a backend knows: it goes along as it stands
LIVE_CARDS = ("compacting", "clearing", "reconnecting", "retrying", "apiError")
STATUS_GIVEN = ("needsYou", "notices", "retrySuppressed", "spendStill", "fastCapable", "authBoth", "authAvail", "authAcct", "modelPending")
UNSETTLED = ("unsettled",)          # in a key, for a file read before its identity was taken: it matches nothing, so the next build derives again
# the kernel's helpers whose answers the port reads from the snapshot: name -> (its key there, where its session id stands:
# an argument's index, "path" for a transcript path, "row" for a session row). tools/rust-spike/dump_world.py has the same table.
RECORDED = {"_closer_pending": ("closerPending", 0), "_interrupting": ("interrupting", 0), "_session_retrying": ("sessionRetrying", 0),
            "_session_awaiting": ("sessionAwaiting", 0), "_bg_live_norm": ("bgLive", 0), "_api_error": ("apiError", "path"),
            "_interrupted_by": ("interruptedBy", 1), "_peer_answered": ("peerAnswered", 0), "_heal_session_tops": ("healSessionTops", "path"),
            "_awaiting_task_descs": ("awaitingTaskDescs", 0), "_warm_wanted": ("warmWanted", "row"), "_cap_switch_offer": ("capSwitchOffer", 0),
            "_bg_owner_tops": ("bgOwnerTops", 0), "_bg_service_descs": ("bgServiceDescs", 0)}
STORE_TRANSIENT = ("_unread", "_relayPending")
KEEP_MB = "ROMP_READ_KEEP_MB"


def _plain(o):
    if isinstance(o, (set, frozenset)):
        return sorted(o)
    return str(o)


class _Wait:
    """A question whose answer the feed's thread waits for."""

    def __init__(self):
        self.done, self.answer = threading.Event(), None
        self.begun, self.gone = threading.Event(), False    # its turn has come; nobody waits for it any more


class _Made:
    """A timeline lane's part, or a chat's rows, as Python made them."""

    def __init__(self, kind, want, fetch=False):
        self.kind, self.want, self.fetch = kind, want, fetch


def _bare(rows):
    """Rows without what the kernel adds from the disk or its backend."""
    return [{k: v for k, v in e.items() if k not in ROW_EXTRAS} for e in rows]


class _Rows:
    """One range of rows on its way through build_session, asked about once the chat's list is finished: what is stamped on them from the
    kernel's own memory is noted as it happens."""

    def __init__(self, sh, n, sid, msg, want, made):
        self.sh, self.n, self.sid, self.msg, self.want, self.made = sh, n, sid, msg, want, made
        self.before = {i: dict(e) for i, e in enumerate(made) if e.get("name") in ("Agent", "Task")}
        self.stamps, self.late = [], []

    def agents(self, late):
        """After _stamp_agents: what it wrote. `late`: the notes past the last atom, in the list since."""
        try:
            self.stamps = [[i, {k: v for k, v in self.made[i].items() if k not in ROW_EXTRAS and (k not in was or was[k] is not v and was[k] != v)}]
                           for i, was in self.before.items()]
            self.late = json.dumps(_bare(late), default=str)
        except Exception as e:                              # noqa: BLE001 - counted, never the chat's problem
            self.drop(e)

    def drop(self, e):
        self.sh.reasons["rows unsent: %s" % type(e).__name__] += 1
        self.msg = None

    def done(self, events, page, is_open, cuts, seams, streamed, branch, index, captions):
        """The finished rows, and what they were finished with."""
        if self.msg is None:
            return
        km, sh = self.sh.km, self.sh
        try:
            want = json.loads(self.want)
            want["late"], want["done"] = json.loads(self.late or "[]"), _bare(events)
            rows, mail = [*self.made], {"index": {}, "bodies": {}, "captions": {}, "names": {}, "colors": {}, "byName": {}}
            for e in rows:
                said = e.get("md") if e.get("kind") == "user" else e.get("output")
                for mid in km.em.POSTAL_RE.findall(said) if isinstance(said, str) and "romp-msg-id" in said else ():
                    if mid in index:
                        mail["index"][mid] = index[mid]
            out = [e for e in events if e.get("kind") == "postal-service" and e.get("direction") == "out"]
            bodies = km._postal_body_rows(index) if out else {}
            for e in out:
                mail["byName"][e["peer"]] = e["color"]
                if e["body"] in bodies:
                    mail["bodies"][e["body"]] = bodies[e["body"]]
            # the captions only where a card asked for one: a marker a tool's output merely quotes makes no card, and the map is dear to load
            shown = {e.get("mid") for e in events if e.get("kind") == "postal-service"} - {None}
            said = captions() if shown else {}
            mail["captions"] = {mid: said.get(mid) for mid in shown}
            for who in {r["fromId"] for r in mail["index"].values() if r["fromId"]}:
                mail["names"][who], mail["colors"][who] = km._name_of(who), km._name_color(who)
            for who in {r["toId"] for recs in mail["bodies"].values() for r in recs if r["toId"]}:
                mail["names"][who] = km._name_of(who)      # the same words to several sessions: which letter is a card's
            uuids = {e.get("uuid") for e in events}
            self.msg["rows"]["finish"] = {"page": bool(page), "agents": self.stamps, "open": bool(is_open), "cuts": list(cuts), "seams": seams, "mail": mail,
                                          "streamed": sorted(u for u in streamed or () if u in uuids), "branch": branch}
            sh.q.put_nowait((self.n, self.sid, None, json.dumps(self.msg, default=_plain), _Made("rows", json.dumps(want, default=str))))
        except queue.Full:
            sh.n["rows dropped"] += 1
        except Exception as e:                              # noqa: BLE001 - counted, never the chat's problem
            self.drop(e)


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
        self.made_ms = collections.Counter()
        self.held = self.dropped = 0
        self.ids = itertools.count(1)                       # a question's number is taken once: several threads ask
        self.looking = threading.Lock()
        self.mode = ""                                      # the setting's word while it holds
        self.shared = (None, "")                            # a build's context, and the line of what its questions share
        self.warm = set()                                   # the sessions this process has made right once
        self.more = set()                                   # the sessions of which it was written down that the other side read more
        self.distrust = False                               # a difference was found: no more is served
        self.chats = False                                  # it makes the pages of older chat turns too
        self.chat_afresh()
        self.draws, self.drew_s = False, 0.0                # it draws the timeline's page too; the seconds waited for those
        self.fetching, self.fetched = 0.0, {}               # until when at most it reads a session for the next page; when each was asked for, how often
        self.unkept = None                                  # the ended lane the last page was not drawn for, and its key
        self.moved, self.apart_for = False, 0               # the last page was raced; looks in a row at which the two pages were not the same
        self.failed, self.resting = 0, -9.0                 # drawings that came to nothing in a row, and until when none is asked for
        self.given = set()                                  # the sessions whose kept part may be a served one
        self.busy, self.busy_since = False, 0.0
        self.laned = self.rowed = self.cut = self.boarded = self.framed = self.lined = self.paged = -9.0; self.last_row = ""
        # the sessions the process holds now; the refusal of each kind last written down; whom a page was refused for
        self.holds, self.told, self.unfit = frozenset(), set(), {}   # when a timeline lane, a chat's rows, a judge's units, a whole frame were last asked about
        self.turn = 0
        self.waited = [0, 0.0, 0.0]                         # the parts served, the time waited for them, the longest
        self.trees = km.rtr.Trees(self)                     # the parsed transcript itself (rust_tree.py), behind a setting of its own
        self.ask = True                                     # hand over only what this process's memory has, and compare the part that
        #                                                     comes back; False hands over every input too, to find where they part
    # ── the setting ──
    def binary(self):
        over = os.environ.get("ROMP_READ_BIN")
        return Path(over) if over else Path(__file__).resolve().parent.parent / "rust" / "target" / "ext" / "romp-read"

    def enabled(self):
        """Read at most once a second; a flip installs or removes the recorders."""
        if time.monotonic() - self.looked < 1.0 or not self.looking.acquire(blocking=False):
            return self.on                                  # looked at a moment ago, or being looked at by another thread
        try:
            self.look()
        except Exception as e:                              # noqa: BLE001 - a build asks this: it never fails for it
            self.reasons["not turned on or off: %s" % type(e).__name__] += 1
        finally:
            self.looking.release()
        return self.on

    def look(self):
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
                word = p.read_text().strip().lower() if key is not None else ""
            except (OSError, ValueError):
                word = ""
            mode, *more = word.split() or [""]
            want = mode in ("on", "serve") and len(more) == len(set(more)) and set(more) <= {"timeline", "chat"}
            if want and not self.binary().exists():
                self.why = "no romp-read: scripts/build-rust-ext.sh builds it"
                want = False
            elif want:
                self.why = ""
            self.stopped = self.distrust = False
            self.failed, self.resting, self.apart_for = 0, -9.0, 0      # written again, by the same word too: from the start
            self.unfit.clear()
            if self.on and (not want or mode != self.mode):
                self.uninstall()                            # another word is another process: one that serves runs at the usual priority
            self.mode = mode if want else ""
            self.draws = want and mode == "serve" and "timeline" in more    # "serve timeline": the timeline's page too
            self.chats = want and mode == "serve" and "chat" in more
            self.chat_afresh()
            if want and not self.on:
                self.install()
        self.trees.look(self.on)

    def install(self):
        km, jd, tl = self.km, self.jd, self.tl
        self.holds, self.told, self.unfit = frozenset(), set(), {}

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

        def units(real):
            def call(session, store=None, floor=jd._UNSET_FLOOR, lazy_text=False):
                got = real(session, store, floor=floor, lazy_text=lazy_text)
                self.units(session, store, floor, lazy_text, got)
                return got
            return call
        patch(jd, "plan_units", units)
        self.busy, self.fetching, self.q = False, 0.0, queue.Queue(QUEUE)
        self.fetched.clear()
        self.failed, self.resting, self.apart_for = 0, -9.0, 0
        self.warm.clear()
        try:
            threading.Thread(target=self.loop, args=(self.q,), daemon=True, name="rust-shadow").start()
        except Exception:
            self.uninstall()                                # the recorders go with it, and the setting is tried again
            self.key = ()
            raise
        self.on = True

    def uninstall(self):
        self.on = False
        self.trees.look(False)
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

    def body(self):
        """The key is taken and a derivation follows: from here the stores read are the body's."""
        rec = getattr(self.tl, "rec", None)
        if rec is not None:
            rec.body = True
            rec.anchors = dict(self.km._node_anchor_last)    # as the derivation finds it: it adds to it

    def end(self):
        self.tl.rec, self.shared = None, (None, self.shared[1])
        if self.distrust:
            self.recall()                                   # one kept while the difference was being found

    def serve(self, s, ctx, key):
        """The part made by the Rust side, or None for Python to make it: what the kernel reads of it (its `reads`, `peers`, `faults`),
        what was read of the subagents folders (the record _feed_sub_reads would have kept), and its text as it is kept. `key` is the
        part's key, taken before anything here is read."""
        rec, km = getattr(self.tl, "rec", None), self.km
        if rec is None or self.mode != "serve" or self.distrust or rec.sid not in self.warm:
            return None
        self.turn += 1
        if self.turn % CHECK == 0:
            self.n["checks"] += 1
            return None
        if self.busy or not self.q.empty():
            self.n["serve busy"] += 1
            return None
        t0 = time.monotonic()
        try:
            msg = self.message(rec, s, ctx, {})
            if isinstance(msg, str):
                return None                                 # Python makes it, and the offer that follows counts why
            for k in ("want", "moved"):
                msg.pop(k)
            n = next(self.ids)
            msg.update(id=n, want=None, ask=True, serve=True)
            box = _Wait()
            self.q.put_nowait((n, rec.sid, self.share(ctx), json.dumps(msg, default=_plain), box))
        except Exception as e:                              # noqa: BLE001 - counted, never the feed's problem
            self.reasons["unserved: %s" % type(e).__name__] += 1
            return None
        if not box.done.wait(SERVE_S):
            self.n["serve late"] += 1
            self.warm.discard(rec.sid)                      # until it has caught up
            return None
        a = box.answer or {}
        if a.get("tree") == "diff":
            self.apart(rec.sid, a)
        part = a.get("part") if a.get("entry") == "given" and a.get("tree") == "same" else None
        # a refused login is marked by Python's derivation (_login_refusal_label): the one thing it writes
        if part is None or (a.get("refusedLogin") and km._login_refusal_label(ctx["live_map"].get(rec.sid), {"authErr": True})):
            self.n["serve %s" % ("refused" if part is None else "left")] += 1
            if a.get("why"):
                self.reasons["unserved: " + generic(str(a["why"]))] += 1
            return None
        self.tl.rec = None
        km._node_anchor_last.update({i: tuple(v) for i, v in (a.get("anchors") or {}).items()})
        took = time.monotonic() - t0
        self.waited = [self.waited[0] + 1, self.waited[1] + took, max(self.waited[2], took)]
        self.n["served"] += 1
        self.given.add(rec.sid)
        # as identities the ones the key already took, for what the last derivation had read too
        trees, agents = map(dict, key[km._FEED_MEMO_LABELS.index("subagents")] or ((), ()))
        looked, path = a.get("looked") or {}, str(s.get("path") or "")
        root = str(km._subagents_dir(path))
        return a["head"], {"trees": {root: trees.get(root, UNSETTLED)} if looked.get("folder") else {},
                      "agents": {(path, x): agents.get((path, x), UNSETTLED) for x in looked.get("agents") or ()}, "bg": {}}, part

    def apart(self, sid, a):
        """The two trees differ: what is made over them says nothing about how it is made. This session is Python's until its trees agree.
        One way there is no fault of the parser's: a tree restored from a checkpoint keeps the end an idle span had when that was written."""
        self.warm.discard(sid)
        why = str(a.get("why") or "")
        if self.first("tree", sid, why):
            self.log(sid, {"tree": "diff"}, why)
        else:
            self.reasons[generic(why)] += 1

    def first(self, kind, sid, why):
        """Whether this is the first time this is said of a session: what lasts is met again at every try."""
        key = (kind, sid, generic(why))
        if key in self.told:
            return False
        if len(self.told) >= 1000:
            self.told.clear()
        self.told.add(key)
        return True

    def misfit(self, sid):
        """A page was refused for this session's sake. Its lane goes along as made here for two minutes, then four, up to an hour: each
        try may cost a page."""
        tries = self.unfit.get(sid, (0, 0))[1]
        self.unfit[sid] = (time.monotonic() + min(3600.0, FETCH_S * 2 ** min(tries, 5)), tries + 1)

    def unfit_now(self, sid):
        return time.monotonic() < self.unfit.get(sid, (-9.0, 0))[0]

    def doubt(self, sid, a):
        """The two sides differ: write it down, serve no more, and let go of what was served, for Python to make again."""
        self.log(sid, {**{k: a[k] for k in ("tree", "inputs", "entry") if k in a}, **{k: v for k, v in (a.get("helpers") or {}).items() if v != "same"}},
                 str(a.get("why") or ""))
        if self.mode == "serve" and not self.distrust:
            self.distrust, self.why = True, "a difference was found: Python makes every part until the setting is written again"
            self.recall()

    def recall(self):
        while self.given:
            self.km._feed_memo_drop(self.given.pop())

    def offer(self, s, ctx, entry, sub_reads=None):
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
        n = msg["id"] = next(self.ids)
        msg["turns"] = outline(ctx["ps"])                   # each of them, to name the first that differs
        shared = self.share(ctx)
        looked = {"folder": bool(sub_reads["trees"]), "agents": sorted({x for _, x in sub_reads["agents"]})} if sub_reads is not None else None
        want = (msg["want"], json.loads(json.dumps(msg.pop("moved"))), looked)
        if self.ask:
            msg["want"], msg["ask"] = None, True
        line = json.dumps(msg, default=_plain)
        while True:
            try:
                return self.q.put_nowait((n, rec.sid, shared, line, want))
            except queue.Full:
                try:
                    out = self.q.get_nowait()
                    self.n["dropped"] += 1
                    if out is not None and isinstance(out[4], _Wait):
                        out[4].done.set()                   # somebody waits for its answer: there is none
                    if out is not None and isinstance(out[4], _Made) and out[4].fetch:
                        self.fetching = 0.0
                except queue.Empty:
                    pass

    def share(self, ctx):
        """The line that brings what a build's questions share, made once per build; the same string while it says the same."""
        if self.shared[0] is not ctx:
            dbg = ctx["dbg_rows"]
            line = json.dumps({"shared": {
                "liveMap": {k: v for k, v in ctx["live_map"].items() if v is not None},
                "board": {"cleared": sorted(ctx["cleared"] or ()), "jactive": sorted(x for x in ctx["jactive"] or () if x), "jauth": ctx["jauth_map"],
                          "wmap": ctx["wmap"], "stalls": ctx["stalls"], "nudgeRecords": ctx.get("nudge_records"), "nudgeTimes": ctx.get("nudge_times"),
                          "debug": dbg is not None, "debugRows": dbg, "notifyCards": {}, "downtime": list(self.km._downtime)}}}, default=_plain)
            line = self.shared[1] if line == self.shared[1] else line
            self.shared = (ctx, line)
            return line                                     # not read back: two threads may build at once
        return self.shared[1]

    def tree(self, sid, path, ps):
        """What says which tree `ps` is: the files its parse was read from and the clock it was made by, its turns' digest, and the live
        messages over it. Or a word for why it cannot be asked about."""
        km, jd = self.km, self.jd
        if ps is None:
            return "no parse"
        parsed = ps.get("_of") or ps                        # the parse itself, and its own entry: a newer one is of other files
        ent = jd._parse_entry(sid, session=parsed)
        if ent is None or len(ent) < 5 or not isinstance(ent[0], (tuple, list)) or path not in (None, ent[2]) or "_parsedAt" not in parsed:
            return "a parse no longer held"
        merged = ps is not parsed
        msg = self.about(sid, ent[2], jd._judge_candidates(sid, [ent[2]]), ent[0], ent[3], parsed)
        if isinstance(msg, str):
            return msg
        shown = overlay(ent[1]["turns"], ps["turns"]) if merged else None
        if isinstance(shown, str):
            return shown
        if merged:
            self.n["live"] += 1
        if "_digest" not in parsed:                         # once for a parse, on it
            parsed["_digest"] = hashlib.sha1(json.dumps(outline(parsed)).encode()).hexdigest()
        return dict(msg, digest=parsed["_digest"], shown=shown)

    def about(self, sid, path, files, key, sdk, parsed):
        """The files a parse was read from, as `key` (the parse cache's) has them, and what else it hangs on."""
        (fileset, cut), states = key, str(self.jd.STATE / "states" / (sid + ".jsonl"))
        here = len(fileset) == len(files) + 1               # the key names the states log only where there is one (jd._parse_key_files)
        if not here and len(fileset) != len(files):
            return "another file set"
        rows = [[p, m, n] for p, (m, n) in zip(sorted([*files, states] if here else files), fileset)]
        if not here:
            rows.append([states, None, None])               # and it must still be absent over there
        return {"sid": sid, "leaf": path, "files": list(files), "sdk": bool(sdk), "cut": cut or None, "now": parsed["_parsedAt"], "states": states,
                "postal": str(self.jd.MESSAGES), "seen": rows, "turns": None, "shown": None, "case": None, "want": None}

    def ask_now(self, sid, msg, gone=lambda: False):
        """Ask and wait for the answer, on a thread that can: None where there was no room for the question, or later no place for it, where the
        process ended, or where nobody wants it any more (`gone`)."""
        n, box, q, end = next(self.ids), _Wait(), self.q, time.monotonic() + ANSWER_S + SINCE_S
        try:
            q.put_nowait((n, sid, None, json.dumps(dict(msg, id=n, ask=True), default=_plain), box))
        except queue.Full:
            return None
        while not box.done.wait(1.0):
            if self.q is not q or gone() or time.monotonic() > end:   # another queue: nobody answers this one any more
                return None
        return box.answer

    def lane(self, sid, path, ps, value, prompts, live, branch, since):
        """A timeline lane's segment part (_lane_segments) as Python derived it, for the other side to make too: compared, never served.
        One a second at most: a long lane is long to write down."""
        if self.enabled() and self.turn_for(sid, self.laned, LANE_S):
            self.laned = time.monotonic()
            self.ask_lane(sid, path, ps, value, prompts, live, branch, since)

    def ask_lane(self, sid, path, ps, value, prompts, live, branch, since, fetch=False):
        """Whether the question went."""
        try:
            km, jd = self.km, self.jd
            msg = self.tree(sid, str(path or ""), ps)
            if isinstance(msg, str):
                self.n["lane skipped"] += 1
                self.reasons["lane skipped: " + msg] += 1
                return False
            bars, ends, last_t, compactions, cap_marks, other = value[:6]
            want = json.dumps([bars, [[k, v] for k, v in ends.items()], last_t, compactions, list(cap_marks), [list(m) for m in other], prompts], default=str)
            n = next(self.ids)
            msg.update(id=n, want=None, ask=True, own=self.files(since),
                       lane={"live": bool(live), "branch": branch, "naps": len(km._downtime), "state": str(jd.STATE)})
            self.q.put_nowait((n, sid, None, json.dumps(msg, default=_plain), _Made("lane", want, fetch)))
            return True
        except queue.Full:
            self.n["lane dropped"] += 1
        except Exception as e:                              # noqa: BLE001 - counted, never the timeline's problem
            self.reasons["lane unsent: %s" % type(e).__name__] += 1
        return False

    def board_begin(self):
        """A list for build_feed to fill with each session's part as it folds it, when it is time to have the whole frame made by the
        other side too; None otherwise."""
        if not self.enabled() or self.busy or not self.q.empty():
            return None
        now = time.monotonic()
        if now - self.boarded < BOARD_S * (WHILE_SERVING if self.mode == "serve" else 1):
            return None
        self.boarded = now
        return []

    def board(self, parts, now, cmap, bells, raw, after, frame):
        """The feed frame as Python made it, over the very parts it folded (`parts`: session id, name, the part's text, None for one
        whose build raised) and what it read for the board: the other side has nothing to read, so a difference is a difference.
        Compared, never sent to a page."""
        try:
            sids = [p[0] for p in parts] + [str(c.get("sid") or "") for c in after]
            made = ("asks", "now", "working", "awaiting", "bgServices", "servingFoldedIds", "absentSids")
            rest = {"now": now, "cmap": cmap, "bells": bells, "flags": {x: raw(x) for x in sids}, "after": after,
                    "keys": [k for k in frame if k not in made[5:]], "frame": {k: v for k, v in frame.items() if k not in made}}
            texts = ", ".join("[%s, %s, %s]" % (json.dumps(x), json.dumps(name), "0" if text is None else text) for x, name, text in parts)
            n = next(self.ids)
            line = '{"id": %d, "board": {"parts": [%s], %s}' % (n, texts, json.dumps(rest, default=str)[1:])
            self.q.put_nowait((n, "", None, line, _Made("board", json.dumps(frame, default=str))))
        except queue.Full:
            self.n["board dropped"] += 1
        except Exception as e:                              # noqa: BLE001 - counted, never the feed's problem
            self.reasons["board unsent: %s" % type(e).__name__] += 1

    def row_due(self, sids):
        """Whose timeline row to compare in this build, None for none: the living sessions (`sids`, in the lanes' order) take turns. A dead
        one's is not compared here: its row is made from what is kept of it, with no parse left to ask about."""
        if not self.enabled():
            return None
        at = sids.index(self.last_row) + 1 if self.last_row in sids else 0
        due = next((x for x in sids[at:] + sids[:at] if self.turn_for(x, self.lined, ROW_S)), None)
        self.last_row = due or self.last_row
        return due

    def row_begin(self, sid):
        """What only the kernel's memory says of a session, before its timeline row is made: the clicks not yet answered (making the row
        settles them) and what its backend says of a compaction or a clear."""
        km = self.km
        return {"since": time.time(), "clicked": km._compact_clicked.get(sid), "interrupt": km._interrupt_clicked.get(sid),
                "word": km._compacting_word(sid), "clearing": km._clearing_now(sid), "login": km._login_waits(sid) is not None}

    def launched(self, sid, tm):
        """The segment each command the backend lists was last seen started in (kernel._task_seg_cache): one whose launch has left the
        transcript stays on its card."""
        seen = self.km._task_seg_cache
        return {t: at[0] for x in (tm or {}).get("bgTasks") or () if isinstance(x, dict) and (t := x.get("toolUseId")) and (at := seen.get((sid, t)))}

    def known(self, note, sid, tm, now, cmap):
        """What only the kernel's memory says of a session, for its row and for its chat's status: what goes beside the question, and the
        question's first fields. None where a click or another word of its backend came since `note` (row_begin)."""
        km, jd = self.km, self.jd
        clicks = (km._compact_clicked.get(sid), note["clicked"]), (km._interrupt_clicked.get(sid), note["interrupt"])
        if (km._compacting_word(sid), km._clearing_now(sid), km._login_waits(sid) is not None) != (note["word"], note["clearing"], note["login"]) or any(a is not None and a != b for a, b in clicks):
            return None                                     # it came while the row was made: a click that is gone was settled by the row
        full, _tops, handed = km._session_stamp_read(sid) if tm is not None else ((None,) * 4 + ((),), (), ())
        return {"own": self.files(note["since"]),
                "mem": {"clicked": note["interrupt"], "state": str(jd.STATE), "launched": self.launched(sid, tm), "watches": km._watches_awaited(sid),
                        "prWatches": [dict(w) for w in list(km._pr_watches) if str(w.get("sid")) == sid]}}, \
               {"now": now, "cmap": cmap, "naps": len(km._downtime), "live": tm, "clicked": note["clicked"], "word": note["word"],
                "clearing": note["clearing"], "login": note["login"], "identities": {p: km._peer_identity(p) for p in {*full[4], *handed}}}

    def asks_row(self, note, sid, path, ps, tm, now, cmap, last_t, row):
        """The question for a session's row, or a word for why there is none."""
        known = self.known(note, sid, tm, now, cmap)
        if known is None:
            return "raced"
        msg = self.tree(sid, str(path or ""), ps)
        if isinstance(msg, str):
            return msg
        return dict(msg, want=None, ask=True, **known[0], row=dict(known[1], lastT=last_t, keys=list(row), row={k: v for k, v in row.items() if k in ROW_GIVEN}))

    def row(self, note, sid, path, ps, tm, now, cmap, last_t, row):
        """A session's row on the timeline as Python made it, for the other side to make too: compared, never sent to a page."""
        try:
            msg = self.asks_row(note, sid, path, ps, tm, now, cmap, last_t, row)
            if msg == "raced":
                self.n["row raced"] += 1
                return
            if isinstance(msg, str):
                self.n["row skipped"] += 1
                self.reasons["row skipped: " + msg] += 1
                return
            n = msg["id"] = next(self.ids)
            self.q.put_nowait((n, sid, None, json.dumps(msg, default=_plain), _Made("row", json.dumps(row, default=str))))
            self.lined = time.monotonic()
        except queue.Full:
            self.n["row dropped"] += 1
        except Exception as e:                              # noqa: BLE001 - counted, never the timeline's problem
            self.reasons["row unsent: %s" % type(e).__name__] += 1

    def page_begin(self, sids):
        """A list for build_timeline to fill with what only the kernel knows of each lane, when it is time to have the other side make the
        whole page from that; None otherwise, and where the process holds none of the living sessions (`sids`) yet."""
        if not self.enabled() or self.draws or self.busy or not self.q.empty() or self.holds.isdisjoint(sids):
            return None                                     # (with `draws` the page that is sent is compared: draw_due)
        now = time.monotonic()
        if now - self.paged < BOARD_S * (WHILE_SERVING if self.mode == "serve" else 1):
            return None
        self.paged = now
        return []

    def page_lane(self, page, note, sid, path, ps, tm, now, cmap, branch, since, row, bars, marks, prompts):
        """One lane for the page: a living session by reference; as it is kept here one that has ended, whose parse is gone, one the process
        does not hold, which is not read again for this, and one that cannot be asked about (no message yet, a click meanwhile)."""
        try:
            msg = "ended" if tm is None else "refused before" if self.unfit_now(sid) else "not held" if sid not in self.holds or ps is None else self.asks_row(dict(note, since=since), sid, path, ps, tm, now, cmap, None, row)
        except Exception as e:                              # noqa: BLE001 - counted, never the timeline's problem
            msg = "raised %s" % type(e).__name__
        if isinstance(msg, dict):
            return self.living_lane(page, sid, msg, branch)
        if tm is not None:
            self.n["page lanes kept"] += 1
            self.reasons["page lane kept: " + msg] += 1
        self.kept_lane(page, sid, now, row, bars, marks, prompts)

    def living_lane(self, page, sid, msg, branch):
        ask = msg.pop("row")
        page.append({"sid": sid, "about": msg, "row": ask, "lane": {"live": True, "branch": branch, "naps": ask["naps"], "state": str(self.jd.STATE)}})

    def kept_lane(self, page, sid, now, row, bars, marks, prompts):
        near = now - self.km.TL_HORIZON - 5                 # a prompt is read for the bars a message can have begun
        page.append({"sid": sid, "kept": {"row": row, "bars": bars, "marks": marks, "prompts": {b["id"]: prompts[b["id"]] for b in bars if b["id"] in prompts and b["start"] >= near}}})

    def page(self, page, frame, t0, cmap, note):
        """The timeline's page as Python made it, for the other side to make from `page` and the two logs: compared, never sent."""
        if not self.on:
            return
        if not {"mail", "usage", "clock"} <= note.keys():
            self.n["page raced"] += 1                       # a log moved under it
            return
        if not any("about" in x for x in page):
            self.n["page skipped"] += 1                     # every lane as kept here: nothing to learn
            return
        try:
            if sum(sum(map(len, x["kept"]["prompts"].values())) if "kept" in x else weight(m for t in x["about"]["shown"] or () if isinstance(t, dict) for a in t["atoms"] if isinstance(a, dict) and isinstance(m := a.get("message"), dict)) for x in page) > FRAME_CHARS:
                self.n["page long"] += 1
                return
            made = ("now", "turns", "messages", "judging", "cmapGrad", "sessions")
            n = next(self.ids)
            ask = {**note, "now": frame["now"], "t0": t0, "cmap": cmap, "sessions": page, "keys": list(frame), "frame": {k: v for k, v in frame.items() if k not in made}}
            self.q.put_nowait((n, "", None, json.dumps({"id": n, "page": ask}, default=_plain), _Made("page", json.dumps(frame, default=str))))
        except queue.Full:
            self.n["page dropped"] += 1
        except Exception as e:                              # noqa: BLE001 - counted, never the timeline's problem
            self.reasons["page unsent: %s" % type(e).__name__] += 1

    def draw_due(self):
        """With the setting `serve timeline`, what the other side is to do for the page the kernel needs now: "draw" it; "check", when
        Python makes it too, to hold the two together; or nothing, while it reads a session anew or after it was late."""
        now = time.monotonic()
        if not self.enabled() or not self.draws or self.distrust or now < max(self.fetching, self.resting):
            return ""
        return "draw" if now - self.paged < BOARD_S * WHILE_SERVING else "check"

    def undrawn(self, why):
        """Counts why Python makes this page after all."""
        self.n["undrawn"] += 1
        self.reasons["undrawn: " + why] += 1

    def rest_from_drawing(self, why):
        """What will not be better in a moment: the next page is asked for in five seconds, then ten, up to ten minutes."""
        self.failed += 1
        self.resting = time.monotonic() + min(600.0, 2.5 * 2 ** min(self.failed, 8))
        self.undrawn(why)

    def not_kept(self, sid, key):
        """An ended lane the kernel has not kept under this key: the page it now makes keeps it, and the next is drawn. Where that page did
        not, for a fault in the session's files, the next will not either."""
        again, self.unkept = self.unkept == (sid, key), (sid, key)
        return (self.rest_from_drawing if again else self.undrawn)("a lane that has ended and is not kept")

    def draw_lane(self, page, note, sid, path, ps, tm, now, cmap, branch, row):
        """A living session's lane of a page to be drawn, or why it cannot be: Python makes that lane then (`kept_lane`). No matter which of
        its files moved while Python looked: the page is of what they say when it is drawn, and the kernel's own signature has the next
        one follow. `ps` gives the parse, the live messages in it."""
        msg = "not held" if sid not in self.holds else "refused before" if self.unfit_now(sid) else self.asks_row(dict(note, since=None), sid, path, ps(), tm, now, cmap, None, row)
        if isinstance(msg, str):
            self.n["drawn lanes kept"] += 1
            self.reasons["drawn lane kept: " + msg] += 1
            return msg
        self.living_lane(page, sid, msg, branch)
        return ""

    def draw(self, page, note, now, t0, cmap, keys, frame, base):
        """The page drawn there, as what moved since the page `base`, or None. The kernel's thread waits; the others run meanwhile."""
        n, box, t = next(self.ids), _Wait(), time.monotonic()
        ask = {**note, "now": now, "t0": t0, "cmap": cmap, "sessions": page, "keys": keys, "frame": frame}
        try:
            self.q.put_nowait((n, "", None, json.dumps({"id": n, "page": ask, "draw": {"base": base}}, default=_plain), box))
        except queue.Full:
            return self.rest_from_drawing("no room for the question")
        if not box.done.wait(DRAW_S):
            return self.rest_from_drawing("late")
        a = box.answer or {}
        if a.get("entry") != "given":
            whose, _, why = str(a.get("why") or a.get("entry") or "no answer").partition(": ")
            if a.get("entry") == "refused" and whose in self.holds:
                self.misfit(whose)
                return self.undrawn(generic(why))
            if a.get("entry") == "raced":
                self.moved = True                           # a transcript grew since the kernel parsed it: worth asking again
                return self.undrawn("raced")
            return self.rest_from_drawing(generic(whose))
        self.failed = 0
        for one in page:
            if "about" in one:
                self.unfit.pop(one["sid"], None)
        self.n["drawn"] += 1
        self.n["page lanes stood"] += a.get("stood") or 0
        self.drew_s += time.monotonic() - t
        return json.loads(a["part"])

    def fetch(self, lanes):
        """Has the process read one of the sessions a page was drawn without, `(sid, path, parse, lane as made, since, prompts, branch)`
        each: one that is muted or silent has no part of the feed made, which is how it comes to hold the others. By the question for its
        lane, which is compared. One at a time. A session that is put out again for want of room is read after two minutes, then four, up
        to an hour: where the sessions together do not fit, each one read puts out another, and all of them went round (2026-12-28:
        eleven sessions, one read every ten seconds, 3.7 percent of a core)."""
        now = time.monotonic()
        for sid, path, ps, value, since, prompts, branch in lanes:
            at, tries = self.fetched.get(sid, (-1e9, 0))
            if now - at > FETCH_AGAIN_S:
                tries = 0                                   # it was held for a good while
            if now < self.fetching or now - at < min(3600.0, FETCH_S * 2 ** min(tries - 1, 5)) * (tries > 0):
                continue
            self.fetched[sid], self.fetching = (now, tries + 1), now + READ_S      # until the answer (`loop`)
            if not self.ask_lane(sid, path, ps, value, prompts, True, branch, since, fetch=True):
                self.fetching = 0.0
            return

    def drew(self, verdict, where=""):
        """A page made by both. `diff`: Python draws from here on, until the setting is written again. So does a page that is never the
        same, always by something that has moved: one that lags behind is no other."""
        self.paged = time.monotonic()
        self.apart_for = self.apart_for + 1 if verdict == "raced" else 0
        if self.apart_for >= RACED_MOST:
            verdict = "diff"
        self.n["drawn " + verdict] += 1
        if verdict == "diff":
            self.draws, self.why = False, "a difference was found in the timeline: Python draws it until the setting is written again"
            self.log("", {"drawn": "diff"}, where)

    def chat_afresh(self):
        """The setting was written: nothing is known of the pages of older chat turns made there."""
        self.chat_right, self.chat_over = False, False      # one was compared and the same; one was not, and none is asked for any more
        self.chatted = [0, -1e9]                            # those made since one was compared, and when a comparison was last tried
        self.chat_rest = [-9.0, 0]                          # until when none is asked for, and the lates in a row
        self.chat_unfit = {}                                # session -> the same for it alone: its tree differs, or the port says no
        self.chat_raced = 0                                 # comparisons in a row that something moved under
        self.live_note, self.live_at, self.live_over, self.healed = None, -1e9, False, {}      # an open chat's rows to compare (live_due); until when
        #                                                     none is; a difference was found; session -> when it was last drawn anew, and how often
        self.status_over, self.status_unfit = False, {}     # the same two of its status, which goes along with its rows
        self.live_built, self.live_seen, self.live_unfit = {}, {}, {}     # session -> when it was last built, and last looked at; and chat_unfit's, for these

    def chat_page_due(self, sid, warm):
        """What the other side is to do for a page of older chat turns: with the setting `serve chat`, "draw" it. "check": Python makes it, and
        then the other side too, to hold the two together; only of a page nobody waits for (`warm`), and before any is shown."""
        now = time.monotonic()
        if not self.enabled() or self.mode != "serve" or self.distrust or self.chat_over or sid not in self.holds \
                or now < max(self.chat_rest[0], self.chat_unfit.get(sid, (-9.0, 0))[0]) or self.busy and now - self.busy_since > BEGIN_S:
            return ""
        if warm and (not self.chat_right or self.chatted[0] >= CHAT_EVERY if self.chats else now - self.chatted[1] >= CHAT_S):
            self.chatted[1] = now
            return "check"
        return "draw" if self.chats and self.chat_right else ""

    def unpaged(self, why, late=False, sid=None, unfit=None, what="chat unpaged"):
        """Counts why Python makes this page after all, or why there is nothing to hold another thing against (`what`). After a late one none is
        asked for for five seconds, then ten, up to ten minutes; of a session (`sid`) whose page is refused, for two minutes, then four, up to
        an hour: each try costs what the page costs."""
        self.n[what] += 1
        self.reasons[what + ": " + why] += 1
        if late:
            self.chat_rest = [time.monotonic() + min(600.0, 5.0 * 2 ** min(self.chat_rest[1], 7)), self.chat_rest[1] + 1]
        if sid is not None:
            unfit = self.chat_unfit if unfit is None else unfit
            tries = unfit.get(sid, (0, 0))[1]
            unfit[sid] = (time.monotonic() + min(3600.0, FETCH_S * 2 ** min(tries, 5)), tries + 1)

    def soon(self, sid, path, ps, ask, unfit=None, what="chat unpaged"):
        """The other side's answer to a question over the tree of `ps`, and its length as text, or None, counted. `ask` makes the rest of the
        question. This thread waits; the others run meanwhile."""
        rest = {"late": True} if unfit is None else {"sid": sid, "unfit": unfit}      # a check nobody waits for, when it is late, rests its own chat and no page
        try:
            msg = self.tree(sid, str(path or ""), ps)
            if isinstance(msg, str):
                return self.unpaged(msg, what=what)
            n, box = next(self.ids), _Wait()
            self.q.put_nowait((n, sid, None, json.dumps(dict(msg, id=n, want=None, ask=True, **ask()), default=_plain), box))
            if not box.begun.wait(BEGIN_S):
                box.gone = True
                return self.unpaged("busy", what=what)
            if not box.done.wait(DRAW_S):
                return self.unpaged("late", **rest, what=what)
            a = box.answer or {}
            if a.get("tree") == "diff":
                self.apart(sid, a)
                return self.unpaged("the tree differs", sid=sid, unfit=unfit, what=what)
            if a.get("entry") != "given":
                why = str(a.get("entry") or "no answer")
                return self.unpaged(generic(str(a.get("why") or why)), **(rest if not a else {"sid": sid, "unfit": unfit} if why == "refused" else {}), what=what)
            (self.chat_unfit if unfit is None else unfit).pop(sid, None)
            self.made_ms["chat"] += (a.get("ms") or [0, 0])[1]
            return json.loads(a["part"]), len(a["part"])
        except queue.Full:
            return self.unpaged("no room for the question", **rest, what=what)
        except Exception as e:                              # noqa: BLE001 - counted: Python has made it, or makes it now
            return self.unpaged("unsent: %s" % type(e).__name__, what=what)

    def chat_page(self, sid, path, ps, span, start, notes, narration, facts, unfit=None):
        """The rows of a page of older turns (build_session's `page`), made there, and about how long they are as text; or None. `facts`: what of
        them only the kernel knows. What it finds on the disk or in a backend for a row it adds itself, and each row's key after that."""
        def ask():
            km, (lo, hi, ext) = self.km, span
            names = getattr(km._live_scope, "names", None)
            names = {who: parts for who, parts in (km._names_snapshot() if names is None else names).items() if parts}
            colors = {who: {"bg": parts[2], "fg": "#ffffff"} for who, parts in names.items() if len(parts) > 2 and parts[2].startswith("#")}
            by_name = {}
            for who, color in colors.items():
                by_name.setdefault(names[who][0], color)
            mail = {"names": {who: parts[0] or None for who, parts in names.items()}, "colors": colors, "byName": by_name}
            uuids = {u for t in ps["turns"][lo:ext] for u in km._turn_uuids(t)} if narration else ()
            return {"rows": {"lo": lo, "hi": hi, "ext": ext, "cursors": list(start[0]), "last_t": start[1], "last_model": start[2],
                             "notes": dict(zip(("orphans", "recoveries", "gaveups", "gestures", "efforts"), notes)), "afterInterrupt": False, "openSkill": False,
                             "narration": {u: sorted(narration[u]) for u in uuids if u in narration}, "texts": facts.pop("texts"),
                             "finish": {"page": True, **facts, "agents": [], "book": True, "mail": mail}}}
        got = self.soon(sid, path, ps, ask, unfit)
        if got is not None:
            self.chat_rest[1] = 0
        return got

    def live_due(self, sid, rows):
        """Whether the rows of an open chat, just built, are to be noted for the other side to make too: one chat in half a minute, and after a
        long one a hundred times as long as that took; where parts are served and the process holds it. The chats at work, built in the last
        minute, take turns: the one looked at longest ago is next, or the first in the push's order would be the only one."""
        if self.mode != "serve" or rows > LIVE_ROWS:
            return False
        self.live_built[sid] = time.monotonic()
        return self.live_turn(sid)

    def live_turn(self, sid):
        now = time.monotonic()
        if self.live_note is not None or now < self.live_at or not self.enabled() or self.distrust or self.live_over or sid not in self.holds \
                or now < max(self.chat_rest[0], self.live_unfit.get(sid, (-9.0, 0))[0]):
            return False
        mine = self.live_seen.get(sid, -1e9)
        return not any(now - t < 60.0 and self.live_seen.get(i, -1e9) < mine and i in self.holds and now >= self.live_unfit.get(i, (-9.0, 0))[0]
                       for i, t in list(self.live_built.items()))      # a copy: handlers build chats too

    def live_begin(self, sid):
        """What a click says before a chat is built, which settles it (row_begin), where the chat's status may be noted with its rows; None for
        every other build, which pays two comparisons for it."""
        return self.row_begin(sid) if self.mode == "serve" and not self.status_over and self.live_turn(sid) else None

    def live_noted(self, note, before, tm, now, status, events, exists, anchor, take=None):
        """An open chat's rows (live_due), and beside them its status, the cards under them, the notes among them that gave way to a card, and what
        of all that only the kernel knows, as it is now: before the events get their keys; None where a click came while it was built. The note
        is another thread's from here on, or that of the one that built the chat to look at it (`take`)."""
        sid, rows, f = note
        try:
            if before is not None and time.monotonic() >= self.status_unfit.get(sid, (-9.0, 0))[0]:
                km = self.km; known = self.known(before, sid, tm and dict(tm), now, km._colormap())
                if known is None:
                    f["status"] = None
                else:
                    f["said"] = dict(status), cards(events), gave_way(rows, events)
                    f["status"] = dict(known[0], status=dict(known[1], anchor=anchor, exists=exists, backend=km._session_backend(sid, None), launch=km._launch_error(sid), gate=list(km._retry_gate_state(sid)),
                                                             needs=km._feed_needs_input_count_of(sid), label=km._claude_login_display(), given={k: status[k] for k in STATUS_GIVEN if k in status}))
        except Exception as e:                              # noqa: BLE001 - counted, never the chat's problem
            self.reasons["status unsent: %s" % type(e).__name__] += 1
        if take is None:
            self.live_note = note
        else:
            take.append(note)

    def status(self, verdict, sid="", where=""):
        """What came of an open chat's status. `diff`: none is asked for, of any chat, until the setting is written again; the rows are."""
        self.n["status " + verdict] += 1
        if verdict == "diff":
            self.status_over = True
            if self.first("status diff", sid, where):
                self.log(sid, {"status": "diff"}, where)

    def live(self, verdict, sid="", where=""):
        """What came of it. `fold`: the rows the kernel kept from an earlier build are not those it makes now, and the other side's are: its own
        fault, and the chat is drawn anew (the caller's). `diff`: the other side's; none is asked for until the setting is written again."""
        self.n["live " + verdict] += 1
        if verdict == "same" and time.monotonic() - self.healed.get(sid, (time.monotonic(), 0))[0] > HEAL_S:
            del self.healed[sid]                            # what was drawn anew has been right since
        if verdict == "diff":
            self.live_over = True
        if verdict in ("diff", "fold", "unsure") and self.first("live " + verdict, sid, where):
            self.log(sid, {"live": verdict}, where)           # once of a chat: what lasts is met again every time

    def heal(self, sid):
        """Whether a chat whose kept rows were wrong is drawn anew now: twice at once, for a build under way may put the old row back, then ten
        minutes after the last time at the soonest, then twenty, up to a day. One that differs again each time differs for another reason."""
        at, times = self.healed.get(sid, (-1e9, 0))
        if time.monotonic() - at > 86400.0:
            times = 0
        if times > 1 and time.monotonic() - at < min(86400.0, HEAL_S * 2 ** min(times - 2, 8)):
            return False
        self.healed[sid] = (time.monotonic(), times + 1)
        return True

    def chat_paged(self, verdict, sid="", where=""):
        """A page both made, or ("made") one that is shown as the other side made it. `diff`: Python makes them from here on, until the setting
        is written again, and those the other side made are let go. So does a page that is never the same, always by something that has moved."""
        if verdict == "made":
            self.chatted[0] += 1
        elif verdict in ("same", "raced"):
            self.chatted[0], self.chat_raced = 0, self.chat_raced + 1 if verdict == "raced" else 0
            self.chat_right = self.chat_right or verdict == "same"
            if self.chat_raced >= RACED_MOST:
                verdict = "diff"
        self.n["chat page " + verdict] += 1
        if verdict == "diff":
            self.chats, self.chat_over = False, True
            self.why = "a difference was found in a page of older chat turns: Python makes them until the setting is written again"
            self.log(sid, {"chat": "diff"}, where)
            if self.n["chat page made"]:                    # since the kernel began, under whatever word: else every kept page is Python's own
                self.km._pages_let_go()

    def timeline_begin(self):
        """Whether it is time to have the timeline's whole frame made by the other side too: build_timeline then notes what it reads."""
        if not self.enabled() or self.busy or not self.q.empty():
            return False
        now = time.monotonic()
        if now - self.framed < BOARD_S * (WHILE_SERVING if self.mode == "serve" else 1):
            return False
        self.framed = now
        return True

    def timeline(self, frame, t0, cmap, lanes, note, marks, prompts):
        """The timeline's frame as Python made it, over the very bars it drew. `note`: how far it had read the postal and the usage log,
        which the other side reads itself, up to there; the rest it read goes along. Compared, never sent to a page."""
        if not self.on:
            return                                          # turned off since timeline_begin: nobody reads the queue
        if not {"mail", "usage", "clock"} <= note.keys():
            self.n["timeline skipped"] += 1                 # a log moved under it: nothing to hold it against
            return
        try:
            # a prompt is read for the bars that began with a message or after it, and none is older than the horizon
            near = (b["id"] for bars in frame["turns"].values() for b in bars if b["start"] >= t0 - 5)
            prompts = {i: prompts[i] for i in near if i in prompts}
            if sum(map(len, prompts.values())) > FRAME_CHARS:
                self.n["timeline long"] += 1
                return
            made = ("now", "turns", "messages", "judging", "cmapGrad")
            ask = {**note, "now": frame["now"], "t0": t0, "cmap": cmap, "lanes": lanes, "marks": marks, "prompts": prompts, "turns": frame["turns"],
                   "keys": list(frame), "frame": {k: v for k, v in frame.items() if k not in made}}
            n = next(self.ids)
            self.q.put_nowait((n, "", None, json.dumps({"id": n, "timeline": ask}, default=str), _Made("timeline", json.dumps(frame, default=str))))
        except queue.Full:
            self.n["timeline dropped"] += 1
        except Exception as e:                              # noqa: BLE001 - counted, never the timeline's problem
            self.reasons["timeline unsent: %s" % type(e).__name__] += 1

    def turn_for(self, sid, last, every):
        """Whether it is time to compare a lane or a chat's rows. While parts are served the same process has those to make: rarely then, only
        of a session it holds already, and not while it has a question."""
        now = time.monotonic()
        if self.mode != "serve":
            return now - last >= every
        return now - last >= every * WHILE_SERVING and sid in self.warm and not self.busy and self.q.empty()

    def rows(self, sid, path, ps, events, first, starts, page, span, start, end, notes, narration):
        """The rows build_session's loop made of turns `span` (from, the page's end, past what a late result fills), before anything is
        stamped on the whole list: events[first:], for the other side to make too, and then to finish as the chat shows them (what this
        returns takes the finished list; None: this one is not compared). Compared, never served; one tab a second at most, and no list
        past ROWS_MOST rows or ROWS_BYTES."""
        if not self.enabled() or not self.turn_for(sid, self.rowed, ROWS_S):
            return
        made = events[first:]
        if len(made) > ROWS_MOST or weight(made) > ROWS_BYTES:
            self.n["rows long"] += 1
            return
        self.rowed = time.monotonic()
        try:
            msg = self.tree(sid, str(path or ""), ps)
            if isinstance(msg, str):
                self.n["rows skipped"] += 1
                self.reasons["rows skipped: " + msg] += 1
                return
            lo, hi, ext = span
            want = json.dumps({"events": _bare(made), "late": None, "starts": [starts[i] - first for i in sorted(starts)],
                               "page": page - first if page is not None else None, "last_t": end[1], "last_model": end[2], "cursors": list(end[0])}, default=str)
            before = next((e for e in reversed(events[:first]) if e.get("kind") != "thinking"), None)
            uuids = {a.get("uuid") for t in ps["turns"][lo:ext] for a in t["atoms"]} if narration else ()
            n = next(self.ids)
            msg.update(id=n, want=None, ask=True,
                       rows={"lo": lo, "hi": hi, "ext": ext, "cursors": list(start[0]), "last_t": start[1], "last_model": start[2],
                             "notes": dict(zip(("orphans", "recoveries", "gaveups", "gestures", "efforts"), notes)),
                             "afterInterrupt": bool((before or {}).get("interruptMarker")), "openSkill": any(e.get("kind") == "tool" and e.get("name") == "Skill" and not e.get("skillMd") for e in events[:first]),
                             "narration": {u: sorted(narration[u]) for u in uuids if u in narration}})
            return _Rows(self, n, sid, msg, want, made)
        except Exception as e:                              # noqa: BLE001 - counted, never the chat's problem
            self.reasons["rows unsent: %s" % type(e).__name__] += 1

    def units(self, session, store, floor, lazy, got):
        """The units jd.plan_units cut a session into for a judge, for the other side to cut too: compared, never used. The judge's store is
        its own, changed as its pass goes, so what is read of it goes along."""
        sid = session.get("rompUuid")
        if not sid or not self.enabled() or not self.turn_for(sid, self.cut, UNITS_S):
            return
        self.cut = time.monotonic()
        try:
            jd = self.jd
            msg = self.tree(str(sid), None, session)
            if isinstance(msg, str):
                self.n["units skipped"] += 1
                self.reasons["units skipped: " + msg] += 1
                return
            held = None
            if store is not None:
                off, nodes = jd._view_cleared(), store.get("nodes") or {}
                held = {"placements": store.get("placements"), "seams": store.get("seams"),
                        "nodes": {k: {"cleared": bool(v.get("cleared")) or k in off, "parentId": v.get("parentId")} for k, v in nodes.items() if v is not None}}
            epoch = jd.episode_floor(str(sid)) or 0
            n = next(self.ids)
            msg.update(id=n, want=None, ask=True, units={"store": held, "floor": epoch if floor is jd._UNSET_FLOOR else floor or 0, "epoch": epoch, "lazy": bool(lazy)})
            self.q.put_nowait((n, str(sid), None, json.dumps(msg, default=_plain), _Made("units", json.dumps(got))))
        except queue.Full:
            self.n["units dropped"] += 1
        except Exception as e:                              # noqa: BLE001 - counted, never the judge's problem
            self.reasons["units unsent: %s" % type(e).__name__] += 1

    def files(self, since):
        """Where the files behind the stores, captions, names and flags are, and since when a change to one means another version."""
        km, jd = self.km, self.jd
        return {"goals": str(jd.GOALDIR), "overrides": str(jd._overrides_dir()), "captions": str(jd.CAPDIR), "names": str(km.NAMES),
                "flags": str(jd.STATE / "session-flags.json"), "since": since}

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
        if self.ask and not ctx["store_as_filed"]:
            return "a store shown otherwise than its file has it"
        peers = {}
        msg = self.tree(sid, path, ps)
        if isinstance(msg, str):
            return msg
        for p, st in rec.peers.items():
            if p != sid and not self.ask:
                peers[p] = {"names": km._names_parts(p), "flags": km._session_flags().get(p), "store": strip(st)}
        for p in (entry.get("peers") or ()) if not self.ask else ():
            if p not in peers and p != sid:
                peers[p] = {"names": km._names_parts(p), "flags": km._session_flags().get(p), "store": strip(jd.load_goals_shared(p))}
        if self.ask:
            peers = {}
        snap = {"schema": "romp-spike-snapshot/1", "world": {"now": ctx["now"]},
                "alive": [{"sid": sid, "name": s["name"], "anchor": s.get("anchor"), "mtime": s.get("mtime"), "tree": "sent apart", "transcript": ""}],
                "sessions": {sid: {"leafOk": ctx["leaf_ok"]} if self.ask else
                             {"names": km._names_parts(sid), "flags": km._session_flags().get(sid), "leafOk": ctx["leaf_ok"],
                              "store": strip(ctx["store"]), "captions": rec.captions, "recorded": rec.answers}},
                "peers": peers, "frameKeys": [], "frame": {}}
        # the files behind the stores, captions, names and flags above, for that side to read too. One changed after this session's
        # derivation began (or in the seconds before, the names being the cycle's own snapshot) may be another version than Python's
        msg["own"] = dict(self.files(rec.since - (0 if self.ask else SINCE_S)),
                          sinceNames=rec.since - (0 if getattr(km._live_scope, "names", None) is None else SINCE_S))
        # what the helpers know that no file says (helpers.rs)
        msg["mem"] = {"clicked": rec.clicked, "interrupting": bool(ctx["interrupting"]), "ask": json.loads(ctx["ask"]) if ctx["ask"] else None, "boot": km._STARTED, "closerOn": bool(jd.CLOSER_ON), "keyPresent": bool(km._auth_key_present()),
                      "usage": str(jd.STATE / "usage.json"), "state": str(jd.STATE), "launched": self.launched(sid, ctx["live_map"].get(sid)),
                      "watches": km._watches_awaited(sid),
                      "prWatches": [dict(w) for w in list(km._pr_watches) if str(w.get("sid")) == sid]}
        ids = [i for nd in (ctx["store"].get("nodes") or {}).values() if (i := nd.get("id")) in km._node_anchor_last]
        msg["mem"]["anchors"] = {i: rec.anchors[i] for i in ids if i in rec.anchors}
        msg["case"], msg["want"] = {"snapshot": snap}, json.dumps(entry, default=str)
        msg["moved"] = {i: v for i in ids if (v := km._node_anchor_last.get(i)) != rec.anchors.get(i)}
        return msg

    # ── the process, on its own thread ──
    def keep_mb(self):
        """How many MB of conversations the other side may hold: what `KEEP_MB` says, else a thirty-second of the memory this process may
        use, and 400 at least. What does not fit is read again each time it is asked for, and puts out another that is asked for next:
        eleven conversations of 620 MB took 4 s each time round, and every page and part asked for meanwhile was late (2027-01-01)."""
        said = os.environ.get(KEEP_MB, "")
        return int(said) if said.isascii() and said.isdigit() else max(400, (self.km._mem_total_bytes() or 0) // 32 >> 20)

    def spawn(self):
        argv = [str(self.binary())]
        if self.mode != "serve" and os.path.exists("/usr/bin/nice"):
            argv = ["/usr/bin/nice", "-n", "19"] + argv
        self.n["spawned"] += 1
        return subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
                                env={**os.environ, KEEP_MB: str(self.keep_mb())})

    def loop(self, q):
        proc, fails, told = None, 0, None                   # `told`: the shared line this process has
        try:
            while self.q is q:
                item = q.get()
                if item is None or self.q is not q:
                    break
                seq, sid, shared, line, want = item
                if isinstance(want, _Wait):
                    want.begun.set()
                    if want.gone:
                        continue
                if self.q is q:
                    self.busy, self.busy_since = True, time.monotonic()
                try:
                    if proc is None or proc.poll() is not None:
                        if self.q is not q:
                            break
                        self.warm.clear()                   # it knows no session yet
                        self.holds = frozenset()
                        proc, told = self.spawn(), None
                    watch = threading.Timer(ANSWER_S, proc.kill)       # an answer that never comes ends the process, not this thread
                    watch.start()
                    try:
                        if shared is not None and shared is not told and shared != told:
                            proc.stdin.write(shared.encode() + b"\n"); told = shared
                        proc.stdin.write(line.encode() + b"\n"); proc.stdin.flush()
                        back = proc.stdout.readline()
                        a = json.loads(back) if back else None
                        if a and a.get("head") is not None:           # a part to be served: the next line, as it is kept
                            a["part"] = proc.stdout.readline().decode().rstrip("\n")
                        if a and a.get("light") is not None:          # a tree: its atoms' rows follow, as they are
                            a["rows"] = proc.stdout.read(a["light"]["bytes"])
                            if len(a["rows"]) < a["light"]["bytes"]:
                                raise OSError("the process ended")
                    finally:
                        watch.cancel()
                    if a is None or a.get("part") == "":
                        raise OSError("the process ended")
                    if a.get("id") not in (seq, None):      # None: a question it could not read
                        raise ValueError("an answer to another question")
                    if self.q is not q:
                        break                               # the setting changed meanwhile: nobody asks any more
                    self.holds = frozenset(a.get("holds") or ())
                    self.held, self.dropped = a.get("held") or 0, a.get("dropped") or 0
                    if sid and a.get("entry") in ("same", "given") and not self.draws:
                        self.unfit.pop(sid, None)           # asked about by itself it was answered (of a page to be sent only the page says so)
                    if isinstance(want, _Wait):
                        want.answer = a
                    elif isinstance(want, _Made):
                        self.take_made(sid, a, want.kind, want.want)
                    else:
                        self.take(sid, a, want)
                    fails = 0
                except Exception as e:                      # noqa: BLE001 - counted; the next part starts a fresh process
                    self.n["lost"] += 1
                    self.reasons["lost: %s" % type(e).__name__] += 1
                    if proc is not None:
                        proc.kill(); proc.wait()
                    proc, fails, self.holds = None, fails + 1, frozenset()
                    if fails >= 5:
                        self.why, self.stopped = "stopped after five failures in a row; write the setting again to retry", True
                        break
                finally:
                    if self.q is q:
                        self.busy = False
                        if isinstance(want, _Made) and want.fetch:
                            self.fetching = 0.0
                    if isinstance(want, _Wait):
                        want.done.set()
        finally:
            if proc is not None:
                proc.kill(); proc.wait()

    def take_made(self, sid, a, kind, want):
        verdict, why = a.get("entry"), str(a.get("why") or "")
        if a.get("tree") == "diff":
            self.n[kind + " tree apart"] += 1
            return self.apart(sid, a)
        if verdict == "given":
            verdict = "same" if a["part"] == want else "diff"
            if verdict == "diff":
                why = differ(json.loads(want), json.loads(a["part"]), kind) or kind + ": the text alone"
        self.n["%s %s" % (kind, verdict)] += 1
        self.made_ms[kind] += (a.get("ms") or [0, 0])[1]
        if a.get("stood"):
            self.n[kind + " lanes stood"] += a["stood"]     # as made before: nothing they are made of moved
        whose, _, rest = why.partition(": ")
        if kind == "page" and verdict == "refused" and whose in self.holds:
            sid, why = whose, rest
            self.misfit(sid)
        if verdict == "diff" or verdict == "refused" and self.first(kind, sid, why):
            self.log(sid, {kind: verdict}, why)
        elif verdict == "refused":
            self.reasons[generic(why)] += 1                 # one that lasts is counted, and written down once

    def take(self, sid, a, want=None):
        self.n["answered"] += 1
        if a.get("entry") == "given":                       # the part itself: held against this kernel's own, to the letter
            text, moved, looked = want
            a["entry"] = "same" if a.get("part") == text and a.get("anchors") == moved else "diff"
            if looked is not None and a.get("tree") != "diff":
                self.reads(sid, looked, a.get("looked") or {}, a)
            if a["entry"] == "diff" and (a.get("part") != text or a.get("anchors") != moved):
                place = differ(json.loads(text), json.loads(a["part"]), "$") if a.get("part") != text else "the places remembered"
                a["why"] = "; ".join(x for x in (a.get("why"), place or "the text alone") if x)
        parts = [p for p in ("tree", "inputs", "entry") if a.get(p)]
        for part in parts:
            self.n["%s %s" % (part, a[part])] += 1
        helped = a.get("helpers") or {}
        for key, verdict in helped.items():
            self.n["%s %s" % (key, verdict)] += 1
        self.ms[0] += (a.get("ms") or [0, 0])[0]; self.ms[1] += (a.get("ms") or [0, 0])[1]
        if a.get("tree") == "diff":
            self.apart(sid, a)
        elif a.get("entry") == "diff":
            self.doubt(sid, a)
        elif any(v in ("diff", "refused") for v in [*(a[p] for p in parts), *helped.values()]):
            self.log(sid, {**{p: a[p] for p in parts}, **{k: v for k, v in helped.items() if v != "same"}}, str(a.get("why") or ""))
        elif a.get("entry") == a.get("tree") == "same":
            self.warm.add(sid)

    def reads(self, sid, mine, theirs, a):
        """Which of the subagents' files each side read for a part. A served part is kept under the list its maker gives, so one that names
        too few would outlive a change to the file left out: that is a difference, whatever the part says. One that names more is made
        again a time too often, no more: the other side answers what a session waits on for an open turn too, where Python does not ask.
        Either is written down, as counts, the harmless one once a session."""
        had, has = set(mine["agents"]), set(theirs.get("agents") or ())
        less = bool(had - has) or (mine["folder"] and not theirs.get("folder"))
        if not less and had == has and mine["folder"] == bool(theirs.get("folder")):
            self.n["looked same"] += 1
            return
        self.n["looked %s" % ("less" if less else "more")] += 1
        why = "agents' files: %d read by both, %d by python alone, %d by rust alone; the folder: python %s, rust %s" % (
            len(had & has), len(had - has), len(has - had), mine["folder"], bool(theirs.get("folder")))
        if less and a["entry"] == "same":
            a["entry"], a["why"] = "diff", why              # the caller's: written down, and the end of any serving
        elif less or sid not in self.more:
            self.more.add(sid)
            self.log(sid, {"looked": "less" if less else "more"}, why)

    def log(self, sid, verdicts, why):
        self.reasons[generic(why)] += 1
        p = self.jd.STATE / LOG
        try:
            if p.exists() and p.stat().st_size > LOG_MAX:
                os.replace(p, str(p) + ".1")
            with open(p, "a", encoding="utf-8") as f:
                f.write(json.dumps({"t": int(time.time()), "sid": sid, **verdicts, "why": why}) + "\n")
        except OSError:
            pass

    def report(self):
        n, all_s, worst = self.waited
        return {"on": self.on, "mode": self.mode, "serveMs": [round(all_s / n * 1e3, 1), round(worst * 1e3, 1)] if n else None, "why": self.why, "queued": self.q.qsize(), "parseMs": round(self.ms[0], 1), "deriveMs": round(self.ms[1], 1),
                "laneMs": round(self.made_ms["lane"], 1), "rowsMs": round(self.made_ms["rows"], 1), "chatMs": round(self.made_ms["chat"], 1), "unitsMs": round(self.made_ms["units"], 1), "boardMs": round(self.made_ms["board"], 1), "timelineMs": round(self.made_ms["timeline"], 1), "rowMs": round(self.made_ms["row"], 1), "pageMs": round(self.made_ms["page"], 1), "drawMs": round(self.drew_s * 1e3, 1), "tree": self.trees.report(), "heldBytes": self.held, "holds": len(self.holds), "dropped": self.dropped, "keepMb": self.keep_mb(), "counts": dict(self.n), "reasons": dict(self.reasons.most_common(12))}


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


def cards(events):
    """The cards of a chat that its status decides, as they were put there: a key each event gets later is none of theirs."""
    return [{k: v for k, v in e.items() if k not in ("uuid", "key")} for e in events if e.get("kind") in LIVE_CARDS]


def gave_way(rows, events):
    """The records whose notes stand among the rows of a chat and no more among its events: a card shows the same error."""
    left = {e.get("uuid") for e in events if e.get("kind") == "apiErrorNote"}
    return [e.get("uuid") for e in rows if e.get("kind") == "apiErrorNote" and e.get("uuid") not in left]


def status_parts(status, cards, notes):
    """A chat's status by its fields, the cards under its rows by their kinds, and the notes that gave way, each as text, to be held against another's."""
    parts = {**status, "the fields' order": list(status), "the cards": [c["kind"] for c in cards], **{"card " + c["kind"]: c for c in cards}, "the note": notes}
    return {k: json.dumps(v, default=str) for k, v in parts.items()}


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


def weight(rows):
    """About how many bytes the rows are, by their texts: a screenshot stands in its row whole."""
    n = 0
    for row in rows:
        for v in row.values():
            if isinstance(v, str):
                n += len(v)
            elif isinstance(v, list):
                n += sum(len(x) if isinstance(x, str) else sum(len(y) for y in x.values() if isinstance(y, str)) if isinstance(x, dict) else 0 for x in v)
    return n


def outline(tree):
    return [[t["id"], t["t"], t["end"], t["ended"], len(t["atoms"])] for t in tree["turns"]]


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

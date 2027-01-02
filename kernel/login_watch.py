"""Logins that only a person can renew, and the sessions stopped for want of one (the user 2027-01-01).

A cluster that asks for a second factor is reached through one ssh connection the user opened by hand (ControlMaster): every
session's `ssh <host>` rides it, and when it ends each of them fails until the user logs in again. Nothing said so: the sessions
read "Ready", and after logging in the user had to write "reconnected" into each.

`romp watch-login <host>` names such a host. Every pass asks ssh on this machine whether the shared connection stands
(`ssh -O check`: a local socket, no traffic, never a login or a second-factor prompt). When it ends the user hears it once; the
sessions whose own commands ssh has refused since are WAITING; when it is back each of them gets one message. Who waits is read from
ssh's own sentences in a command's output, never guessed from what a session says, and the tab says so (`waits`) only while the
refusal lies in the session's latest turn: one that has gone on to other work is still told, but does not stand there as stopped.

The state is STATE/login-watch.json, so a restart neither repeats the alert nor forgets who waits. Everything the kernel owns (the
sessions, the mail, the alert, the redraw) is handed in; this file holds no kernel state and is tested alone."""
import datetime
import json
import os
import re
import subprocess
import sys
import threading
import time

HOST_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._@-]{0,127}$")   # an ssh alias; never a leading dash, which ssh reads as an option
HOSTS_MAX = 8
PROBE_S = 5                       # one check's bound: a wedged connection answers nothing, and that is not "ended"
READ_MAX = 4 << 20                # of one transcript in one pass: a longer stretch is read from its newest end
TELL_TRIES = 240                  # a message that is not taken is tried on every pass this many times (an hour)
LATE_S = 900                      # how long after a return a command refused before it may still answer: longer than a command may run
FLOOR_S = 60                      # how far the file's floor may trail (LoginWatch._save)
LOOKBACK_S = 12 * 3600            # a login named when it has ended already: how far back a refusal still counts
CALLS_MAX = 200                   # commands that name the host and whose output has not been read yet, of one session
SURE_S = 600                      # how long a login known to have ended stands for a tab's word without another answer from ssh
USER_RE, BACK_RE = re.compile(rb'"type": ?"user"'), re.compile(r"running in background with ID: ([\w-]+)")
# what the CLI writes as the user and opens no work of the session's: reports, a stop, a command of its own, another session's line, a picture's place
NOISE_RE = re.compile(r"\s*(?:<task-notification|<system-reminder|<local-command|<command-name>|\[Request interrupted|\[SYSTEM NOTIFICATION - NOT USER INPUT\]|"
                      r"(?:Another Claude|A peer) session sent a message|<cross-session-message|\[Image:[^\]]*\]\s*$)")
# an ssh that names no host, or only its address: counted in the output of a command that names it
BARE_RE = re.compile(r"^\s*(?:Connection (?:closed|reset) by |Connection to \S+ port \d+ timed out|Received disconnect from |kex_exchange_identification: )", re.M)


def sentences(facts):
    """What ssh prints, at the start of a line, when it cannot reach this host: each with the host where ssh writes it. Written out, because
    a looser rule (the host and "Permission denied" on one line) took a log, a note about ssh and another host's fault for it."""
    host = "(?:%s)" % "|".join(re.escape(n) for n in sorted({facts["hostname"], facts["host"]}))
    return re.compile(r"^\s*(?:Control socket connect\(%s|[^\s@:\"'/]+@%s: Permission denied \(|ssh: connect to host %s port |ssh: Could not resolve hostname %s: |"
                      r"Timeout, server %s not responding|Connection to %s closed by remote host)" % ((re.escape(facts["controlpath"][:100]),) + (host,) * 5), re.M | re.I)


def ssh_facts(host, run=None):
    """What ssh makes of `host`: {"host", "hostname", "controlpath"}, or a word for why it cannot be watched."""
    if not HOST_RE.match(str(host or "")):
        return "not an ssh host name"
    try:
        r = (run or subprocess.run)(["ssh", "-G", host], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=PROBE_S)
    except Exception as e:
        return "ssh could not be asked (%s)" % type(e).__name__
    if r.returncode != 0:
        return "ssh does not know it: %s" % ((r.stderr or "").strip().split("\n")[-1][:160] or "exit %s" % r.returncode)
    got = dict(line.split(" ", 1) for line in r.stdout.splitlines() if " " in line)
    path = got.get("controlpath") or "none"
    if path == "none":
        return "its connection is not shared: its entry in ~/.ssh/config needs ControlMaster and ControlPath"
    facts = {"host": host, "hostname": got.get("hostname") or host, "controlpath": path}        # ssh prints no more than 100 of a socket's path
    facts["says"], facts["named"] = sentences(facts), re.compile(r"(?<![\w.-])(?:%s)(?![\w.-])" % "|".join(re.escape(n) for n in sorted({facts["hostname"], host})), re.I)
    facts["marks"] = [n.encode() for n in (facts["hostname"], host, path[:100])]
    return facts


def probe(host, run=None):
    """Does the shared connection of `host` stand? ("up", its process id), ("down", None), or ("unknown", why): only ssh saying that
    nothing answers on its socket is down."""
    try:
        r = (run or subprocess.run)(["ssh", "-O", "check", host], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=PROBE_S)
    except Exception as e:
        return "unknown", type(e).__name__
    out = (r.stderr or "") + (r.stdout or "")
    if r.returncode == 0:
        m = re.search(r"pid=(\d+)", out)
        return "up", int(m.group(1)) if m else 0
    if "Control socket connect(" in out:
        return "down", None
    return "unknown", out.strip().split("\n")[-1][:160] or "exit %s" % r.returncode


def _text(v):
    return v if isinstance(v, str) else "\n".join(b.get("text") or "" for b in v if isinstance(b, dict)) if isinstance(v, list) else ""


def _stamp(rec):
    try:
        return datetime.datetime.fromisoformat(str(rec.get("timestamp")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _opens(rec, text):
    """Does this record give the session something else to do? The user's words, a letter, a nudge, a scheduled prompt."""
    origin = rec.get("origin") if isinstance(rec.get("origin"), dict) else {}
    if origin.get("kind") == "peer" or (origin.get("kind") == "task-notification" and origin.get("subkind") != "scheduled-trigger"):
        return False
    if rec.get("isCompactSummary") or rec.get("isSidechain") or (rec.get("isMeta") and "<!-- romp-msg-id:" not in text):
        return False                                         # (a letter handed over as a turn ends is written as meta)
    return bool(text.strip()) and not NOISE_RE.match(text)


def read_on(path, at, since, facts, calls):
    """What a session's transcript has gained from byte `at` (None: a first read): (the newest time since `since` a command of it was
    refused by the host, the newest time a turn of it began, where to read on from), a time None for none. `calls` holds, from read to
    read, the commands that named the host and have not answered. Only whole lines are read: the last may still be being written."""
    size = os.path.getsize(path)
    start = at if at is not None and at <= size else 0
    whole = True
    if size - start > READ_MAX:
        start, whole = size - READ_MAX, False                # it begins inside a line
    with open(path, "rb") as f:
        f.seek(start)
        raw = f.read(size - start)
    end = raw.rfind(b"\n") + 1
    last = turn = None
    for line in raw[:end].split(b"\n")[0 if whole else 1:]:
        named = any(m in line for m in facts["marks"]) or any(k[1].encode() in line for k in calls if isinstance(k, tuple))
        if not named and not USER_RE.search(line):
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        t = _stamp(rec) if isinstance(rec, dict) and isinstance(rec.get("message"), dict) else None
        if t is None or (t <= since and rec.get("type") != "assistant"):         # a command may have begun while the login still stood
            continue
        body = rec["message"].get("content")
        blocks = [b for b in body if isinstance(b, dict)] if isinstance(body, list) else []
        if rec.get("type") == "assistant":
            for b in blocks:
                given = b.get("input") if b.get("type") == "tool_use" and isinstance(b.get("input"), dict) else {}
                if facts["named"].search(str(given.get("command") or "")) or ("background", given.get("task_id") or given.get("bash_id")) in calls:
                    calls[b.get("id")] = None
            while len(calls) > CALLS_MAX:
                del calls[next(iter(calls))]
        elif rec.get("type") == "user":
            results = [b for b in blocks if b.get("type") == "tool_result"]
            for b in results:
                text, asked = _text(b.get("content")), b.get("tool_use_id") in calls
                calls.pop(b.get("tool_use_id"), None)
                later = BACK_RE.search(text) if asked else None
                if later:
                    calls["background", later.group(1)] = None      # …its output is asked for by this name
                if facts["says"].search(text) or (asked and BARE_RE.search(text)):
                    last = max(last or 0, t)
            if not results and _opens(rec, _text(body)):
                turn = max(turn or 0, t)
    return last, turn, start + end


def ago(s):
    s = max(0, int(s))
    return "%d h %02d min" % (s // 3600, s % 3600 // 60) if s >= 3600 else "%d min" % (s // 60) if s >= 60 else "a moment"


def back_text(host, since):
    """What a waiting session is told."""
    return ("[romp] The login to %s is back: the user has logged in again. A command of this session was refused there %s ago, because the login "
            "had ended. If that work still stands, go on with it; if it was dropped or done another way, nothing is needed." % (host, ago(since)))


class LoginWatch:
    """The hosts watched, one row each: {"host", "up" (None before the first answer), "since" (of that answer), "pid" (of the connection),
    "floor": refusals up to this moment are dealt with, "backAt": when it last came back,
    "waiting": {sid: {"t": when it was last refused, "path": in which transcript, "on": in its latest turn}},
    "tell": {sid: {"t", "n": tries}} owed the message, "told": {sid: when}}."""

    def __init__(self, path, run=None):
        self.path, self.run = path, run
        self.lock = threading.Lock()
        self.rows, self.facts, self.read, self.said, self.kept = [], {}, {}, {}, None
        self.sure, self.clock = {}, 0                           # when ssh last answered for each host, and this pass's time
        try:
            rows = json.loads(path.read_text())
        except FileNotFoundError:
            rows = []
        except (OSError, ValueError) as e:
            sys.stderr.write("romp-kernel: login-watch.json could not be read (%s): no login is watched until `romp watch-login <host>` names one\n" % e)
            rows = []
        num = lambda v: v if isinstance(v, (int, float)) and not isinstance(v, bool) else None
        own = lambda r, k: r.get(k).items() if isinstance(r.get(k), dict) else ()
        for r in rows if isinstance(rows, list) else ():        # only what this file writes is taken: a tab's word may not fail on it
            if isinstance(r, dict) and HOST_RE.match(str(r.get("host") or "")):
                self.rows.append(dict({k: num(r.get(k)) for k in ("since", "pid", "floor", "backAt")}, host=str(r["host"]), up=r.get("up") if isinstance(r.get("up"), bool) else None,
                                      waiting={s: {"t": e["t"], "path": e.get("path"), "on": bool(e.get("on"))} for s, e in own(r, "waiting") if isinstance(e, dict) and num(e.get("t")) is not None},
                                      tell={s: {"t": e["t"], "n": num(e.get("n")) or 0, "path": e.get("path"), "on": bool(e.get("on"))} for s, e in own(r, "tell") if isinstance(e, dict) and num(e.get("t")) is not None},
                                      told={s: t for s, t in own(r, "told") if num(t) is not None}))

    def _save(self):
        """The lock is held. Written when something changed, and else once a minute for the floor: a restart reads on from it."""
        seen = json.dumps([{k: v for k, v in r.items() if k != "floor"} for r in self.rows]), max([r["floor"] or 0 for r in self.rows] + [0])
        if self.kept and self.kept[0] == seen[0] and 0 <= seen[1] - self.kept[1] < FLOOR_S:
            return
        self.kept = seen
        try:
            tmp = self.path.with_name(self.path.name + ".tmp.%d" % os.getpid())
            tmp.write_text(json.dumps(self.rows))
            os.replace(tmp, self.path)
        except OSError as e:
            self.kept = None
            self._say("the file", "login-watch.json could not be written (%s)" % e)

    def add(self, host):
        """Watch `host`: (its row, None), or (None, why not)."""
        host = str(host or "").strip()
        facts = ssh_facts(host, self.run)
        if isinstance(facts, str):
            return None, "%s: %s" % (host or "(no host)", facts)
        with self.lock:
            row = next((r for r in self.rows if r["host"] == host), None)
            if row is None:
                twin = next((h for h, f in self.facts.items() if f["controlpath"] == facts["controlpath"] and any(r["host"] == h for r in self.rows)), None)
                if twin:
                    return None, "%s: it is the same connection as %s, which is watched already" % (host, twin)
                if len(self.rows) >= HOSTS_MAX:
                    return None, "%d logins are watched already: take one off first" % HOSTS_MAX
                row = dict.fromkeys(("up", "since", "pid", "floor", "backAt"), None) | {"host": host, "waiting": {}, "tell": {}, "told": {}}
                self.rows.append(row)
                self._save()
            self.facts[host] = facts
            return dict(row), None

    def drop(self, host):
        with self.lock:
            had = [r for r in self.rows if r["host"] == host]
            self.rows = [r for r in self.rows if r["host"] != host]
            if had:
                self._save()
        return bool(had)

    def listing(self):
        with self.lock:
            return [{"host": r["host"], "up": r["up"], "since": r["since"], "waiting": sorted(r["waiting"])} for r in self.rows]

    def _stands(self, row):
        """Is this login known to have ended? One whose check has given no answer for a while holds no tab's word and no nudge."""
        return row["up"] is False and self.clock - self.sure.get(row["host"], self.clock) <= SURE_S

    def _shown(self):
        return {(r["host"], s) for r in self.rows if self._stands(r) for s, e in r["waiting"].items() if e["on"]}

    def waits(self, sid):
        """The host whose login this session is stopped for, or None: a read of memory, for the tab's word."""
        return next((r["host"] for r in self.rows if sid in r["waiting"] and r["waiting"][sid]["on"] and self._stands(r)), None)

    def tick(self, now, sessions, tell, alert, changed):
        """One pass. `sessions()` is {sid: (transcript path, when it was forked, 0 for never)} of the live ones, `tell(sid, text)` True once
        the message is taken, `alert(host)` the one notice that a login ended, `changed()` redraws. Each is called with no lock held."""
        with self.lock:
            drew = self._shown()
        self.clock = now
        for host in [r["host"] for r in self.rows]:
            self.sure.setdefault(host, now)
            try:
                why = self._host(host, now, sessions, tell, alert)
            except Exception as e:
                why = "its pass failed (%s: %s)" % (type(e).__name__, e)
            self._say(host, why)
        with self.lock:
            redraw = self._shown() != drew
        if redraw:
            changed()

    def _say(self, what, why):
        """One line in the log per fault, not one per pass."""
        if self.said.get(what) != why:
            self.said[what] = why
            if why:
                sys.stderr.write("romp-kernel: login watch, %s: %s\n" % (what, why))

    def _host(self, host, now, sessions, tell, alert):
        """One host's pass: a word for what kept it from being done, or None."""
        facts = self.facts.get(host)
        if facts is None:
            facts = ssh_facts(host, self.run)
            if isinstance(facts, str):
                return facts
            self.facts[host] = facts
        word, pid = probe(host, self.run)
        if word == "unknown":
            return "its connection could not be checked (%s)" % pid
        self.sure[host] = now
        with self.lock:
            row = next((r for r in self.rows if r["host"] == host), None)
            if row is None:
                return None
            was, up = row["up"], word == "up"
            if was is None:                                                     # named just now: who was stopped before is read from the start
                self.read = {k: v for k, v in self.read.items() if k[0] != host}
            renewed = up and was is True and row["pid"] not in (None, pid)     # it ended and came back between two passes
            back = up and (was is False or renewed)
            # a command refused before it was back may still answer: looked for while it may, and once after (romp may have been off meanwhile)
            may = up and not back and row["backAt"] is not None and now - row["backAt"] <= LATE_S
            late = may or (up and not back and row["backAt"] is not None and (row["floor"] or 0) < row["backAt"])
            floor = row["floor"] if row["floor"] is not None else now - LOOKBACK_S      # named when it had ended already: who was stopped before that counts
        if not up or back or late:
            why = self._look(row, facts, floor, sessions())
        else:
            why = None
        with self.lock:
            if back:
                row["backAt"] = now
            if up:
                for s, e in row["waiting"].items():
                    if back or row["told"].get(s, -1) < (row["backAt"] or now):
                        row["tell"].setdefault(s, {**e, "n": 0})
                    else:                                                       # one told at this return knows
                        row["told"][s] = max(row["told"][s], e["t"])
                row["waiting"] = {}
                if not (back or may):
                    row["floor"], row["told"] = max([now] + list(row["told"].values())), {}
            else:
                for s, e in row["tell"].items():                                # it ended again before they could be told
                    row["waiting"].setdefault(s, {k: e[k] for k in ("t", "path", "on")})
                row["tell"] = {}
            row["up"], row["pid"] = up, pid
            if up != was:
                row["since"] = now
            owed = {s: dict(e) for s, e in row["tell"].items()}
            self._save()
        if up and not (back or may):
            self.read = {k: v for k, v in self.read.items() if k[0] != host}
        if was is True and not up:
            try:
                alert(host)
            except Exception as e:
                why = "its notice could not be given (%s: %s)" % (type(e).__name__, e)
        for sid, e in owed.items():
            try:
                taken = tell(sid, back_text(host, now - e["t"]))
            except Exception as x:
                taken, why = False, "a session could not be told (%s: %s)" % (type(x).__name__, x)
            with self.lock:
                if taken or e["n"] + 1 >= TELL_TRIES:
                    row["tell"].pop(sid, None)
                    row["told"][sid] = max(now, e["t"])
                elif sid in row["tell"]:
                    row["tell"][sid]["n"] = e["n"] + 1
                self._save()
            if not taken and e["n"] + 1 >= TELL_TRIES:
                sys.stderr.write("romp-kernel: login watch, %s: %s never took the word that it is back\n" % (host, sid[:8]))
        return why

    def _look(self, row, facts, since, paths):
        """Who has been refused since `since`: what each live transcript has gained. A session missing from `paths` keeps its wait: a list
        can lack a live one for a pass."""
        why = None
        for sid, (path, forked) in paths.items():
            key = (row["host"], sid)
            at, of, calls = self.read.get(key) or (None, None, {})
            if of != path:
                at, calls = None, {}
                with self.lock:
                    if (row["waiting"].get(sid) or {}).get("path") not in (None, path):
                        del row["waiting"][sid]             # cleared since: the conversation that was refused is over (one that only moved is found again)
            try:
                if at is None and os.path.getmtime(path) < since:
                    continue
                t, turn, end = read_on(path, at, max(since, forked), facts, calls)     # a fork's copied history was refused in its parent
            except OSError:
                continue                                    # not written yet, or gone: looked at again on the next pass
            except Exception as e:                          # a record nothing here expects: this stretch is passed over, the others are read
                why = "a transcript could not be read (%s: %s)" % (type(e).__name__, e)
                t, turn, end = None, None, os.path.getsize(path)
            self.read[key] = (end, path, calls)
            with self.lock:
                was = row["waiting"].get(sid)
                if t is not None and t > row["told"].get(sid, 0):
                    row["waiting"][sid] = {"t": t, "path": path, "on": not (turn and turn > t)}
                elif was and turn and turn > was["t"]:
                    row["waiting"][sid] = {**was, "path": path, "on": False}
        return why

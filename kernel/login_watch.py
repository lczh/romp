"""Logins that only a person can renew, and the sessions stopped for want of one (the user 2027-01-01).

A cluster that asks for a second factor is reached through one ssh connection the user opened by hand (ControlMaster): every
session's `ssh <host>` rides it, and when it ends each of them fails until the user logs in again. Nothing said so: the sessions
read "Ready", and after logging in the user had to write "reconnected" into each.

`romp watch-login <host>` names such a host. Every pass asks ssh on this machine whether the shared connection stands
(`ssh -O check`: a local socket, no traffic, never a login or a second-factor prompt). When it ends the user hears it once; the
sessions whose own tool output shows the host refusing them since are WAITING (`waits`, the tab's word); when it is back each of
them gets one message. Who waits is read from what ssh printed, never guessed from what a session says.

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
TELL_S = 3600                     # how long a message that is not accepted is tried again
REFUSED = re.compile(r"Permission denied \(|Control socket connect\(|Connection (?:closed|reset|refused|timed out)|Operation timed out|"
                     r"Could not resolve hostname|No route to host|Network is unreachable|Host is down|not responding", re.I)


def ssh_facts(host, run=subprocess.run):
    """What ssh makes of `host`: {"host", "hostname", "controlpath"}, or a word for why it cannot be watched."""
    if not HOST_RE.match(str(host or "")):
        return "not an ssh host name"
    try:
        r = run(["ssh", "-G", host], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=PROBE_S)
    except Exception as e:
        return "ssh could not be asked (%s)" % type(e).__name__
    if r.returncode != 0:
        return "ssh does not know it: %s" % ((r.stderr or "").strip().split("\n")[-1][:160] or "exit %s" % r.returncode)
    got = dict(line.split(" ", 1) for line in r.stdout.splitlines() if " " in line)
    path = got.get("controlpath") or "none"
    if path == "none":
        return "its connection is not shared: its entry in ~/.ssh/config needs ControlMaster and ControlPath"
    return {"host": host, "hostname": got.get("hostname") or host, "controlpath": path}


def probe(host, run=subprocess.run):
    """Does the shared connection of `host` stand? ("up", its process id), ("down", None), or ("unknown", why): only ssh saying that
    nothing answers on its socket is down."""
    try:
        r = run(["ssh", "-O", "check", host], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=PROBE_S)
    except Exception as e:
        return "unknown", type(e).__name__
    out = (r.stderr or "") + (r.stdout or "")
    if r.returncode == 0:
        m = re.search(r"pid=(\d+)", out)
        return "up", int(m.group(1)) if m else 0
    if "Control socket connect(" in out:
        return "down", None
    return "unknown", out.strip().split("\n")[-1][:160] or "exit %s" % r.returncode


def refused(text, facts):
    """Does a tool's output show ssh failing to reach this host? One line has to hold both the host (as ssh names it, as the user
    does, or its socket) and one of ssh's own words for it."""
    names = (facts["hostname"], facts["host"], facts["controlpath"][:100])     # ssh prints no more of a socket's path
    return any(REFUSED.search(line) and any(n in line for n in names) for line in text.split("\n"))


def _strings(v):
    if isinstance(v, str):
        yield v
    elif isinstance(v, list):
        for x in v:
            yield from _strings(x)
    elif isinstance(v, dict):
        for k in ("text", "content", "output", "stdout", "stderr", "aggregated_output"):
            if k in v:
                yield from _strings(v[k])


def outputs(rec):
    """The tool output a transcript's record carries, of either kind of session: a Claude tool_result block, a Codex *_output item."""
    if rec.get("type") == "user":
        c = (rec.get("message") or {}).get("content")
        for b in c if isinstance(c, list) else ():
            if isinstance(b, dict) and b.get("type") == "tool_result":
                yield from _strings(b.get("content"))
    elif rec.get("type") == "response_item":
        p = rec.get("payload")
        if isinstance(p, dict) and str(p.get("type") or "").endswith("_output"):
            yield from _strings(p.get("output"))


def _stamp(rec):
    try:
        return datetime.datetime.fromisoformat(str(rec.get("timestamp")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def failed_at(path, at, since, facts):
    """(The newest time since `since` a tool of this transcript was refused by the host, or None; where to read on from.) `at` is where
    the last read ended, None for a first one. Only whole lines are read; the last one may still be being written."""
    size = os.path.getsize(path)
    start = at if at is not None and at <= size else max(0, size - READ_MAX)
    whole = start == at or start == 0
    if size - start > READ_MAX:
        start, whole = size - READ_MAX, False
    with open(path, "rb") as f:
        f.seek(start)
        raw = f.read(size - start)
    end = raw.rfind(b"\n") + 1
    lines = raw[:end].split(b"\n")
    if not whole:
        lines = lines[1:]                                   # it began inside a line
    marks = [m.encode() for m in (facts["hostname"], facts["host"], facts["controlpath"][:100])]
    last = None
    for line in lines:
        if not any(m in line for m in marks):
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        t = _stamp(rec) if isinstance(rec, dict) else None
        if t is not None and t >= since and any(refused(x, facts) for x in outputs(rec)):
            last = max(last or 0, t)
    return last, start + end


def ago(s):
    s = max(0, int(s))
    return "%d h %02d min" % (s // 3600, s % 3600 // 60) if s >= 3600 else "%d min" % (s // 60) if s >= 60 else "a moment"


def back_text(host, since):
    """What a waiting session is told."""
    return ("[romp] The login to %s is back: the user has logged in again. Your command there failed %s ago because the login had ended; "
            "carry on with what needed it. romp sends this to every session it saw fail, so nobody has to ask about it." % (host, ago(since)))


class LoginWatch:
    """The hosts watched, one row each: {"host", "up" (None before the first answer), "since" (of that answer), "lastUp", "pid",
    "waiting": {sid: when it last failed}, "tell": {sid: when it failed, owed a message}, "backAt"}."""

    KEYS = ("host", "up", "since", "lastUp", "pid", "waiting", "tell", "backAt")

    def __init__(self, path, run=subprocess.run):
        self.path, self.run = path, run
        self.lock = threading.Lock()
        self.rows, self.facts, self.read, self.said = [], {}, {}, {}
        try:
            rows = json.loads(path.read_text())
        except FileNotFoundError:
            rows = []
        except (OSError, ValueError) as e:
            sys.stderr.write("romp-kernel: login-watch.json could not be read (%s): no login is watched until `romp watch-login <host>` names one\n" % e)
            rows = []
        for r in rows if isinstance(rows, list) else ():
            if isinstance(r, dict) and HOST_RE.match(str(r.get("host") or "")):
                self.rows.append({k: r.get(k) for k in self.KEYS} | {k: dict(r.get(k) or {}) for k in ("waiting", "tell")})

    def _save(self):
        """The lock is held."""
        try:
            tmp = self.path.with_name(self.path.name + ".tmp.%d" % os.getpid())
            tmp.write_text(json.dumps(self.rows))
            os.replace(tmp, self.path)
        except OSError as e:
            sys.stderr.write("romp-kernel: login-watch.json could not be written (%s)\n" % e)

    def add(self, host):
        """Watch `host`: (its row, None), or (None, why not)."""
        host = str(host or "").strip()
        facts = ssh_facts(host, self.run)
        if isinstance(facts, str):
            return None, "%s: %s" % (host or "(no host)", facts)
        with self.lock:
            row = next((r for r in self.rows if r["host"] == host), None)
            if row is None:
                if len(self.rows) >= HOSTS_MAX:
                    return None, "%d logins are watched already: take one off first" % HOSTS_MAX
                row = dict.fromkeys(self.KEYS) | {"host": host, "waiting": {}, "tell": {}}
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

    def waits(self, sid):
        """The host whose login this session is waiting for, or None: a read of memory, for the tab's word."""
        for r in self.rows:
            if r["up"] is False and sid in r["waiting"]:
                return r["host"]
        return None

    def tick(self, now, sessions, tell, alert, changed):
        """One pass. `sessions()` is {sid: transcript path} of the live sessions, `tell(sid, text)` True once the message is taken,
        `alert(host)` the one notice that a login ended, `changed()` redraws. Each is called with no lock held."""
        for host in [r["host"] for r in self.rows]:
            try:
                self._host(host, now, sessions, tell, alert, changed)
            except Exception as e:
                self._say(host, "its pass failed (%s: %s)" % (type(e).__name__, e))

    def _say(self, host, why):
        """One line in the log per fault, not one per pass."""
        if self.said.get(host) != why:
            self.said[host] = why
            if why:
                sys.stderr.write("romp-kernel: login watch of %s: %s\n" % (host, why))

    def _host(self, host, now, sessions, tell, alert, changed):
        facts = self.facts.get(host)
        if facts is None:
            facts = ssh_facts(host, self.run)
            if isinstance(facts, str):
                return self._say(host, facts)
            self.facts[host] = facts
        word, pid = probe(host, self.run)
        if word == "unknown":
            return self._say(host, "its connection could not be checked (%s)" % pid)
        self._say(host, None)
        with self.lock:
            row = next((r for r in self.rows if r["host"] == host), None)
            if row is None:
                return
            was, drew = row["up"], set(row["waiting"]) if row["up"] is False else set()
            since = row["lastUp"] or row["since"] or now           # one never seen standing: from the first look at it
            renewed = word == "up" and was is True and row["pid"] not in (None, pid)   # it ended and came back between two passes
            fell = word == "down" and was is True
        if word == "down" or was is False or renewed:
            self._look(row, facts, since, sessions())
        with self.lock:
            if word == "up":
                if was is False or renewed:
                    row["tell"].update(row["waiting"])
                    row["backAt"] = now
                row["waiting"] = {}
                row["lastUp"], row["pid"] = now, pid
            else:
                row["waiting"] = {**row["tell"], **row["waiting"]}        # it ended again before they could be told
                row["tell"], row["pid"] = {}, None
            row["up"] = word == "up"
            if row["up"] != was:
                row["since"] = now
            owed = dict(row["tell"])
            shown = set() if row["up"] else set(row["waiting"])
            if row["up"] != was or drew != shown or owed or renewed:
                self._save()
        if row["up"]:
            self.read = {k: v for k, v in self.read.items() if k[0] != host}
        if row["up"] != was or drew != shown:
            changed()
        if fell:
            alert(host)
        for sid, t in owed.items():
            told = tell(sid, back_text(host, now - t))
            if told or now - (row["backAt"] or now) > TELL_S:
                if not told:
                    sys.stderr.write("romp-kernel: login watch of %s: %s could not be told that it is back\n" % (host, sid[:8]))
                with self.lock:
                    row["tell"].pop(sid, None)
                    self._save()

    def _look(self, row, facts, since, paths):
        """Who has been refused since the login was last seen standing: what each live transcript has gained."""
        found = {}
        for sid, path in paths.items():
            key = (row["host"], sid)
            at, of = self.read.get(key) or (None, None)
            try:
                if at is None and os.path.getmtime(path) < since:
                    continue
                t, end = failed_at(path, at if of == path else None, since, facts)
            except OSError:
                continue                                    # not written yet, or gone: looked at again on the next pass
            self.read[key] = (end, path)
            if t is not None:
                found[sid] = t
        with self.lock:
            row["waiting"].update(found)
            for sid in [s for s in row["waiting"] if paths and s not in paths]:
                del row["waiting"][sid]                     # its session was closed

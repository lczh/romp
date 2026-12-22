#!/usr/bin/env python3
"""The record store in a real kernel (rust/SPIKE.md, step M1): two lab kernels over identical synthetic worlds, one with
STATE/record-store off and one `lazy`, side by side. Each is booted, driven, stopped as the manager stops it, and booted again,
so the measured life starts from checkpoints as a live kernel's does; then a chat client looks at every session while records are
appended, and the two are compared: the memory each process holds, the CPU of the measured window, what the lazy one decoded
from the file in that window (a hot loop over old records would show here), and what they answered (/feed.json and every
session's chat frame, the clock's own fields aside).

    lab_records.py [--sessions 4] [--turns 9000] [--window 20] [--mode lazy]     about a minute; hermetic, no live state"""
import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests"), str(ROOT)]
import bench_boot_parse as bbp                                 # noqa: E402  (the synthetic world)
import test_fold_checkpoints_served as served                  # noqa: E402  (the chat client)


def compact(recs, at):
    """A manual-free compaction at record `at`: the boundary and its summary, as the CLI writes them, then the rest."""
    prev, nxt = recs[at - 1], recs[at]
    b = {"type": "system", "subtype": "compact_boundary", "uuid": "cb%06d" % at, "parentUuid": None,
         "logicalParentUuid": prev["uuid"], "timestamp": nxt["timestamp"], "content": "Conversation compacted",
         "compactMetadata": {"trigger": "auto", "preTokens": 100000}}
    s = {"type": "user", "uuid": "cs%06d" % at, "parentUuid": b["uuid"], "timestamp": nxt["timestamp"], "isCompactSummary": True,
         "isVisibleInTranscriptOnly": True, "message": {"role": "user", "content": "This session is being continued. Summary: fixtures."}}
    return recs[:at] + [b, s, dict(nxt, parentUuid=s["uuid"])] + recs[at + 1:]


def own_ids(recs, seed):
    """The world's builder gives every session the same uuids; a kernel keys memos on them, as real ones are unique."""
    for r in recs:
        for k in ("uuid", "parentUuid", "logicalParentUuid"):
            if r.get(k):
                r[k] = "s%d-%s" % (seed, r[k])
    return recs


class Lab:
    def __init__(self, base, mode, a, t0):
        self.second = base.endswith("/b")
        self.lab, self.mode, self.a = os.path.join(base, mode or "off"), mode, a
        os.makedirs(self.lab)
        real, served_t = bbp.synthetic_transcript, t0
        bbp.synthetic_transcript = lambda t, turns, seed: own_ids(compact(real(served_t, turns, seed), 2 * int(turns * .9)), seed)
        try:
            self.mod, self.state, self.claude, self.bytes = bbp.build_world(self.lab, a.sessions, a.turns)
        finally:
            bbp.synthetic_transcript = real
        Path(self.state, "record-store").write_text(mode)
        self.leaves = sorted(Path(self.claude).rglob("*.jsonl"))
        self.sids = [p.stem for p in self.leaves]
        self.last = {p: json.loads(p.read_bytes().splitlines()[-1]) for p in self.leaves}
        self.dist = os.path.join(self.lab, "dist"); os.makedirs(self.dist)
        self.out, self.n = {}, 0

    def boot(self):
        self.port = bbp._free_port()
        env = self.mod.kernel_env(self.lab, self.claude, self.dist, self.port, "tok", ROMP_HOST_NAME="TESTHOST",
                                  **({"ROMP_EXT_LIB": os.environ["ROMP_EXT_LIB"]} if "ROMP_EXT_LIB" in os.environ else {}))
        env.pop("ROMP_RECORD_STORE", None)                      # the file is the switch, as on a real machine
        self.log = os.path.join(self.lab, "kernel.log")
        self.k = subprocess.Popen([sys.executable, str(ROOT / "bin" / "romp-kernel")], stdout=open(self.log, "a"),
                                  stderr=subprocess.STDOUT, env=env)
        for _ in range(200):
            try:
                return urllib.request.urlopen("http://127.0.0.1:%d/healthz" % self.port, timeout=1)
            except Exception:
                if self.k.poll() is not None:
                    raise RuntimeError("kernel died: " + Path(self.log).read_text()[-600:])
                time.sleep(0.1)
        raise RuntimeError("never served")

    def get(self, path):
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (self.port, path), headers={"X-Romp-Token": "tok"})
        return json.loads(urllib.request.urlopen(req, timeout=30).read().decode())

    def look(self, sid, wait=12):
        c = served.ChatClient(self.port, "tok", sid)
        try:
            c.send({"type": "ready"})
            for fr in c.frames(wait):
                if fr.get("type") == "session" and sid in (fr.get("id"), fr.get("sid")):
                    return fr
        finally:
            c.close()

    def append(self):
        """One user and one assistant record to one session: identical bytes in both worlds."""
        p = self.leaves[self.n % len(self.leaves)]
        prev, self.n = self.last[p], self.n + 1
        t = served_stamp(prev["timestamp"], 60)
        u = {"type": "user", "timestamp": t, "uuid": "nu%05d" % self.n, "parentUuid": prev["uuid"], "promptSource": "typed",
             "message": {"role": "user", "content": "please check the widget %d" % self.n}}
        r = {"type": "assistant", "timestamp": served_stamp(t, 20), "uuid": "na%05d" % self.n, "parentUuid": u["uuid"],
             "message": {"role": "assistant", "content": [{"type": "text", "text": "checked %d " % self.n + "green " * 400}],
                         "stop_reason": "end_turn"}}
        with open(p, "a") as f:
            f.write(json.dumps(u) + "\n" + json.dumps(r) + "\n")
        self.last[p] = r

    def stop(self):
        self.k.send_signal(signal.SIGTERM)
        try:
            self.k.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self.k.kill()

    def cpu(self):
        t = subprocess.run(["ps", "-o", "time=", "-p", str(self.k.pid)], capture_output=True, text=True).stdout.strip()
        s = 0.0
        for part in re.split("[-:]", t):
            s = s * 60 + float(part)
        return s

    def memory(self):
        t = subprocess.run(["footprint", "-p", str(self.k.pid)], capture_output=True, text=True).stdout
        m = re.search(r"phys_footprint: (\d+) (KB|MB|GB)", t)
        return int(m[1]) * {"KB": 1e-3, "MB": 1, "GB": 1e3}[m[2]]

    def run(self):
        try:
            self.boot()
            for sid in self.sids:
                self.look(sid)
            time.sleep(3)
            self.stop()                                         # the first life: it writes the checkpoints
            docs = sorted(Path(self.state, "checkpoints").glob("*.asm.json"))
            if self.a.drop_doc and self.second and docs:        # the control for a restart from unequal checkpoints
                docs.pop().unlink()
            self.out["docs"] = len(docs)
            if self.a.whole:                                    # a fold with no document reads its leaf whole and the reader keeps it,
                for p in Path(self.state, "checkpoints").glob("*.json"):   # as the judges and the message summaries make a live kernel
                    if not p.name.endswith(".asm.json"):        #  do; the trees still restore from theirs
                        p.unlink()
            self.boot()
            for sid in self.sids:
                self.look(sid)
            time.sleep(2)
            before, c0, w0 = self.get("/perf")["recordCache"], self.cpu(), time.time()
            for i in range(int(self.a.window)):                 # a fixed count: the two worlds must end byte for byte alike
                self.append(); time.sleep(max(0, w0 + i + 1 - time.time()))
            o = self.out
            o["cpuPct"] = 100 * (self.cpu() - c0) / (time.time() - w0)
            time.sleep(1.5)
            perf = self.get("/perf")
            o["memMB"] = self.memory()
            o["cache"], o["before"] = perf["recordCache"], before
            o["resident"] = (perf.get("heap") or {}).get("recordCacheResident")
            same = lambda x: json.loads(json.dumps(strip(x)).replace(self.lab, "LAB").replace(self.lab.replace("/", "-").replace("_", "-"), "LAB"))
            o["feed"], o["chat"] = same(self.get("/feed.json")), {s: same(self.look(s)) for s in self.sids}
            o["asm"] = perf.get("asmCheckpoint")
            o["appended"] = self.n
            o["cycles"] = perf["pusher"]["cycles"]
            log = Path(self.log).read_text()
            o["tracebacks"] = log.count("Traceback")
            o["said"] = [ln for ln in log.splitlines() if "record-store" in ln]
        except Exception as e:
            self.out["error"] = repr(e)
        finally:
            if self.k.poll() is None:
                self.stop()


def served_stamp(iso, add):
    from datetime import datetime
    return bbp.iso(datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp() + add)


CLOCK = re.compile(r"^(now|wm|t0?|at|since|mt|mtime|seq|rev|ver|v|uptime.*|.*Ms|.*Stamp|pid|port|gen|epoch|bootId|sig|etag|.*[aA]t)$")


def strip(o):
    """`o` without the fields that hold the wall clock or a process's own counters."""
    if isinstance(o, dict):
        return {k: strip(v) for k, v in o.items() if not CLOCK.match(k)}
    return [strip(x) for x in o] if isinstance(o, list) else o


def diffs(a, b, at=""):
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b)):
            yield from diffs(a.get(k), b.get(k), at + "." + k)
    elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        for i, (x, y) in enumerate(zip(a, b)):
            yield from diffs(x, y, "%s[%d]" % (at, i))
    elif a != b:
        yield "%s: %.80r != %.80r" % (at, a, b)


def by_id(frame):
    """{id: event} of a chat frame's events: two kernels may open one chat at different places (a tree parsed whole, or
    restored from its document), and what must agree then is every message both of them show."""
    return {str(e.get("uuid") or e.get("id") or e.get("key") or i): e for i, e in enumerate((frame or {}).get("events") or [])}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sessions", type=int, default=4)
    ap.add_argument("--turns", type=int, default=9000)
    ap.add_argument("--window", type=float, default=20)
    ap.add_argument("--mode", default="lazy", help="the second kernel's switch; '' runs off against off, the comparison's control")
    ap.add_argument("--whole", action="store_true")
    ap.add_argument("--drop-doc", action="store_true", help="remove one tree document from the second world before its restart")
    a = ap.parse_args()
    base = tempfile.mkdtemp(prefix="romp-lab-records-", dir="/tmp")
    try:
        t0 = int(time.time()) - 90 * a.turns
        labs = [Lab(os.path.join(base, w), m, a, t0) for w, m in (("a", ""), ("b", a.mode))]
        ts = [threading.Thread(target=x.run) for x in labs]
        [t.start() for t in ts]; [t.join() for t in ts]
        off, lazy = (x.out for x in labs)
        print("%d sessions, %.1f MB of transcript each world, %.0f s window" % (a.sessions, labs[0].bytes / 1e6, a.window))
        for name, o in (("off", off), (a.mode, lazy)):
            if "error" in o:
                print(name, "ERROR", o["error"]); continue
            c = o["cache"]
            print("%-12s memory %6.0f MB   cpu %5.1f%%   appended %d   cycles %d   tracebacks %d   cache: %d entries, %.1f MB of file"
                  % (name, o["memMB"], o["cpuPct"], o["appended"], o["cycles"], o["tracebacks"], c["entries"], c["bytes"] / 1e6))
            print("   trees: %d documents at the restart;" % o["docs"], {k: v for k, v in (o["asm"] or {}).items() if v and k in ("written", "restored", "fallbacks", "skipped", "refresh")})
            print("   whole reads:", {k: v["count"] for k, v in c["wholeReads"].items() if v["bytes"] > 5e6}, "resident:", json.dumps(o["resident"])[:300])
            if c.get("lazy"):
                print("   lazy over the life:", c["lazy"])
                print("   lazy in the window:", {k: round(v - o["before"]["lazy"][k], 1) for k, v in c["lazy"].items() if isinstance(v, (int, float)) and v != o["before"]["lazy"][k]})
            [print("  ", s) for s in o["said"][:3]]
        if "error" in off or "error" in lazy:
            return 1
        d = list(diffs(off["feed"], lazy["feed"], "feed"))
        for sid in labs[0].sids:
            x, y = by_id(off["chat"][sid]), by_id(lazy["chat"][sid])
            both = [k for k in x if k in y]
            print("   chat %s: %d and %d messages, %d shown by both, newest shown by both: %s"
                  % (sid[:8], len(x), len(y), len(both), bool(x) and list(x)[-1] == list(y)[-1]))
            d += [e for k in both for e in diffs(x[k], y[k], "chat.%s.%s" % (sid[:8], k))]
            if not both:
                d.append("chat.%s: the two windows share no message" % sid[:8])
        n = len(json.dumps(off["chat"])) + len(json.dumps(off["feed"]))
        print("answers: %d differences over %d bytes of feed and chat" % (len(d), n))
        [print("  ", x) for x in d[:12]]
        return 1 if d else 0
    finally:
        shutil.rmtree(base, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())

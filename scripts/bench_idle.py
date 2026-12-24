#!/usr/bin/env python3
"""What a kernel's loops cost when nothing changes: a hermetic lab kernel (its judges left out) over a synthetic board of idle
sessions, a dashboard's sockets open (chat, feed, timeline), left alone. Prints its CPU as a share of one core, the milliseconds a pusher cycle and a jobs
pass take from /perf, and the largest stages. `--profile` samples the two loops' stacks every
millisecond from inside the process and prints the functions by their own and their whole share, as milliseconds a run.

    bench_idle.py [--sessions 11] [--turns 120] [--window 20] [--profile] [--json OUT]

Nothing live is read or written; the lab lives in a temp directory, removed after."""
import argparse
import base64
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "tests"), str(ROOT)]
import bench_boot_parse as bbp                                 # noqa: E402  (the synthetic world)

WRAP = r"""
import collections, importlib.machinery, importlib.util, json, os, signal, sys, threading, time
path = sys.argv[1]
loader = importlib.machinery.SourceFileLoader("romp_kernel_bench", path)
km = importlib.util.module_from_spec(importlib.util.spec_from_loader("romp_kernel_bench", loader))
sys.modules["romp_kernel_bench"] = km
loader.exec_module(km)
km._producer = lambda *a, **k: None    # no judges: here their model calls can only fail, and the retries would be what is timed
on, inside, runs = threading.Event(), {}, collections.Counter()
own, whole, seen = collections.Counter(), collections.Counter(), collections.Counter()
def wrap(name):
    body = getattr(km, name)
    def run(*a, **k):
        runs[name] += on.is_set()
        inside[threading.get_ident()] = name
        try:
            return body(*a, **k)
        finally:
            inside.pop(threading.get_ident(), None)
    setattr(km, name, run)
for n in ("_pusher_cycle", "_jobs_cycle"):
    wrap(n)
def sample():
    # a short switch interval: the sampler gets the interpreter soon after it asks, wherever the loop is, not only at its file calls
    sys.setswitchinterval(0.0002)
    while True:
        on.wait()
        time.sleep(0.001)
        fr = sys._current_frames()
        for tid, name in list(inside.items()):
            f, chain = fr.get(tid), []
            while f is not None:
                c = f.f_code
                chain.append("%s:%d %s" % (os.path.basename(c.co_filename), c.co_firstlineno, c.co_name))
                f = f.f_back
            if chain:
                seen[name] += 1
                own[(name, chain[0])] += 1
                for c in set(chain):
                    whole[(name, c)] += 1
def flip(*_):
    if not on.is_set():
        return on.set()
    on.clear()
    out = [[[k[0], k[1], v] for k, v in t.items()] for t in (own, whole)]
    with open(os.environ["BENCH_PROF"] + ".tmp", "w") as f:
        json.dump({"runs": runs, "seen": seen, "own": out[0], "whole": out[1]}, f)
    os.replace(os.environ["BENCH_PROF"] + ".tmp", os.environ["BENCH_PROF"])
signal.signal(signal.SIGUSR2, flip)
threading.Thread(target=sample, daemon=True).start()
km.main()
"""


def drain(port, app, active):
    """A pane's socket, read and thrown away: the kernel builds for a page that is looking."""
    s = socket.create_connection(("127.0.0.1", port), timeout=20)
    s.sendall(("GET /ws?app=%s&wid=bench&active=%s HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\nX-Romp-Token: tok\r\n\r\n"
               % (app, active, port, base64.b64encode(os.urandom(16)).decode())).encode())
    msg = b'{"type":"ready"}'
    s.sendall(bytes([0x81, 0x80 | len(msg)]) + b"\0\0\0\0" + msg)
    s.settimeout(None)

    buf = bytearray()

    def need(n):
        while len(buf) < n:
            d = s.recv(1 << 16)
            if not d:
                raise OSError("closed")
            buf.extend(d)

    def read():
        try:
            while b"\r\n\r\n" not in buf:
                need(len(buf) + 1)
            del buf[:buf.index(b"\r\n\r\n") + 4]
            while True:
                need(2)
                op, n, at = buf[0] & 15, buf[1] & 127, 2
                if n > 125:
                    w = 2 if n == 126 else 8
                    need(2 + w); n, at = int.from_bytes(buf[2:2 + w], "big"), 2 + w
                need(at + n)
                body = bytes(buf[at:at + n]); del buf[:at + n]
                if op == 9:                                    # a ping: the kernel drops a page that does not answer
                    s.sendall(bytes([0x8a, 0x80 | len(body)]) + b"\0\0\0\0" + body)
        except OSError:
            s.close()
    threading.Thread(target=read, daemon=True).start()
    return s


def cpu(pid):
    t = subprocess.run(["ps", "-o", "time=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    s = 0.0
    for part in re.split("[-:]", t):
        s = s * 60 + float(part)
    return s


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sessions", type=int, default=11); ap.add_argument("--turns", type=int, default=120)
    ap.add_argument("--window", type=float, default=20); ap.add_argument("--warm", type=int, default=45, help="how many two-second looks to wait for the boot to settle")
    ap.add_argument("--pace", help="write this into STATE/quiet-pace"); ap.add_argument("--who", action="store_true", help="name the busy threads")
    ap.add_argument("--work", type=float, default=0, metavar="S", help="one session's transcript grows by a record every S seconds")
    ap.add_argument("--root", default=str(ROOT), help="another checkout's kernel, to compare")
    ap.add_argument("--profile", action="store_true"); ap.add_argument("--json")
    a = ap.parse_args()
    lab = tempfile.mkdtemp(prefix="romp-idle-")
    k = None
    try:
        mod, state, claude, _ = bbp.build_world(lab, a.sessions, a.turns)
        dist = os.path.join(lab, "dist"); os.makedirs(dist)
        for i in range(80):                                    # a used machine's state root holds about a hundred entries
            Path(state, "pad-%02d.json" % i).write_text("{}")
        if a.pace:
            Path(state, "quiet-pace").write_text(a.pace)
        port = bbp._free_port()
        env = mod.kernel_env(lab, claude, dist, port, "tok", ROMP_HOST_NAME="TESTHOST", BENCH_PROF=os.path.join(lab, "prof"))
        cmd = [sys.executable, "-c", WRAP, str(Path(a.root) / "bin" / "romp-kernel")]
        log = os.path.join(lab, "kernel.log")
        k = subprocess.Popen(cmd, stdout=open(log, "w"), stderr=subprocess.STDOUT, env=env)
        for _ in range(300):
            try:
                urllib.request.urlopen("http://127.0.0.1:%d/healthz" % port, timeout=1); break
            except Exception:                                  # noqa: BLE001 - not up yet
                if k.poll() is not None:
                    raise SystemExit("the kernel died: " + Path(log).read_text()[-800:])
                time.sleep(0.1)
        sid = sorted(p.name for p in Path(state, "names").iterdir())[0]
        socks = [drain(port, app, sid) for app in ("chat", "feed", "timeline", "shell")]
        prev, steady = cpu(k.pid), 0                           # the boot's parses and first builds: wait them out
        for i in range(int(a.warm)):
            time.sleep(2)
            cur = cpu(k.pid)
            steady = steady + 1 if cur - prev < 0.8 else 0
            prev = cur
            if steady >= 3:
                break
        print("settled after %d s%s" % (2 * (i + 1), "" if steady >= 3 else " (NOT settled)"), file=sys.stderr)
        if a.work:
            leaf = sorted(Path(claude).rglob("*.jsonl"))[1]    # not the watched tab: another session at work
            last = json.loads(leaf.read_bytes().splitlines()[-1])

            def work():
                nonlocal last
                for i in range(10 ** 6):
                    time.sleep(a.work)
                    last = {"type": "assistant", "uuid": "w%06d" % i, "parentUuid": last["uuid"], "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                            "message": {"role": "assistant", "content": [{"type": "text", "text": "step %d " % i + "word " * 60}], "stop_reason": "tool_use"}}
                    try:
                        with open(leaf, "a") as f:
                            f.write(json.dumps(last) + "\n")
                    except OSError:
                        return
            threading.Thread(target=work, daemon=True).start()
            time.sleep(4)
        perf = lambda: bbp._get(port, "tok", "/perf", timeout=20)          # noqa: E731
        if a.profile:
            k.send_signal(signal.SIGUSR2)
        p0, c0, t0 = perf(), cpu(k.pid), time.time()
        if a.who:
            busy = {}
            while time.time() - t0 < a.window:
                d = bbp._get(port, "tok", "/perf?stacks=1", timeout=20)
                for n, v in d.get("stacks", d).items():
                    fr = v.get("frames") or ["?"]
                    if not any(w in fr[-1] for w in ("wait", "select", "accept", "recv", "poll", "_thread_stacks", "read", "acquire", "sleep")):
                        key = n.split(" ", 1)[-1] + " | " + " < ".join(x.split(" (")[0] for x in fr[-1:-5:-1])
                        busy[key] = busy.get(key, 0) + 1
                time.sleep(0.02)
            for key, n in sorted(busy.items(), key=lambda x: -x[1])[:16]:
                print(n, key)
        time.sleep(max(0, a.window - (time.time() - t0)))
        c1, t1, p1 = cpu(k.pid), time.time(), perf()
        cyc, pas = p1["pusher"]["cycles"] - p0["pusher"]["cycles"], p1["jobs"]["passes"] - p0["jobs"]["passes"]
        ms = lambda x, y: p1[x][y] - p0[x][y]                              # noqa: E731
        st = {s: v - p0["stages_ms"].get(s, 0) for s, v in p1["stages_ms"].items() if isinstance(v, (int, float))}
        out = {"cpuPct": round((c1 - c0) / (t1 - t0) * 100, 2), "cycles": cyc, "passes": pas,
               "cycleCpuMs": round(ms("pusher", "cycle_cpu_ms_sum") / max(1, cyc), 2), "passCpuMs": round(ms("jobs", "pass_cpu_ms_sum") / max(1, pas), 2),
               "idleCycles": ms("pusher", "idle_cycles"), "pusherPct": round(ms("pusher", "cycle_cpu_ms_sum") / (t1 - t0) / 10, 2),
               "late": {k: (p1["memos"].get("quietPace") or {}).get(k) for k in ("late", "tabLate", "tabStood")}, "stood": (p1["memos"].get("quietPace") or {}).get("stood", 0) - (p0["memos"].get("quietPace") or {}).get("stood", 0), "socketsOpen": sum(s.fileno() >= 0 for s in socks),
               "stagesMs": {s: round(v / max(1, pas if s.startswith("jobs.") else cyc), 2) for s, v in sorted(st.items(), key=lambda x: -x[1])[:16]}}
        print(json.dumps(out, indent=None if a.json else 1))
        if a.json:
            Path(a.json).write_text(json.dumps(out))
        if a.profile:
            k.send_signal(signal.SIGUSR2)
            for _ in range(100):
                if os.path.exists(env["BENCH_PROF"]):
                    break
                time.sleep(0.1)
            d = json.loads(Path(env["BENCH_PROF"]).read_text())
            wall = {"_pusher_cycle": ms("pusher", "cycle_ms_sum") / max(1, cyc), "_jobs_cycle": ms("jobs", "pass_ms_sum") / max(1, pas)}
            for loop, total in d["seen"].items():
                print("\n== %s: %d runs, %d samples, %.1f ms a run" % (loop, d["runs"].get(loop, 0), total, wall[loop]))
                for title in ("own", "whole"):
                    print("-- " + title)
                    for _, fn, v in sorted((r for r in d[title] if r[0] == loop), key=lambda r: -r[2])[:40]:
                        print("%7.2f ms %5.1f%%  %s" % (v / total * wall[loop], v / total * 100, fn))
    finally:
        if k is not None and k.poll() is None:
            k.send_signal(signal.SIGTERM)
            try:
                k.wait(timeout=20)
            except subprocess.TimeoutExpired:
                k.kill()
        shutil.rmtree(lab, ignore_errors=True)


if __name__ == "__main__":
    main()

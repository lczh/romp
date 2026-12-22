#!/usr/bin/env python3
"""What lazy transcript records cost and save (kernel/record_store.py; rust/SPIKE.md, step M1), over files given by path.

    measure_records.py FILE… [--rounds N] [--modes off,lazy-python,lazy]

Every (mode, round) is a fresh process, the modes interleaved, that does with a leaf what a kernel whose TREES CAME FROM THEIR
DOCUMENTS does: read it whole through the reader, run seven folds over it (a kernel's leaf folds), then sit. It does NOT parse
a session tree: a tree parsed whole keeps every record in its own maps, and there lazy records save nothing (rust/SPIKE.md,
M1). The collector runs at the kernel's thresholds with the start-up heap frozen. It reports the memory the process gained and
keeps, the CPU and wall time of the read and of the seven folds, the longest another thread waited for the interpreter lock (a
1 ms ticker's worst gap), and a digest of every record's whole content, one value across the modes or the run fails. The files
are in the page cache in every mode (each is read once before the clock), and the page cache is not counted as memory: a lazy
record costs a read of it, or of the disk when the system has let it go. Read-only; prints counts and sizes, never content or
paths."""
import argparse
import hashlib
import json
import os
import subprocess
import statistics
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def footprint():
    """Bytes of physical memory the process is charged for: phys_footprint on macOS (compressed pages counted), RSS on Linux."""
    if sys.platform == "darwin":
        import ctypes
        lib, buf = ctypes.CDLL(None), (ctypes.c_uint64 * 64)()
        if lib.proc_pid_rusage(os.getpid(), 4, ctypes.byref(buf)) != 0:      # RUSAGE_INFO_V4
            raise OSError("proc_pid_rusage")
        return buf[9]                    # 16 bytes of uuid, then user, system, 2 wakeups, pageins, wired, resident, footprint
    return int(open("/proc/self/statm").read().split()[1]) * os.sysconf("SC_PAGE_SIZE")


def child(files):
    import gc
    sys.path.insert(0, str(ROOT / "kernel"))
    import event_model as em
    if os.environ["ROMP_RECORD_STORE"] == "lazy" and em._rs.library() is None:
        sys.exit("no native library: scripts/build-rust-ext.sh")
    gap, stop = [0.0], threading.Event()

    def tick():
        last = time.perf_counter()
        while not stop.is_set():
            time.sleep(0.001)
            now = time.perf_counter()
            gap[0], last = max(gap[0], now - last), now
    sys.setswitchinterval(0.005)
    threading.Thread(target=tick, daemon=True).start()
    out = {"bytes": sum(os.path.getsize(f) for f in files), "records": 0}
    for f in files:                                       # into the page cache, for every mode alike
        with open(f, "rb") as fh:
            while fh.read(1 << 22):
                pass
    gc.collect(); gc.freeze(); gc.set_threshold(2000, 10, 100)
    m0 = footprint()

    def phase(name, fn):
        gap[0] = 0.0
        c, w = time.process_time(), time.perf_counter()
        fn()
        out[name] = {"cpu": time.process_time() - c, "wall": time.perf_counter() - w, "gap": gap[0]}
    phase("read", lambda: [em._read_jsonl_entry(f) for f in files])
    out["readMem"] = footprint() - m0
    step = lambda n, r: n + (r.get("type") == "user")
    phase("fold", lambda: [em.fold_records({}, f, int, step) for _ in range(7) for f in files])
    gc.collect()
    out["heldMem"] = footprint() - m0
    stop.set()
    dig = hashlib.sha256()                                # after the figures: it is the check, not the work

    def whole(n, r):
        dig.update(json.dumps(r, sort_keys=True).encode())
        return n + 1
    out["records"] = sum(em.fold_records({}, f, int, whole) for f in files)
    out["digest"] = dig.hexdigest()[:16]
    out["lazy"] = em._rs.held_stats(em._JSONL_CACHE.values())
    print(json.dumps(out))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="+")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--modes", default="off,lazy-python,lazy")
    ap.add_argument("--child", action="store_true")
    a = ap.parse_args()
    if a.child:
        return child(a.files)
    modes, runs = a.modes.split(","), {}
    for r in range(a.rounds):
        for m in (modes if r % 2 == 0 else modes[::-1]):
            env = dict(os.environ, ROMP_RECORD_STORE=m, PYTHONDONTWRITEBYTECODE="1")
            p = subprocess.run([sys.executable, __file__, "--child", *a.files], env=env, capture_output=True, text=True)
            if p.returncode:
                sys.exit("%s: %s" % (m, p.stderr[-800:]))
            runs.setdefault(m, []).append(json.loads(p.stdout.splitlines()[-1]))
    every = [x for v in runs.values() for x in v]
    same = len({(x["digest"], x["records"], x["bytes"]) for x in every}) == 1
    one = every[0]
    print("%d files, %.1f MB, %d records, %d rounds; every run stepped the same records: %s"
          % (len(a.files), one["bytes"] / 1e6, one["records"], a.rounds, same))
    med = lambda m, f: statistics.median(f(x) for x in runs[m])
    print("%-12s %9s %9s %9s | %8s %8s %8s | %8s %8s %8s" % ("mode", "after rd", "held MB", "per byte", "read cpu", "wall", "gap ms",
                                                              "7 folds", "wall", "gap ms"))
    for m in modes:
        print("%-12s %9.1f %9.1f %9.3f | %8.2f %8.2f %8.0f | %8.2f %8.2f %8.0f" % (
            m, med(m, lambda x: x["readMem"]) / 1e6, med(m, lambda x: x["heldMem"]) / 1e6, med(m, lambda x: x["heldMem"] / x["bytes"]),
            *(med(m, lambda x, p=p, k=k: x[p][k] * (1000 if k == "gap" else 1)) for p in ("read", "fold") for k in ("cpu", "wall", "gap"))))
    print("held MB, every run:", {m: [round(x["heldMem"] / 1e6, 1) for x in v] for m, v in runs.items()})
    sys.exit(0 if same else 1)


if __name__ == "__main__":
    main()

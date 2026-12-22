#!/usr/bin/env python3
"""The whole Python suite twice, plain and with every record lazy (tests/lazy_forced.py), one array task per shard (rust/SPIKE.md,
step M1). `run SHARD OF OUT` runs this shard's test files, each file in each mode in a process of its own; `diff OUT` compares:
a test whose outcome differs between the modes is the finding, whatever fails in both is this machine's (no node build, no
extra packages)."""
import collections
import concurrent.futures as cf
import json
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def one(f, mode, tmp):
    xml = os.path.join(tmp, "%s.%s.xml" % (f.stem, mode))
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
    env.pop("ROMP_RECORD_STORE", None)
    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--junitxml", xml]
    if mode == "lazy":
        cmd += ["-p", "tests.lazy_forced"]
    try:
        p = subprocess.run(cmd + [str(f.relative_to(ROOT))], cwd=ROOT, env=env, capture_output=True, text=True, timeout=400)
        tail = [ln for ln in p.stdout.splitlines() if ln.startswith("lazy records:")]
    except subprocess.TimeoutExpired:
        return {"file": f.name, "mode": mode, "tests": {"(file)": "timeout"}}
    out, why = {}, {}
    try:
        for c in ET.parse(xml).getroot().iter("testcase"):
            k = "%s::%s" % (c.get("classname"), c.get("name"))
            bad = [x for x in c if x.tag in ("failure", "error", "skipped")]
            out[k] = bad[0].tag if bad else "passed"
            if bad and bad[0].tag != "skipped":
                why[k] = (bad[0].get("message") or "")[:300]
    except (OSError, ET.ParseError):
        out["(file)"] = "no report, exit %d" % p.returncode
    return {"file": f.name, "mode": mode, "tests": out, "why": why, "lazy": tail}


def main():
    if sys.argv[1] == "run":
        shard, of, dest = int(sys.argv[2]), int(sys.argv[3]), Path(sys.argv[4])
        files = sorted(f for f in (ROOT / "tests").glob("test_*.py") if "browser" not in f.name)
        files.sort(key=lambda f: -f.stat().st_size)
        with tempfile.TemporaryDirectory() as tmp, cf.ThreadPoolExecutor(int(os.environ.get("SLURM_CPUS_PER_TASK", 2))) as ex:
            dest.mkdir(parents=True, exist_ok=True)
            have = {(r["file"], r["mode"]) for p in dest.glob("shard*.jsonl") for r in map(json.loads, p.read_text().splitlines())}
            jobs = [(f, m) for f in files[shard::of] for m in ("plain", "lazy") if (f.name, m) not in have]
            with open(dest / ("shard%d.jsonl" % shard), "a") as out:         # a row as it lands: a job cut short is run again for
                for r in cf.as_completed([ex.submit(one, f, m, tmp) for f, m in jobs]):   # the rest
                    out.write(json.dumps(r.result()) + "\n"); out.flush()
        print("shard %d: %d runs, %d were there" % (shard, len(jobs), 2 * len(files[shard::of]) - len(jobs)))
        return
    rows = [r for p in sorted(Path(sys.argv[2]).glob("shard*.jsonl")) for r in map(json.loads, p.read_text().splitlines())]
    by = collections.defaultdict(dict)
    for r in rows:
        by[r["file"]][r["mode"]] = r
    tot = {m: collections.Counter(v for r in rows if r["mode"] == m for v in r["tests"].values()) for m in ("plain", "lazy")}
    print("%d files; plain %s; lazy %s" % (len(by), dict(tot["plain"]), dict(tot["lazy"])))
    print("files without both modes: %s" % (sorted(f for f, ms in by.items() if len(ms) < 2) or "none"))
    for f, ms in sorted(by.items()):
        if len(ms) < 2:
            continue
        a, b = ms["plain"]["tests"], ms["lazy"]["tests"]
        for k in sorted(set(a) | set(b)):
            if a.get(k) != b.get(k):
                print("%s | %s | plain %s, lazy %s | %s" % (f, k.split(".")[-1], a.get(k), b.get(k), (ms["lazy"].get("why") or {}).get(k, "")[:200].replace("\n", " ")))


if __name__ == "__main__":
    main()

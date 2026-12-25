#!/usr/bin/env python3
"""One appended record's cost, Python's append fold against the Rust live tree (rust/SPIKE.md, M2.4): a transcript's last K lines
are appended to a copy one at a time and parsed after each, `parse_session` from its warm assembly entry here, whole and restored from its checkpoint document, `romp-spike live
--time` there. Prints numbers only. The Python side must be the interpreter romp runs.

    time_live.py BIN WORKDIR FILE… [--appends K]"""
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "kernel"))
import event_model as em  # noqa: E402


def python(src, work, k, restored=False):
    body = Path(src).read_bytes()
    ends = [i + 1 for i, b in enumerate(body) if b == 10]
    k = min(k, len(ends) // 2)
    work.write_bytes(body[:ends[-1 - k]])
    em._ASM_CACHE.clear(); em._JSONL_CACHE.clear()
    ck = Path(str(work) + ".ck")
    if restored:                                         # as after a restart: the entry comes from its document and holds the tail
        em.set_checkpoint_dir(lambda: ck)
        tree = em.parse_session(str(work), states=[], postal_log=[], sdk_human=True)
        why = []
        # with the tree, as the kernel writes it: without, the restored entry parses the whole tail anew at every append
        if not em.asm_checkpoint_write(str(work), work.stem, True, tree=tree, reason_out=why):
            em.set_checkpoint_dir(None)
            return {"no document": why}
        em._ASM_CACHE.clear(); em._JSONL_CACHE.clear()
    ms, modes = [], []
    for i in range(k + 1):
        if i:
            with open(work, "ab") as fh:
                fh.write(body[ends[-2 - k + i]:ends[-1 - k + i]])
        mode = []
        t0 = time.perf_counter()
        em.parse_session(str(work), states=[], postal_log=[], sdk_human=True, asm_mode_out=mode)
        ms.append((time.perf_counter() - t0) * 1000)
        modes += mode
    em.set_checkpoint_dir(None)
    shutil.rmtree(ck, ignore_errors=True)
    first, rest = ms[0], sorted(ms[1:])
    return {"first": round(first, 2), "median": round(rest[len(rest) // 2], 3), "p90": round(rest[len(rest) * 9 // 10], 3),
            "max": round(rest[-1], 3), "roads": {m: modes.count(m) for m in sorted(set(modes))}}


def main():
    args = sys.argv[1:]
    k = int(args.pop(args.index("--appends") + 1)) if "--appends" in args else 200
    args = [a for a in args if a != "--appends"]
    binary, work = args[0], Path(args[1])
    for i, f in enumerate(args[2:]):
        w = work / ("live-%d-%d.jsonl" % (os.getpid(), i))
        for _ in range(2):
            print("file %d python %s" % (i, json.dumps(python(f, w, k))))
            print("file %d restored %s" % (i, json.dumps(python(f, w, k, True))))
            print("file %d rust   %s" % (i, subprocess.run([binary, "live", "--time", f, str(w), "--appends", str(k)],
                                                          capture_output=True, text=True, check=True).stdout.strip()))
        w.unlink()


if __name__ == "__main__":
    main()

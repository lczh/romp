#!/usr/bin/env python3
"""The live shadow (kernel/rust_shadow.py, M2.5) over dump_world.py's synthetic worlds: the real kernel builds the feed with the shadow on,
romp-read parses the worlds' transcripts itself, and every session part must come back the same. A difference in any input is then
planted, to show the shadow would see it.

    check_shadow.py [--world small|large|both]     (needs rust/target/ext/romp-read: scripts/build-rust-ext.sh)"""
import atexit
import shutil
import argparse
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import dump_world as dw                                        # noqa: E402


@contextlib.contextmanager
def live_world(name, given):
    """dump_world.py's world, its kernel loaded over it with the clock frozen, as its dump() sets it up."""
    dw.clean_env(given)
    spec = dw.WORLDS[name]
    state, claude, sids, paths = dw.build_world(given, spec, dw.load_bcp())
    _b, _p, km, _rec = dw.load_romp(given, state, claude)
    km.rsh.subprocess = subprocess                             # the bench's tripwire refuses every spawn; the shadow's is what runs here
    live = dw.live_rows(sids)
    km._live_map = lambda: live
    km._live_scope.snapshot, km._live_scope.paths, km._live_scope.sessions, km._live_scope.names = live, {}, {}, km._names_snapshot()
    km._STARTED = float(dw.NOW)
    with mock.patch("time.time", return_value=float(dw.T_MINT)):
        dw.mint_stores(km, sids, paths)
    dw.pin_mtimes(given, sids, paths)
    with mock.patch("time.time", return_value=float(dw.NOW)):
        with km.jd._active_lock:
            km.jd._active["spike-run"] = {"fsid": sids[1], "kind": "planner", "t": dw.NOW - 20}
        km.jd._discover_cache.clear()
        for s in km._alive_sessions(dw.NOW, live):
            km._parse(s["path"], s["sid"], dw.NOW)
        km.build_feed(dw.NOW, live)
        yield km, sids, live


HANDED = False           # --handed: every input goes with the question, and each is compared (rust_shadow.Shadow.ask)


def real(state, claude):
    """A private COPY of a real state directory (the caller made it, without its credentials; tools/perf-bench.py's docstring says
    how), transcripts read where they are: every living session's part, once. Prints counts and places, never a text."""
    pb = dw.load_bcp().load_bench_tools()
    private = tempfile.mkdtemp(prefix="romp-shadow-private-")
    pb.prepare_env(state, claude, private)
    rec = pb.new_recorder()
    shadow = pb.StateShadow(state, os.path.join(private, "writes"), rec["refused_writes"])
    km, sbmod = pb.load_kernel(dw.REPO, shadow)
    km._sdk_backend = pb.make_backend(sbmod, state, False, True)
    km._sdk_backend.__dict__["login_ok"] = lambda *a, **k: True          # newer than the bench's stand-in
    km._codex_backend = False
    pb.install_guards(km, sbmod, shadow, rec, no_git=True)
    km.rsh.subprocess = subprocess
    live = km.Sessions.live()
    now = int(time.time())
    km._live_scope.snapshot, km._live_scope.paths, km._live_scope.sessions, km._live_scope.names = live, {}, {}, km._names_snapshot()
    alive = km._alive_sessions(now, live)
    for s in alive:
        km._parse(s["path"], s["sid"], now)
    Path(state, "rust-shadow").write_text("on")
    sh = km._rust_shadow(); sh.looked = -9.0; sh.ask = not HANDED
    for _ in range(2):                                         # twice: the second meets warm sessions on both sides
        dw.clear_build_memos(km)
        n0 = sh.n["answered"] + sh.n["lost"] + sh.n["dropped"]
        d0 = sh.n["derived"] - sh.n["skipped"] - sh.n["unsent"]
        km.build_feed(now, live)
        settle(sh, n0 + sh.n["derived"] - sh.n["skipped"] - sh.n["unsent"] - d0)
    print("%d sessions alive, modes %s" % (len(alive), {k: v for k, v in km.em.assembly_stats().items() if v and ":" not in k} if hasattr(km.em, "assembly_stats") else ""))
    print(json.dumps(sh.report(), indent=1))
    good = lanes(km, sh, now, live) & chats(km, sh, now, live, alive) & units(km, sh, now, alive) and (HANDED or served(km, sh, state, now, live))
    Path(state, "rust-shadow").unlink()
    return good and not (sh.n["entry diff"] or sh.n["entry refused"] or sh.n["tree refused"] or sh.n["tree diff"] or sh.n["lost"])


def chats(km, sh, now, live, alive):
    """Every living session's chat, whole and one page of it, its rows made by both."""
    was, km.rsh.ROWS_S, km.rsh.ROWS_MOST, km.rsh.ROWS_BYTES = (km.rsh.ROWS_S, km.rsh.ROWS_MOST, km.rsh.ROWS_BYTES), -1.0, 10 ** 9, 10 ** 12
    took = rows = 0
    for s in alive:
        km._chat_fold.pop(s["sid"], None)
        t = time.perf_counter(); m = km.build_session(s["sid"], now, live, floor=0); took += time.perf_counter() - t
        rows += len((m or {}).get("events") or ())
        n = len(km._parse(s["path"], s["sid"], now)["turns"])
        if n > 1:
            km.build_session(s["sid"], now, live, page=(n // 3, n // 3 + 5))
        end = time.monotonic() + 60
        while time.monotonic() < end and (sh.busy or not sh.q.empty()):
            time.sleep(0.02)
    km.rsh.ROWS_S, km.rsh.ROWS_MOST, km.rsh.ROWS_BYTES = was
    got = {k: v for k, v in sh.n.items() if k.startswith("rows")}
    print("chats: %s, %d rows; %.1f ms over there, Python's whole builds with the comparing %.1f ms" % (got, rows, sh.made_ms["rows"], took * 1e3))
    return bool(got) and set(got) <= {"rows same", "rows raced"}


def units(km, sh, now, alive):
    """Every living session cut into the judges' units, with its store and without, texts written and left: by both."""
    jd, was = km.jd, km.rsh.UNITS_S
    km.rsh.UNITS_S = -1.0
    took = n = 0
    for s in alive:
        tree = jd.parsed_session(s["sid"], [s["path"]], now)
        for store, lazy in ((jd.load_goals(s["sid"]), True), (jd.load_goals(s["sid"]), False), (None, False)):
            t = time.perf_counter(); n += len(jd.plan_units(tree, store, lazy_text=lazy)); took += time.perf_counter() - t
            end = time.monotonic() + 30
            while time.monotonic() < end and (sh.busy or not sh.q.empty()):
                time.sleep(0.01)
    km.rsh.UNITS_S = was
    got = {k: v for k, v in sh.n.items() if k.startswith("units")}
    print("judges' units: %s, %d units; %.1f ms over there, Python's with the comparing %.1f ms" % (got, n, sh.made_ms["units"], took * 1e3))
    return bool(got) and set(got) <= {"units same", "units raced"}


def lanes(km, sh, now, live):
    """Every living session's timeline lane, by both."""
    was, km.rsh.LANE_S = km.rsh.LANE_S, -1.0
    with km._LANES_LOCK:
        km._lanes_memo.clear()
    t = time.perf_counter(); km.build_timeline(now, live); took = time.perf_counter() - t
    settle(sh, sh.n["answered"] + 1, wait=0.1)
    end = time.monotonic() + 60
    while time.monotonic() < end and (sh.busy or not sh.q.empty()):
        time.sleep(0.02)
    km.rsh.LANE_S = was
    got = {k: v for k, v in sh.n.items() if k.startswith("lane")}
    print("timeline lanes: %s; %.1f ms over there, the build with the comparing %.1f ms" % (got, sh.made_ms["lane"], took * 1e3))
    return bool(got) and set(got) <= {"lane same", "lane raced"}


def served(km, sh, state, now, live):
    """The same board with its parts served (the word `serve`) and by Python, five times each in turn: the same strings, and how long
    each takes."""
    Path(state, "rust-shadow").write_text("serve"); sh.looked = -9.0
    km.rsh.CHECK = 10 ** 9
    dw.clear_build_memos(km); km.build_feed(now, live)          # its own process: this board makes the sessions known to it
    settle(sh, sh.n["derived"] - sh.n["skipped"] - sh.n["unsent"])
    kept, took, serve, offer = {}, {"served": [], "python": []}, sh.serve, sh.offer
    n0 = sh.n["served"]
    for i in range(10):
        who = ("served", "python")[i % 2]
        if who == "python":
            sh.serve = sh.offer = lambda *a: None
        else:
            sh.serve, sh.offer = serve, offer
        km._feed_memo.clear()
        t = time.perf_counter()
        km.build_feed(now, live)
        took[who].append(time.perf_counter() - t)
        kept.setdefault(who, {k: v[1] for k, v in km._feed_memo.items()})
    n, same = sh.n["served"] - n0, kept["served"] == kept["python"]
    print("served %d of %d parts, the same: %s; a whole board in ms: %s" % (n, 5 * len(kept["python"]), same, {k: round(sorted(v)[2] * 1e3, 1) for k, v in took.items()}))
    if n != 5 * len(kept["python"]):
        print("not served: %s, %s" % ({k: v for k, v in sh.n.items() if k.startswith("serve ")}, dict(sh.reasons)))
    return same and n == 5 * len(kept["python"])


def settle(sh, want, wait=60):
    t = time.monotonic()
    while time.monotonic() - t < wait and sh.n["answered"] + sh.n["lost"] + sh.n["dropped"] < want:
        time.sleep(0.02)
    return dict(sh.n)


def world(name):
    print("== %s" % name, flush=True)
    given = os.path.realpath(tempfile.mkdtemp(prefix="romp-shadow-"))
    atexit.register(shutil.rmtree, given, ignore_errors=True)
    with live_world(name, given) as (km, sids, live):
        (km.jd.STATE / "rust-shadow").write_text("on")
        sh = km._rust_shadow(); sh.ask = not HANDED; sh.looked = -9.0             # the setting is read at most once a second
        whole = sh.message

        def still(*args):                                      # the clock is the world's, the files' change times are today's: nothing moves here
            m = whole(*args)
            if isinstance(m, dict):
                m["own"].update(since=1e12, sinceNames=1e12)
            return m
        sh.message = still
        dw.clear_build_memos(km)
        km.build_feed(dw.NOW, live)
        got = settle(sh, sh.n["derived"] - sh.n["skipped"] - sh.n["unsent"])
        rep = sh.report()
        print(json.dumps(rep))
        bad = [k for k in got if k.endswith(("diff", "refused", "raced")) or k in ("lost", "unsent", "dropped")]
        ok = not bad and got.get("entry same", 0) == got.get("derived", 0) - got.get("skipped", 0) and got.get("entry same", 0) >= len(sids)
        real = km._session_awaiting                            # a planted difference: the port is told one thing, Python another
        n0 = sh.n["entry diff"]
        km._feed_memo.clear()
        orig = sh.message

        def lie(rec, s, ctx, entry):
            m = orig(rec, s, ctx, entry)
            if isinstance(m, dict) and m["want"]:
                m["case"]["snapshot"]["alive"][0]["name"] = "renamed"
            return m
        sh.message = lie
        before = sh.n["answered"]
        km.build_feed(dw.NOW, live)
        settle(sh, before + len(sids))
        caught = sh.n["entry diff"] - n0
        print("planted a renamed session: %d of %d parts differ" % (caught, len(sids)))
        assert real is km._session_awaiting
        (km.jd.STATE / "rust-shadow").write_text("off"); sh.looked = -9.0
        sh.enabled()
        return ok and caught > 0


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--world", default="both")
    ap.add_argument("--state", metavar="COPY", help="a private copy of a real state directory instead of a world")
    ap.add_argument("--handed", action="store_true", help="hand every input over and compare each")
    ap.add_argument("--claude-dir", default=os.path.expanduser("~/.claude")); a = ap.parse_args()
    global HANDED
    HANDED = a.handed
    if a.state:
        ok = real(os.path.realpath(a.state), a.claude_dir)
        print("check_shadow: %s" % ("OK" if ok else "FAILED"))
        sys.exit(0 if ok else 1)
    ok = [world(w) for w in (("small", "large") if a.world == "both" else (a.world,))]
    print("check_shadow: %s" % ("OK" if all(ok) else "FAILED"))
    sys.exit(0 if all(ok) else 1)


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Who holds the kernel's memory, counted object by object: GET /perf/holders (`romp perf holders`).

/perf's `heap` block estimates what a few named caches weigh; on 2026-12-26 those estimates named about 1 GB of a kernel holding
1.7 GB, and one of them (records a restored session no longer holds) was half a gigabyte too high. Only a walk of the objects
says where the rest is, and a walk of ten million objects under the interpreter lock would stop the kernel for ten seconds and
more. So the walk runs in a FORK of the process: the copy has the whole heap as it stood, the kernel goes on, and pays the fork
itself (the memory map's copy) and a page copy for each page it writes while the count runs.

The copy only READS. It closes its duplicates of every file and socket first, so a connection the kernel closes is closed; it
never collects (a collection runs finalizers, and an object's finalizer may remove a file or end a process that is the
kernel's), takes no lock (a lock another thread held at the fork stays held in the copy for good), and leaves by os._exit. Its
answer is names of module globals, classes and functions, dictionary keys, counts and sizes. Never a value.

What it counts, each object once and at the first holder that reaches it, in this order:
  - `globals`: the kernel modules' globals, by name;
  - `code`: what their classes hold as attributes and their functions as defaults and closures;
  - `elsewhere`: the rest of what the collector tracks, and what that holds. The copy has one thread, so what only another
    thread's running frames held is here or gone. Of it, `garbage` is what nothing outside `elsewhere` itself refers to: cycles
    no collection has reached yet (gc_freeze.py says why there can be many).
`alone` beside one of the largest globals is what would go with it: the bytes nothing else named here holds.
"""
import gc
import json
import os
import select
import signal
import sys
import threading
import time
import types
import warnings

LIMIT_S = 150                 # the copy is killed past this: a heap several times the one measured (11 million objects, about a minute)
TOP = 30                      # the holders named, the rest summed
ALONE = 5                     # the largest globals that get an `alone`, each a walk of everything else
SHAPE_LEAST = 1000            # dictionaries of one shape before its keys are named
SHAPE_EVERY = 8               # one dictionary in so many gives its keys to `shapes`
_CODE = (types.ModuleType, type, types.FunctionType, types.BuiltinFunctionType, types.CodeType, types.FrameType,
         types.GetSetDescriptorType, types.MemberDescriptorType, types.WrapperDescriptorType, types.MethodDescriptorType,
         types.ClassMethodDescriptorType, property, staticmethod, classmethod)       # the walk stops here: these are `code`'s
_IS_CODE = {}                 # type -> whether its instances are the walk's stops (issubclass once a type, not once an object)
_LEAF = frozenset((str, int, float, bytes, bool, type(None), complex, bytearray))
_ONE = threading.Lock()       # one count at a time
warnings.filterwarnings("ignore", message=r".*multi-threaded, use of fork\(\) may lead to deadlocks.*", category=DeprecationWarning)


def _stops(o):
    t = type(o)
    v = _IS_CODE.get(t)
    if v is None:
        v = _IS_CODE[t] = issubclass(t, _CODE)
    return v


def _walk(roots, seen, kinds=None, shapes=None):
    """(bytes, objects) of what `roots` reach that `seen` (ids) does not hold yet; `seen` then holds it."""
    size, refs = sys.getsizeof, gc.get_referents
    total = count = 0
    stack = []
    for r in roots:
        if id(r) not in seen and not _stops(r):
            seen.add(id(r)); stack.append(r)
    stops = _IS_CODE.get
    while stack:
        o = stack.pop()
        t = type(o)
        b = size(o, 64)
        total += b; count += 1
        if kinds is not None:
            k = kinds.get(t)
            if k is None:
                kinds[t] = [1, b]
            else:
                k[0] += 1; k[1] += b
        if t in _LEAF:
            continue
        if shapes is not None and t is dict and not count % SHAPE_EVERY:
            key = tuple(sorted(k for k in o if type(k) is str and len(k) < 32 and k.isidentifier())[:7]) if len(o) < 64 else ("(64 keys or more)",)
            shapes[key] = shapes.get(key, 0) + SHAPE_EVERY
        for x in refs(o):
            i = id(x)
            if i not in seen:
                v = stops(type(x))
                if v or v is None and _stops(x):
                    continue
                seen.add(i); stack.append(x)
    return total, count


def _garbage(rest):
    """(bytes, objects) of `rest` (tracked objects no root reached) that nothing outside it refers to, by the collector's own rule:
    an object with more references than `rest` accounts for is held by something, and so is all it reaches."""
    inside = {id(o): 0 for o in rest}
    for o in rest:
        for x in gc.get_referents(o):
            i = id(x)
            if i in inside:
                inside[i] += 1
    o = x = None
    # three references are this function's: the list, the loop variable and getrefcount's argument
    held = [o for o in rest if sys.getrefcount(o) - 3 > inside[id(o)]]
    alive = set()
    _walk(held, alive)
    return _walk([o for o in rest if id(o) not in alive], alive)


def census(modules, clock=time.monotonic):
    """The count itself, in this process: the copy's, or a test's."""
    t0 = clock()
    named, code, done = [], [], set()
    for mname, m in modules:
        if id(m) in done:
            continue
        done.add(id(m))
        for k, v in list(vars(m).items()):
            if k.startswith("__") or isinstance(v, types.ModuleType):
                continue
            if isinstance(v, type):
                code.append(("%s.%s" % (mname, k), [x for n, x in list(vars(v).items()) if not isinstance(x, _CODE)]))
            if isinstance(v, types.FunctionType):
                cells = [c.cell_contents for c in (v.__closure__ or ()) if _filled(c)]
                code.append(("%s.%s" % (mname, k), [*(v.__defaults__ or ()), *(v.__kwdefaults__ or {}).values(), *vars(v).values()] + cells))
            elif not isinstance(v, _CODE):
                named.append(("%s.%s" % (mname, k), v))
    kinds, shapes, seen = {}, {}, set()
    # not walked: this count's own lists, and every module's name table (a closure over globals() would reach all there is)
    own = {id(named), id(code), id(done), id(kinds), id(shapes), id(seen), id(modules)}
    own |= {id(vars(m)) for m in list(sys.modules.values()) + [m for _, m in modules] if isinstance(m, types.ModuleType)}
    seen |= own | {id(x) for x in named} | {id(x) for x in code}
    rows = [(n,) + _walk([v], seen, kinds, shapes) for n, v in named]
    codes = [(n,) + _walk(vs, seen, kinds, shapes) for n, vs in code]
    held = sum(r[1] for r in rows) + sum(r[1] for r in codes)
    rest = [o for o in gc.get_objects() if id(o) not in seen and not _stops(o)]
    seen.add(id(rest))
    ekinds, eshapes = {}, {}
    garbage = _garbage(rest)
    first = {}                                                  # what the untracked-by-name part begins with: its containers' types
    for o in rest:
        first[type(o)] = first.get(type(o), 0) + 1
    else_ = _walk(rest, seen, ekinds, eshapes)
    del rest
    rows.sort(key=lambda r: -r[1]); codes.sort(key=lambda r: -r[1])
    alone = {}
    by_name = dict(named)
    code_vals = [v for _, vs in code for v in vs]
    for n, b, _c in rows[:ALONE]:
        if clock() - t0 > LIMIT_S * 0.75:
            break                                               # the rest of the answer matters more than the last of these
        mine = by_name[n]                                       # (another name for it, a function's default among them, is no other holder)
        alone[n] = held - _walk([v for v in list(by_name.values()) + code_vals if v is not mine], set(own))[0]

    def table(rs, top):
        out = [{"name": n, "bytes": b, "objects": c, **({"alone": alone[n]} if n in alone else {})} for n, b, c in rs[:top] if b]
        return {"bytes": sum(r[1] for r in rs), "objects": sum(r[2] for r in rs), "top": out}

    def types_of(ks, top=14):
        return [{"type": t.__name__, "objects": c, "bytes": b} for t, (c, b) in sorted(ks.items(), key=lambda x: -x[1][1])[:top]]

    def shapes_of(ss, top=14):
        # a shape many dictionaries share is a record's; one a few have may have data for keys, and stays out
        return [{"keys": list(k), "about": c} for k, c in sorted(ss.items(), key=lambda x: -x[1])[:top] if c >= SHAPE_LEAST]
    return {"seconds": round(clock() - t0, 1), "blocks": sys.getallocatedblocks(),
            "globals": table(rows, TOP), "code": table(codes, 10),
            "elsewhere": {"bytes": else_[0], "objects": else_[1], "garbage": {"bytes": garbage[0], "objects": garbage[1]},
                          "tracked": [{"type": t.__name__, "objects": c} for t, c in sorted(first.items(), key=lambda x: -x[1])[:14]],
                          "types": types_of(ekinds), "shapes": shapes_of(eshapes)},
            "types": types_of(kinds), "shapes": shapes_of(shapes)}


def _filled(cell):
    try:
        cell.cell_contents
        return True
    except ValueError:
        return False


def _copy(w, modules):
    """The copy's whole life, from the fork to os._exit."""
    code = 1
    try:
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGALRM):
            signal.signal(s, signal.SIG_DFL) if threading.current_thread() is threading.main_thread() else None
        signal.alarm(LIMIT_S + 5)                               # should the kernel die first
        gc.disable()
        top = os.sysconf("SC_OPEN_MAX")
        os.closerange(3, w); os.closerange(w + 1, max(w + 2, min(top if top > 0 else 65536, 65536)))
        os.nice(10)
        gc.unfreeze()                                           # gc.get_objects() leaves the frozen ones out
        data = json.dumps(census(modules)).encode()
        code = 0
    except BaseException as e:                                  # its last words; no traceback, which would go to the kernel's log
        data = json.dumps({"error": "%s: %s" % (type(e).__name__, str(e)[:200])}).encode()
    try:
        while data:
            data = data[os.write(w, data):]
    finally:
        os._exit(code)


def run(modules, limit=LIMIT_S):
    """Fork, let the copy count, and return its answer (or {"error": …}). The caller waits; the kernel's other threads do not."""
    if not hasattr(os, "fork"):
        return {"error": "this system cannot copy a process"}
    if not _ONE.acquire(blocking=False):
        return {"error": "a count is running already"}
    try:
        modules = list(modules)
        r, w = os.pipe()
        t = time.monotonic()
        pid = os.fork()
        if pid == 0:
            _copy(w, modules)
        forked = time.monotonic() - t
        os.close(w)
        out, end = [], time.monotonic() + limit
        try:
            while True:
                left = end - time.monotonic()
                if left <= 0 or not select.select([r], [], [], left)[0]:
                    out = None
                    break
                b = os.read(r, 1 << 16)
                if not b:
                    break
                out.append(b)
        finally:
            os.close(r)
            if out is None:
                os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        if out is None:
            return {"error": "the count took more than %d s and was stopped" % limit}
        try:
            d = json.loads(b"".join(out))
        except ValueError:
            return {"error": "the copy ended without an answer"}
        d["forkMs"] = round(forked * 1e3, 1)
        return d
    finally:
        _ONE.release()

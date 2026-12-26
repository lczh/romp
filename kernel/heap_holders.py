#!/usr/bin/env python3
"""Who holds the kernel's memory, counted object by object: GET /perf/holders (`romp perf holders`).

/perf's `heap` block estimates what a few named caches weigh; on 2026-12-26 those estimates named about 1 GB of a kernel holding
1.7 GB, and one of them (records a restored session no longer holds) was half a gigabyte too high. Only a walk of the objects
says where the rest is, and a walk of ten million objects under the interpreter lock would stop the kernel for ten seconds and
more. So the walk runs in a FORK of the process: the copy has the whole heap as it stood, the kernel goes on, and pays the fork
itself (the memory map's copy) and a page copy for each page it writes while the count runs.

The copy only READS, and runs no code of the objects it meets: not a hash, not a comparison, not a __sizeof__ written in Python
(an object that makes another when it is asked its size kept a count going to 33 GB in four seconds). It closes its duplicates of every file and socket first, so a connection the kernel closes is closed; it
never collects (a collection runs finalizers, and an object's finalizer may remove a file or end a process that is the
kernel's), takes no lock (a lock another thread held at the fork stays held in the copy for good), and leaves by os._exit. The
fork alone drops something: the other threads' threading.local values, whose finalizers run in the copy, so nothing whose
finalizer touches a file or a process may be held by a threading.local only. Its answer is names of module globals, classes and
functions, the keys a thousand dictionaries share, counts and sizes. Never a value.

The copy writes a reference count into every page it walks and keeps a table of what it met, so for its minute the machine
needs about twice the kernel's size and more on top. Where the free memory is known and short of that, there is no count: on
Linux a process killed for memory can take the whole service down with it (systemd stops the unit), and the copy offers
itself first besides (oom_score_adj).

What it counts, each object once and at the first holder that reaches it, in this order:
  - `globals`: the kernel modules' globals, by name;
  - `code`: what their classes hold as attributes and their functions as defaults and closures;
  - `elsewhere`: the rest of what the collector tracks, and what that holds. The copy has one thread, so what only another
    thread's running frames held is here or gone. Beside it `garbage`, what nothing alive refers to: cycles no collection has
    reached yet (gc_freeze.py says why there can be many), dead functions and classes with them, which `elsewhere` leaves
    out. A text both a dead cycle and a running frame hold counts as garbage.
`alone` beside one of the largest globals is what no other name here holds; a running session or task may still hold it.
Not counted: functions, classes and their code, an instance's own attribute table, a text only a running frame holds, and what
C libraries allocate. So the total is the data's, some percent under the heap's.
"""
import gc
import itertools
import json
import os
import resource
import selectors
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
SHAPES_MOST = 100_000         # different shapes told apart (dictionaries with data for keys have one each)
TABLE_BYTES = 200             # the count's own tables, per object of the heap
_CODE = (types.ModuleType, type, types.FunctionType, types.BuiltinFunctionType, types.CodeType, types.FrameType,
         types.GetSetDescriptorType, types.MemberDescriptorType, types.WrapperDescriptorType, types.MethodDescriptorType,
         types.ClassMethodDescriptorType, property, staticmethod, classmethod)       # the walk stops here: these are `code`'s
_IS_CODE = {}                 # id of a type -> whether its instances are the walk's stops (issubclass once a type, not once an object)
_LEAF = frozenset(map(id, (str, int, float, bytes, bool, type(None), complex, bytearray)))
#                               (types are looked up by id throughout: a class's own hash is its metaclass's code)
_DICT = id(dict)
_ONE = threading.Lock()       # one count at a time
warnings.filterwarnings("ignore", message=r".*multi-threaded, use of fork\(\) may lead to deadlocks.*", category=DeprecationWarning)


_SIZERS = {}                  # id of a type -> how its instances are weighed (_sizer)
_BOUND = [None]               # bytes the copy may hold before it gives up (_copy)


def _sizer(t):
    """sys.getsizeof for a type whose __sizeof__ is C's, the plain object's for one that wrote its own."""
    space = type.__dict__["__dict__"].__get__
    own = next((space(k)["__sizeof__"] for k in type.__dict__["__mro__"].__get__(t) if "__sizeof__" in space(k)), None)
    f = _SIZERS[id(t)] = sys.getsizeof if type(own) is types.MethodDescriptorType else (lambda o: object.__sizeof__(o) + 16)
    return f


def _held():
    """This process's largest size so far, in bytes."""
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == "darwin" else 1024)


def _within():
    if _BOUND[0] is not None and _held() > _BOUND[0]:
        raise MemoryError("the count passed %d MB and was stopped" % (_BOUND[0] / 1e6))


def _stops(o):
    t = type(o)
    v = _IS_CODE.get(id(t))
    if v is None:
        v = _IS_CODE[id(t)] = issubclass(t, _CODE)
    return v


def _walk(roots, seen, kinds=None, shapes=None):
    """(bytes, objects) of what `roots` reach that `seen` (ids) does not hold yet; `seen` then holds it."""
    sizer, refs = _SIZERS.get, gc.get_referents
    total = count = 0
    stack = []
    for r in roots:
        if id(r) not in seen and not _stops(r):
            seen.add(id(r)); stack.append(r)
    stops = _IS_CODE.get
    while stack:
        o = stack.pop()
        t = id(type(o))
        b = (sizer(t) or _sizer(type(o)))(o)
        total += b; count += 1
        if not count & 0x3FFFF:
            _within()
        if kinds is not None:
            k = kinds.get(t)
            if k is None:
                kinds[t] = [1, b, type(o)]
            else:
                k[0] += 1; k[1] += b
        if t in _LEAF:
            continue
        if shapes is not None and t == _DICT and o:
            key = tuple(itertools.islice(o, 7))                 # texts only: another key's hash is code of its own
            if all(type(k) is str for k in key) and (key in shapes or len(shapes) < SHAPES_MOST):
                shapes[key] = shapes.get(key, 0) + 1
        for x in refs(o):
            i = id(x)
            if i not in seen:
                v = stops(id(type(x)))
                if v or v is None and _stops(x):
                    continue
                seen.add(i); stack.append(x)
    return total, count


def _spread(roots, seen, met):
    """(bytes, objects) of what `roots` reach, functions, classes and frames included, that neither `seen` nor `met` holds;
    `met` then holds it."""
    sizer, refs = _SIZERS.get, gc.get_referents
    total = count = 0
    stack = [r for r in roots if id(r) not in seen and id(r) not in met]
    met.update(map(id, stack))
    while stack:
        o = stack.pop()
        t = id(type(o))
        total += (sizer(t) or _sizer(type(o)))(o); count += 1
        if not count & 0x3FFFF:
            _within()
        if t in _LEAF:
            continue
        for x in refs(o):
            i = id(x)
            if i not in seen and i not in met:
                met.add(i); stack.append(x)
    return total, count


def _garbage(tracked, seen):
    """(bytes, objects) of `tracked` (what the collector tracks and no name reached: a list only the caller holds) that nothing
    alive refers to, by the collector's own rule: an object with more references than `tracked` accounts for is held by
    something, and so is all it reaches. What `seen` holds is alive and not walked again."""
    inside = {id(o): 0 for o in tracked}
    for o in tracked:
        for x in gc.get_referents(o):
            i = id(x)
            if i in inside:
                inside[i] += 1
    o = x = None
    ours = [sys.getrefcount(o) for o in [object()]][0]          # what the list, the loop and the call add, on this Python
    held = [o for o in tracked if sys.getrefcount(o) - ours > inside[id(o)]]
    met = set()
    _spread(held, seen, met)
    return _spread([o for o in tracked if id(o) not in met], seen, met)


def census(modules, clock=time.monotonic):
    """The count itself, in this process: the copy's, or a test's."""
    t0, blocks = clock(), sys.getallocatedblocks()              # before this count's own tables
    named, code, done = [], [], set()
    for mname, m in modules:
        if id(m) in done:
            continue
        done.add(id(m))
        for k, v in list(vars(m).items()):
            t = type(v)                                         # never isinstance: it may read the object's own __class__
            if k.startswith("__") or issubclass(t, types.ModuleType):
                continue
            if issubclass(t, type):
                code.append(("%s.%s" % (mname, k), [x for x in list(type.__dict__["__dict__"].__get__(v).values()) if not _stops(x)]))
            if t is types.FunctionType:
                cells = [c.cell_contents for c in (v.__closure__ or ()) if _filled(c)]
                code.append(("%s.%s" % (mname, k), [*(v.__defaults__ or ()), *(v.__kwdefaults__ or {}).values(), *vars(v).values()] + cells))
            elif not _stops(v):
                named.append(("%s.%s" % (mname, k), v))
    kinds, shapes, seen = {}, {}, set()
    # not walked: this count's own lists, and every module's name table (a closure over globals() would reach all there is)
    own = {id(named), id(code), id(done), id(kinds), id(shapes), id(seen), id(modules)}
    own |= {id(vars(m)) for m in list(sys.modules.values()) + [m for _, m in modules] if isinstance(m, types.ModuleType)}
    seen |= own | {id(x) for x in named} | {id(x) for x in code}
    rows = [(n,) + _walk([v], seen, kinds, shapes) for n, v in named]
    codes = [(n,) + _walk(vs, seen, kinds, shapes) for n, vs in code]
    held = sum(r[1] for r in rows) + sum(r[1] for r in codes)
    tracked = [o for o in gc.get_objects() if id(o) not in seen]
    seen.add(id(tracked))
    garbage = _garbage(tracked, seen)
    rest = [o for o in tracked if not _stops(o)]
    del tracked
    seen.add(id(rest))
    ekinds, eshapes = {}, {}
    first = {}                                                  # what `elsewhere` begins with: its containers' types
    for o in rest:
        first.setdefault(id(type(o)), [0, type(o)])[0] += 1
    else_ = _walk(rest, seen, ekinds, eshapes)
    del rest
    rows.sort(key=lambda r: -r[1]); codes.sort(key=lambda r: -r[1])
    alone = {}
    by_name = dict(named)
    code_vals = [v for _, vs in code for v in vs]
    walk = clock() - t0                                         # everything so far took this long: more than one more walk will
    for n, b, _c in rows[:ALONE]:
        if clock() - t0 + walk > LIMIT_S * 0.9:
            break                                               # the rest of the answer matters more than the last of these
        mine = by_name[n]                                       # (another name for it, a function's default among them, is no other holder)
        alone[n] = held - _walk([v for v in list(by_name.values()) + code_vals if v is not mine], set(own))[0]

    def table(rs, top):
        out = [{"name": n, "bytes": b, "objects": c, **({"alone": alone[n]} if n in alone else {})} for n, b, c in rs[:top] if b]
        return {"bytes": sum(r[1] for r in rs), "objects": sum(r[2] for r in rs), "top": out}

    def types_of(ks, top=14):
        return [{"type": _name(t), "objects": c, "bytes": b} for c, b, t in sorted(ks.values(), key=lambda x: -x[1])[:top]]

    def shapes_of(ss, top=14):
        # a shape many dictionaries share is a record's; one a few have may have data for keys, and stays out
        return [{"first": list(k), "dicts": c} for k, c in sorted(ss.items(), key=lambda x: -x[1])[:top]
                if c >= SHAPE_LEAST and all(len(x) < 32 and x.isidentifier() for x in k)]
    return {"seconds": round(clock() - t0, 1), "blocks": blocks,
            "globals": table(rows, TOP), "code": table(codes, 10),
            "elsewhere": {"bytes": else_[0], "objects": else_[1], "garbage": {"bytes": garbage[0], "objects": garbage[1]},
                          "tracked": [{"type": _name(t), "objects": c} for c, t in sorted(first.values(), key=lambda x: -x[0])[:14]],
                          "types": types_of(ekinds), "shapes": shapes_of(eshapes)},
            "types": types_of(kinds), "shapes": shapes_of(shapes)}


def _name(t):
    return type.__dict__["__name__"].__get__(t)


def _filled(cell):
    try:
        cell.cell_contents
        return True
    except ValueError:
        return False


def _copy(w, modules, most):
    """The copy's whole life, from the fork to os._exit. `most`: the bytes it may come to hold."""
    code = 1
    _BOUND[0] = most
    try:
        for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP, signal.SIGALRM):
            signal.signal(s, signal.SIG_DFL) if threading.current_thread() is threading.main_thread() else None
        signal.alarm(LIMIT_S + 5)                               # should the kernel die first
        if sys.platform.startswith("linux"):                    # out of memory: this process, never the kernel
            with open("/proc/self/oom_score_adj", "w") as f:
                f.write("1000")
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


def run(modules, limit=LIMIT_S, resident=0, available=None):
    """Fork, let the copy count, and return its answer (or {"error": …}). The caller waits; the kernel's other threads do not.
    `resident` and `available`: this process's size and the machine's free memory in bytes, None where it is not known."""
    if not hasattr(os, "fork"):
        return {"error": "this system cannot copy a process"}
    if not _ONE.acquire(blocking=False):
        return {"error": "a count is running already"}
    try:
        need = 2 * resident + TABLE_BYTES * sys.getallocatedblocks()
        if available is not None and available < need:
            return {"error": "not enough free memory for a copy: %d MB free, about %d MB needed" % (available / 1e6, need / 1e6)}
        modules = list(modules)
        ends, collecting = (), gc.isenabled()
        try:
            ends = r, w = os.pipe()
            gc.disable()                                        # over the fork: the copy's first allocations could collect
            t = time.monotonic()
            pid = os.fork()
            if pid == 0:
                _copy(w, modules, max(1 << 30, 2 * need))
            forked = time.monotonic() - t
        except OSError as e:
            for f in ends:
                os.close(f)
            return {"error": "the process could not be copied: %s" % e}
        finally:
            if collecting:
                gc.enable()
        whole, out, end = False, [], time.monotonic() + limit
        try:
            os.close(w)
            with selectors.DefaultSelector() as sel:            # (select.select refuses a descriptor past 1023)
                sel.register(r, selectors.EVENT_READ)
                while True:
                    left = end - time.monotonic()
                    if left <= 0 or not sel.select(left):
                        break
                    b = os.read(r, 1 << 16)
                    if not b:
                        whole = True
                        break
                    out.append(b)
        finally:
            os.close(r)
            if not whole:
                os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
        if not whole:
            return {"error": "the count took more than %d s and was stopped" % limit}
        try:
            d = json.loads(b"".join(out))
        except ValueError:
            return {"error": "the copy ended without an answer"}
        d["forkMs"] = round(forked * 1e3, 1)
        return d
    finally:
        _ONE.release()

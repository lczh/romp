"""Lazy transcript records: a large transcript held as an index, its records decoded from the file when asked for.

The reader (event_model._read_jsonl_entry) holds every record of every live transcript as Python objects, two to three
bytes of memory per byte of file. On a kernel ten days up (2026-12-21) six whole transcripts, 331 MB of file, were about
945 MB of the 2.2 GB it held, and almost nothing used them: the folds had stepped every record, the trees hold what they
need, and the lists stood so that an append is cheap. Records is a list's stand-in for them. It keeps the byte offsets the
reader's entry already carries, a CRC-32 per record, and the newest records decoded; an older record is read from the file
and decoded when a caller indexes or walks to it.

What it does NOT save: a session tree parsed WHOLE keeps every record in its own maps (FileAdapter.by_uuid), so for such a leaf
the lists cost nothing extra and dropping them frees nothing. The saving is on leaves whose tree was restored from its document
(it holds the records past the cut) or that no tree is over, which is what a kernel that has restarted holds.

Two scanners fill the index of a file read whole, and they answer alike (tests/test_record_store.py):
  native  rust/crates/romp-ext through ctypes: no record is decoded and the interpreter lock is free for the scan;
  python  json.loads line by line, each record dropped once it is known to parse. Used when the library is not built.

OFF by default. STATE/record-store turns it on (`lazy`: native, else python; `lazy-python`: python always); absent,
unreadable or anything else is off, and the reader is exactly what it was. ROMP_RECORD_STORE overrides the file.

What a caller may rely on: length, order, equality of values, slices, `+` with the appended records, one object for the
list itself. What it may NOT rely on, unlike a list: two reads of one older record are two equal objects, never the same
one, and changing one changes nothing."""
from __future__ import annotations

import array
import collections.abc
import ctypes
import json
import os
import platform
import sys
import threading
import time
import zlib
from pathlib import Path

ABI = 1                               # crates/romp-ext's ABI; a library of another version is refused
SETTING = "record-store"
MIN_BYTES = 8 << 20                   # a file under this stays a list: the logs every pass walks (states, the postal log) are
#                                       small and hot, and holding them decoded is what their readers want
TAIL_KEEP = 2 << 20                   # file bytes of the newest records kept decoded after a freeze
TAIL_MAX = 6 << 20                    # and how many may gather by appends before the older ones are frozen
BOOK_READS = True                     # tests/lazy_forced.py turns this off: suites that count bytes were written for lists
_BLOCK = 1 << 20                      # a walk reads this many bytes at a time

_LOCK = threading.RLock()             # reentrant: a collection inside _count can finish a dropped walk, whose own count then
#                                       runs on the same thread (review, 2026-12-21: a plain lock hung the kernel there)
STATS = {"nativeScans": 0, "pythonScans": 0, "scanMs": 0.0, "scanBytes": 0, "freezes": 0, "declined": 0,
         "singles": 0, "singleBytes": 0, "walked": 0, "walkedBytes": 0, "stale": 0}


def _count(**kw):
    with _LOCK:
        for k, v in kw.items():
            STATS[k] += v


class StaleRecord(RuntimeError):
    """The file no longer holds the bytes a record was indexed from: rewritten in place under a held list. The walk that met it
    stops here rather than answer another record, and marks the source, so the reader's next call reads the file again whole
    even when its own test (the 64 bytes before the offset) would have taken the rewrite for an append."""


# ── the switch ───────────────────────────────────────────────────────────────────────────────────────────────────────
def mode(state_dir):
    """"" (off), "lazy" or "lazy-python"."""
    v = os.environ.get("ROMP_RECORD_STORE")
    if v is None:
        try:
            v = (Path(state_dir) / SETTING).read_text(errors="replace")
        except OSError:
            return ""
    v = v.strip()
    return v if v in ("lazy", "lazy-python") else ""


# ── the native library ───────────────────────────────────────────────────────────────────────────────────────────────
class _Index(ctypes.Structure):
    _fields_ = [("status", ctypes.c_int32), ("crc", ctypes.c_uint32), ("consumed", ctypes.c_uint64), ("seen", ctypes.c_uint64),
                ("records", ctypes.c_uint64), ("offs", ctypes.c_void_p), ("crcs", ctypes.c_void_p)]


_LIB = [None, None]                   # [the loaded library or False, why there is none]


def library_path():
    """Where the library is looked for: ROMP_EXT_LIB, else the checkout's own build (scripts/build-rust-ext.sh)."""
    over = os.environ.get("ROMP_EXT_LIB")
    if over:
        return Path(over)
    name = "libromp_ext.dylib" if sys.platform == "darwin" else "libromp_ext.so"
    return Path(__file__).resolve().parent.parent / "rust" / "target" / "ext" / name


def library():
    """The loaded library, or None; tried once a process, and why it is missing is said once on stderr."""
    if _LIB[0] is None:
        with _LOCK:
            if _LIB[0] is None:
                p = library_path()
                try:
                    lib = ctypes.CDLL(str(p))
                    lib.romp_ext_abi.restype = ctypes.c_uint32
                    got = lib.romp_ext_abi()
                    if got != ABI:
                        raise OSError("it speaks version %d, this kernel %d: rebuild it" % (got, ABI))
                    lib.romp_index_fd.argtypes = [ctypes.c_int, ctypes.c_uint64, ctypes.c_uint64, ctypes.c_uint32]
                    lib.romp_index_fd.restype = ctypes.POINTER(_Index)
                    lib.romp_index_free.argtypes = [ctypes.POINTER(_Index)]
                    lib.romp_index_free.restype = None
                    _LIB[0] = lib
                except (OSError, AttributeError) as e:
                    _LIB[:] = [False, str(e)]
                    sys.stderr.write("record-store: no native scanner (%s, %s): transcripts are indexed in Python\n"
                                     % (platform.machine(), e))
    return _LIB[0] or None


def native_index(fd, start, limit, crc=0):
    """(offs, crcs, consumed, seen, crc) for `fd` from `start` for `limit` bytes, or None when the library is missing or
    refused the file (the caller scans in Python, which raises what the file raises)."""
    lib = library()
    if lib is None:
        return None
    p = lib.romp_index_fd(fd, start, limit, crc)      # ctypes lets the interpreter lock go for the call
    try:
        ix = p.contents
        if ix.status != 0:
            return None
        offs, crcs = array.array("q"), array.array("I")
        if ix.records:
            offs.frombytes(ctypes.string_at(ix.offs, ix.records * 16))
            crcs.frombytes(ctypes.string_at(ix.crcs, ix.records * 4))
        return offs, crcs, ix.consumed, ix.seen, ix.crc
    finally:
        lib.romp_index_free(p)


def python_index(fh, start, limit, crc=0):
    """native_index's answer from Python: the reader's own line rules (event_model._scan_jsonl_stream), every record parsed to
    know that it parses, and dropped."""
    offs, crcs = array.array("q"), array.array("I")
    fh.seek(start)
    seen, consumed, remaining = 0, 0, limit
    while True:
        line = fh.readline(remaining)
        if not line:
            break
        if not line.endswith(b"\n"):
            seen += len(line)
            break
        remaining -= len(line)
        crc = zlib.crc32(line, crc)
        for piece in line.splitlines(keepends=True):
            at = seen
            seen += len(piece)
            if not piece.strip():
                continue
            try:
                _loads(piece)
            except Exception:
                continue
            offs.append(start + at); offs.append(len(piece))
            crcs.append(zlib.crc32(piece))
        consumed = seen
    return offs, crcs, start + consumed, seen, crc


def _loads(piece):
    return json.loads(piece.strip().decode("utf-8", "replace"))


# ── the records ──────────────────────────────────────────────────────────────────────────────────────────────────────
class _Source:
    """The file the frozen records are read from, held open: a path replaced by another file cannot change what a held list
    says. Closed when the last list over it goes."""
    __slots__ = ("fd", "ident", "path", "stale", "on_read")

    def __init__(self, fh, path="", on_read=None):
        self.fd, self.stale, self.on_read = -1, False, on_read   # on_read(path, bytes): the reader's own byte counters
        self.fd = os.dup(fh.fileno())
        st = os.fstat(self.fd)
        self.ident, self.path = (st.st_dev, st.st_ino), str(path)

    def read(self, at, n):
        out = os.pread(self.fd, n, at)
        while len(out) < n:                               # a short read is rare and legal; the end of the file is not
            more = os.pread(self.fd, n - len(out), at + len(out))
            if not more:
                break
            out += more
        if self.on_read is not None and BOOK_READS:
            self.on_read(self.path, len(out))
        return out

    def __del__(self):
        if self.fd >= 0:
            os.close(self.fd)


class Records(collections.abc.Sequence):
    """The records of one file: `[a, b)` of the frozen index, then `tail`, decoded. Immutable, like the lists the reader serves
    (an append makes a new one over the same source)."""
    __slots__ = ("_src", "_offs", "_crcs", "_a", "_b", "tail")

    def __init__(self, src, offs, crcs, a, b, tail):
        self._src, self._offs, self._crcs, self._a, self._b, self.tail = src, offs, crcs, a, b, tail

    # sizes, for /perf and the freeze
    @property
    def frozen(self):
        return self._b - self._a

    def frozen_bytes(self):
        return self._offs[2 * self._b - 2] + self._offs[2 * self._b - 1] - self._offs[2 * self._a] if self.frozen else 0

    def where(self, i):
        """The file and byte offset record `i` came from: its identity, since two reads of it are two objects."""
        k = 2 * (self._a + i)
        return self._src.ident, self._offs[k] if k < len(self._offs) else None

    def __len__(self):
        return self.frozen + len(self.tail)

    def _decode(self, i, raw):
        if zlib.crc32(raw) != self._crcs[i]:
            self._src.stale = True
            _count(stale=1)
            raise StaleRecord("record %d of %s at byte %d is not what was indexed: the file was rewritten in place"
                              % (i, self._src.path, self._offs[2 * i]))
        return _loads(raw)

    def _walk(self, lo, hi):
        """The frozen records [lo, hi), read in blocks."""
        offs, i = self._offs, lo
        n = got = 0
        try:
            while i < hi:
                start, j = offs[2 * i], i + 1
                while j < hi and offs[2 * j] + offs[2 * j + 1] - start <= _BLOCK:
                    j += 1
                block = self._src.read(start, offs[2 * j - 2] + offs[2 * j - 1] - start)
                got += len(block)
                while i < j:
                    at = offs[2 * i] - start
                    r = self._decode(i, block[at:at + offs[2 * i + 1]])
                    i += 1
                    n += 1
                    yield r
        finally:
            _count(walked=n, walkedBytes=got)

    def __iter__(self):
        yield from self._walk(self._a, self._b)
        yield from self.tail

    def __getitem__(self, k):
        n = self.frozen
        if isinstance(k, slice):
            lo, hi, step = k.indices(len(self))
            if step != 1:
                return [self[i] for i in range(lo, hi, step)]
            hi = max(lo, hi)
            if lo >= n:
                return self.tail[lo - n:hi - n]
            return Records(self._src, self._offs, self._crcs, self._a + lo, self._a + min(hi, n), self.tail[:max(0, hi - n)])
        i = k.__index__()
        if i < 0:
            i += len(self)
        if not 0 <= i < len(self):
            raise IndexError("record index out of range")
        if i >= n:
            return self.tail[i - n]
        i += self._a
        raw = self._src.read(self._offs[2 * i], self._offs[2 * i + 1])
        _count(singles=1, singleBytes=len(raw))
        return self._decode(i, raw)

    def __add__(self, other):
        if not isinstance(other, (list, Records)):
            return NotImplemented
        return Records(self._src, self._offs, self._crcs, self._a, self._b, self.tail + list(other))

    def __radd__(self, other):
        return other + list(self) if isinstance(other, list) else NotImplemented

    def __eq__(self, other):
        if self is other:
            return True
        if not isinstance(other, (list, Records)):
            return NotImplemented
        return len(self) == len(other) and all(x == y for x, y in zip(self, other))

    __hash__ = None

    def __repr__(self):
        return "<Records %d on file, %d decoded, %s>" % (self.frozen, len(self.tail), self._src.path)


# ── what the reader calls ────────────────────────────────────────────────────────────────────────────────────────────
def _tail_start(offs, end):
    """The index of the first record to keep decoded: the ones inside the last TAIL_KEEP bytes before `end`."""
    lo, hi = 0, len(offs) // 2
    while lo < hi:
        mid = (lo + hi) // 2
        if offs[2 * mid] < end - TAIL_KEEP:
            lo = mid + 1
        else:
            hi = mid
    return lo


def scan_whole(fh, path, limit, which, on_read=None):
    """The whole file, read lazily: (records, offs, consumed, seen, crc), or None when the caller should read it into a list: it
    is small, nothing in it falls outside the decoded tail, it changed while it was scanned, or no descriptor is left to hold.
    `which` is mode()'s answer. An OSError reading the file is the caller's to take, as a list read's is."""
    if limit < MIN_BYTES:
        return None
    t = time.perf_counter()
    got = native_index(fh.fileno(), 0, limit) if which == "lazy" else None
    native = got is not None
    if got is None:
        got = python_index(fh, 0, limit)
    offs, crcs, consumed, seen, crc = got
    cut = _tail_start(offs, consumed)
    if cut == 0:
        _count(declined=1)
        return None
    try:
        src = _Source(fh, path, on_read)
        tail = list(Records(src, offs, crcs, cut, len(crcs), [])._walk(cut, len(crcs)))
    except (OSError, StaleRecord):
        _count(declined=1)
        return None
    _count(scanMs=(time.perf_counter() - t) * 1000.0, scanBytes=seen, **{"nativeScans" if native else "pythonScans": 1})
    return Records(src, offs, crcs[:cut], 0, cut, tail), offs, consumed, seen, crc


def after_append(records, fh, path, offs, size, which, on_read=None):
    """`records` after an append (the old ones plus the new), its older part frozen when enough has gathered; `offs` is its flat
    offsets array. A list becomes a Records here once it weighs enough (a tail a checkpoint restored, grown past the bound)
    and only while the switch is on; a Records freezes whatever the switch says now. Each record is compared with what the file
    holds before it leaves memory. Returned unchanged when there is nothing to do, when a record and the file differ, or when
    the file under `fh` is not the one the frozen part came from."""
    lazy = isinstance(records, Records)
    n = len(records)
    if n == 0 or len(offs) != 2 * n or (lazy and records._a != 0):
        return records
    frozen = records.frozen if lazy else 0
    if size - offs[2 * frozen if frozen < n else 2 * n - 2] < (TAIL_MAX if lazy else MIN_BYTES) or not (lazy or which):
        return _rebased(records, offs) if lazy else records
    cut = _tail_start(offs, size)
    if cut <= frozen:
        return _rebased(records, offs) if lazy else records
    crcs = array.array("I", records._crcs) if lazy else array.array("I")
    old = records.tail if lazy else records
    try:
        src = records._src if lazy else _Source(fh, path, on_read)
        st = os.fstat(fh.fileno())
        if (st.st_dev, st.st_ino) != src.ident:
            return records
        i = frozen
        while i < cut:
            start, j = offs[2 * i], i + 1
            while j < cut and offs[2 * j] + offs[2 * j + 1] - start <= _BLOCK:
                j += 1
            block = src.read(start, offs[2 * j - 2] + offs[2 * j - 1] - start)
            for k in range(i, j):
                at = offs[2 * k] - start
                raw = block[at:at + offs[2 * k + 1]]
                if _loads(raw) != old[k - frozen]:
                    raise ValueError("not the record in memory")
                crcs.append(zlib.crc32(raw))
            i = j
    except (OSError, ValueError, RecursionError):         # no descriptor, or a rewrite the reader has not seen: keep what is held
        _count(declined=1)
        return records
    _count(freezes=1)
    return Records(src, offs, crcs, 0, cut, old[cut - frozen:])


def _rebased(records, offs):
    """The same records over the entry's new offsets array, so the superseded copy goes with the superseded entry."""
    return Records(records._src, offs, records._crcs, 0, records.frozen, records.tail)


def is_stale(records):
    """Whether a walk of `records` met a rewrite of the file under it: the reader drops such an entry and reads again."""
    return isinstance(records, Records) and records._src.stale


def same_record(x, i, y, j):
    """Whether x[i] and y[j] are the same record: one object for two lists, one place in one file for two lazy ones. A list and
    a lazy one never share: the list holds every record decoded, which is what its callers ask this to learn."""
    if isinstance(x, Records) and isinstance(y, Records):
        p, q = x.where(i), y.where(j)
        return p == q and p[1] is not None
    if isinstance(x, Records) or isinstance(y, Records):
        return False
    return x[i] is y[j]


def peek(records, i):
    """records[i], or None when the file was rewritten in place under a lazy list: for a caller whose record is a detail of
    what it writes, and whose own check of the file (the checkpoint document's guard) refuses a rewrite anyway."""
    try:
        return records[i]
    except StaleRecord:
        return None


def frozen_bytes(ent):
    """The file bytes of a reader entry's records that are not decoded in memory."""
    return ent[4].frozen_bytes() if len(ent) > 4 and isinstance(ent[4], Records) else 0


def counters():
    """What the store has done since the process began, for /perf recordCache.lazy."""
    with _LOCK:
        out = dict(STATS)
    out["scanMs"], out["native"] = round(out["scanMs"], 1), bool(_LIB[0])
    return out


def held_stats(entries):
    """What the lazy lists among the reader's `entries` hold, for /perf's heap block."""
    held = [e[4] for e in entries if len(e) > 4 and isinstance(e[4], Records)]
    return {"entries": len(held), "frozenRecords": sum(r.frozen for r in held), "tailRecords": sum(len(r.tail) for r in held),
            "frozenBytes": sum(r.frozen_bytes() for r in held), "indexBytes": sum(20 * r.frozen for r in held)}

//! The store: per file, the raw bytes of every complete line, a per-line index, and the identity the Python record
//! cache checks before it trusts what it holds. A read follows `_read_jsonl_entry_unlocked` (kernel/event_model.py)
//! step for step, for a whole entry (base 0; the checkpoint's tail entries are not ported):
//!
//! 1. `stat` fails: the entry is dropped and the read answers no records (`Absent` for a missing file, `Failed`
//!    for any other error, as Python's `on_fail` tells them apart).
//! 2. The same mtime (compared as the float CPython computes, `sec + nsec * 1e-9`) and the same size: served as held,
//!    nothing read (`Hit`). Neither the inode nor the bytes are looked at, so a same-size rewrite that keeps its
//!    mtime, or a copy renamed over the path with its mtime preserved, is served stale, as in Python.
//! 3. Larger than the entry: the 64 bytes before the held offset are read and compared with the held ones (the
//!    tail guard). Standing, only the bytes from the offset to the size the stat saw are read and indexed (`Grown`,
//!    generation kept). The inode is not consulted on this road, so a longer file renamed over the path whose guard
//!    bytes agree is read as an append, and a change before the guard window is not seen, as in Python.
//! 4. The same size under a new mtime and the same inode: the tail guard, then the CRC-32 of every held byte
//!    `[0, offset)` read back from the file against the one the entry kept. Both standing: served under its
//!    generation, with the bytes past the offset scanned as for a growth (`Touched`). Either failing: from zero.
//! 5. Anything else is read from zero under a new generation: smaller than the held offset (`Shrunk`), a guard
//!    mismatch (`Guard`), a held-byte mismatch or the same size under a new inode (`Rewrite`, the name Python's trace
//!    gives both), or a first read (`Zero`).
//!
//! A read never goes past the size its stat saw, and a trailing line with no newline is left unconsumed: the entry's
//! offset stays before it, so the read that finds it completed indexes it (scan.rs).
//!
//! Reads are positioned (`FileExt::read_at`, Unix `pread`), never a memory map: the CLI can truncate a transcript in
//! place, and touching a mapped page past the new end kills the process with SIGBUS.
//!
//! What an entry holds per kept record: its raw bytes inside the entry's blocks (which also keep the bytes of blank
//! and refused lines, everything in `[0, offset)`), one 64-byte `LineIndex` and 8 bytes per tool id. Decoded records
//! are never held (`Line::decode` builds one for the caller). Python's entry holds every decoded record (measured at
//! 2.86 heap bytes per file byte) plus 16 bytes of offsets per record and a 64-byte tail copy.
//!
//! A reader that has taken what it needs may let the older bytes go (`Store::release`): the index and the identity stay, the last
//! lines stay held, and a line before them is read from the file again when asked for (`Entry::text`), checked for its length and
//! its line end. `Store::whole` holds everything again, checked against the CRC.
//!
//! How the held bytes grow (`Growth`, decided in S6, rust/SPIKE.md "S6 method"): by default each read's consumed
//! bytes, whole lines only, become one block of exactly their size, so an append copies and frees nothing it held, a
//! record never spans two blocks, and the index vectors are shrunk to fit after every read. `Growth::Double` keeps S3's
//! store as built: one buffer extended in place, which doubles its capacity on the first append after a cold read.

use crate::Plant;
use crate::crc32;
use crate::decode::{self, DecodeError};
use crate::scan::{self, Kind, LineIndex, Scratch, Span};
use romp_json::Value;
use std::borrow::Cow;
use std::collections::HashMap;
use std::fs::{self, File, Metadata};
use std::io;
use std::os::unix::fs::{FileExt, MetadataExt};
use std::path::{Path, PathBuf};

/// How an entry's held bytes grow on an append read (the module docs; S6's decision).
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub enum Growth {
    /// Each read's consumed bytes (whole lines) become one block of exactly their size; nothing held is copied or freed
    /// on growth, and the index vectors are shrunk to fit after each read.
    #[default]
    Blocks,
    /// One buffer extended in place (`Vec::extend_from_slice`, doubling its capacity): S3's store as built.
    Double,
}

impl Growth {
    pub fn parse(s: &str) -> Option<Growth> {
        match s {
            "blocks" => Some(Growth::Blocks),
            "double" => Some(Growth::Double),
            _ => None,
        }
    }

    pub fn name(self) -> &'static str {
        match self {
            Growth::Blocks => "blocks",
            Growth::Double => "double",
        }
    }
}

/// Bytes before the held offset re-read and compared before an append is trusted (`_JSONL_TAIL_GUARD`).
pub const TAIL_GUARD: u64 = 64;
const CRC_CHUNK: usize = 1 << 22; // `_held_crc` reads 4 MiB at a time

/// How a read was served: Python's trace kinds (`ROMP_READER_TRACE`), plus `Hit` (no bytes read) and the two
/// answers with no entry.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ReadKind {
    Hit,
    Zero,
    Grown,
    Touched,
    Guard,
    Rewrite,
    Shrunk,
    Absent,
    Failed,
}

impl ReadKind {
    pub const ALL: [ReadKind; 9] = [
        ReadKind::Hit,
        ReadKind::Zero,
        ReadKind::Grown,
        ReadKind::Touched,
        ReadKind::Guard,
        ReadKind::Rewrite,
        ReadKind::Shrunk,
        ReadKind::Absent,
        ReadKind::Failed,
    ];

    pub fn name(self) -> &'static str {
        match self {
            ReadKind::Hit => "hit",
            ReadKind::Zero => "zero",
            ReadKind::Grown => "grown",
            ReadKind::Touched => "touched",
            ReadKind::Guard => "guard",
            ReadKind::Rewrite => "rewrite",
            ReadKind::Shrunk => "shrunk",
            ReadKind::Absent => "absent",
            ReadKind::Failed => "failed",
        }
    }

    /// The file was indexed again from byte zero under a new generation.
    pub fn reindexed(self) -> bool {
        matches!(self, ReadKind::Zero | ReadKind::Guard | ReadKind::Rewrite | ReadKind::Shrunk)
    }
}

/// What the store has done since it was made.
#[derive(Clone, Debug, Default)]
pub struct Stats {
    /// Bytes pulled off disk: tail guards, held-byte CRCs and scanned ranges (trailing partials included).
    pub bytes_read: u64,
    /// Reads by kind, in `ReadKind::ALL` order.
    pub reads: [u64; 9],
}

/// One file's entry.
pub struct Entry {
    mtime: f64,
    mtime_ns: (i64, i64),
    size: u64,
    offset: u64,
    inode: u64,
    crc: u32,
    generation: u64,
    /// The held bytes `[0, offset)`, in blocks of whole lines, each starting at the matching `starts` offset (one
    /// block under `Growth::Double`).
    blocks: Vec<Vec<u8>>,
    starts: Vec<u64>,
    held: usize,
    /// Bytes before this offset were let go (0: none were).
    gone: u64,
    file: File,
    lines: Vec<LineIndex>,
    tools: Vec<Span>,
}

/// The transcript store.
pub struct Store {
    entries: HashMap<PathBuf, Entry>,
    next_gen: u64,
    scratch: Scratch,
    plant: Option<Plant>,
    growth: Growth,
    /// The most one block takes in, for a store that lets its blocks go: blocks of one size are used again by the next file.
    piece: usize,
    /// Of a file being read, let go of each piece but this much of its end (`release`) before the next is read.
    keep: Option<usize>,
    /// The files that are there and whose last read failed, with the system's word for why.
    pub failed: HashMap<PathBuf, String>,
    pub stats: Stats,
}

impl Default for Store {
    fn default() -> Self {
        Store::new()
    }
}

/// `os.stat(path).st_mtime` as CPython computes it (`fill_time`: `sec + nsec * 1e-9` in doubles). Two mtimes a few
/// hundred nanoseconds apart can give the same float, and Python's cache then sees no change; so does this one.
pub fn py_mtime(md: &Metadata) -> f64 {
    md.mtime() as f64 + md.mtime_nsec() as f64 * 1e-9
}

fn fail_kind(e: &io::Error) -> ReadKind {
    if e.kind() == io::ErrorKind::NotFound { ReadKind::Absent } else { ReadKind::Failed }
}

/// Fill `buf` from `off` with positioned reads; returns how many bytes the file had (fewer at its end).
fn read_full_at(file: &File, buf: &mut [u8], off: u64) -> io::Result<usize> {
    let mut got = 0;
    while got < buf.len() {
        match file.read_at(&mut buf[got..], off + got as u64) {
            Ok(0) => break,
            Ok(n) => got += n,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(e),
        }
    }
    Ok(got)
}

impl Store {
    pub fn new() -> Self {
        Store {
            entries: HashMap::new(),
            next_gen: 0,
            scratch: Scratch::default(),
            plant: None,
            growth: Growth::default(),
            piece: usize::MAX,
            keep: None,
            failed: HashMap::new(),
            stats: Stats::default(),
        }
    }

    /// A store that reads a file `piece` bytes at a time (more where one line is longer).
    pub fn in_pieces(piece: usize) -> Self {
        Store { piece, ..Store::new() }
    }

    /// One that never holds more of a file than a piece and `keep` of its end: its lines are read through a `Window`.
    pub fn thrifty(piece: usize, keep: usize) -> Self {
        Store { piece, keep: Some(keep), ..Store::new() }
    }

    /// A store whose entries grow by `growth` (S6 measures both policies).
    pub fn with_growth(growth: Growth) -> Self {
        Store { growth, ..Store::new() }
    }

    pub fn growth(&self) -> Growth {
        self.growth
    }

    /// A store with one deliberate defect, for the comparison's self-check (it must catch it).
    pub fn with_plant(plant: Option<Plant>) -> Self {
        Store { plant, ..Store::new() }
    }

    /// Bring `path`'s entry up to date with the file (the module docs give the rules) and say how.
    pub fn read(&mut self, path: &Path) -> ReadKind {
        self.failed.remove(path);
        let kind = self.read_inner(path);
        self.stats.reads[ReadKind::ALL.iter().position(|k| *k == kind).expect("listed")] += 1;
        kind
    }

    /// The entry the last read left, if any.
    pub fn get(&self, path: &Path) -> Option<&Entry> {
        self.entries.get(path)
    }

    /// Let go of the bytes of `path` but the last lines, about `keep` bytes of them.
    pub fn release(&mut self, path: &Path, keep: usize) {
        if let Some(e) = self.entries.get_mut(path) {
            Store::let_go(e, keep);
        }
    }

    fn let_go(e: &mut Entry, keep: usize) {
        if e.held <= keep.saturating_mul(2) {
            return;
        }
        // the line the kept bytes begin in, and at least what the tail guard compares
        let from = e.offset.saturating_sub((keep as u64).max(TAIL_GUARD));
        let i = e.lines.partition_point(|l| l.off <= from).saturating_sub(1);
        let Some(at) = e.lines.get(i).map(|l| l.off).filter(|at| *at > e.gone) else { return };
        let mut tail = Vec::with_capacity((e.offset - at) as usize);
        for (b, s) in e.blocks.iter().zip(&e.starts) {
            if s + b.len() as u64 > at {
                tail.extend_from_slice(&b[at.saturating_sub(*s) as usize..]);
            }
        }
        e.held = tail.len();
        (e.blocks, e.starts, e.gone) = (vec![tail], vec![at], at);
    }

    /// Whether the file still has the bytes `path`'s entry was indexed from. Read through, nothing of it held.
    pub fn intact(&mut self, path: &Path) -> bool {
        let Some((file, end, crc)) = self.entries.get(path).map(|e| (e.file.try_clone(), e.offset, e.crc)) else { return true };
        file.and_then(|f| self.held_crc(&f, end)).is_ok_and(|now| now == Some(crc))
    }

    /// Hold every byte of `path`'s entry again. False: the file no longer has them.
    pub fn whole(&mut self, path: &Path) -> bool {
        let Some(e) = self.entries.get_mut(path) else { return true };
        if e.gone == 0 {
            return true;
        }
        // block by block, each ending where a line does
        let Ok(f) = File::open(path) else { return false };
        let (mut blocks, mut starts, mut crc, mut at, mut i) = (Vec::new(), Vec::new(), 0, 0u64, 0);
        while at < e.offset {
            let most = at.saturating_add(self.piece as u64);
            i += e.lines[i..].partition_point(|l| l.off + u64::from(l.len) <= most).max(1).min(e.lines.len() - i);
            let end = e.lines.get(i).map_or(e.offset, |l| l.off);
            let mut buf = vec![0u8; (end - at) as usize];
            if !read_full_at(&f, &mut buf, at).is_ok_and(|n| n == buf.len()) {
                return false;
            }
            crc = crc32::update(crc, &buf);
            blocks.push(buf);
            starts.push(at);
            at = end;
        }
        if crc != e.crc {
            return false;
        }
        self.stats.bytes_read += e.offset;
        (e.held, e.blocks, e.starts, e.gone) = (e.offset as usize, blocks, starts, 0);
        true
    }

    /// Drop `path`'s entry.
    pub fn forget(&mut self, path: &Path) {
        self.entries.remove(path);
    }

    pub fn entries(&self) -> impl Iterator<Item = (&PathBuf, &Entry)> {
        self.entries.iter()
    }

    fn read_inner(&mut self, path: &Path) -> ReadKind {
        let md = match fs::metadata(path) {
            Ok(m) => m,
            Err(e) => {
                self.entries.remove(path);
                return self.fail(path, &e);
            }
        };
        if let Some(e) = self.entries.get(path)
            && e.mtime == py_mtime(&md)
            && e.size == md.len()
        {
            return ReadKind::Hit;
        }
        let prev = self.entries.remove(path);
        match self.refresh(path, &md, prev) {
            Ok((entry, kind)) => {
                self.entries.insert(path.to_path_buf(), entry);
                kind
            }
            Err(e) => self.fail(path, &e), // the entry stays out, as Python pops it on an OSError
        }
    }

    fn fail(&mut self, path: &Path, e: &io::Error) -> ReadKind {
        let kind = fail_kind(e);
        if kind == ReadKind::Failed {
            let why = e.to_string();
            self.failed.insert(path.to_path_buf(), why.split(" (os error").next().unwrap_or("").to_string());
        }
        kind
    }

    fn refresh(&mut self, path: &Path, md: &Metadata, prev: Option<Entry>) -> io::Result<(Entry, ReadKind)> {
        if md.is_dir() {
            return Err(io::Error::from_raw_os_error(21)); // EISDIR: Python's open() refuses it
        }
        let file = File::open(path)?;
        let (mtime, size, inode) = (py_mtime(md), md.len(), md.ino());
        let mut kind = ReadKind::Zero;
        if let Some(mut e) = prev {
            let grown = size > e.size;
            let touched = size == e.size && mtime != e.mtime && e.inode == inode;
            if grown || touched {
                let tail_len = e.offset.min(TAIL_GUARD) as usize;
                let tail = e.tail(tail_len);
                let mut guard = vec![0u8; tail_len];
                let n = read_full_at(&file, &mut guard, e.offset - tail_len as u64)?;
                self.stats.bytes_read += n as u64;
                let guard_ok = n == tail_len && guard == tail;
                let held_ok = guard_ok
                    && (!touched || self.plant == Some(Plant::SkipHeldCrc) || self.held_crc(&file, e.offset)? == Some(e.crc));
                if held_ok {
                    self.extend(&file, &mut e, size)?;
                    e.mtime = mtime;
                    e.mtime_ns = (md.mtime(), md.mtime_nsec());
                    e.size = size;
                    e.inode = inode;
                    e.file = file; // what was let go is read from the file that is there now, not from one renamed over
                    return Ok((e, if touched { ReadKind::Touched } else { ReadKind::Grown }));
                }
                kind = if guard_ok { ReadKind::Rewrite } else { ReadKind::Guard };
            } else {
                kind = if size < e.offset { ReadKind::Shrunk } else { ReadKind::Rewrite };
            }
        }
        self.next_gen += 1;
        let mut e = Entry {
            mtime,
            mtime_ns: (md.mtime(), md.mtime_nsec()),
            size,
            offset: 0,
            inode,
            crc: 0,
            generation: self.next_gen,
            blocks: Vec::new(),
            starts: Vec::new(),
            held: 0,
            gone: 0,
            file: file.try_clone()?,
            lines: Vec::new(),
            tools: Vec::new(),
        };
        self.extend(&file, &mut e, size)?;
        Ok((e, kind))
    }

    /// `_held_crc`: the CRC-32 of the file's bytes `[0, end)`, or None when it holds fewer.
    fn held_crc(&mut self, file: &File, end: u64) -> io::Result<Option<u32>> {
        let mut buf = vec![0u8; CRC_CHUNK.min(end as usize)];
        let (mut crc, mut at) = (0u32, 0u64);
        while at < end {
            let want = ((end - at) as usize).min(buf.len());
            let n = read_full_at(file, &mut buf[..want], at)?;
            self.stats.bytes_read += n as u64;
            crc = crc32::update(crc, &buf[..n]);
            at += n as u64;
            if n < want {
                return Ok(None);
            }
        }
        Ok(Some(crc))
    }

    /// Read the file from the entry's offset to `size` (the stat's), index its complete lines and hold their bytes.
    fn extend(&mut self, file: &File, e: &mut Entry, size: u64) -> io::Result<()> {
        let mut most = self.piece;
        loop {
            let (at, left) = (e.offset, size.saturating_sub(e.offset) as usize);
            self.extend_by(file, e, left.min(most))?;
            if let Some(keep) = self.keep {
                Store::let_go(e, keep);
            }
            if left <= most {
                return Ok(());
            }
            if e.offset == at {
                most = most.saturating_mul(2); // no line ends in the piece
            }
        }
    }

    fn extend_by(&mut self, file: &File, e: &mut Entry, want: usize) -> io::Result<()> {
        let mut buf = vec![0u8; want];
        let n = read_full_at(file, &mut buf, e.offset)?;
        self.stats.bytes_read += n as u64;
        buf.truncate(n);
        let consumed = scan::scan_chunk(&buf, e.offset, &mut e.lines, &mut e.tools, &mut self.scratch, self.plant)
            .map_err(|err| io::Error::new(io::ErrorKind::InvalidData, format!("{err:?}")))?;
        buf.truncate(consumed);
        e.crc = crc32::update(e.crc, &buf);
        let at = e.offset;
        e.offset += consumed as u64;
        match self.growth {
            Growth::Double if e.held > 0 => e.blocks[0].extend_from_slice(&buf),
            Growth::Double => {
                buf.shrink_to_fit();
                e.blocks = vec![buf];
                e.starts = vec![at];
            }
            Growth::Blocks => {
                if consumed > 0 {
                    if want != self.piece {
                        buf.shrink_to_fit();
                    }
                    e.blocks.push(buf);
                    e.starts.push(at);
                }
                e.lines.shrink_to_fit();
                e.tools.shrink_to_fit();
            }
        }
        e.held += consumed;
        Ok(())
    }
}

/// A summary field of a record.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Field {
    /// The record's `type`.
    Type,
    /// The record's `uuid`.
    Uuid,
    /// The record's `parentUuid`.
    ParentUuid,
    /// The record's `timestamp`.
    Timestamp,
    /// `message.role`, when `message` is an object.
    Role,
}

impl Field {
    pub const ALL: [Field; 5] = [Field::Type, Field::Uuid, Field::ParentUuid, Field::Timestamp, Field::Role];

    pub fn name(self) -> &'static str {
        match self {
            Field::Type => "type",
            Field::Uuid => "uuid",
            Field::ParentUuid => "parentUuid",
            Field::Timestamp => "timestamp",
            Field::Role => "role",
        }
    }

    fn slot(self) -> usize {
        match self {
            Field::Type => scan::F_TYPE,
            Field::Uuid => scan::F_UUID,
            Field::ParentUuid => scan::F_PARENT,
            Field::Timestamp => scan::F_TS,
            Field::Role => scan::F_ROLE,
        }
    }
}

/// A summary field's value: absent (no such key), null, a string, or a value of another kind.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum FieldRef<'a> {
    Absent,
    Null,
    Str(StrRef<'a>),
    Other(Kind),
}

/// A JSON string as the held bytes have it (between its quotes, escapes undecoded).
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct StrRef<'a>(&'a [u8]);

impl<'a> StrRef<'a> {
    pub fn raw(&self) -> &'a [u8] {
        self.0
    }

    /// The string's UTF-16 code units, as Python's `str` holds it (lone surrogates included).
    pub fn units(&self) -> Vec<u16> {
        let mut u = Vec::with_capacity(self.0.len());
        scan::decode_units(self.0, &mut u);
        u
    }

    /// The string, with any lone surrogate replaced by U+FFFD.
    pub fn to_string_lossy(&self) -> String {
        String::from_utf16_lossy(&self.units())
    }

    /// Whether it decodes to `s` (ASCII).
    pub fn eq_ascii(&self, s: &str) -> bool {
        scan::raw_str_eq(self.0, s.as_bytes())
    }

    /// Append `json.dumps(s)` (ensure_ascii) to `out`, exactly as Python writes the decoded `str`.
    pub fn write_json(&self, out: &mut String) {
        out.push('"');
        for u in self.units() {
            match u {
                0x22 => out.push_str("\\\""),
                0x5c => out.push_str("\\\\"),
                0x0a => out.push_str("\\n"),
                0x0d => out.push_str("\\r"),
                0x09 => out.push_str("\\t"),
                0x08 => out.push_str("\\b"),
                0x0c => out.push_str("\\f"),
                0x20..=0x7e => out.push(u as u8 as char),
                _ => {
                    use std::fmt::Write as _;
                    let _ = write!(out, "\\u{u:04x}");
                }
            }
        }
        out.push('"');
    }
}

/// One kept record, borrowed from its entry.
#[derive(Clone, Copy)]
pub struct Line<'a> {
    e: &'a Entry,
    ix: &'a LineIndex,
}

impl<'a> Line<'a> {
    /// The record's byte offset in the file.
    pub fn offset(&self) -> u64 {
        self.ix.off
    }

    /// Its length in bytes, line terminator included.
    pub fn len(&self) -> u32 {
        self.ix.len
    }

    pub fn is_empty(&self) -> bool {
        self.ix.len == 0
    }

    pub fn kind(&self) -> Kind {
        self.ix.kind
    }

    /// The line as the file has it, terminator included.
    pub fn raw(&self) -> &'a [u8] {
        let e = self.e;
        // the block holding the line: lines never span blocks, since each block is whole lines one read consumed
        let b = if e.blocks.len() == 1 { 0 } else { e.starts.partition_point(|&s| s <= self.ix.off) - 1 };
        let at = (self.ix.off - e.starts[b]) as usize;
        &e.blocks[b][at..at + self.ix.len as usize]
    }

    /// The JSON text: the line stripped as `bytes.strip()` strips it.
    pub fn json(&self) -> &'a [u8] {
        let raw = self.raw();
        let (a, b) = scan::py_strip(raw, None);
        &raw[a..b]
    }

    fn span(&self, sp: Span) -> StrRef<'a> {
        StrRef(&self.raw()[sp.start as usize..sp.end as usize])
    }

    pub fn field(&self, f: Field) -> FieldRef<'a> {
        let slot = f.slot();
        match self.ix.tag(slot) {
            scan::T_ABSENT => FieldRef::Absent,
            scan::T_NULL => FieldRef::Null,
            scan::T_STR => FieldRef::Str(self.span(self.ix.fields[slot])),
            scan::T_NUMBER => FieldRef::Other(Kind::Number),
            scan::T_BOOL => FieldRef::Other(Kind::Bool),
            scan::T_OBJECT => FieldRef::Other(Kind::Object),
            _ => FieldRef::Other(Kind::Array),
        }
    }

    /// The ids of `message.content`'s blocks in order: a `tool_use` block's `id`, a `tool_result` block's
    /// `tool_use_id` (string values only).
    pub fn tool_ids(&self) -> impl Iterator<Item = StrRef<'a>> + 'a {
        let line = *self;
        let (a, n) = (self.ix.tools_start as usize, self.ix.tools_len as usize);
        self.e.tools[a..a + n].iter().map(move |&sp| line.span(sp))
    }

    /// The full record, decoded now; the store keeps nothing of it.
    pub fn decode(&self) -> Result<Value, DecodeError> {
        decode::decode(self.json())
    }
}

/// Lines of a file let go of, read again in order: a stretch of the file at a time and not a line.
#[derive(Default)]
pub struct Window {
    of: Option<(u64, u64)>,
    at: u64,
    buf: Vec<u8>,
}

impl Window {
    const STRETCH: usize = 1 << 20;

    /// Line `i` of `e` as the file has it. An error: the file no longer has it there.
    pub fn line<'a>(&'a mut self, e: &'a Entry, i: usize) -> io::Result<&'a [u8]> {
        let l = e.line(i);
        if l.ix.off >= e.gone {
            return Ok(l.raw());
        }
        let (off, len) = (l.ix.off, l.ix.len as usize);
        let whose = Some((e.generation, e.offset));
        if self.of != whose || off < self.at || off + len as u64 > self.at + self.buf.len() as u64 {
            self.buf.resize(len.max(Window::STRETCH.min((e.offset - off) as usize)), 0);
            let n = read_full_at(&e.file, &mut self.buf, off)?;
            self.buf.truncate(n);
            (self.of, self.at) = (whose, off);
        }
        match self.buf.get((off - self.at) as usize..(off - self.at) as usize + len) {
            Some(b) if b.last() == Some(&b'\n') => Ok(b),
            _ => Err(io::Error::new(io::ErrorKind::UnexpectedEof, "the file changed under a line")),
        }
    }

    /// Its record.
    pub fn record(&mut self, e: &Entry, i: usize) -> Result<Value, &'static str> {
        let raw = self.line(e, i).map_err(|_| "a file changed since its read")?;
        let (a, b) = scan::py_strip(raw, None);
        decode::decode(&raw[a..b]).map_err(|e| e.reason())
    }
}

impl Entry {
    /// How many records are held (Python's `len(records)`).
    pub fn records(&self) -> usize {
        self.lines.len()
    }

    /// Line `i` as the file has it, from memory or, once let go, from the file. An error: the file no longer has it there.
    pub fn text(&self, i: usize) -> io::Result<Cow<'_, [u8]>> {
        let l = self.line(i);
        if l.ix.off >= self.gone {
            return Ok(Cow::Borrowed(l.raw()));
        }
        let mut buf = vec![0u8; l.ix.len as usize];
        let n = read_full_at(&self.file, &mut buf, l.ix.off)?;
        if n < buf.len() || buf.last() != Some(&b'\n') {
            return Err(io::Error::new(io::ErrorKind::UnexpectedEof, "the file changed under a line"));
        }
        Ok(Cow::Owned(buf))
    }

    /// The record of line `i`, wherever its bytes are.
    pub fn record(&self, i: usize) -> Option<Value> {
        let raw = self.text(i).ok()?;
        let (a, b) = scan::py_strip(&raw, None);
        decode::decode(&raw[a..b]).ok()
    }

    /// The records of these lines, wherever their bytes are. Lines let go that follow each other are read from the file some at a time, and many
    /// are decoded side by side.
    pub fn records_of(&self, at: &[usize]) -> Vec<Option<Value>> {
        // one short buffer a thread, and no more: macOS keeps large blocks that are given back, and the process would stand at several times its use
        const AHEAD: u64 = 256 << 10;
        let some = |at: &[usize]| {
            let (mut held, mut from) = (Vec::new(), 0);
            at.iter().enumerate().map(|(n, i)| {
                let l = &self.lines[*i];
                if l.off >= self.gone {
                    return self.record(*i);
                }
                let (len, within) = (l.len as u64, |held: &Vec<u8>, from: u64| l.off >= from && l.off + l.len as u64 <= from + held.len() as u64);
                if !within(&held, from) {
                    let near = at.get(n + 1).map(|i| self.lines[*i].off).is_some_and(|o| o >= l.off && o < l.off + AHEAD);
                    held.resize(if near { len.max(AHEAD) } else { len } as usize, 0);
                    let n = read_full_at(&self.file, &mut held, l.off).ok()?;
                    held.truncate(n);
                    from = l.off;
                    if !within(&held, from) {
                        return None;
                    }
                }
                let raw = &held[(l.off - from) as usize..][..l.len as usize];
                if raw.last() != Some(&b'\n') {
                    return None;
                }
                let (a, b) = scan::py_strip(raw, None);
                decode::decode(&raw[a..b]).ok()
            }).collect::<Vec<_>>()
        };
        if at.len() < 128 {
            return some(at);
        }
        let some = &some;
        std::thread::scope(|s| {
            let parts: Vec<_> = at.chunks(at.len().div_ceil(4)).map(|c| s.spawn(move || some(c))).collect();
            parts.into_iter().flat_map(|p| p.join().expect("decoding does not panic")).collect()
        })
    }

    /// A line whose bytes are held (`raw` panics on one let go: `text` is for those).
    pub fn line(&self, i: usize) -> Line<'_> {
        Line { e: self, ix: &self.lines[i] }
    }

    pub fn lines(&self) -> impl Iterator<Item = Line<'_>> {
        self.lines.iter().map(move |ix| Line { e: self, ix })
    }

    /// `st_mtime` as the float Python compares.
    pub fn mtime(&self) -> f64 {
        self.mtime
    }

    /// The mtime as (seconds, nanoseconds).
    pub fn mtime_ns(&self) -> (i64, i64) {
        self.mtime_ns
    }

    /// The size the read's stat saw.
    pub fn size(&self) -> u64 {
        self.size
    }

    /// The offset just past the last complete line (Python's consumed offset).
    pub fn offset(&self) -> u64 {
        self.offset
    }

    pub fn inode(&self) -> u64 {
        self.inode
    }

    /// The CRC-32 of the held bytes `[0, offset)`.
    pub fn crc32(&self) -> u32 {
        self.crc
    }

    /// The generation: new for every read from zero, kept across appends and touches.
    pub fn generation(&self) -> u64 {
        self.generation
    }

    /// Bytes held: the file's `[0, offset)`.
    pub fn bytes_held(&self) -> usize {
        self.held
    }

    /// How many blocks hold them (one under `Growth::Double`).
    pub fn blocks(&self) -> usize {
        self.blocks.len()
    }

    /// The last `n` held bytes (n at most what is held), gathered across blocks: the tail guard's comparison.
    fn tail(&self, n: usize) -> Vec<u8> {
        let mut parts: Vec<&[u8]> = Vec::new();
        let mut need = n;
        for b in self.blocks.iter().rev() {
            if need == 0 {
                break;
            }
            let take = need.min(b.len());
            parts.push(&b[b.len() - take..]);
            need -= take;
        }
        let mut out = Vec::with_capacity(n);
        for p in parts.iter().rev() {
            out.extend_from_slice(p);
        }
        out
    }

    /// The index's size: one `LineIndex` per record plus one span per tool id.
    pub fn index_bytes(&self) -> usize {
        self.lines.len() * std::mem::size_of::<LineIndex>() + self.tools.len() * std::mem::size_of::<Span>()
    }

    /// What the entry's vectors have allocated (held blocks and their table, index and tool table, slack included).
    pub fn allocated_bytes(&self) -> usize {
        self.blocks.iter().map(Vec::capacity).sum::<usize>()
            + self.blocks.capacity() * std::mem::size_of::<Vec<u8>>()
            + self.starts.capacity() * std::mem::size_of::<u64>()
            + self.lines.capacity() * std::mem::size_of::<LineIndex>()
            + self.tools.capacity() * std::mem::size_of::<Span>()
    }
}

#[cfg(test)]
mod tests {
    /// Lines let go and held, few and many, near and far apart, in any order and twice: each is the record `record` gives; and none where the
    /// file lost its end or has other bytes there.
    #[test]
    fn records_read_at_once_are_those_read_one_by_one() {
        use super::*;
        let p = std::env::temp_dir().join(format!("romp-store-at-once-{}.jsonl", std::process::id()));
        let text: String = (0..3000).map(|i| format!("{{\"n\": {i}, \"t\": \"{}\"}}\n", "x".repeat(i * 7919 % 400))).collect();
        fs::write(&p, &text).unwrap();
        let mut store = Store::new();
        store.read(&p);
        store.release(&p, 64 << 10);
        let e = store.get(&p).unwrap();
        assert!(e.gone > 300_000 && e.offset - e.gone > 60_000, "some are let go, some are held");
        let held = e.lines.partition_point(|l| l.off < e.gone);
        let n = |v: &Option<Value>| match v {
            Some(Value::Object(o)) => match o[0].1 { Value::Int(i) => i as usize, _ => usize::MAX },
            _ => usize::MAX,
        };
        for at in [vec![], vec![5], vec![0, 2999], (100..900).collect(), (held - 300..(held + 300).min(3000)).collect(), (0..3000).rev().collect(), (0..3000).step_by(40).collect(), vec![7; 200]] as [Vec<usize>; 8] {
            let got = e.records_of(&at);
            assert_eq!(got.iter().map(n).collect::<Vec<_>>(), at);
            assert!(at.iter().zip(&got).all(|(i, v)| *v == e.record(*i)));
        }
        let size = e.lines[200].off;
        fs::OpenOptions::new().write(true).open(&p).unwrap().set_len(size + 3).unwrap();
        let got = e.records_of(&(0..400).collect::<Vec<_>>());
        assert!(got[..200].iter().all(Option::is_some) && got[200..].iter().all(Option::is_none), "the file's end is gone");
        fs::remove_file(&p).unwrap();
    }

    #[test]
    fn index_entries_stay_compact() {
        assert_eq!(std::mem::size_of::<super::LineIndex>(), 64);
        assert_eq!(std::mem::size_of::<super::Span>(), 8);
    }
}

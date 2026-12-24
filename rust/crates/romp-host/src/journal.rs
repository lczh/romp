//! The journal (kernel/session_host.py's Journal): every record the CLI wrote, one line each, in segment files named by the
//! offset of their first record. Both hosts and the kernel's orphan reader read the same files.
use crate::json::Raw;
use std::collections::{BTreeMap, BTreeSet};
use std::fs::{File, OpenOptions};
use std::io::{self, Read, Write};
use std::os::unix::fs::FileExt;
use std::path::{Path, PathBuf};

pub const SEGMENT_BYTES: u64 = 64 * 1024 * 1024;
pub const GAP_TYPE: &str = "romp-journal-gap";

/// Where a record stands: its segment, its place there, and its length without the newline; a length of 0 is a gap or a record
/// whose segment is gone.
#[derive(Clone, Copy, PartialEq, Debug)]
struct Slot {
    seg: u64,
    pos: u64,
    len: u64,
}
const NONE: Slot = Slot { seg: 0, pos: 0, len: 0 };

pub struct Journal {
    dir: PathBuf,
    segment_bytes: u64,
    pub next: u64,
    pub acked: i64,
    index: Vec<Slot>,
    last: BTreeMap<u64, u64>, // segment -> the last offset in it
    gaps: BTreeSet<u64>,
    seg: u64,
    file: Option<File>,
    pos: u64,
    reading: Option<(u64, File)>,
    unsaved: bool, // gaps.json does not say what `gaps` does
}

fn segments(dir: &Path) -> io::Result<Vec<(u64, PathBuf)>> {
    let mut out = Vec::new();
    for e in std::fs::read_dir(dir)? {
        let e = e?;
        let name = e.file_name();
        let first = name.to_str().and_then(|n| n.strip_prefix("journal-")?.strip_suffix(".jsonl")?.parse().ok());
        if let Some(first) = first {
            out.push((first, e.path()));
        }
    }
    out.sort();
    Ok(out)
}

impl Journal {
    /// The journal of a host that took over: the index rebuilt from the files, the last segment opened for append.
    pub fn reopen(dir: &Path, segment_bytes: u64) -> io::Result<Journal> {
        let text = std::fs::read(dir.join("gaps.json")).unwrap_or_default();
        let gaps = Raw::parse(&text).map(|r| r.items().iter().filter_map(|x| x.text().parse().ok()).collect()).unwrap_or_default();
        let mut j = Journal { dir: dir.to_path_buf(), segment_bytes, next: 0, acked: -1, index: Vec::new(), last: BTreeMap::new(), gaps,
                              seg: 0, file: None, pos: 0, reading: None, unsaved: false };
        let segs = segments(dir)?;
        let mut end = 0;
        for (first, path) in &segs {
            while j.next < *first {
                j.push(NONE);
            }
            end = 0;
            let mut len = 0;
            let mut f = File::open(path)?;
            let mut buf = vec![0u8; 1 << 18];
            loop {
                let n = f.read(&mut buf)?;
                if n == 0 {
                    break;
                }
                let mut from = 0;
                while let Some(at) = buf[from..n].iter().position(|c| *c == b'\n') {
                    len += at as u64;
                    j.found(*first, end, len);
                    end += len + 1;
                    len = 0;
                    from += at + 1;
                }
                len += (n - from) as u64;
            }
            if len > 0 {
                j.found(*first, end, len); // a last line without its newline
                end += len;
            }
        }
        if let Some((first, _)) = segs.last() {
            j.skip_gaps(*first, end);
            j.seg = *first;
        }
        j.open(j.seg)?;
        Ok(j)
    }

    fn push(&mut self, s: Slot) {
        self.index.push(s);
        self.next += 1;
    }

    fn skip_gaps(&mut self, seg: u64, pos: u64) {
        while self.gaps.contains(&self.next) {
            self.last.insert(seg, self.next);
            self.push(Slot { seg, pos, len: 0 });
        }
    }

    fn found(&mut self, seg: u64, pos: u64, len: u64) {
        self.skip_gaps(seg, pos);
        self.last.insert(seg, self.next);
        self.push(Slot { seg, pos, len });
    }

    fn path(&self, seg: u64) -> PathBuf {
        self.dir.join(format!("journal-{seg}.jsonl"))
    }

    fn open(&mut self, seg: u64) -> io::Result<()> {
        self.file = None;
        self.seg = seg;
        let f = OpenOptions::new().create(true).append(true).open(self.path(seg))?;
        self.pos = f.metadata()?.len();
        self.file = Some(f);
        Ok(())
    }

    /// One record at the end. On a failure nothing has moved: the file is cut back to where it was, or left behind for a fresh
    /// segment when it will not be cut.
    pub fn append(&mut self, record: &str, result: bool) -> io::Result<u64> {
        let off = self.next;
        let mut line = Vec::with_capacity(record.len() + 1);
        line.extend_from_slice(record.as_bytes());
        line.push(b'\n');
        let Some(f) = self.file.as_mut() else {
            self.open(off)?;
            return Err(io::Error::other("no segment"));
        };
        if let Err(e) = f.write_all(&line) {
            if f.set_len(self.pos).is_err() {
                let _ = self.open(off);
            }
            return Err(e);
        }
        self.last.insert(self.seg, off);
        self.push(Slot { seg: self.seg, pos: self.pos, len: record.len() as u64 });
        self.pos += line.len() as u64;
        if result {
            self.turn_boundary();
        }
        Ok(off)
    }

    /// The record at `off` could not be written, nor a word in its place: the numbering goes on, and gaps.json says so.
    pub fn note_gap(&mut self, off: u64) {
        if off != self.next {
            return;
        }
        self.gaps.insert(off);
        self.last.insert(self.seg, off);
        self.push(Slot { seg: self.seg, pos: self.pos, len: 0 });
        self.unsaved = true;
        self.save_gaps();
    }

    /// Whether the files alone tell every record's number: a gap the disk would not take is known only here, and a host that
    /// read the files without it would number every record after it one short.
    pub fn save_gaps(&mut self) -> bool {
        if !self.unsaved {
            return true;
        }
        let list = self.gaps.iter().map(u64::to_string).collect::<Vec<_>>().join(", ");
        let tmp = self.dir.join("gaps.json.tmp");
        self.unsaved = std::fs::write(&tmp, format!("[{list}]")).and_then(|()| std::fs::rename(&tmp, self.dir.join("gaps.json"))).is_err();
        if self.unsaved {
            let _ = std::fs::remove_file(&tmp);
        }
        !self.unsaved
    }

    fn turn_boundary(&mut self) {
        if self.pos >= self.segment_bytes {
            let _ = self.open(self.next);
        }
        let done: Vec<(u64, u64)> = self.last.iter().map(|(s, l)| (*s, *l)).filter(|(s, l)| *s != self.seg && *l as i64 <= self.acked).collect();
        for (seg, last) in done {
            let _ = std::fs::remove_file(self.path(seg));
            self.index[seg as usize..=last as usize].fill(NONE);
            self.last.remove(&seg);
        }
    }

    pub fn ack(&mut self, off: i64) {
        if off > self.acked {
            self.acked = off.min(self.next as i64 - 1);
        }
    }

    /// The record at `off`, or None for a gap, a gap's marker or a record whose segment is gone.
    pub fn read(&mut self, off: u64) -> Option<String> {
        let s = *self.index.get(off as usize)?;
        if s.len == 0 {
            return None;
        }
        if self.reading.as_ref().is_none_or(|(seg, _)| *seg != s.seg) {
            self.reading = Some((s.seg, File::open(self.path(s.seg)).ok()?));
        }
        let mut buf = vec![0u8; s.len as usize];
        self.reading.as_ref()?.1.read_exact_at(&mut buf, s.pos).ok()?;
        let r = Raw::parse(&buf)?;
        if !r.is_object() || r.get("type").and_then(Raw::string).as_deref() == Some(GAP_TYPE) {
            return None;
        }
        String::from_utf8(buf).ok()
    }

    /// Nothing is being replayed: the segment last read need not stay open.
    pub fn rest(&mut self) {
        self.reading = None;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn dir(name: &str) -> PathBuf {
        let d = std::env::temp_dir().join(format!("romp-host-{}-{name}", std::process::id()));
        let _ = std::fs::remove_dir_all(&d);
        std::fs::create_dir_all(&d).unwrap();
        d
    }

    #[test]
    fn a_reopened_journal_is_the_live_one_across_gaps_rotation_and_deleted_segments() {
        let d = dir("oracle");
        let mut j = Journal::reopen(&d, 40).unwrap();
        let mut seed = 7u64;
        for n in 0..400u64 {
            seed = seed.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
            match seed >> 61 {
                0 => j.note_gap(n),
                1 => {
                    j.append(&format!("{{\"type\":\"{GAP_TYPE}\",\"offset\":{n}}}"), false).unwrap();
                }
                k => {
                    j.append(&format!("{{\"type\":\"x\",\"n\":{n}}}"), k == 2).unwrap();
                }
            }
            if seed >> 58 & 7 == 0 {
                j.ack(n as i64 - 3);
            }
            if n % 23 == 0 {
                let r = Journal::reopen(&d, 40).unwrap();
                assert_eq!((r.next, r.seg, r.pos, &r.index), (j.next, j.seg, j.pos, &j.index), "after {n}");
                assert_eq!(r.last, j.last);
            }
        }
        assert!(j.last.len() > 1 && !d.join("journal-0.jsonl").exists());
        let kept: Vec<u64> = (0..j.next).filter(|n| j.read(*n).is_some()).collect();
        for n in &kept {
            assert_eq!(j.read(*n).unwrap(), format!("{{\"type\":\"x\",\"n\":{n}}}"));
        }
        assert!(kept.len() > 10);
        std::fs::remove_dir_all(&d).unwrap();
    }

    #[test]
    fn an_empty_directory_starts_at_zero_and_an_ack_never_passes_the_end() {
        let d = dir("empty");
        let mut j = Journal::reopen(&d, SEGMENT_BYTES).unwrap();
        assert_eq!((j.next, j.read(0)), (0, None));
        j.append("{}", true).unwrap();
        j.ack(99);
        assert_eq!(j.acked, 0);
        std::fs::remove_dir_all(&d).unwrap();
    }
}

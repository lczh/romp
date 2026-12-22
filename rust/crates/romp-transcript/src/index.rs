//! The index-only read (rust/SPIKE.md, step M1, 2026-12-21): where every record of a transcript sits, and nothing else.
//!
//! The spike's store (store.rs) holds a file's bytes, about one byte of memory per file byte, and failed the memory gate
//! on real transcripts. This pass holds none: it reads the file in chunks and returns each kept record's byte offset,
//! length and CRC-32, 20 bytes a record. The caller decodes a record from the file when it is asked for and proves the
//! bytes by the CRC. Which lines are records is `scan::scan_chunk`'s answer, held equal to Python's `json.loads`.

use std::fs::File;
use std::io;
use std::os::unix::fs::FileExt;

use crate::crc32;
use crate::scan::{Scratch, ScanError, scan_chunk};

/// Bytes pulled per read. A line longer than this grows the buffer to hold it.
const CHUNK: usize = 4 << 20;

#[derive(Debug, Default)]
pub struct Index {
    /// (byte offset, byte length) per record, flattened: Python's `offsets` array, value for value.
    pub offs: Vec<i64>,
    /// CRC-32 of each record's bytes, as `offs` delimits them.
    pub crcs: Vec<u32>,
    /// The offset just past the last complete line.
    pub consumed: u64,
    /// The bytes read, a trailing partial line included.
    pub seen: u64,
    /// The CRC-32 of `start..consumed`, continued from the caller's.
    pub crc: u32,
}

/// Index `file` from `start` for at most `limit` bytes (the size the caller's stat saw: a line crossing it is a partial,
/// left for the next read). Reads by position, so the file's own cursor does not move.
pub fn index_file(file: &File, start: u64, limit: u64, crc: u32) -> io::Result<Index> {
    index_with(file, start, limit, crc, CHUNK)
}

fn index_with(file: &File, start: u64, limit: u64, crc: u32, chunk: usize) -> io::Result<Index> {
    let mut out = Index { consumed: start, crc, ..Index::default() };
    let (mut lines, mut tools, mut sc) = (Vec::new(), Vec::new(), Scratch::default());
    let mut buf: Vec<u8> = Vec::new();
    let mut held = 0; // bytes of a partial line carried to the front of `buf`
    loop {
        let want = (limit - out.seen).min(chunk as u64) as usize;
        if want == 0 {
            break;
        }
        if buf.len() < held + want {
            buf.resize(held + want, 0);
        }
        let got = match file.read_at(&mut buf[held..held + want], start + out.seen) {
            Ok(0) => break,
            Ok(n) => n,
            Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
            Err(e) => return Err(e),
        };
        out.seen += got as u64;
        let have = held + got;
        // Only the new bytes can hold a newline: a long partial line is not searched again on every read.
        if !buf[held..have].contains(&b'\n') {
            held = have;
            continue;
        }
        let used = scan_chunk(&buf[..have], out.consumed, &mut lines, &mut tools, &mut sc, None)
            .map_err(|ScanError::LineTooLong(n)| io::Error::new(io::ErrorKind::InvalidData, format!("a line of {n} bytes")))?;
        for l in &lines {
            let at = (l.off - out.consumed) as usize;
            out.offs.push(l.off as i64);
            out.offs.push(l.len as i64);
            out.crcs.push(crc32::update(0, &buf[at..at + l.len as usize]));
        }
        out.crc = crc32::update(out.crc, &buf[..used]);
        out.consumed += used as u64;
        lines.clear();
        tools.clear();
        buf.copy_within(used..have, 0);
        held = have - used;
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;

    fn temp(bytes: &[u8], tag: &str) -> File {
        let p = std::env::temp_dir().join(format!("romp-index-{}-{tag}", std::process::id()));
        File::create(&p).unwrap().write_all(bytes).unwrap();
        let f = File::open(&p).unwrap();
        std::fs::remove_file(&p).unwrap();
        f
    }

    #[test]
    fn every_chunk_size_gives_the_same_index() {
        let body = b"{\"a\":1}\r{\"b\":2}\r\nnot json\n\n  {\"c\":\"caf\xc3\xa9\"} \n[1,2]\n{\"d\":3}";
        let f = temp(body, "chunks");
        let whole = index_with(&f, 0, body.len() as u64, 0, 1 << 20).unwrap();
        assert_eq!(whole.offs.len(), 8, "four records; the last line has no newline yet");
        assert_eq!(whole.consumed as usize, body.len() - 7);
        assert_eq!(whole.seen as usize, body.len());
        assert_eq!(whole.crc, crc32::update(0, &body[..body.len() - 7]));
        for (i, w) in whole.offs.chunks(2).enumerate() {
            assert_eq!(whole.crcs[i], crc32::update(0, &body[w[0] as usize..(w[0] + w[1]) as usize]));
        }
        for chunk in 1..body.len() {
            let got = index_with(&f, 0, body.len() as u64, 0, chunk).unwrap();
            assert_eq!((got.offs, got.crcs, got.consumed, got.seen, got.crc),
                       (whole.offs.clone(), whole.crcs.clone(), whole.consumed, whole.seen, whole.crc), "chunk {chunk}");
        }
    }

    #[test]
    fn a_limit_and_a_start_bound_the_read() {
        let body = b"{\"a\":1}\n{\"b\":2}\n{\"c\":3}\n";
        let f = temp(body, "limit");
        let cut = index_file(&f, 0, 12, 0).unwrap();
        assert_eq!((cut.offs, cut.consumed, cut.seen), (vec![0, 8], 8, 12), "a line crossing the limit is a partial");
        let rest = index_file(&f, 8, 1000, cut.crc).unwrap();
        assert_eq!((rest.offs, rest.consumed), (vec![8, 8, 16, 8], 24));
        assert_eq!(rest.crc, crc32::update(0, body), "the checksum continues across reads");
        assert_eq!(index_file(&f, 24, 0, 7).unwrap().crc, 7);
    }
}

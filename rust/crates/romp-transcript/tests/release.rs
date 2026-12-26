//! A store that reads in pieces and lets its bytes go answers every line as one that holds the file whole.
use romp_transcript::{ReadKind, Store, Window};
use std::io::Write;
use std::path::PathBuf;

struct Rng(u64);
impl Rng {
    fn below(&mut self, n: u64) -> u64 {
        self.0 = self.0.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
        (self.0 >> 33) % n
    }
}

fn line(r: &mut Rng, n: u64) -> Vec<u8> {
    match r.below(12) {
        0 => b"\n".to_vec(),
        1 => b"not json\n".to_vec(),
        2 => b"  \t\n".to_vec(),
        k => format!("{{\"type\":\"user\",\"n\":{n},\"t\":\"{}\"}}\n", "é".repeat(r.below(if k == 3 { 3000 } else { 40 }) as usize)).into_bytes(),
    }
}

fn file(name: &str) -> PathBuf {
    let p = std::env::temp_dir().join(format!("romp-release-{}-{name}", std::process::id()));
    let _ = std::fs::remove_file(&p);
    p
}

fn same(a: &Store, b: &Store, p: &PathBuf, why: &str) {
    let (a, b) = (a.get(p).unwrap(), b.get(p).unwrap());
    assert_eq!((a.records(), a.offset(), a.crc32()), (b.records(), b.offset(), b.crc32()), "{why}");
    for i in 0..a.records() {
        assert_eq!(&*a.text(i).unwrap(), b.line(i).raw(), "{why}: line {i}");
        assert_eq!(a.record(i), b.line(i).decode().ok(), "{why}: record {i}");
    }
}

#[test]
fn pieces_and_released_bytes_answer_as_the_whole() {
    for seed in 0..40 {
        let mut r = Rng(seed * 7919 + 1);
        let p = file(&format!("a{seed}"));
        let piece = 1 + r.below(900) as usize;
        // every other one lets go as it reads
        let (mut whole, mut lean) = (Store::new(), if seed % 2 == 0 { Store::in_pieces(piece) } else { Store::thrifty(piece, r.below(700) as usize) });
        let mut window = Window::default();
        for step in 0..12 {
            let mut f = std::fs::OpenOptions::new().create(true).append(true).open(&p).unwrap();
            for n in 0..r.below(30) {
                f.write_all(&line(&mut r, n)).unwrap();
            }
            drop(f);
            let (a, b) = (lean.read(&p), whole.read(&p));
            assert_eq!(a, b, "seed {seed} step {step}: read as the same kind");
            same(&lean, &whole, &p, &format!("seed {seed} step {step} read"));
            lean.release(&p, r.below(2000) as usize);
            same(&lean, &whole, &p, &format!("seed {seed} step {step} released"));
            let (a, b) = (lean.get(&p).unwrap(), whole.get(&p).unwrap());
            // in order as a first read goes, then anywhere
            for i in (0..a.records()).chain((0..a.records()).map(|_| r.below(a.records() as u64) as usize).collect::<Vec<_>>()) {
                assert_eq!(window.line(a, i).unwrap(), b.line(i).raw(), "seed {seed} step {step}: line {i} through the window");
                assert_eq!(window.record(a, i).ok(), b.record(i));
            }
            if r.below(4) == 0 {
                assert!(lean.whole(&p));
                same(&lean, &whole, &p, &format!("seed {seed} step {step} held again"));
                assert_eq!(lean.get(&p).unwrap().bytes_held() as u64, whole.get(&p).unwrap().offset());
            }
        }
        std::fs::remove_file(&p).unwrap();
    }
}

#[test]
fn a_file_cut_short_or_rewritten_is_never_answered_from() {
    let p = file("b");
    let text = |c: char| (0..200).map(|n| format!("{{\"n\":{n},\"c\":\"{c}\"}}\n")).collect::<String>();
    std::fs::write(&p, text('a')).unwrap();
    let mut s = Store::in_pieces(512);
    s.read(&p);
    s.release(&p, 100);
    assert!(s.get(&p).unwrap().bytes_held() < 400);
    std::fs::OpenOptions::new().write(true).open(&p).unwrap().set_len(50).unwrap();
    assert!(s.get(&p).unwrap().text(100).is_err(), "past the new end");
    assert!(s.get(&p).unwrap().record(100).is_none());
    assert!(!s.whole(&p));
    std::fs::write(&p, text('b')).unwrap();
    assert!(!s.whole(&p), "the same length, other bytes");
    assert_ne!(s.read(&p), ReadKind::Hit);
    assert!(s.whole(&p));
    assert!(s.get(&p).unwrap().record(100).is_some());
    std::fs::remove_file(&p).unwrap();
}

/// A writer that prunes a log by renaming a new file over it: where that is read as the old one grown, a line let go is read from the
/// file that is there now.
#[test]
fn a_line_let_go_is_read_from_the_file_renamed_over_it() {
    let dir = std::env::temp_dir().join(format!("romp-renamed-{}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    let (log, next) = (dir.join("log.jsonl"), dir.join("next"));
    let body = |n: usize| (0..n).map(|i| format!("{{\"i\": {i}}}\n")).collect::<String>();
    std::fs::write(&log, body(3)).unwrap();
    let mut store = romp_transcript::Store::new();
    store.read(&log);
    std::fs::write(&next, body(2000)).unwrap();
    std::fs::rename(&next, &log).unwrap();
    assert_eq!(store.read(&log), romp_transcript::ReadKind::Grown);
    store.release(&log, 0);
    let e = store.get(&log).unwrap();
    assert_eq!(e.records(), 2000);
    assert!((0..2000).all(|i| e.record(i).is_some_and(|v| romp_json::dumps(&v) == format!("{{\"i\": {i}}}"))));
    std::fs::remove_dir_all(&dir).unwrap();
}

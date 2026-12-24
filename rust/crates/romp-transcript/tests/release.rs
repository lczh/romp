//! A store that reads in pieces and lets its bytes go answers every line as one that holds the file whole.
use romp_transcript::{ReadKind, Store};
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
        let (mut whole, mut lean) = (Store::new(), Store::in_pieces(1 + r.below(900) as usize));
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

//! `romp-spike live DIR [--plant NAME]` (rust/SPIKE.md, M2.4): each parse case of dump_graph.py replayed as files that grow. The
//! leaf is written in steps cut at random bytes, mid-line included, with its states rows and postal log growing beside it; now and
//! then another file grows, the leaf is cut back, or nothing moves but the clock. After every step the live tree must be the text a
//! cold parse gives for the same files (`tree::parse`, itself compared with Python by `romp-spike graph`).

use crate::graph_cmd::{field, list, text};
use romp_events::live::{Live, Plant};
use romp_events::tree::{self, Parse, postal_index};
use romp_json::{Value, dumps};
use romp_transcript::{Store, decode};
use romp_views::record::Num;
use std::collections::BTreeMap;
use std::io::Write;
use std::path::Path;
use std::process::ExitCode;
use std::time::{Duration, Instant};

const USAGE: &str = "usage: romp-spike live DIR [--plant keep-atoms|keep-repairs|ignore-repeat|deaf]\n       romp-spike live --time SRC WORK [--appends K]";

/// xorshift64*, seeded by the case's number.
struct Rng(u64);

impl Rng {
    fn below(&mut self, n: usize) -> usize {
        self.0 ^= self.0 >> 12;
        self.0 ^= self.0 << 25;
        self.0 ^= self.0 >> 27;
        (self.0.wrapping_mul(0x2545_F491_4F6C_DD1D) >> 33) as usize % n.max(1)
    }
}

/// `path` holding `body[..to]`: appended to when it holds a shorter part, written anew otherwise.
fn grow(path: &Path, body: &[u8], from: usize, to: usize) -> std::io::Result<()> {
    if to > from && from > 0 {
        std::fs::OpenOptions::new().append(true).open(path)?.write_all(&body[from..to])
    } else if to != from || !path.exists() {
        std::fs::write(path, &body[..to])
    } else {
        Ok(())
    }
}

/// One transcript's last K lines appended to a copy one at a time, an update each: milliseconds, as one JSON line.
/// tools/rust-spike/time_live.py runs Python's fold the same way.
fn time(src: &Path, work: &Path, k: usize) -> Result<(), String> {
    let io = |e: std::io::Error| e.to_string();
    let body = std::fs::read(src).map_err(io)?;
    let ends: Vec<usize> = body.iter().enumerate().filter(|(_, b)| **b == b'\n').map(|(i, _)| i + 1).collect();
    let k = k.min(ends.len() / 2);
    let mut at = ends[ends.len() - 1 - k];
    std::fs::write(work, &body[..at]).map_err(io)?;
    let leaf = work.to_string_lossy().into_owned();
    let p = Parse {
        leaf: &leaf,
        files: None,
        rompuuid: None,
        name: None,
        color: "#123456",
        dir: None,
        states: &[],
        postal: &[],
        now: None,
        sdk_human: true,
        leaf_override: None,
        plant: None,
    };
    let postal = postal_index(&[]).map_err(|e| e.0.to_string())?;
    let (mut store, mut live) = (Store::new(), Live::default());
    let mut ms = Vec::new();
    for i in 0..=k {
        if i > 0 {
            let to = ends[ends.len() - 1 - k + i];
            grow(work, &body, at, to).map_err(io)?;
            at = to;
        }
        let t0 = Instant::now();
        let t = live.update(&mut store, &p, &postal, 1).map_err(|e| e.0.to_string())?;
        ms.push(t0.elapsed().as_secs_f64() * 1000.0);
        std::hint::black_box(t.turns.len());
    }
    let first = ms.remove(0);
    ms.sort_by(f64::total_cmp);
    println!(
        "{{\"mb\": {:.1}, \"records\": {}, \"first\": {first:.2}, \"median\": {:.3}, \"p90\": {:.3}, \"max\": {:.3}, \"cold\": {}}}",
        body.len() as f64 / 1e6,
        ends.len(),
        ms[ms.len() / 2],
        ms[ms.len() * 9 / 10],
        ms[ms.len() - 1],
        live.stats.cold
    );
    Ok(())
}

pub fn cmd(args: &[String]) -> ExitCode {
    if let [f, src, work, rest @ ..] = args
        && f == "--time"
    {
        let k = rest.get(1).and_then(|k| k.parse().ok()).unwrap_or(200);
        return match time(Path::new(src), Path::new(work), k) {
            Ok(()) => ExitCode::SUCCESS,
            Err(e) => {
                eprintln!("romp-spike: {e}");
                ExitCode::from(2)
            }
        };
    }
    let (dir, plant) = match args {
        [d] => (Path::new(d), None),
        [d, f, n] if f == "--plant" && Plant::parse(n).is_some() => (Path::new(d), Plant::parse(n)),
        _ => {
            eprintln!("{USAGE}");
            return ExitCode::from(2);
        }
    };
    let tmp = std::env::temp_dir().join(format!("romp-live-{}", std::process::id()));
    let out = run(dir, &tmp, plant);
    let _ = std::fs::remove_dir_all(&tmp);
    match out {
        Ok(true) => ExitCode::SUCCESS,
        Ok(false) => ExitCode::from(1),
        Err(e) => {
            eprintln!("romp-spike: {e}");
            ExitCode::from(2)
        }
    }
}

fn run(dir: &Path, tmp: &Path, plant: Option<Plant>) -> Result<bool, String> {
    let io = |e: std::io::Error| e.to_string();
    let body = std::fs::read_to_string(dir.join("cases.jsonl")).map_err(io)?;
    let (mut cases, mut steps, mut trees, mut bad) = (0usize, 0usize, 0usize, 0usize);
    let (mut updates, mut cold, mut made, mut held) = (0u64, 0u64, 0u64, 0u64);
    let (mut live_time, mut cold_time) = (Duration::ZERO, Duration::ZERO);
    let mut kinds: BTreeMap<&str, usize> = BTreeMap::new();
    for (n, line) in body.lines().enumerate() {
        let Ok(case) = decode(line.as_bytes()) else { continue };
        let Some(a) = field(&case, "parse") else { continue };
        cases += 1;
        let root = tmp.join(n.to_string());
        let files: Vec<&str> = list(field(&case, "files")).iter().filter_map(|v| text(Some(v))).collect();
        let leaf = text(field(&case, "leaf")).unwrap_or("");
        let mut bodies: BTreeMap<&str, (Vec<u8>, usize)> = BTreeMap::new(); // each file's bytes and how many are written
        for f in files.iter().copied().chain([leaf]) {
            if let Ok(b) = std::fs::read(dir.join(f)) {
                bodies.insert(f, (b, 0));
            }
        }
        let mut rng = Rng(0x9E37_79B9_7F4A_7C15 ^ (n as u64 + 1).wrapping_mul(0xD6E8_FEB8_6659_FD93));
        for (f, (b, at)) in &mut bodies {
            let to = if *f == leaf { rng.below(b.len() / 2 + 1) } else { b.len() - if rng.below(4) == 0 { rng.below(b.len()) } else { 0 } };
            std::fs::create_dir_all(root.join(f).parent().expect("a file has a directory")).map_err(io)?;
            grow(&root.join(f), b, 0, to).map_err(io)?;
            *at = to;
        }
        let here = |f: &str| root.join(f).to_string_lossy().into_owned();
        let (paths, leaf_path) = (files.iter().map(|f| here(f)).collect::<Vec<_>>(), here(leaf));
        let (states, postal) = (list(field(a, "states")), list(field(a, "postal")));
        let (mut s, mut m, mut version) = (rng.below(states.len() + 1), rng.below(postal.len() + 1), 1u64);
        let now = match field(a, "now") {
            Some(Value::Int(i)) => Some(Num::Int(*i)),
            Some(Value::Float(f)) => Some(Num::Float(*f)),
            _ => None,
        };
        let (mut store, mut live) = (Store::new(), Live::default());
        live.plant = plant;
        let (mut clock, mut same) = (0, false); // `same`: nothing moved since the last step but the postal log
        for step in 0..9 {
            let p = Parse {
                leaf: &leaf_path,
                files: (field(a, "alone") != Some(&Value::Bool(true))).then_some(paths.as_slice()),
                rompuuid: text(field(a, "rompuuid")),
                name: text(field(a, "name")),
                color: "#123456",
                dir: text(field(a, "dir")),
                states: &states[..s],
                postal: &postal[..m],
                now: now.map(|n| if let Num::Int(i) = n { Num::Int(i + clock) } else { n }),
                sdk_human: field(a, "sdk") == Some(&Value::Bool(true)),
                leaf_override: text(field(&case, "override")).filter(|_| clock % 3 != 1),
                plant: None,
            };
            let index = postal_index(p.postal);
            let t0 = Instant::now();
            let got = index.and_then(|x| live.kept(&mut store, &p, &x, version, same));
            let t1 = Instant::now();
            let want = tree::parse(&mut Store::new(), &p);
            live_time += t1 - t0;
            cold_time += t1.elapsed();
            steps += 1;
            let wrong = match (&got, &want) {
                (Ok(g), Ok(w)) => {
                    trees += 1;
                    held += w.turns.iter().map(|t| t.atoms.len() as u64).sum::<u64>();
                    let (g, w) = (dumps(&g.to_value()), dumps(&w.to_value()));
                    (g != w).then(|| {
                        let i = g.bytes().zip(w.bytes()).position(|(a, b)| a != b).unwrap_or(g.len().min(w.len()));
                        let show = |x: &str| x.get(i.saturating_sub(150)..).map_or("", |x| x).chars().take(330).collect::<String>();
                        format!("byte {i}\n    cold ...{}\n    live ...{}", show(&w), show(&g))
                    })
                }
                (Err(g), Err(w)) => (g != w).then(|| format!("refused for {:?} against {:?}", g.0, w.0)),
                (g, w) => Some(format!("cold refused {:?}, live refused {:?}", w.as_ref().err(), g.as_ref().err())),
            };
            if let Some(w) = wrong {
                bad += 1;
                if bad <= 5 {
                    println!("case {n} step {step}: {w}");
                }
            }
            // the next step
            let mut kind = "the leaf grows";
            let whole = bodies.get(leaf).map_or(0, |(b, _)| b.len());
            let x = rng.below(20);
            if x == 0 {
                kind = "the leaf is cut back";
                if let Some((b, at)) = bodies.get_mut(leaf).filter(|(_, at)| *at > 0) {
                    let to = rng.below(*at);
                    std::fs::write(root.join(leaf), &b[..to]).map_err(io)?;
                    *at = to;
                }
            } else if x == 1 {
                kind = "another file grows";
                if let Some((f, (b, at))) = bodies.iter_mut().find(|(f, (b, at))| **f != leaf && *at < b.len()) {
                    let to = *at + 1 + rng.below(b.len() - *at);
                    grow(&root.join(f), b, *at, to).map_err(io)?;
                    *at = to;
                }
            } else if x == 2 {
                kind = "only the clock moves";
            } else if x < 7 {
                kind = "only letters come";
            } else if let Some((b, at)) = bodies.get_mut(leaf) {
                let to = if step == 7 { whole } else { (*at + rng.below(whole / 5 + 2)).min(whole) };
                grow(&root.join(leaf), b, *at, to).map_err(io)?;
                *at = to;
            }
            *kinds.entry(kind).or_default() += 1;
            same = (3..7).contains(&x);
            clock += i64::from(!same);
            if x != 2 {
                if !same {
                    s = (s + rng.below(3)).min(states.len());
                }
                // a log written anew may lack letters it had
                let more = if same && rng.below(6) == 0 { rng.below(m + 1) } else { (m + rng.below(3)).min(postal.len()) };
                version += u64::from(more != m);
                m = more;
            }
        }
        let st = live.stats;
        (updates, cold, made) = (updates + st.updates, cold + st.cold, made + st.atoms_made);
        let _ = std::fs::remove_dir_all(&root);
    }
    println!("live: {cases} cases, {steps} steps, {trees} trees compared, {bad} different; {kinds:?}");
    println!(
        "  {updates} updates, {cold} from nothing; {made} atoms made for {held} in the trees; live {:.3} s, cold {:.3} s",
        live_time.as_secs_f64(),
        cold_time.as_secs_f64()
    );
    Ok(bad == 0 && trees > 0)
}

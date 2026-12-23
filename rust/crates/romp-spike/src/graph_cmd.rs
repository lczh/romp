//! `romp-spike graph DIR|CASES.jsonl [--plant NAME]` (rust/SPIKE.md, M2.1): the conversation graph against the
//! cases tools/rust-spike/dump_graph.py wrote. Every case is equal, different (a failure), or refused; a refusal is counted
//! by its reason, and a case where Python raised must be refused.

use romp_events::atoms::{self, Ask};
use romp_events::author::Postal;
use romp_events::graph::{Graph, Input, Plant};
use romp_events::tree;
use romp_views::record::Num;
use romp_json::{Value, dumps};
use romp_transcript::{Store, decode};
use std::collections::BTreeMap;
use std::path::Path;
use std::process::ExitCode;

const USAGE: &str = "usage: romp-spike graph DIR|CASES.jsonl [--plant no-batch|no-select|repeat-moves|last-stdout|\
arm-at-boundary|at-send|first-marker|keep-twin|\
match-far|idle-before|boundary-joins|interrupt-open]";

/// Rust's tree against the case's: the fields beside the turns, then turn by turn, a large one by its SHA-1.
fn tree_differs(want: &Value, got: &Value) -> Option<String> {
    let Value::Object(g) = got else { return Some("not a tree".into()) };
    let head = Value::Object(g.iter().filter(|(k, _)| k != "turns").cloned().collect());
    let w = field(want, "head").unwrap_or(&Value::Null);
    if dumps(w) != dumps(&head) {
        return Some(format!("beside the turns: {}", where_differs(w, &head)));
    }
    let (rows, turns) = (list(field(want, "turns")), list(field(got, "turns")));
    for (i, (w, g)) in rows.iter().zip(turns).enumerate() {
        let (a, b) = (dumps(w), dumps(g));
        let same = text(field(w, "sha1")).map_or(a == b, |h| romp_views::sha1::hex(b.as_bytes()) == h);
        if !same {
            return Some(format!("turn {i}:\n    python {a:.700}\n    rust   {b:.700}"));
        }
    }
    (rows.len() != turns.len()).then(|| format!("{} turns against {}", rows.len(), turns.len()))
}

/// Rust's atoms against the case's: a large one is there by the SHA-1 of its text. The first difference, or None.
fn atoms_differ(want: &Value, got: &[Value], carry: &Value) -> Option<String> {
    let rows = list(field(want, "atoms"));
    for (i, (w, g)) in rows.iter().zip(got).enumerate() {
        let same = match text(field(w, "sha1")) {
            Some(h) => romp_views::sha1::hex(dumps(g).as_bytes()) == h,
            None => dumps(w) == dumps(g), // the text: a NaN is not equal to itself
        };
        if !same {
            return Some(format!("atom {i}:\n    python {:.600}\n    rust   {:.600}", dumps(w), dumps(g)));
        }
    }
    if rows.len() != got.len() {
        let next = rows.get(got.len()).or(got.get(rows.len())).map(dumps).unwrap_or_default();
        return Some(format!("{} atoms against {}; the first unmatched {next:.400}", rows.len(), got.len()));
    }
    let w = field(want, "carry").unwrap_or(&Value::Null);
    (w != carry).then(|| format!("the carry: {}", where_differs(w, carry)))
}

pub(crate) fn field<'a>(v: &'a Value, k: &str) -> Option<&'a Value> {
    match v {
        Value::Object(o) => o.iter().find(|(n, _)| n == k).map(|(_, v)| v),
        _ => None,
    }
}

pub(crate) fn text(v: Option<&Value>) -> Option<&str> {
    match v {
        Some(Value::Str(s)) => Some(s),
        _ => None,
    }
}

pub(crate) fn list(v: Option<&Value>) -> &[Value] {
    match v {
        Some(Value::Array(a)) => a,
        _ => &[],
    }
}

/// The first field that differs, and the first row in it when both are lists.
fn where_differs(want: &Value, got: &Value) -> String {
    let (Value::Object(w), Value::Object(g)) = (want, got) else { return "not two objects".into() };
    for ((k, a), (k2, b)) in w.iter().zip(g) {
        if k != k2 {
            return format!("field {k} against {k2}");
        }
        if a != b {
            let (x, y) = (list(Some(a)), list(Some(b)));
            return match x.iter().zip(y).position(|(p, q)| p != q) {
                Some(i) => format!("{k}[{i}]: python {} rust {}", dumps(&x[i]), dumps(&y[i])),
                None => format!("{k}: python {:.200} rust {:.200}", dumps(a), dumps(b)),
            };
        }
    }
    "field count".into()
}

pub fn cmd(args: &[String]) -> ExitCode {
    let (path, plant, atom_plant, tree_plant) = match args {
        [p] => (p, None, None, None),
        [p, f, n] if f == "--plant" && Plant::parse(n).is_some() => (p, Plant::parse(n), None, None),
        [p, f, n] if f == "--plant" && atoms::Plant::parse(n).is_some() => (p, None, atoms::Plant::parse(n), None),
        [p, f, n] if f == "--plant" && tree::Plant::parse(n).is_some() => (p, None, None, tree::Plant::parse(n)),
        _ => {
            eprintln!("{USAGE}");
            return ExitCode::from(2);
        }
    };
    let path = Path::new(path);
    let file = if path.is_dir() { path.join("cases.jsonl") } else { path.to_path_buf() };
    let base = file.parent().unwrap_or(Path::new("."));
    let body = match std::fs::read_to_string(&file) {
        Ok(b) => b,
        Err(e) => {
            eprintln!("romp-spike: {}: {e}", file.display());
            return ExitCode::from(2);
        }
    };
    let at = |p: &str| base.join(p).to_string_lossy().into_owned(); // an absolute path stands as it is
    let (mut cases, mut equal, mut different, mut records) = (0usize, 0usize, 0usize, 0usize);
    let (mut atoms_bad, mut atom_count) = (0usize, 0usize);
    let mut atoms_refused: BTreeMap<(&str, bool), usize> = BTreeMap::new();
    let (mut trees, mut trees_bad, mut turn_count) = (0usize, 0usize, 0usize);
    let mut trees_refused: BTreeMap<(&str, bool), usize> = BTreeMap::new();
    let mut tree_spent = std::time::Duration::ZERO;
    let mut spent = std::time::Duration::ZERO;
    let mut refused: BTreeMap<(&str, bool), usize> = BTreeMap::new();
    let mut verdicts: BTreeMap<String, usize> = BTreeMap::new();
    for (i, line) in body.lines().enumerate() {
        cases += 1;
        let Ok(case) = decode(line.as_bytes()) else {
            *refused.entry(("the case itself does not decode (a lone surrogate)", false)).or_default() += 1;
            continue;
        };
        let files: Vec<String> = list(field(&case, "files")).iter().filter_map(|v| text(Some(v))).map(at).collect();
        let leaf = at(text(field(&case, "leaf")).unwrap_or(""));
        let links: Vec<(String, String)> = list(field(&case, "links"))
            .iter()
            .filter_map(|p| Some((text(list(Some(p)).first())?.to_string(), text(list(Some(p)).get(1))?.to_string())))
            .collect();
        let input = Input { files: &files, leaf: &leaf, leaf_override: text(field(&case, "override")), resume_links: &links };
        let want = field(&case, "want").unwrap_or(&Value::Null);
        let raised = text(field(want, "raises"));
        let want_atoms = field(&case, "atoms");
        let a = field(&case, "ask").unwrap_or(&Value::Null);
        let postal: Postal = match field(a, "postal") {
            Some(Value::Object(o)) => o.iter().filter_map(|(k, v)| Some((k.clone(), text(Some(v))?.to_string()))).collect(),
            _ => Postal::new(),
        };
        let ask = Ask {
            session: field(a, "session").cloned().unwrap_or(Value::Null),
            sdk_human: field(a, "sdk") == Some(&Value::Bool(true)),
            postal: &postal,
        };
        let t0 = std::time::Instant::now();
        let mut store = Store::new();
        let mut held = Vec::new();
        let built = Graph::read(&mut store, &input, plant, want_atoms.map(|_| &mut held));
        let mut made = None;
        if let Ok(g) = &built {
            match want_atoms {
                Some(_) => made = Some(atoms::atoms(g, std::mem::take(&mut held), &ask, atom_plant)),
                None => drop(std::hint::black_box(g.chain_verdicts())),
            }
        }
        spent += t0.elapsed();
        if let (Some(w), Some(m), Ok(g)) = (want_atoms, made, &built) {
            let raised = text(field(w, "raises"));
            let bad = match (m, raised) {
                (Err(why), r) => {
                    *atoms_refused.entry((why.0, r.is_some())).or_default() += 1;
                    None
                }
                (Ok(_), Some(r)) => Some(format!("Python raises {r}, Rust answers")),
                (Ok((got, st)), None) => {
                    atom_count += got.len();
                    atoms_differ(w, &got, &st.answer(g))
                }
            };
            if let Some(bad) = bad {
                atoms_bad += 1;
                if atoms_bad <= 6 {
                    println!("case {i} atoms: {bad}");
                }
            }
        }
        if let (Some(a), Some(w)) = (field(&case, "parse"), field(&case, "tree")) {
            let alone = field(a, "alone") == Some(&Value::Bool(true));
            let now = match field(a, "now") {
                Some(Value::Int(i)) => Some(Num::Int(*i)),
                Some(Value::Float(f)) => Some(Num::Float(*f)),
                _ => None,
            };
            let ask = tree::Parse {
                leaf: &leaf,
                files: (!alone).then_some(files.as_slice()),
                rompuuid: text(field(a, "rompuuid")),
                name: text(field(a, "name")),
                color: "#123456",
                dir: text(field(a, "dir")),
                states: list(field(a, "states")),
                postal: list(field(a, "postal")),
                now,
                sdk_human: field(a, "sdk") == Some(&Value::Bool(true)),
                leaf_override: text(field(&case, "override")),
                plant: tree_plant,
            };
            let t0 = std::time::Instant::now();
            let got = tree::parse(&mut Store::new(), &ask);
            tree_spent += t0.elapsed();
            let bad = match (got, text(field(w, "raises"))) {
                (Err(why), r) => {
                    *trees_refused.entry((why.0, r.is_some())).or_default() += 1;
                    None
                }
                (Ok(_), Some(r)) => Some(format!("Python raises {r}, Rust answers")),
                (Ok(t), None) => {
                    trees += 1;
                    let t = t.to_value();
                    turn_count += list(field(&t, "turns")).len();
                    tree_differs(w, &t)
                }
            };
            if let Some(bad) = bad {
                trees_bad += 1;
                if trees_bad <= 6 {
                    println!("case {i} tree: {bad}");
                }
            }
            if field(&case, "want").is_none() {
                continue;
            }
        }
        match (built, raised) {
            (Err(why), r) => *refused.entry((why.0, r.is_some())).or_default() += 1,
            (Ok(_), Some(r)) => {
                different += 1;
                if different <= 10 {
                    println!("case {i}: Python raises {r}, Rust answers");
                }
            }
            (Ok(g), None) => {
                let got = g.answer();
                records += g.len();
                if got == *want {
                    equal += 1;
                    for r in list(field(&got, "rows")) {
                        *verdicts.entry(text(list(Some(r)).get(5)).unwrap_or("?").to_string()).or_default() += 1;
                    }
                    if !list(field(&got, "adopted")).is_empty() {
                        *verdicts.entry("(cases with an adoption)".into()).or_default() += 1;
                    }
                } else {
                    different += 1;
                    if different <= 10 {
                        println!("case {i}: {}", where_differs(want, &got));
                    }
                }
            }
        }
    }
    println!("graph: {cases} cases, {equal} equal, {different} different, {} refused; {records} records", cases - equal - different);
    println!("  the port's own time: {:.3} s", spent.as_secs_f64());
    println!("  verdicts {verdicts:?}");
    for ((why, raised), n) in &refused {
        println!("  refused {n}: {why}{}", if *raised { " (Python raises too)" } else { "" });
    }
    if atom_count > 0 {
        let n: usize = atoms_refused.values().sum();
        println!("atoms: {atom_count} atoms, {atoms_bad} cases different, {n} more refused {atoms_refused:?}");
    }
    if trees > 0 {
        let n: usize = trees_refused.values().sum();
        let t = tree_spent.as_secs_f64();
        println!("trees: {trees} trees, {turn_count} turns, {trees_bad} different, {n} refused {trees_refused:?}; {t:.3} s");
    }
    if different == 0 && atoms_bad == 0 && trees_bad == 0 && cases > 0 { ExitCode::SUCCESS } else { ExitCode::from(1) }
}

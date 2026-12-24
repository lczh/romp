//! The read side in Rust, as a shadow (rust/SPIKE.md, M2.5). The kernel spawns it while STATE/rust-shadow is on and sends it one
//! line for each session part of the feed it derives (kernel/rust_shadow.py): where the transcript is, the exact versions of the
//! files Python read, the inputs this side does not read itself yet, and Python's answer. This side parses the transcript itself,
//! derives the same part, and answers one line: whether the tree and the part are the same.
//!
//! It serves nothing and writes nothing but those lines, which carry no text of a session: a difference is named by its path.
//!
//!     {"id", "sid", "leaf", "files", "sdk", "cut", "now", "states", "postal", "seen": [[path, mtime, size]…],
//!      "turns": [[id, t, end, ended, atoms]…] | null, "case": {"snapshot", "trees": {}} | null, "want": text | null}
//!     -> {"id", "tree", "entry", "why", "ms": [parse, derive], "held": bytes}
//!
//! `tree` and `entry` are "same", "diff", "refused", "raced" (a file moved on since Python read it) or "none" (not asked).

use romp_events::author::Postal;
use romp_events::live::Live;
use romp_events::tree::{Parse, Tree, postal_index};
use romp_json::{Value, dumps};
use romp_transcript::{Store, decode, py_mtime};
use romp_views::record::Num;
use romp_views::{layer6, load};
use std::collections::HashMap;
use std::io::{BufRead, Write};
use std::path::Path;
use std::time::Instant;

/// Sessions kept parsed; past it the one asked longest ago is dropped and parsed again when it comes back.
const KEEP: usize = 6;
/// Transcripts past this many bytes in all are not held, so the shadow stays a small process.
const KEEP_BYTES: usize = 400 << 20;

struct Session {
    store: Store,
    live: Live,
    used: u64,
}

#[derive(Default)]
struct Mail {
    store: Option<Store>,
    index: Postal,
    read: (u64, usize),
    version: u64,
}

fn get<'a>(v: &'a Value, k: &str) -> &'a Value {
    match v {
        Value::Object(o) => o.iter().find(|(n, _)| n == k).map_or(&Value::Null, |(_, v)| v),
        _ => &Value::Null,
    }
}

fn text(v: &Value) -> Option<&str> {
    if let Value::Str(s) = v { Some(s) } else { None }
}

fn list(v: &Value) -> &[Value] {
    if let Value::Array(a) = v { a } else { &[] }
}

fn num(v: &Value) -> Option<Num> {
    match v {
        Value::Int(i) => Some(Num::Int(*i)),
        Value::Float(f) => Some(Num::Float(*f)),
        _ => None,
    }
}

fn s(v: &str) -> Value {
    Value::Str(v.to_string())
}

fn obj(f: Vec<(&str, Value)>) -> Value {
    Value::Object(f.into_iter().map(|(k, v)| (k.to_string(), v)).collect())
}

/// Whether every file still is the one Python read; one with no stamp was not there, and must not be now.
fn unmoved(seen: &Value) -> bool {
    list(seen).iter().all(|row| {
        let [p, m, n] = list(row) else { return false };
        if let (Some(p), Value::Null) = (text(p), m) {
            return std::fs::metadata(p).is_err();
        }
        let (Some(p), Some(m), Value::Int(n)) = (text(p), num(m), n) else { return false };
        std::fs::metadata(p).is_ok_and(|md| py_mtime(&md) == m.as_f64() && md.len() as i64 == *n)
    })
}

/// A log's rows, read whole or by what was appended.
fn rows(store: &mut Store, path: &str) -> Result<Vec<Value>, String> {
    store.read(Path::new(path));
    let Some(e) = store.get(Path::new(path)) else { return Ok(Vec::new()) };
    e.lines().map(|l| l.decode().map_err(|e| e.reason().to_string())).collect()
}

impl Mail {
    fn bring(&mut self, path: &str) -> Result<(), String> {
        let store = self.store.get_or_insert_with(Store::new);
        store.read(Path::new(path));
        let now = store.get(Path::new(path)).map_or((0, 0), |e| (e.generation(), e.records()));
        if now != self.read {
            let rows = rows(store, path)?;
            self.index = postal_index(&rows).map_err(|e| e.0.to_string())?;
            self.read = now;
            self.version += 1;
        }
        Ok(())
    }
}

/// The first place two JSON values differ, by keys and indexes alone.
fn differ(a: &Value, b: &Value, at: &str) -> Option<String> {
    match (a, b) {
        (Value::Object(x), Value::Object(y)) => {
            if x.len() != y.len() || x.iter().zip(y).any(|((k, _), (l, _))| k != l) {
                let only = |p: &[(String, Value)], q: &[(String, Value)]| {
                    p.iter().map(|(k, _)| k.as_str()).filter(|k| !q.iter().any(|(l, _)| l == k)).take(3).collect::<Vec<_>>().join(",")
                };
                return Some(format!("{at}: keys, python alone [{}] rust alone [{}]", only(x, y), only(y, x)));
            }
            x.iter().zip(y).find_map(|((k, v), (_, w))| differ(v, w, &format!("{at}.{k}")))
        }
        (Value::Array(x), Value::Array(y)) => {
            if x.len() != y.len() {
                return Some(format!("{at}: {} items against {}", x.len(), y.len()));
            }
            x.iter().zip(y).enumerate().find_map(|(i, (v, w))| differ(v, w, &format!("{at}[{i}]")))
        }
        _ if dumps(a) == dumps(b) => None,
        _ => {
            let kind = |v: &Value| match v {
                Value::Null => "null".into(),
                Value::Bool(b) => format!("{b}"),
                Value::Int(_) | Value::BigInt(_) => "an int".into(),
                Value::Float(_) => "a float".into(),
                Value::Str(s) => format!("a text of {}", s.chars().count()),
                Value::Array(_) => "a list".into(),
                Value::Object(_) => "a dict".into(),
            };
            Some(format!("{at}: {} against {}", kind(a), kind(b)))
        }
    }
}

/// Python's turns, by their ids, times and sizes, against the tree's.
fn turns_differ(want: &Value, tree: &Tree) -> Option<String> {
    let rows = list(want);
    if rows.len() != tree.turns.len() {
        return Some(format!("{} turns against {}", rows.len(), tree.turns.len()));
    }
    let n = |t: Num| match t {
        Num::Int(i) => Value::Int(i),
        Num::Float(f) => Value::Float(f),
    };
    rows.iter().zip(&tree.turns).enumerate().find_map(|(i, (w, t))| {
        let got = [s(&t.id), n(t.t), n(t.end), Value::Bool(t.ended), Value::Int(t.atoms.len() as i64)];
        let names = ["id", "t", "end", "ended", "atoms"];
        let k = list(w).iter().zip(&got).position(|(a, b)| dumps(a) != dumps(b))?;
        Some(format!("turn {i} of {}: {}", rows.len(), names[k]))
    })
}

struct Answer {
    tree: &'static str,
    entry: &'static str,
    why: String,
    ms: [f64; 2],
}

fn answer(msg: &Value, sessions: &mut HashMap<String, Session>, mail: &mut Mail, tick: u64) -> Answer {
    let mut a = Answer { tree: "none", entry: "none", why: String::new(), ms: [0.0; 2] };
    let raced = |mut a: Answer| {
        a.tree = "raced";
        if *get(msg, "want") != Value::Null {
            a.entry = "raced";
        }
        a
    };
    if !unmoved(get(msg, "seen")) {
        return raced(a);
    }
    let sid = text(get(msg, "sid")).unwrap_or("").to_string();
    let leaf = text(get(msg, "leaf")).unwrap_or("").to_string();
    let files: Vec<String> = list(get(msg, "files")).iter().filter_map(text).map(str::to_string).collect();
    let refuse = |mut a: Answer, why: String| {
        a.tree = "refused";
        if *get(msg, "want") != Value::Null {
            a.entry = "refused";
        }
        a.why = why;
        a
    };
    let t0 = Instant::now();
    if let Err(e) = mail.bring(text(get(msg, "postal")).unwrap_or("")) {
        return refuse(a, format!("the postal log: {e}"));
    }
    let own = sessions.entry(sid.clone()).or_insert_with(|| Session { store: Store::new(), live: Live::default(), used: 0 });
    own.used = tick;
    let states = match rows(&mut Store::new(), text(get(msg, "states")).unwrap_or("")) {
        Ok(r) => r,
        Err(e) => return refuse(a, format!("the states log: {e}")),
    };
    let ask = Parse {
        leaf: &leaf,
        files: Some(&files),
        rompuuid: Some(&sid),
        name: None,
        color: "#888888",
        dir: Some(""),
        states: &states,
        postal: &[],
        now: num(get(msg, "now")),
        sdk_human: *get(msg, "sdk") == Value::Bool(true),
        leaf_override: text(get(msg, "cut")),
        plant: None,
    };
    let tree = match own.live.update(&mut own.store, &ask, &mail.index, mail.version) {
        Ok(t) => t,
        Err(e) => return refuse(a, e.0.to_string()),
    };
    a.ms[0] = t0.elapsed().as_secs_f64() * 1e3;
    if !unmoved(get(msg, "seen")) {
        return raced(a);
    }
    a.tree = "none";
    if *get(msg, "turns") != Value::Null {
        a.tree = "same";
        if let Some(why) = turns_differ(get(msg, "turns"), &tree) {
            (a.tree, a.why) = ("diff", why);
        }
    }
    let Some(want) = text(get(msg, "want")) else { return a };
    let t1 = Instant::now();
    match derive(msg, &sid, &tree) {
        Err(e) => {
            a.entry = "refused";
            a.why = format!("{}{}{e}", a.why, if a.why.is_empty() { "" } else { "; " });
        }
        Ok(got) => {
            let same = dumps(&got) == want;
            a.entry = if same { "same" } else { "diff" };
            if !same {
                let d = decode(want.as_bytes()).ok().and_then(|w| differ(&w, &got, "$")).unwrap_or_else(|| "the text alone".into());
                a.why = format!("{}{}{d}", a.why, if a.why.is_empty() { "" } else { "; " });
            }
        }
    }
    a.ms[1] = t1.elapsed().as_secs_f64() * 1e3;
    a
}

/// The session's part of the feed over this side's tree and the inputs sent.
fn derive(msg: &Value, sid: &str, tree: &Tree) -> Result<Value, String> {
    let snap = load::snapshot_from_slice(dumps(get(get(msg, "case"), "snapshot")).as_bytes())?;
    layer6::validate(&snap)?;
    let Value::Object(mut t) = tree.to_value() else { return Err("no tree".into()) };
    t.retain(|(k, _)| k != "dir");
    let typed = load::tree_from_slice(dumps(&Value::Object(t)).as_bytes())?;
    let none = *get(get(msg, "case"), "parsed") == Value::Bool(false); // Python had no parse to read
    let trees = vec![(sid.to_string(), (!none).then_some(typed))];
    let build = layer6::Build::new(&snap, &trees, None);
    let mut all = build.entries();
    let (_, got) = all.pop().ok_or("no session in the snapshot")?;
    Ok(layer6::answer_json(&got))
}

fn main() {
    let mut sessions: HashMap<String, Session> = HashMap::new();
    let mut mail = Mail::default();
    let (stdin, mut out) = (std::io::stdin().lock(), std::io::stdout().lock());
    for (tick, line) in stdin.lines().enumerate() {
        let Ok(line) = line else { return };
        let a = match decode(line.as_bytes()) {
            Ok(msg) => {
                // a panic in one session's port ends that answer, not the process, and its session starts over
                let got = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| answer(&msg, &mut sessions, &mut mail, tick as u64)));
                let a = got.unwrap_or_else(|_| {
                    sessions.remove(text(get(&msg, "sid")).unwrap_or(""));
                    Answer { tree: "refused", entry: "refused", why: "a panic".into(), ms: [0.0; 2] }
                });
                (get(&msg, "id").clone(), a)
            }
            Err(e) => {
                (Value::Null, Answer { tree: "refused", entry: "refused", why: format!("the line: {}", e.reason()), ms: [0.0; 2] })
            }
        };
        let held = |m: &HashMap<String, Session>| m.values().flat_map(|x| x.store.entries()).map(|(_, e)| e.bytes_held()).sum::<usize>();
        while sessions.len() > KEEP || (sessions.len() > 1 && held(&sessions) > KEEP_BYTES) {
            let oldest = sessions.iter().min_by_key(|(_, x)| x.used).map(|(k, _)| k.clone()).expect("not empty");
            sessions.remove(&oldest);
        }
        let (id, a) = a;
        let row = obj(vec![
            ("id", id),
            ("tree", s(a.tree)),
            ("entry", s(a.entry)),
            ("why", s(&a.why)),
            ("ms", Value::Array(a.ms.iter().map(|m| Value::Float((m * 100.0).round() / 100.0)).collect())),
            ("held", Value::Int(held(&sessions) as i64)),
        ]);
        if writeln!(out, "{}", dumps(&row)).and_then(|()| out.flush()).is_err() {
            return;
        }
    }
}

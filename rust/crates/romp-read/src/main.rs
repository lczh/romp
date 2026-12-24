//! The read side in Rust, as a shadow (rust/SPIKE.md, M2.5). The kernel spawns it while STATE/rust-shadow is on and sends it one
//! line for each session part of the feed it derives (kernel/rust_shadow.py): where the transcript is, the exact versions of the
//! files Python read, the inputs this side does not read itself yet, and Python's answer. This side parses the transcript itself,
//! derives the same part, and answers one line: whether the tree and the part are the same.
//!
//! It serves nothing and writes nothing but those lines, which carry no text of a session: a difference is named by its path.
//!
//!     {"id", "sid", "leaf", "files", "sdk", "cut", "now", "states", "postal", "seen": [[path, mtime, size]…],
//!      "turns": [[id, t, end, ended, atoms]…] | null, "case": {"snapshot", "trees": {}} | null, "want": text | null}
//!     and "own": {"goals", "overrides", "captions", "names": directories, "flags": a file, "since": seconds} for inputs.rs
//!     -> {"id", "tree", "inputs", "entry", "why", "ms": [parse, derive], "held": bytes}
//!
//!     and "mem": the facts only the kernel's memory has, for helpers.rs, whose verdicts come back as "helpers": {key: verdict}
//! `inputs` is whether the files read here say what the kernel handed over. The part is derived over them where they do.
//! `tree`, `inputs` and `entry` are "same", "diff", "refused", "raced" (a file moved on since Python read it) or "none" (not asked).

mod awaiting;
mod background;
mod helpers;
mod inputs;
mod waits;

use awaiting::Launches;
use background::Tasks;
use helpers::World;
use inputs::{Own, Read, moved};
use romp_events::author::Postal;
use waits::Waits;
use romp_events::live::Live;
use romp_events::tree::{Parse, Tree, postal_index};
use romp_json::{Value, dumps};
use romp_transcript::{Store, decode, py_mtime};
use romp_views::record::Num;
use romp_views::{layer6, load};
use std::cell::{OnceCell, RefCell};
use std::collections::HashMap;
use std::io::{BufRead, Write};
use std::path::Path;
use std::rc::Rc;
use std::time::Instant;

/// Sessions kept parsed; past it the one asked longest ago is dropped and parsed again when it comes back.
const KEEP: usize = 6;
/// Transcripts past this many bytes in all are not held, so the shadow stays a small process.
const KEEP_BYTES: usize = 400 << 20;

struct Session {
    tasks: Tasks,
    launches: Launches,
    store: Store,
    live: Live,
    used: u64,
}

struct Mail {
    store: Option<Store>,
    index: Postal,
    waits: Result<Waits, String>,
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

fn truthy(v: &Value) -> bool {
    match v {
        Value::Null | Value::Bool(false) | Value::Int(0) => false,
        Value::Float(f) => *f != 0.0,
        Value::Str(t) => !t.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
        _ => true,
    }
}

/// `int(v or 0)`.
fn int(v: &Value) -> Result<i64, String> {
    match v {
        Value::Null => Ok(0),
        Value::Bool(b) => Ok(*b as i64),
        Value::Int(i) => Ok(*i),
        Value::Float(f) if f.is_finite() => Ok(*f as i64),
        v if !truthy(v) => Ok(0),
        _ => Err("a time that is no number".into()),
    }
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

impl Default for Mail {
    fn default() -> Mail {
        Mail { store: None, index: Postal::default(), waits: Ok(Waits::default()), read: (0, 0), version: 0 }
    }
}

impl Mail {
    fn bring(&mut self, path: &str) -> Result<(), String> {
        let store = self.store.get_or_insert_with(Store::new);
        store.read(Path::new(path));
        let now = store.get(Path::new(path)).map_or((0, 0), |e| (e.generation(), e.records()));
        if now != self.read {
            let rows = rows(store, path)?;
            self.index = postal_index(&rows).map_err(|e| e.0.to_string())?;
            self.waits = Waits::of(&rows);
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

/// The value with the keys of its dicts in order.
fn sorted(v: &Value) -> Value {
    match v {
        Value::Array(a) => Value::Array(a.iter().map(sorted).collect()),
        Value::Object(o) => {
            let mut o: Vec<_> = o.iter().map(|(k, v)| (k.clone(), sorted(v))).collect();
            o.sort_by(|a, b| a.0.cmp(&b.0));
            Value::Object(o)
        }
        v => v.clone(),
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

/// A member's value, in place.
fn put(v: &mut Value, k: &str, to: Value) {
    if let Value::Object(o) = v {
        match o.iter_mut().find(|(n, _)| n == k) {
            Some((_, at)) => *at = to,
            None => o.push((k.to_string(), to)),
        }
    }
}

fn member<'a>(v: &'a mut Value, k: &str) -> Option<&'a mut Value> {
    match v {
        Value::Object(o) => o.iter_mut().find(|(n, _)| n == k).map(|(_, v)| v),
        _ => None,
    }
}

/// Read what the snapshot was handed, put the reading in its place where the two agree, and say whether they all did.
fn own_inputs(msg: &Value, snap: &mut Value, sid: &str) -> (&'static str, String) {
    let o = get(msg, "own");
    if *o == Value::Null {
        return ("none", String::new());
    }
    let dir = |k: &str| text(get(o, k)).unwrap_or("");
    let own = Own { goals: dir("goals"), overrides: dir("overrides"), captions: dir("captions"), names: dir("names"), flags: dir("flags") };
    let since = num(get(o, "since")).map_or(0.0, |n| n.as_f64());
    let peers: Vec<String> = match get(snap, "peers") {
        Value::Object(p) => p.iter().map(|(k, _)| k.clone()).collect(),
        _ => vec![],
    };
    let mut worst = ("same", String::new());
    let rank = |w: &str| ["same", "raced", "refused", "diff"].iter().position(|x| *x == w).unwrap_or(0);
    for (group, id) in std::iter::once(("sessions", sid)).chain(peers.iter().map(|p| ("peers", p.as_str()))) {
        let Some(facts) = member(snap, group).and_then(|g| member(g, id)) else { continue };
        for what in ["store", "names", "flags", "captions"] {
            if what == "captions" && group == "peers" {
                continue;
            }
            let handed = get(facts, what);
            if what == "store" && *handed == Value::Null {
                continue; // Python could not read it, or did not
            }
            let read = match what {
                "store" => own.store(id),
                "names" => own.names(id),
                "flags" => own.flags(id),
                _ => own.captions(id),
            };
            let (got, why) = match read {
                Read::Refused(why) => ("refused", why),
                Read::Is(v, files) => {
                    // captions the build never asked for were handed as null: nothing to compare, and the reading stands
                    match if what == "captions" && *handed == Value::Null { None } else { differ(handed, &v, what) } {
                        None => {
                            put(facts, what, v);
                            continue;
                        }
                        Some(_) if moved(&files, since) => ("raced", String::new()),
                        Some(at) => ("diff", at),
                    }
                }
            };
            if rank(got) > rank(worst.0) {
                worst = (got, if group == "peers" { format!("a peer's {why}") } else { why });
            }
        }
    }
    worst
}

struct Answer {
    tree: &'static str,
    inputs: &'static str,
    /// Each helper answered here, by its key in the snapshot.
    helpers: Vec<(String, &'static str)>,
    entry: &'static str,
    why: String,
    ms: [f64; 2],
}

fn answer(msg: &Value, sessions: &mut HashMap<String, Session>, mail: &mut Mail, tick: u64) -> Answer {
    let mut a = Answer { tree: "none", inputs: "none", helpers: vec![], entry: "none", why: String::new(), ms: [0.0; 2] };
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
    let own = sessions.entry(sid.clone()).or_insert_with(|| Session { tasks: Tasks::default(), launches: Launches::default(), store: Store::new(), live: Live::default(), used: 0 });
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
    let t1 = Instant::now();
    let mut snap = get(get(msg, "case"), "snapshot").clone();
    let (inputs, why) = own_inputs(msg, &mut snap, &sid);
    a.inputs = inputs;
    if !why.is_empty() {
        a.why = format!("{}{}{why}", a.why, if a.why.is_empty() { "" } else { "; " });
    }
    let snapped = |k: &str| get(&snap, k);
    let facts = get(snapped("sessions"), &sid);
    let transcripts = &own.store;
    let world_state = text(get(get(msg, "mem"), "state")).unwrap_or("");
    let paths = get(msg, "own");
    let made: OnceCell<Result<Rc<romp_views::tree::Tree>, String>> = OnceCell::new();
    let typed = || made.get_or_init(|| typed_tree(&tree).map(Rc::new)).clone();
    let world = World {
        sid: &sid,
        state: Path::new(world_state).to_path_buf(),
        waits: mail.waits.as_ref(),
        tasks: RefCell::new(&mut own.tasks),
        launches: RefCell::new(&mut own.launches),
        typed: &typed,
        leaf: &leaf,
        live: get(snapped("liveMap"), &sid),
        mem: get(msg, "mem"),
        now: num(get(snapped("world"), "now")).map_or(0.0, |n| n.as_f64()),
        tree: &tree,
        store: get(facts, "store"),
        states: &states,
        files: transcripts,
        states_path: text(get(msg, "states")).unwrap_or(""),
        goal_path: format!("{}/{sid}.json", text(get(paths, "goals")).unwrap_or("")),
    };
    if let Value::Object(recorded) = get(facts, "recorded") {
        for (key, handed) in recorded {
            let Some(got) = world.answer(key, handed) else { continue };
            let (verdict, why) = match got {
                Err(why) => ("refused", why),
                // a dict Python filled from a set has no order to hold it to
                Ok(v) => match if key == "peerAnswered" { differ(&sorted(handed), &sorted(&v), key) } else { differ(handed, &v, key) } {
                    None => ("same", String::new()),
                    Some(at) => ("diff", at),
                },
            };
            if !why.is_empty() {
                a.why = format!("{}{}{key}: {why}", a.why, if a.why.is_empty() { "" } else { "; " });
            }
            a.helpers.push((key.clone(), verdict));
        }
    }
    let Some(want) = text(get(msg, "want")) else { return a };
    match typed().and_then(|t| derive(msg, &snap, &sid, t)) {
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

/// The tree in the types romp-views reads.
fn typed_tree(tree: &Tree) -> Result<romp_views::tree::Tree, String> {
    let Value::Object(mut t) = tree.to_value() else { return Err("no tree".into()) };
    t.retain(|(k, _)| k != "dir");
    load::tree_from_slice(dumps(&Value::Object(t)).as_bytes())
}

/// The session's part of the feed over this side's tree and the inputs sent.
fn derive(msg: &Value, snap: &Value, sid: &str, typed: Rc<romp_views::tree::Tree>) -> Result<Value, String> {
    let snap = load::snapshot_from_slice(dumps(snap).as_bytes())?;
    layer6::validate(&snap)?;
    let none = *get(get(msg, "case"), "parsed") == Value::Bool(false); // Python had no parse to read
    let trees = vec![(sid.to_string(), (!none).then(|| Rc::unwrap_or_clone(typed)))];
    let build = layer6::Build::new(&snap, &trees, None);
    let mut all = build.entries();
    let (_, got) = all.pop().ok_or("no session in the snapshot")?;
    Ok(layer6::answer_json(&got))
}

/// `romp-read --stores GOALS OVERRIDES`: for each session id on a line, the store as this side reads it, or why it will not. For the
/// tests, which hold it to Python's loader.
fn stores(goals: &str, overrides: &str) {
    let own = Own { goals, overrides, captions: "", names: "", flags: "" };
    for sid in std::io::stdin().lock().lines().map_while(Result::ok) {
        match own.store(&sid) {
            Read::Is(v, _) => println!("{}", dumps(&v)),
            Read::Refused(why) => println!("refused {why}"),
        }
    }
}

fn main() {
    let argv: Vec<String> = std::env::args().skip(1).collect();
    if let [flag, goals, overrides] = argv.as_slice()
        && flag == "--stores"
    {
        return stores(goals, overrides);
    }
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
                    Answer { tree: "refused", inputs: "none", helpers: vec![], entry: "refused", why: "a panic".into(), ms: [0.0; 2] }
                });
                (get(&msg, "id").clone(), a)
            }
            Err(e) => {
                (Value::Null, Answer { tree: "refused", inputs: "none", helpers: vec![], entry: "refused", why: format!("the line: {}", e.reason()), ms: [0.0; 2] })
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
            ("inputs", s(a.inputs)),
            ("helpers", Value::Object(a.helpers.into_iter().map(|(k, v)| (k, s(v))).collect())),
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

//! The read side in Rust, as a shadow (rust/SPIKE.md, M2.5). The kernel spawns it while STATE/rust-shadow is on and sends it one
//! line for each session part of the feed it derives (kernel/rust_shadow.py): where the transcript is, the exact versions of the
//! files Python read, the inputs this side does not read itself yet, and Python's answer. This side parses the transcript itself,
//! derives the same part, and answers one line: whether the tree and the part are the same.
//!
//! It writes nothing but those lines; a difference is named by its path, never by a text.
//!
//!     {"id", "sid", "leaf", "files", "sdk", "cut", "now", "states", "postal", "seen": [[path, mtime, size]…],
//!      "turns": [[id, t, end, ended, atoms]…] | null, "case": {"snapshot", "trees": {}} | null, "want": text | null}
//!     and "own": {"goals", "overrides", "captions", "names": directories, "flags": a file, "since": seconds} for inputs.rs
//!     -> {"id", "tree", "inputs", "entry", "why", "ms": [parse, derive], "held": bytes}
//!
//!     and "mem": the facts only the kernel's memory has, for helpers.rs, whose verdicts come back as "helpers": {key: verdict}
//! With "ask": true nothing is handed over that this side can read: the snapshot's session holds only what the kernel's memory has,
//! `want` is null, and the answer carries the part itself, "part": text (null when refused), with what the kernel keeps beside it:
//! "anchors" {node: [prompt, work]}, "looked" {"folder", "agents"} and "refusedLogin". With "serve": true as well the part is the next line, as it is, with its "head":
//! what the kernel reads of it. A line {"shared": …} brings what the questions after it share, and has no answer.
//! With "tree": true and "have": a version, the answer has "light": the session itself as light rows (light.rs), and `bytes` of them after it.
//! `inputs` is whether the files read here say what the kernel handed over. The part is derived over them where they do.
//! `tree`, `inputs` and `entry` are "same", "diff", "refused", "raced" (a file moved on since Python read it) or "none" (not asked).

mod awaiting;
mod background;
mod chat;
mod draw;
mod frame;
mod helpers;
mod inputs;
mod lane;
mod light;
mod page;
mod row;
mod status;
mod typed;
mod units;
mod waits;

use awaiting::Launches;
use background::Tasks;
use helpers::World;
use inputs::{Both, Files, Own, Stamp, fit, moved, stamp};
use romp_events::author::Postal;
use waits::Waits;
use romp_events::live::Live;
use romp_events::tree::{Parse, Tree, postal_index, postal_more};
use romp_json::{Value, dumps};
use romp_transcript::{Store, decode, py_mtime};
use romp_views::record::{Num, OMap};
use romp_views::snapshot::{Board, CaptionRow, LiveRow, Snapshot};
use romp_views::layer4::AnchorTable;
use romp_views::{layer6, load};
use std::cell::RefCell;
use std::collections::HashMap;
use std::io::{BufRead, Write};
use std::path::{Path, PathBuf};
use std::rc::{Rc, Weak};
use std::time::{Duration, Instant};

/// Sessions past this many bytes in all are not held: the one asked longest ago is dropped, and parsed again when it comes back. The
/// kernel says how many, by the machine's memory (rust_shadow.keep_mb), in `KEEP_MB`: where all that are asked for in turn do not fit,
/// each one read puts out the next, for as long as they are asked (2027-01-01: eleven conversations of 620 MB, every page late).
const KEEP_BYTES: usize = 400 << 20;
const KEEP_MB: &str = "ROMP_READ_KEEP_MB";

/// Nor is one that no question and no page has named for a day, with room or without: it has ended, most likely.
const KEEP_FOR: Duration = Duration::from_secs(24 * 3600);

/// What a session is held for, in bytes: a record of its transcript, an atom beside that, and an atom's own record twice, packed and in
/// the views' types. Within 13 percent of what each of eleven transcripts was measured to take alone, and 2 of them all: a Codex one,
/// nearly every record a message, 2,100 to 2,600 bytes a record, a Claude one 900 to 1,200.
const RECORD: usize = 330;
const ATOM: usize = 1250;
const PACKED: usize = 2;

/// Of each transcript this much of the end stays held after an answer: what the next one looks back at is nearly always there.
const KEEP_TAIL: usize = 256 << 10;

type At = (Stamp, Option<Num>);

struct Session {
    tasks: Tasks,
    launches: Launches,
    /// The timeline lane made last, and what it was made of.
    lane: Option<LaneKept>,
    typed: typed::Typed,
    store: Store,
    live: Live,
    /// The states log as last read, with its stamp, and the time now of the last question.
    states: Option<(At, Vec<Value>)>,
    /// The last tree with its turns' digest (rust_shadow.outline).
    digest: Option<(Rc<Tree>, String)>,
    /// The tree the kernel has the rows of.
    given: Option<light::Given>,
    used: u64,
    /// When it was last asked about, by a page too, which leaves `used` as it was.
    named: Instant,
}

/// Let go of what nobody has asked about for a day.
fn forget(sessions: &mut HashMap<String, Session>, now: Instant) {
    sessions.retain(|_, x| now.saturating_duration_since(x.named) < KEEP_FOR);
}

/// A lane stands while all it is made of does: the tree and the live messages over it, the cards, the captions, the archive, and how it
/// was asked for. It keeps none of them in memory: a weak one holds the place alone, so that no other comes to stand there.
struct LaneKept {
    tree: Weak<Tree>,
    store: Weak<Value>,
    captions: Weak<Value>,
    archive: Stamp,
    /// The live messages, whether it lives, where a fork begins and how often the host had slept, as text.
    asked: String,
    made: Rc<lane::Made>,
}

struct Mail {
    store: Option<Store>,
    index: Postal,
    /// Once a page was asked for.
    book: Option<chat::book::Book>,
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
        Mail { store: None, book: None, index: Postal::default(), waits: Ok(Waits::default()), read: (0, 0), version: 0 }
    }
}

impl Mail {
    fn bring(&mut self, path: &str) -> Result<(), String> {
        let store = self.store.get_or_insert_with(Store::new);
        store.read(Path::new(path));
        let now = store.get(Path::new(path)).map_or((0, 0), |e| (e.generation(), e.records()));
        if now == self.read {
            return Ok(());
        }
        let grew = now.0 == self.read.0 && self.read.1 > 0 && now.1 > self.read.1;
        let all = |store: &mut Store| rows(store, path);
        if grew && let Some(e) = store.get(Path::new(path)) {
            let new: Vec<Value> = (self.read.1..now.1).map(|i| e.line(i).decode().map_err(|e| e.reason().to_string())).collect::<Result<_, _>>()?;
            postal_more(&mut self.index, &new).map_err(|e| e.0.to_string())?;
            if let Some(b) = &mut self.book {
                b.more(&new);
            }
            if !matches!(self.waits.as_mut().map(|w| w.more(&new)), Ok(Ok(true))) {
                self.waits = Waits::of(&all(store)?);
            }
        } else {
            let rows = all(store)?;
            self.index = postal_index(&rows).map_err(|e| e.0.to_string())?;
            self.book = None;
            self.waits = Waits::of(&rows);
        }
        self.read = now;
        self.version += 1;
        Ok(())
    }

    /// The log as the chat's cards read it.
    fn letters(&mut self, path: &str) -> Result<&chat::book::Book, String> {
        if self.book.is_none() {
            let mut book = chat::book::Book::default();
            if let Some(store) = &mut self.store {
                book.more(&rows(store, path)?);
            }
            self.book = Some(book);
        }
        Ok(self.book.as_ref().expect("just made"))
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

/// The digest of a tree's turns: their ids, times and sizes, as Python writes them down.
fn outline(tree: &Tree) -> String {
    let n = |t: Num| match t {
        Num::Int(i) => Value::Int(i),
        Num::Float(f) => Value::Float(f),
    };
    let row = |t: &romp_events::tree::Turn| Value::Array(vec![s(&t.id), n(t.t), n(t.end), Value::Bool(t.ended), Value::Int(t.atoms.len() as i64)]);
    romp_views::sha1::hex(dumps(&Value::Array(tree.turns.iter().map(row).collect())).as_bytes())
}

/// Python's turns, by their ids, times and sizes, against the tree's.
/// `count`: how many there are, where `want` is only the last of them.
fn turns_differ(want: &Value, count: &Value, tree: &Tree) -> Option<String> {
    let rows = list(want);
    let all = if let Value::Int(n) = count { *n as usize } else { rows.len() };
    if all != tree.turns.len() || rows.len() > all {
        return Some(format!("{all} turns against {}", tree.turns.len()));
    }
    let n = |t: Num| match t {
        Num::Int(i) => Value::Int(i),
        Num::Float(f) => Value::Float(f),
    };
    rows.iter().zip(&tree.turns[all - rows.len()..]).enumerate().find_map(|(i, (w, t))| {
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

/// The facts every question of a build shares, sent ahead of them when they changed: `{"shared": {"liveMap", "board"}}`.
struct Shared {
    /// As it came, to begin again from.
    came: Value,
    live: Value,
    /// Out of here only while a part is derived over them.
    typed: Option<(Board, OMap<LiveRow>)>,
    why: String,
}

impl Shared {
    fn none(why: String) -> Shared {
        Shared { came: Value::Null, live: Value::Null, typed: None, why }
    }

    fn new(v: &Value) -> Shared {
        let live = get(v, "liveMap").clone();
        let whole = obj(vec![("schema", s("romp-spike-snapshot/1")), ("world", obj(vec![("now", Value::Int(0))])), ("alive", Value::Array(vec![])),
                             ("liveMap", live.clone()), ("board", get(v, "board").clone()), ("sessions", obj(vec![])), ("peers", obj(vec![])),
                             ("frameKeys", Value::Array(vec![])), ("frame", obj(vec![]))]);
        match load::snapshot_from_slice(dumps(&whole).as_bytes()) {
            Ok(mut snap) => Shared { came: v.clone(), live, typed: snap.board.take().zip(snap.live_map.take()), why: String::new() },
            Err(why) => Shared { came: Value::Null, live, typed: None, why },
        }
    }
}

/// This side's readings of the files behind a part, for the session and the peers it names: what the part is derived over.
#[derive(Default)]
struct Readings {
    stores: HashMap<String, Both<romp_views::snapshot::Store>>,
    captions: Option<Both<OMap<CaptionRow>>>,
}

/// Read the files behind the snapshot's stores, captions, names and flags, and say whether each says what the kernel handed over.
/// Stores and captions are taken out of the snapshot: they go back in their types (`derive`).
fn own_inputs(msg: &Value, snap: &mut Value, sid: &str, files: &mut Files) -> Result<(Readings, &'static str, String), String> {
    let o = get(msg, "own");
    let dir = |k: &str| text(get(o, k)).unwrap_or("");
    let own = Own { goals: dir("goals"), overrides: dir("overrides"), captions: dir("captions"), names: dir("names"), flags: dir("flags") };
    let since = num(get(o, "since")).map_or(0.0, |n| n.as_f64());
    let peers: Vec<String> = match get(snap, "peers") {
        Value::Object(p) => p.iter().map(|(k, _)| k.clone()).collect(),
        _ => vec![],
    };
    let mut out = Readings::default();
    let mut worst = (if *o == Value::Null { "none" } else { "same" }, String::new());
    let rank = |w: &str| ["none", "same", "raced", "refused", "diff"].iter().position(|x| *x == w).unwrap_or(0);
    for (group, id) in std::iter::once(("sessions", sid)).chain(peers.iter().map(|p| ("peers", p.as_str()))) {
        let Some(facts) = member(snap, group).and_then(|g| member(g, id)) else { continue };
        let mut verdict = |handed: &Value, got: Result<&Value, &String>, what: &str, on: &[PathBuf]| {
            let (w, why) = match got {
                Err(why) => ("refused", why.clone()),
                Ok(v) => match differ(handed, v, what) {
                    None => ("same", String::new()),
                    Some(_) if moved(on, since) => ("raced", String::new()),
                    Some(at) => ("diff", at),
                },
            };
            if rank(w) > rank(worst.0) {
                worst = (w, if group == "peers" { format!("a peer's {why}") } else { why });
            }
            w == "same"
        };
        for what in ["store", "captions"] {
            let Some(slot) = member(facts, what) else { continue };
            let handed = std::mem::replace(slot, Value::Null);
            if what == "store" {
                if handed == Value::Null {
                    continue; // Python could not read it, or did not
                }
                let read = if *o == Value::Null { Err(String::new()) } else { own.store(files, id) };
                let same = *o != Value::Null && verdict(&handed, read.as_ref().map(|b| &*b.json), what, &own.store_files(id));
                out.stores.insert(id.to_string(), match read {
                    Ok(b) if same => b,
                    _ => {
                        let b = given(handed)?;
                        fit(&b.typed)?;
                        b
                    }
                });
            } else {
                let read = if *o == Value::Null { Err(String::new()) } else { own.captions(files, id) };
                // captions the build never asked for were handed as null: nothing to compare, and the reading stands
                let same = handed == Value::Null || (*o != Value::Null && verdict(&handed, read.as_ref().map(|b| &*b.json), what, &[own.captions_file(id)]));
                out.captions = match read {
                    Ok(b) if same => Some(b),
                    _ if handed == Value::Null => None,
                    _ => Some(given(handed)?),
                };
            }
        }
        if *o != Value::Null {
            for (what, got, on) in [("names", own.names(files, id), PathBuf::from(own.names).join(id)), ("flags", own.flags(files, id), PathBuf::from(own.flags))] {
                if verdict(get(facts, what), got.as_ref(), what, &[on])
                    && let Ok(v) = got
                {
                    put(facts, what, v);
                }
            }
        }
    }
    Ok((out, worst.0, worst.1))
}

/// What was handed over, in both forms.
fn given<T: serde::de::DeserializeOwned>(v: Value) -> Result<Both<T>, String> {
    let typed = serde_json::from_slice(dumps(&v).as_bytes()).map_err(|e| e.to_string())?;
    Ok(Both { json: Rc::new(v), typed: Rc::new(typed) })
}

/// The peers a store names: whose work it handed over, whose it is, whom it waits on; and every live session, which its mail may.
fn peers_of(store: &Value, live: &Value, sid: &str) -> Vec<String> {
    let mut out: Vec<String> = Vec::new();
    let mut add = |v: &Value| {
        if let Some(p) = text(v).filter(|p| !p.is_empty() && !p.contains(':') && !p.contains('/') && *p != sid)
            && !out.iter().any(|x| x == p)
        {
            out.push(p.to_string());
        }
    };
    if let Value::Object(nodes) = get(store, "nodes") {
        for (_, n) in nodes {
            add(get(get(n, "handoff"), "peer"));
            add(get(get(n, "origin"), "peer"));
            list(get(n, "awaitingPeers")).iter().for_each(&mut add);
        }
    }
    if let Value::Object(l) = live {
        l.iter().for_each(|(k, _)| add(&s(k)));
    }
    out
}

/// For an ask: everything read here, nothing compared. The verdict is "raced" when a file changed after the kernel's own derivation
/// began ("since"; absent where the kernel makes no part of its own).
fn read_all(msg: &Value, snap: &mut Value, live: &Value, sid: &str, files: &mut Files) -> Result<(Readings, &'static str, String), String> {
    let o = get(msg, "own");
    let dir = |k: &str| text(get(o, k)).unwrap_or("");
    let own = Own { goals: dir("goals"), overrides: dir("overrides"), captions: dir("captions"), names: dir("names"), flags: dir("flags") };
    let mut out = Readings { captions: Some(own.captions(files, sid)?), ..Readings::default() };
    let mut on = vec![own.captions_file(sid), PathBuf::from(own.flags)];
    let mut names = vec![PathBuf::from(own.names).join(sid)]; // the kernel's are a little older: one snapshot for the whole cycle
    on.extend(own.store_files(sid));
    let mine = own.store(files, sid)?;
    let peers = peers_of(&mine.json, live, sid);
    out.stores.insert(sid.to_string(), mine);
    let facts = member(snap, "sessions").and_then(|g| member(g, sid)).ok_or("no session in the snapshot")?;
    put(facts, "names", own.names(files, sid)?);
    put(facts, "flags", own.flags(files, sid)?);
    let mut rows = Vec::new();
    for p in peers {
        on.extend(own.store_files(&p));
        names.push(PathBuf::from(own.names).join(&p));
        rows.push((p.clone(), obj(vec![("names", own.names(files, &p)?), ("flags", own.flags(files, &p)?), ("store", Value::Null)])));
        out.stores.insert(p.clone(), own.store(files, &p).map_err(|e| format!("a peer's {e}"))?);
    }
    put(snap, "peers", Value::Object(rows));
    let raced = num(get(o, "since")).is_some_and(|t| moved(&on, t.as_f64())) || num(get(o, "sinceNames")).is_some_and(|t| moved(&names, t.as_f64()));
    Ok((out, if raced { "raced" } else { "same" }, String::new()))
}

/// The turns the kernel shows: the disk's, with the live messages it has ahead of them (rust_shadow.overlay).
fn shown(tree: &Tree, over: &Value) -> Result<Tree, String> {
    let run = |v: &Value, most: usize| match v {
        Value::Array(r) => match r.as_slice() {
            [Value::Int(a), Value::Int(b)] if 0 <= *a && a <= b && *b as usize <= most => Ok(*a as usize..*b as usize),
            _ => Err("a run past what this side parsed".to_string()),
        },
        _ => Err("neither a run nor an object".into()),
    };
    let mut turns = Vec::new();
    for t in list(over) {
        if matches!(t, Value::Array(_)) {
            turns.extend_from_slice(&tree.turns[run(t, tree.turns.len())?]);
            continue;
        }
        let of = match get(t, "of") {
            Value::Int(i) => tree.turns.get(*i as usize).ok_or("a turn past what this side parsed")?.atoms.as_slice(),
            _ => &[],
        };
        let mut atoms = Vec::new();
        for a in list(get(t, "atoms")) {
            if matches!(a, Value::Array(_)) {
                atoms.extend_from_slice(&of[run(a, of.len())?]);
            } else {
                atoms.push(Rc::new(romp_events::tree::Atom::live(a).map_err(|e| e.0.to_string())?));
            }
        }
        let at = |k: &str| num(get(t, k)).ok_or("a turn without its times");
        turns.push(romp_events::tree::Turn {
            id: text(get(t, "id")).ok_or("a turn without its id")?.to_string(),
            trigger: match get(t, "trigger") {
                Value::Null => None,
                v => Some(get(v, "uuid").clone()),
            },
            atoms,
            t: at("t")?,
            end: at("end")?,
            ended: *get(t, "ended") == Value::Bool(true),
            placed: match get(t, "placedEchoes") {
                Value::Array(ids) => Some(ids.iter().map(|u| text(u).map(str::to_string)).collect()),
                _ => None,
            },
            echo: *get(t, "echoTurn") == Value::Bool(true),
        });
    }
    Ok(Tree { turns, rompuuid: tree.rompuuid.clone(), name: tree.name.clone(), dir: tree.dir.clone(), color: tree.color.clone(),
              leaf_fsid: tree.leaf_fsid.clone(), landed: tree.landed.clone(), skill_loads: tree.skill_loads.clone() })
}

struct Answer {
    part: Option<String>,
    /// A part in pieces, for a long one.
    pieces: Vec<String>,
    /// A timeline lane for a page of them, and a row; the row is written down when it goes as a part of its own.
    lane: Option<Rc<lane::Made>>,
    row: Option<Value>,
    /// How many of the lanes are as they were made before.
    stood: usize,
    /// For a part that is served: what the kernel reads of it (`reads`, `peers`, `faults`), so that it need not decode the rest.
    head: Value,
    /// What the kernel keeps beside a part: the jump targets new to it, the agents' files read, and whether the API refused the login.
    anchors: Value,
    looked: Value,
    refused_login: bool,
    /// The session as light rows: what is said of them, and they.
    light: Option<(Value, String)>,
    tree: &'static str,
    inputs: &'static str,
    /// Each helper answered here, by its key in the snapshot.
    helpers: Vec<(String, &'static str)>,
    entry: &'static str,
    why: String,
    ms: [f64; 2],
}

impl Answer {
    fn none() -> Answer {
        Answer { part: None, pieces: vec![], lane: None, row: None, stood: 0, head: Value::Null, anchors: Value::Null, looked: Value::Null, refused_login: false, light: None, tree: "none", inputs: "none", helpers: vec![], entry: "none", why: String::new(), ms: [0.0; 2] }
    }

    fn refused(why: String) -> Answer {
        Answer { tree: "refused", entry: "refused", why, ..Answer::none() }
    }
}

/// A page to be shown, over another tree than the kernel's: nothing is made of it.
fn refuse_page(mut a: Answer) -> Answer {
    a.entry = "refused";
    a
}

fn answer(msg: &Value, sessions: &mut HashMap<String, Session>, mail: &mut Mail, cache: &mut Files, shared: &mut Shared, tick: u64) -> Answer {
    let mut a = Answer::none();
    let raced = |mut a: Answer| {
        a.tree = "raced";
        if *get(msg, "want") != Value::Null || *get(msg, "ask") == Value::Bool(true) {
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
        (a.head, a.part) = (Value::Null, None);
        if *get(msg, "want") != Value::Null || *get(msg, "ask") == Value::Bool(true) {
            a.entry = "refused";
        }
        a.why = why;
        a
    };
    let t0 = Instant::now();
    if let Err(e) = mail.bring(text(get(msg, "postal")).unwrap_or("")) {
        return refuse(a, format!("the postal log: {e}"));
    }
    let own = sessions.entry(sid.clone()).or_insert_with(|| Session { lane: None, tasks: Tasks::default(), launches: Launches::default(), typed: Default::default(), store: Store::thrifty(8 << 20, KEEP_TAIL), live: Live::slim(), states: None, digest: None, given: None, used: 0, named: Instant::now() });
    (own.used, own.named) = (tick, Instant::now());
    if *get(msg, "tree") == Value::Bool(true) && own.live.leaf().is_some_and(|l| l != leaf) {
        return refuse(a, "another transcript than the one held for this session".into()); // it would drop the one its parts are made of
    }
    let path = Path::new(text(get(msg, "states")).unwrap_or(""));
    let now = (stamp(path), num(get(msg, "now")));
    let same = own.states.as_ref().is_some_and(|(at, _)| *at == now);
    if own.states.as_ref().is_none_or(|(at, _)| at.0 != now.0) {
        match rows(&mut Store::new(), &path.to_string_lossy()) {
            Ok(r) => own.states = Some((now, r)),
            Err(e) => return refuse(a, format!("the states log: {e}")),
        }
    }
    let states = own.states.as_mut().map(|(at, r)| {
        at.1 = now.1;
        &*r
    }).expect("just read");
    let ask = Parse {
        leaf: &leaf,
        files: Some(&files),
        rompuuid: Some(&sid),
        name: None,
        color: "#888888",
        dir: Some(""),
        states,
        postal: &[],
        now: num(get(msg, "now")),
        sdk_human: *get(msg, "sdk") == Value::Bool(true),
        leaf_override: text(get(msg, "cut")),
        plant: None,
    };
    let made = own.live.kept(&mut own.store, &ask, &mail.index, mail.version, same);
    if made.is_err() || own.given.as_ref().is_some_and(|g| g.1 != own.live.stats.cold) {
        own.given = None; // a parse begun anew shares no atom with it: it would be a second copy, and stands for nothing
    }
    let tree = match made {
        Ok(t) => t,
        Err(e) => return refuse(a, e.0.to_string()),
    };
    a.ms[0] = t0.elapsed().as_secs_f64() * 1e3;
    if !unmoved(get(msg, "seen")) {
        return raced(a);
    }
    let over = match get(msg, "shown") {
        Value::Null => None,
        v => match shown(&tree, v) {
            Ok(t) => Some(t),
            Err(e) => return refuse(a, format!("the live messages: {e}")),
        },
    };
    let seen = over.as_ref().unwrap_or(&tree);
    a.tree = "none";
    if let Some(want) = text(get(msg, "digest")) {
        // the disk's turns, all of them: the live ones over them came with the question
        if own.digest.as_ref().is_none_or(|(t, _)| !Rc::ptr_eq(t, &tree)) {
            own.digest = Some((tree.clone(), outline(&tree)));
        }
        let same = own.digest.as_ref().is_some_and(|(_, d)| d == want);
        a.tree = if same { "same" } else { "diff" };
        if !same {
            a.why = format!("the turns, {} here", tree.turns.len());
            if *get(get(get(msg, "rows"), "finish"), "book") == Value::Bool(true) {
                return refuse_page(a);
            }
        }
    }
    if *get(msg, "turns") != Value::Null {
        a.tree = if a.tree == "none" { "same" } else { a.tree };
        if let Some(why) = turns_differ(get(msg, "turns"), get(msg, "turnCount"), seen) {
            (a.tree, a.why) = ("diff", why);
        }
    }
    let t1 = Instant::now();
    if *get(msg, "tree") == Value::Bool(true) {
        let made = light::light(own, &tree, &files, &leaf, get(msg, "have"));
        a.ms[1] = t1.elapsed().as_secs_f64() * 1e3;
        return match made {
            Ok(made) => {
                (a.light, a.entry) = (Some(made), "given");
                a
            }
            Err(e) => refuse(a, e.0.to_string()),
        };
    }
    if *get(msg, "units") != Value::Null {
        let made = own.typed.follow(&tree).map_err(String::from).and_then(|typed| {
            let ask = get(msg, "units");
            let store = get(ask, "store");
            let seams = obj(vec![("nodes", obj(vec![])), ("seams", get(store, "seams").clone())]);
            let seams: romp_views::snapshot::Store = serde_json::from_slice(dumps(&seams).as_bytes()).map_err(|e| format!("seams: {e}"))?;
            units::units(&units::Ask {
                turns: typed.turns.as_deref().unwrap_or_default(),
                store: (*store != Value::Null).then_some((store, &seams)),
                floor: units::floor(get(ask, "floor")),
                epoch: units::floor(get(ask, "epoch")),
                lazy: *get(ask, "lazy") == Value::Bool(true),
            })
        });
        a.ms[1] = t1.elapsed().as_secs_f64() * 1e3;
        return match made {
            Ok(v) => {
                (a.part, a.entry) = (Some(dumps(&v)), "given");
                a
            }
            Err(e) => refuse(a, e),
        };
    }
    if *get(msg, "rows") != Value::Null {
        // a page to be shown: the mail's rows are this process's own, and the finished rows alone go back
        let shown = *get(get(get(msg, "rows"), "finish"), "book") == Value::Bool(true);
        if shown && let Err(e) = mail.letters(text(get(msg, "postal")).unwrap_or("")) {
            return refuse(a, format!("the mail: {e}"));
        }
        let book = mail.book.as_ref().filter(|_| shown);
        let whole = |atoms: &[&romp_events::tree::Atom]| own.live.whole(&own.store, &ask, &mail.index, atoms).map_err(|e| e.0.to_string());
        let mut made = chat_rows(get(msg, "rows"), seen, &whole);
        if *get(get(msg, "rows"), "finish") != Value::Null {
            made = made.and_then(|mut m| {
                let done = finished(get(msg, "rows"), &sid, &m, book, &mut own.typed, &tree, seen)?;
                if shown {
                    return Ok(done);
                }
                put(&mut m, "done", done);
                Ok(m)
            });
        }
        a.ms[1] = t1.elapsed().as_secs_f64() * 1e3;
        return match made {
            Ok(v) => {
                a.entry = "given";
                if shown {
                    (a.pieces, a.head) = (romp_json::dumps_list(list(&v)), Value::Bool(true)); // on a line of its own, for the one who asked to read
                } else {
                    a.part = Some(dumps(&v));
                }
                a
            }
            Err(e) => refuse(a, e),
        };
    }
    if *get(msg, "lane") != Value::Null {
        let made = lane_of(msg, &sid, own, &tree, seen, cache);
        a.ms[1] = t1.elapsed().as_secs_f64() * 1e3;
        return match made {
            Ok(Drawn::Kept(lane, stood)) => {
                (a.lane, a.stood, a.entry) = (Some(lane), stood as usize, "given");
                a
            }
            Ok(Drawn::Whole(text)) => {
                (a.part, a.entry) = (Some(text), "given");
                a
            }
            Ok(Drawn::Raced) => {
                a.entry = "raced";
                a
            }
            Err(e) => refuse(a, e),
        };
    }
    // a session's row on the timeline, or the status of its open chat: one asks what the other does, and each a little more
    let (asked_row, asked_status) = (get(msg, "row"), get(msg, "status"));
    if *asked_row != Value::Null || *asked_status != Value::Null {
        let ask = if *asked_row != Value::Null { asked_row } else { asked_status };
        let own_ = Own::of(get(msg, "own"));
        let store = match own_.store(cache, &sid) {
            Ok(x) => x,
            Err(e) => return refuse(a, e),
        };
        let since = num(get(get(msg, "own"), "since"));
        let state = Path::new(text(get(get(msg, "mem"), "state")).unwrap_or(""));
        let [goals, journal] = own_.store_files(&sid);
        let anchor = text(get(ask, "anchor")).filter(|a| !a.is_empty() && *a != sid).map(|a| state.join("states").join(format!("{a}.jsonl")));
        let mut read = vec![goals, journal, Path::new(text(get(msg, "postal")).unwrap_or("")).to_path_buf()];
        if *asked_row != Value::Null {
            read.extend([state.join("comments").join(format!("{sid}.json")), state.join("episodes").join(format!("{sid}.jsonl"))]);
        }
        read.extend(anchor.clone());
        if since.is_some_and(|t| moved(&read, t.as_f64())) {
            a.entry = "raced";
            return a;
        }
        let (naps, known) = match cache.slept(state, get(ask, "naps")) {
            Ok(x) => x,
            Err(e) => return refuse(a, e),
        };
        let typed = own.typed.follow(&tree);
        let world = World {
            sid: &sid,
            state: Path::new(text(get(get(msg, "mem"), "state")).unwrap_or("")).to_path_buf(),
            waits: mail.waits.as_ref(),
            tasks: RefCell::new(&mut own.tasks),
            launches: RefCell::new(&mut own.launches),
            typed: typed.as_ref().map(|t| *t).map_err(String::clone),
            leaf: &leaf,
            live: get(ask, "live"),
            mem: get(msg, "mem"),
            now: num(get(ask, "now")).map_or(0.0, |n| n.as_f64()),
            tree: &tree,
            shown: seen,
            store: Some(&store),
            states,
            files: &own.store,
            states_path: text(get(msg, "states")).unwrap_or(""),
            goal_path: String::new(),
        };
        let made = if *asked_row != Value::Null {
            row::row(&world, ask, &naps[..known])
        } else {
            anchor.map_or(Ok(Vec::new()), |p| rows(&mut Store::new(), &p.to_string_lossy())).and_then(|log| status::status(&world, ask, &naps[..known], &log))
        };
        a.ms[1] = t1.elapsed().as_secs_f64() * 1e3;
        return match made {
            Ok(v) => {
                (a.row, a.entry) = (Some(v), "given");
                a
            }
            Err(e) => refuse(a, e),
        };
    }
    let mut snap = get(get(msg, "case"), "snapshot").clone();
    let asked = *get(msg, "ask") == Value::Bool(true);
    let inline = get(&snap, "liveMap").clone(); // a question may bring its own
    let live_map = if inline == Value::Null { &shared.live } else { &inline };
    let read = if asked { read_all(msg, &mut snap, live_map, &sid, cache) } else { own_inputs(msg, &mut snap, &sid, cache) };
    let (readings, inputs, why) = match read {
        Ok(x) => x,
        Err(e) => return refuse(a, e),
    };
    a.inputs = inputs;
    if asked && inputs == "raced" {
        a.entry = "raced";
        return a;
    }
    if !why.is_empty() {
        a.why = format!("{}{}{why}", a.why, if a.why.is_empty() { "" } else { "; " });
    }
    let snapped = |k: &str| get(&snap, k);
    let facts = get(snapped("sessions"), &sid);
    let transcripts = &own.store;
    let world_state = text(get(get(msg, "mem"), "state")).unwrap_or("");
    let paths = get(msg, "own");
    let typed = own.typed.follow(&tree);
    let world = World {
        sid: &sid,
        state: Path::new(world_state).to_path_buf(),
        waits: mail.waits.as_ref(),
        tasks: RefCell::new(&mut own.tasks),
        launches: RefCell::new(&mut own.launches),
        typed: typed.as_ref().map(|t| *t).map_err(String::clone),
        leaf: &leaf,
        live: get(live_map, &sid),
        mem: get(msg, "mem"),
        now: num(get(snapped("world"), "now")).map_or(0.0, |n| n.as_f64()),
        tree: &tree,
        shown: seen,
        store: readings.stores.get(&sid),
        states,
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
    let want = text(get(msg, "want"));
    if want.is_none() && !asked {
        return a;
    }
    let t1 = if asked { Instant::now() } else { t1 };
    awaiting::looked();
    let mut answers = match world.all(get(facts, "recorded"), asked) {
        Ok(v) => v,
        Err(e) => return refuse(a, e),
    };
    drop(world);
    if asked && get(get(msg, "mem"), "interrupting") != &Value::Null && get(get(msg, "mem"), "interrupting") != get(&answers, "interrupting") {
        return refuse(a, "interrupting: a click came or settled meanwhile".into());
    }
    let ask = get(get(msg, "mem"), "ask");
    if *ask != Value::Null {
        put(&mut answers, "currentAsk", ask.clone());
    }
    let l = awaiting::looked();
    a.looked = obj(vec![("folder", Value::Bool(l.folder)), ("agents", Value::Array(l.agents.iter().map(|x| s(x)).collect()))]);
    a.refused_login = truthy(get(get(&answers, "apiError"), "authErr"));
    if let Some(f) = member(&mut snap, "sessions").and_then(|x| member(x, &sid)) {
        put(f, "recorded", answers);
    }
    let typed = if over.is_some() { own.typed.bring(seen) } else { own.typed.now() };
    let on_disk = over.is_some().then(|| typed::last_turn(&tree)).transpose();
    match typed.and_then(|t| derive(msg, &mut snap, &readings, &sid, t, on_disk?.as_ref(), shared)) {
        Err(e) => {
            a.entry = "refused";
            a.why = format!("{}{}{e}", a.why, if a.why.is_empty() { "" } else { "; " });
        }
        Ok((mut got, moved)) => {
            a.anchors = moved;
            if *get(msg, "serve") == Value::Bool(true) {
                if got == Value::Null {
                    return refuse(a, "a session that shows nothing".into());
                }
                keep_looked(&mut got, Path::new(&leaf), &a.looked);
                a.head = obj(["reads", "peers", "faults"].iter().filter_map(|k| member(&mut got, k).map(|v| (*k, v.clone()))).collect());
            }
            let text = dumps(&got);
            let Some(want) = want else {
                a.part = Some(text);
                a.entry = "given";
                a.ms[1] = t1.elapsed().as_secs_f64() * 1e3;
                return a;
            };
            let same = text == want;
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

/// The chat's rows for a range of turns, for `"rows": {"lo", "hi", "ext", "notes", "cursors", "last_t", "last_model", "afterInterrupt",
/// "openSkill", "narration"}`.
fn chat_rows(ask: &Value, seen: &Tree, whole: &dyn Fn(&[&romp_events::tree::Atom]) -> Result<Vec<Value>, String>) -> Result<Value, String> {
    let at = |k: &str| match get(ask, k) {
        Value::Int(n) if *n >= 0 => Ok(*n as usize),
        _ => Err(format!("rows without their {k}")),
    };
    let (lo, hi, ext) = (at("lo")?, at("hi")?, at("ext")?.min(seen.turns.len()));
    if lo > ext {
        return Err("rows past the last turn".into());
    }
    let mut made = whole(&seen.turns[lo..ext].iter().flat_map(|t| &t.atoms).map(|a| &**a).collect::<Vec<_>>())?.into_iter();
    let turns: Vec<_> = seen.turns.iter().enumerate().map(|(i, t)| chat::rows::Turn {
        t: t.t,
        end: t.end,
        atoms: (lo..ext).contains(&i).then(|| made.by_ref().take(t.atoms.len()).collect()),
    }).collect();
    let mut chips = std::collections::HashSet::new();
    let notes = |k: &str| list(get(get(ask, "notes"), k));
    for a in seen.turns.iter().flat_map(|t| &t.atoms).filter(|_| !notes("gestures").is_empty()) {
        if a.rec.has("command") && a.rec.has("_echo_text") {
            let field = |k: &str| a.rec.get(k).map_or(Value::Null, |v| v.value());
            chips.insert((int(&field("t"))?, text(&field("_echo_text")).ok_or("a command that is no text")?.to_string()));
        }
    }
    let mut cursors = [0; 5];
    for (to, from) in cursors.iter_mut().zip(list(get(ask, "cursors"))) {
        *to = int(from)? as usize;
    }
    chat::rows::rows(&chat::rows::Ask {
        turns: &turns,
        other: &|i| seen.turns[i].atoms.iter().map(|a| a.rec.value()).collect(),
        chips,
        lo,
        hi,
        ext,
        notes: chat::rows::Notes { orphans: notes("orphans"), recoveries: notes("recoveries"), gaveups: notes("gaveups"), gestures: notes("gestures"), efforts: notes("efforts") },
        cursors,
        last_t: get(ask, "last_t").clone(),
        last_model: get(ask, "last_model").clone(),
        after_interrupt: *get(ask, "afterInterrupt") == Value::Bool(true),
        open_skill: *get(ask, "openSkill") == Value::Bool(true),
        narration: get(ask, "narration"),
        landed: &|u| seen.landed.iter().any(|x| **x == *u),
        after: *get(get(ask, "finish"), "page") == Value::Bool(false),
        texts: *get(ask, "texts") == Value::Bool(true),
    })
}

/// The rows as the chat shows them, for `"finish"` beside what the rows were asked with; `made` is chat_rows's.
fn finished(ask: &Value, sid: &str, made: &Value, book: Option<&chat::book::Book>, own: &mut typed::Typed, tree: &Rc<Tree>, seen: &Tree) -> Result<Value, String> {
    let facts = get(ask, "finish");
    own.follow(tree)?;
    let typed = if std::ptr::eq(&**tree, seen) { own.now()? } else { own.bring(seen)? };
    let seams = obj(vec![("nodes", obj(vec![])), ("seams", get(facts, "seams").clone())]);
    let seams: romp_views::snapshot::Store = serde_json::from_slice(dumps(&seams).as_bytes()).map_err(|e| format!("seams: {e}"))?;
    let at = |k: &str| int(get(ask, k)).map(|n| n.max(0) as usize);
    let starts = list(get(made, "starts")).iter().map(|n| int(n).map(|n| n as usize)).collect::<Result<Vec<_>, _>>()?;
    let rows = [list(get(made, "events")), list(get(made, "late"))].concat();
    chat::finish::finish(&chat::finish::Ask {
        facts,
        sid,
        tree: seen,
        typed: typed.turns.as_deref().unwrap_or_default(),
        seams: &seams,
        lo: at("lo")?,
        hi: at("hi")?,
        ext: at("ext")?,
        page: *get(facts, "page") == Value::Bool(true),
        starts: &starts,
        book,
    }, rows).map(Value::Array)
}

/// A lane as asked for: whole, as text, or as a page keeps it, and whether it is the one made last. Raced: a file it is read from moved
/// since the kernel read it.
enum Drawn {
    Raced,
    Whole(String),
    Kept(Rc<lane::Made>, bool),
}

fn is<T>(kept: &Weak<T>, now: &Rc<T>) -> bool {
    std::ptr::eq(kept.as_ptr(), Rc::as_ptr(now))
}

/// The segment part of a session's timeline lane, for `"lane": {"live", "branch", "naps", "state"}`; with `"paged"` for a page.
fn lane_of(msg: &Value, sid: &str, own: &mut Session, tree: &Rc<Tree>, seen: &Tree, cache: &mut Files) -> Result<Drawn, String> {
    let (ask, o) = (get(msg, "lane"), get(msg, "own"));
    let files = Own::of(o);
    let (store, captions) = (files.store(cache, sid)?, files.captions(cache, sid)?);
    let state = Path::new(text(get(ask, "state")).unwrap_or(""));
    let archive = state.join("archive").join(format!("{sid}.json"));
    let stood = stamp(&archive); // before it is read
    let mut on = vec![files.captions_file(sid), archive];
    on.extend(files.store_files(sid));
    if num(get(o, "since")).is_some_and(|t| moved(&on, t.as_f64())) {
        return Ok(Drawn::Raced);
    }
    let paged = truthy(get(msg, "paged"));
    let asked = dumps(&Value::Array(["shown"].iter().map(|k| get(msg, k)).chain(["live", "branch", "naps"].iter().map(|k| get(ask, k))).cloned().collect()));
    if let Some(k) = own.lane.as_ref().filter(|_| paged)
        && is(&k.tree, tree) && is(&k.store, &store.json) && is(&k.captions, &captions.json) && k.archive == stood && k.asked == asked
    {
        return Ok(Drawn::Kept(k.made.clone(), true));
    }
    if paged {
        own.lane = None; // before the next is made, which then takes its room
    }
    own.typed.follow(tree)?;
    let typed = if std::ptr::eq(&**tree, seen) { own.typed.now()? } else { own.typed.bring(seen)? };
    let (naps, known) = cache.slept(state, get(ask, "naps"))?;
    let all = lane::lane(&lane::Ask {
        sid,
        turns: typed.turns.as_deref().unwrap_or_default(),
        store: &store.json,
        typed: &store.typed,
        captions: &captions.json,
        live: *get(ask, "live") == Value::Bool(true),
        branch: num(get(ask, "branch")),
        naps: &naps[..known],
        state,
    })?;
    if !paged {
        return Ok(Drawn::Whole(dumps(&all)));
    }
    let made = Rc::new(lane::Made::of(&all)?);
    own.lane = Some(LaneKept { tree: Rc::downgrade(tree), store: Rc::downgrade(&store.json), captions: Rc::downgrade(&captions.json), archive: stood, asked, made: made.clone() });
    Ok(Drawn::Kept(made, false))
}

/// kernel._feed_sub_record: what was read of the subagents folder goes with the part, last among its reads.
fn keep_looked(part: &mut Value, leaf: &Path, looked: &Value) {
    let agents = list(get(looked, "agents"));
    let folder = truthy(get(looked, "folder"));
    if !folder && agents.is_empty() {
        return;
    }
    let trees = if folder { vec![s(&awaiting::beside(leaf).to_string_lossy())] } else { vec![] };
    let agents = agents.iter().map(|a| Value::Array(vec![s(&leaf.to_string_lossy()), a.clone()])).collect();
    if member(part, "reads").is_none() {
        put(part, "reads", obj(vec![]));
    }
    put(member(part, "reads").expect("just put"), "subagents", obj(vec![("trees", Value::Array(trees)), ("agents", Value::Array(agents))]));
}

/// The session's part of the feed over this side's tree and the inputs sent.
/// With it, the places its cards now jump to that are new to the kernel's memory of them (kernel._node_anchor_last, `mem.anchors`).
fn derive(msg: &Value, facts: &mut Value, readings: &Readings, sid: &str, typed: &romp_views::tree::Tree, on_disk: Option<&romp_views::tree::Tree>, shared: &mut Shared) -> Result<(Value, Value), String> {
    let apart = *get(facts, "board") == Value::Null;
    if apart {
        if shared.typed.is_none() {
            return Err(format!("the shared facts: {}", if shared.why.is_empty() { "none came" } else { &shared.why }));
        }
        for k in ["board", "liveMap"] {
            put(facts, k, obj(vec![]));
        }
    }
    let mut snap = load::snapshot_from_slice(dumps(facts).as_bytes())?;
    if apart {
        (snap.board, snap.live_map) = shared.typed.take().unzip();
    }
    let got = over(msg, &mut snap, readings, sid, typed, on_disk);
    if apart {
        shared.typed = snap.board.take().zip(snap.live_map.take());
    }
    got
}

fn over(msg: &Value, snap: &mut Snapshot, readings: &Readings, sid: &str, typed: &romp_views::tree::Tree, on_disk: Option<&romp_views::tree::Tree>) -> Result<(Value, Value), String> {
    for (id, s) in snap.sessions.iter_mut().flat_map(|m| m.0.iter_mut()) {
        s.store = Some(readings.stores.get(id).map(|b| b.typed.clone()));
        s.captions = Some(readings.captions.as_ref().map(|b| b.typed.clone()));
    }
    for (id, p) in snap.peers.iter_mut().flat_map(|m| m.0.iter_mut()) {
        p.store = Some(readings.stores.get(id).map(|b| b.typed.clone()));
    }
    layer6::validate_but_stores(snap)?; // those were looked at when they were read (inputs::fit)
    let none = *get(get(msg, "case"), "parsed") == Value::Bool(false); // Python had no parse to read
    let mut build = layer6::Build::from_parts(snap, (!none).then_some((sid, typed)), None);
    build.on_disk = on_disk;
    let mut table = AnchorTable::default();
    if let Value::Object(kept) = get(get(msg, "mem"), "anchors") {
        for (id, pair) in kept {
            let [prompt, Value::Str(work)] = list(pair) else { return Err("a remembered place without its work".into()) };
            table.0.insert(id.to_string(), (text(prompt).map(str::to_string), work.clone()));
        }
    }
    let before = table.0.clone();
    let got = build.entry(snap.alive().first().ok_or("no session in the snapshot")?, &mut table);
    let got = got.map_err(|r| format!("the part: {}", r.exc))?; // Python raises there too, or a fact was not read
    let mut moved: Vec<_> = table.0.into_iter().filter(|(id, p)| before.get(id) != Some(p)).collect();
    moved.sort();
    let moved = moved.into_iter().map(|(id, (prompt, work))| (id.into(), Value::Array(vec![prompt.map_or(Value::Null, Value::Str), Value::Str(work)])));
    Ok((got, Value::Object(moved.collect())))
}

/// `romp-read --stores GOALS OVERRIDES`: for each session id on a line, the store as this side reads it, or why it will not. For the
/// tests, which hold it to Python's loader.
fn stores(goals: &str, overrides: &str) {
    let own = Own { goals, overrides, captions: "", names: "", flags: "" };
    let mut files = Files::default();
    for sid in std::io::stdin().lock().lines().map_while(Result::ok) {
        match own.store(&mut files, &sid) {
            Ok(b) => println!("{}", dumps(&b.json)),
            Err(why) => println!("refused {why}"),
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
    if argv == ["--fn"] {
        return chat::serve();
    }
    let mut sessions: HashMap<String, Session> = HashMap::new();
    let mut mail = Mail::default();
    let mut files = Files::default();
    let mut shared = Shared::none(String::new());
    let mut logs = frame::Logs::default();
    let mut drawn: Option<draw::Drawn> = None;
    let keep = std::env::var(KEEP_MB).ok().and_then(|v| v.parse::<usize>().ok()).map_or(KEEP_BYTES, |mb| mb.saturating_mul(1 << 20));
    let (stdin, mut out) = (std::io::stdin().lock(), std::io::stdout().lock());
    let mut dropped = 0;
    for (tick, line) in stdin.lines().enumerate() {
        let Ok(line) = line else { return };
        let a = match decode(line.as_bytes()) {
            Ok(msg) if *get(&msg, "shared") != Value::Null => {
                shared = Shared::new(get(&msg, "shared"));
                continue;
            }
            Ok(mut msg) if *get(&msg, "board") != Value::Null => {
                // the whole feed frame over the parts the kernel has just folded: no session's own, and nothing read here
                let (id, t0) = (get(&msg, "id").clone(), Instant::now());
                let ask = member(&mut msg, "board").map_or(Value::Null, |v| std::mem::replace(v, Value::Null));
                let got = std::panic::catch_unwind(|| romp_views::layer7::compose(ask).map(|v| dumps(&v))).unwrap_or_else(|_| Err("a panic".into()));
                let a = match got {
                    Ok(part) => Answer { part: Some(part), entry: "given", ms: [0.0, t0.elapsed().as_secs_f64() * 1e3], ..Answer::none() },
                    Err(why) => Answer::refused(why),
                };
                (id, a)
            }
            Ok(msg) if *get(&msg, "page") != Value::Null => {
                // the whole timeline page from what only the kernel knows: every session's bars and row are made here
                // with "draw": {"base": n} to be sent, as what moved since the page n (draw.rs), on a line of its own
                let t0 = Instant::now();
                let got = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                    page::page(get(&msg, "page"), &mut |m| {
                        // a page looks at all of them: none is parsed for it, and which was asked about longest ago stays so
                        let sid = text(get(m, "sid")).unwrap_or("").to_string();
                        let Some(used) = sessions.get(&sid).map(|x| x.used) else { return Answer { entry: "raced", ..Answer::none() } }; // put out since
                        let a = answer(m, &mut sessions, &mut mail, &mut files, &mut shared, tick as u64);
                        if let Some(x) = sessions.get_mut(&sid) {
                            x.used = used;
                        }
                        a
                    }, |ask, page| match get(&msg, "draw") {
                        Value::Null => frame::compose(&mut logs, ask, page),
                        d => draw::draw(&mut drawn, num(get(d, "base")).map(|n| n.as_f64() as i64), &mut logs, ask, page),
                    })
                }));
                let a = match got {
                    Ok(Ok((part, stood))) => Answer { part: Some(part), stood, entry: "given", head: get(&msg, "draw").clone(), ms: [0.0, t0.elapsed().as_secs_f64() * 1e3], ..Answer::none() },
                    Ok(Err(page::Not::Raced)) => Answer { entry: "raced", ..Answer::none() },
                    Ok(Err(page::Not::Refused(why))) => Answer::refused(why),
                    Err(_) => {
                        (sessions, logs, drawn) = (HashMap::new(), frame::Logs::default(), None);
                        Answer::refused("a panic".into())
                    }
                };
                (get(&msg, "id").clone(), a)
            }
            Ok(msg) if *get(&msg, "timeline") != Value::Null => {
                // the timeline's frame over the bars the kernel has just drawn
                let t0 = Instant::now();
                let got = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| frame::Page::of(get(&msg, "timeline")).and_then(|p| frame::compose(&mut logs, get(&msg, "timeline"), &p))));
                let a = match got {
                    Ok(Ok(part)) => Answer { part: Some(part), entry: "given", ms: [0.0, t0.elapsed().as_secs_f64() * 1e3], ..Answer::none() },
                    Ok(Err(why)) => Answer::refused(why),
                    Err(_) => {
                        logs = frame::Logs::default();
                        Answer::refused("a panic".into())
                    }
                };
                (get(&msg, "id").clone(), a)
            }
            Ok(msg) => {
                // a panic in one session's port ends that answer, not the process, and its session starts over
                let got = std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| answer(&msg, &mut sessions, &mut mail, &mut files, &mut shared, tick as u64)));
                let a = got.unwrap_or_else(|_| {
                    sessions.remove(text(get(&msg, "sid")).unwrap_or(""));
                    if shared.typed.is_none() && shared.came != Value::Null {
                        shared = Shared::new(&shared.came); // it was out for the part that failed
                    }
                    Answer::refused("a panic".into())
                });
                (get(&msg, "id").clone(), a)
            }
            Err(e) if line.starts_with("{\"shared\"") => {
                shared = Shared::none(format!("unread: {}", e.reason())); // it has no answer, or the next question would take it for its own
                continue;
            }
            Err(e) => {
                (Value::Null, Answer::refused(format!("the line: {}", e.reason())))
            }
        };
        if let Some(x) = sessions.values_mut().max_by_key(|x| x.used) {
            for p in x.store.entries().map(|(p, _)| p.clone()).collect::<Vec<_>>() {
                x.store.release(&p, KEEP_TAIL);
            }
        }
        // a session is mostly its tree; the transcript's own bytes are let go
        let size = |x: &Session| {
            let (atoms, packed) = x.live.size();
            x.store.entries().map(|(_, e)| e.bytes_held() + e.records() * RECORD).sum::<usize>() + atoms * ATOM + packed * PACKED
        };
        let held = |m: &HashMap<String, Session>| m.values().map(size).sum::<usize>();
        forget(&mut sessions, Instant::now());
        while sessions.len() > 1 && held(&sessions) > keep {
            let oldest = sessions.iter().min_by_key(|(_, x)| x.used).map(|(k, _)| k.clone()).expect("not empty");
            sessions.remove(&oldest);
            dropped += 1;
        }
        let (id, mut a) = a;
        let mut part = a.part.take().or_else(|| a.row.take().map(|r| dumps(&r)));
        let (light, rows) = a.light.take().unwrap_or((Value::Null, String::new()));
        let raw = a.head != Value::Null && part.is_some();
        let row = obj(vec![
            ("id", id),
            ("tree", s(a.tree)),
            ("inputs", s(a.inputs)),
            ("helpers", Value::Object(a.helpers.into_iter().map(|(k, v)| (k, s(v))).collect())),
            ("entry", s(a.entry)),
            ("head", a.head),
            ("part", if raw { Value::Null } else { part.take().map_or(Value::Null, Value::Str) }),
            ("anchors", a.anchors),
            ("looked", a.looked),
            ("refusedLogin", Value::Bool(a.refused_login)),
            ("light", light),
            ("why", s(&a.why)),
            ("stood", Value::Int(a.stood as i64)),
            ("ms", Value::Array(a.ms.iter().map(|m| Value::Float((m * 100.0).round() / 100.0)).collect())),
            ("held", Value::Int(held(&sessions) as i64)),
            ("dropped", Value::Int(dropped)),
            ("holds", Value::Array(sessions.iter().filter(|(_, x)| x.live.leaf().is_some()).map(|(k, _)| s(k)).collect())), // with a parse that stands
        ]);
        let said = writeln!(out, "{}", dumps(&row)).and_then(|()| part.map_or(Ok(()), |p| writeln!(out, "{p}")))
            .and_then(|()| a.pieces.iter().try_for_each(|p| out.write_all(p.as_bytes()))).and_then(|()| if a.pieces.is_empty() { Ok(()) } else { writeln!(out) })
            .and_then(|()| out.write_all(rows.as_bytes())).and_then(|()| out.flush());
        if said.is_err() {
            return;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A conversation nobody has asked about for a day is let go, with room or without; one asked about since stays.
    #[test]
    fn what_nobody_names_for_a_day_is_let_go() {
        let leaf = std::env::temp_dir().join(format!("romp-read-named-{}.jsonl", std::process::id()));
        std::fs::write(&leaf, "{\"type\": \"user\", \"uuid\": \"u1\", \"parentUuid\": null, \"timestamp\": \"2026-01-01T00:00:00Z\", \"message\": {\"role\": \"user\", \"content\": \"hi\"}}\n").unwrap();
        let at = s(leaf.to_str().unwrap());
        let (mut sessions, mut mail, mut files, mut shared) = (HashMap::new(), Mail::default(), Files::default(), Shared::none(String::new()));
        for sid in ["a", "b"] {
            let ask = obj(vec![("sid", s(sid)), ("leaf", at.clone()), ("files", Value::Array(vec![at.clone()])), ("now", Value::Int(1)), ("seen", Value::Array(vec![]))]);
            answer(&ask, &mut sessions, &mut mail, &mut files, &mut shared, 1);
        }
        let later = Instant::now() + KEEP_FOR - Duration::from_secs(60);
        forget(&mut sessions, later);
        assert_eq!(sessions.len(), 2);
        sessions.get_mut("b").unwrap().named = later;
        forget(&mut sessions, later + Duration::from_secs(120));
        assert_eq!(sessions.keys().collect::<Vec<_>>(), ["b"]);
        std::fs::remove_file(&leaf).unwrap();
    }

    /// The postal log read as it grows, is cut, written anew, emptied or gone, is what it is read at once; and it says so when it moved.
    #[test]
    fn letters_read_from_a_log_as_it_goes() {
        let mut x = 0x2545_F491_4F6C_DD1Du64;
        let mut below = |n: usize| {
            x ^= x >> 12;
            x ^= x << 25;
            x ^= x >> 27;
            (x.wrapping_mul(0x2545_F491_4F6C_DD1D) >> 33) as usize % n
        };
        let path = std::env::temp_dir().join(format!("romp-read-letters-{}.jsonl", std::process::id()));
        let p = path.to_string_lossy().into_owned();
        let (mut grew, mut waits, mut refused, mut letters) = (0, 0, 0, 0);
        for _ in 0..60 {
            let (mut mail, mut body, mut t) = (Mail::default(), String::new(), 100);
            for _ in 0..25 {
                let mut row = || {
                    t += [0, 1, 4, -2][below(4)];
                    let (f, to) = (["a", "b", "c"][below(3)], ["a", "b", "c", "peer:x"][below(4)]);
                    let ev = ["sent", "sent", "sent", "sent", "exec", "bounced", "unexec"][below(7)];
                    let host = if below(6) == 0 { r#", "from_host": "h", "from": "n""# } else { "" };
                    format!(r#"{{"ev": "{ev}", "id": "m{}", "from_id": "{f}", "to_id": "{to}", "toName": "h:n", "body": "w{}", "why": "x", "kind": "{}", "t": {t}{host}}}"#, below(30), below(4), ["question", "coordinate"][below(2)]) + "\n"
                };
                let more: String = (0..3).map(|_| row()).collect();
                let last = row();
                match below(14) {
                    0 => body = more,
                    1 => body.truncate(below(body.len() + 1)),
                    2 => body.clear(),
                    3 => body += &last[..last.len() / 2], // still being written, or never ended
                    4 => body += ["not json\n", "{\"id\": 5, \"from_id\": \"a\"}\n"][below(2)], // passed over; refused
                    _ => {
                        body += &more;
                        grew += 1;
                    }
                }
                if below(20) == 0 {
                    let _ = std::fs::remove_file(&path);
                } else {
                    std::fs::write(&path, &body).unwrap();
                }
                let (was, had) = (mail.version, mail.index.clone());
                let mut anew = Mail::default();
                let (got, want) = (mail.bring(&p), anew.bring(&p));
                assert_eq!(got, want, "{body}");
                if got.is_err() {
                    refused += 1;
                    body.clear(); // and goes on from a log that reads
                    continue;
                }
                assert_eq!((&mail.index, &mail.waits), (&anew.index, &anew.waits), "{body}");
                assert!(mail.index == had || mail.version > was);
                let said = |m: &mut Mail| {
                    let b = m.letters(&p).unwrap();
                    ((0..30).map(|i| b.letter(&format!("m{i}"))).collect::<Vec<_>>(), (0..4).map(|i| b.of_words(&format!("w{i}"))).collect::<Vec<_>>())
                };
                let (book, want) = (said(&mut mail), said(&mut anew));
                assert_eq!(book, want, "{body}");
                let whole = |o: &Value| book.1.iter().flatten().flatten().any(|l| l == o);
                assert!(book.0.iter().all(|l| l.as_ref().unwrap().as_ref().is_none_or(whole)), "a letter is found by its words too");
                letters += book.0.iter().filter(|l| matches!(l, Ok(Some(l)) if *get(l, "bounced") != Value::Null)).count();
                waits += usize::from(mail.waits.as_ref().is_ok_and(|w| *w != Waits::default()));
            }
        }
        let _ = std::fs::remove_file(&path);
        assert!(grew > 500 && waits > 500 && refused > 20 && letters > 200, "{grew} {waits} {refused} {letters}");
    }
}

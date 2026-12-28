//! M2.3: a cold `parse_session`, from the files to the session tree: the lineage closure, `_assemble`'s whole road,
//! `synthesize_orphans`, `synthesize_idle`, `segment_turns`, `_finalize_turn`. No assembly entry, no restored document, no
//! tail-first window: those roads answer as the whole parse does, and stay Python's.
//!
//! `Tree::to_value` is `parse_session`'s dict, keys in Python's insertion order. The work is `live::Live`'s, which a cold parse
//! runs once from nothing.

use crate::author::Postal;
use crate::graph::stem;
use crate::live::Live;
use crate::pack::{P, Packed};
use crate::pytime::parse_z;
use crate::rec::{Blocks, Rec, get, is, str_or_none, truthy};
use crate::Refused;
use romp_json::Value;
use romp_transcript::{DecodeError, Store, decode};
use romp_views::fxhash::FxSet;
use romp_views::pystr::strip;
use romp_views::record::Num;
use romp_views::sha1;
use std::cell::OnceCell;
use std::cmp::Ordering;
use std::io::BufRead;
use std::path::{Path, PathBuf};
use std::rc::Rc;

/// A deliberate defect, planted by the comparison to show it would catch one.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Plant {
    /// A salvaged reply is matched against the whole session, not the turns beside it.
    MatchFar,
    /// An idle span may start before the first atom.
    IdleBefore,
    /// A compaction joins the turn running.
    BoundaryJoins,
    /// An interrupt does not end its turn.
    InterruptOpen,
}

impl Plant {
    pub fn parse(s: &str) -> Option<Plant> {
        Some(match s {
            "match-far" => Plant::MatchFar,
            "idle-before" => Plant::IdleBefore,
            "boundary-joins" => Plant::BoundaryJoins,
            "interrupt-open" => Plant::InterruptOpen,
            _ => return None,
        })
    }
}

/// `parse_session`'s arguments. `states` and `postal` are the rows, read by the caller.
pub struct Parse<'a> {
    pub leaf: &'a str,
    /// None: the leaf alone.
    pub files: Option<&'a [String]>,
    /// None: the leaf's stem.
    pub rompuuid: Option<&'a str>,
    pub name: Option<&'a str>,
    pub color: &'a str,
    /// None: the leaf's directory.
    pub dir: Option<&'a str>,
    pub states: &'a [Value],
    pub postal: &'a [Value],
    pub now: Option<Num>,
    pub sdk_human: bool,
    pub leaf_override: Option<&'a str>,
    pub plant: Option<Plant>,
}

/// An atom with what the grouping asks of it.
pub struct Atom {
    /// The dict, without `_seq`, in one block.
    pub rec: Packed,
    /// The record it was made of, for `Live::whole`. None: made here or absorbed into a turn, and whole as it is.
    pub(crate) from: Option<crate::graph::Id>,
    /// `_text_hash8`, once a turn's id asks.
    hash: OnceCell<String>,
    t: Num,
    end: Option<Num>,
    seq: Num,
    user: bool,
    assistant: bool,
    boundary: bool,
    idle: bool,
    opener: bool,
    command: bool,
    interrupt: bool,
    /// Its message's `stop_reason` is one of `END_STOPS`.
    stops: bool,
    /// It has a `toolUseResult`, a `skillMd`: what a cut down one no longer shows.
    pub(crate) result: bool,
    pub(crate) skill: bool,
}

/// A turn, its atoms shared with whoever made them.
#[derive(Clone)]
pub struct Turn {
    pub id: String,
    /// The trigger's uuid, for a turn an opener started.
    pub trigger: Option<Value>,
    pub atoms: Vec<Rc<Atom>>,
    pub t: Num,
    pub end: Num,
    pub ended: bool,
    /// The unsent messages the kernel placed here by their time (`placedEchoes`), and that the turn is of nothing else (`echoTurn`):
    /// never of a parse.
    pub placed: Option<Vec<Option<String>>>,
    pub echo: bool,
}

impl Turn {
    /// Whether it says what `b` says. The live tree hands out the same atoms while they stand, but makes the idle spans and the salvaged
    /// replies anew each time.
    pub fn same(&self, b: &Turn) -> bool {
        (self.t, self.end, self.ended) == (b.t, b.end, b.ended) && self.id == b.id && self.trigger == b.trigger && self.atoms.len() == b.atoms.len()
            && self.atoms.iter().zip(&b.atoms).all(|(x, y)| Rc::ptr_eq(x, y) || x.same(y))
    }
}

/// `parse_session`'s answer.
#[derive(Clone)]
pub struct Tree {
    pub rompuuid: String,
    pub name: String,
    pub dir: String,
    pub color: String,
    pub leaf_fsid: String,
    pub turns: Vec<Turn>,
    pub landed: Vec<Rc<str>>,
    pub skill_loads: Value,
}

impl Tree {
    pub fn to_value(&self) -> Value {
        let turns = self.turns.iter().map(|t| {
            object(vec![
                ("id", s(&t.id)),
                ("trigger", t.trigger.as_ref().map_or(Value::Null, |u| object(vec![("uuid", u.clone())]))),
                ("t", value(t.t)),
                ("end", value(t.end)),
                ("ended", Value::Bool(t.ended)),
                ("atoms", Value::Array(t.atoms.iter().map(|a| a.rec.value()).collect())),
            ])
        });
        object(vec![
            ("rompUuid", s(&self.rompuuid)),
            ("name", s(&self.name)),
            ("dir", s(&self.dir)),
            ("color", s(&self.color)),
            ("leafFsid", s(&self.leaf_fsid)),
            ("turns", Value::Array(turns.collect())),
            ("landedTextUuids", Value::Array(self.landed.iter().map(|u| s(u)).collect())),
            ("skillLoads", self.skill_loads.clone()),
        ])
    }
}

fn num(v: Option<&Value>) -> Option<Num> {
    match v {
        Some(Value::Int(i)) => Some(Num::Int(*i)),
        Some(Value::Float(f)) if f.is_finite() => Some(Num::Float(*f)),
        _ => None,
    }
}

pub(crate) fn value(n: Num) -> Value {
    match n {
        Num::Int(i) => Value::Int(i),
        Num::Float(f) => Value::Float(f),
    }
}

/// `10 ** 12 + t`.
fn late(t: Num) -> Num {
    match t {
        Num::Int(i) => Num::Int(1_000_000_000_000 + i),
        Num::Float(f) => Num::Float(1e12 + f),
    }
}

/// A states row's time. One past 2**62 is refused: `int()` of it, or 10**12 more, would not fit where Python's still does.
fn row_time(v: Option<&Value>) -> Result<Num, Refused> {
    let t = num(v).ok_or(Refused("a state row's time is not a number"))?;
    if t.as_f64().abs() < 4.6e18 { Ok(t) } else { Err(Refused("a state row's time is out of range")) }
}

/// `int(t)`.
fn whole(t: Num) -> i64 {
    match t {
        Num::Int(i) => i,
        Num::Float(f) => f as i64,
    }
}

pub(crate) fn text(rec: &Rec) -> Result<std::borrow::Cow<'_, str>, Refused> {
    Blocks::of(get(rec, "message")).text()
}

impl Atom {
    /// From the dict `atoms()` gives, `_seq` and all.
    pub fn new(v: Value) -> Result<Atom, Refused> {
        Atom::cut(v, |_| {})
    }

    /// `new`, and of the dict only what `less` leaves is kept: what the atom says of itself is read of the whole.
    pub(crate) fn cut(v: Value, less: impl FnOnce(&mut Rec)) -> Result<Atom, Refused> {
        let Value::Object(mut rec) = v else { return Err(Refused("an atom is not an object")) };
        let at = rec.iter().position(|(k, _)| k == "_seq").expect("every atom has a place");
        let seq = num(Some(&rec.remove(at).1)).expect("a place is a number");
        let ty = get(&rec, "type");
        let (user, assistant, system, idle) = (is(ty, "user"), is(ty, "assistant"), is(ty, "system"), is(ty, "idle"));
        let opener = user
            && match get(&rec, "author") {
                Some(Value::Str(a)) => a == "human" || a == "sdk" || a == "romp",
                Some(Value::Object(_)) => true,
                _ => false,
            };
        let stop = match get(&rec, "message") {
            Some(Value::Object(m)) => get(m, "stop_reason"),
            _ => None,
        };
        let mut atom = Atom {
            t: num(get(&rec, "t")).ok_or(Refused("an atom's time is not a number"))?,
            end: num(get(&rec, "end")),
            seq,
            user,
            assistant,
            boundary: system && is(get(&rec, "subtype"), "compact_boundary"),
            idle,
            opener,
            command: truthy(get(&rec, "command")),
            interrupt: user && text(&rec)?.starts_with("[Request interrupted by user"),
            stops: is(stop, "end_turn") || is(stop, "stop_sequence"),
            result: get(&rec, "toolUseResult").is_some(),
            skill: get(&rec, "skillMd").is_some_and(|v| *v != Value::Null),
            hash: OnceCell::new(),
            from: None,
            rec: Packed::of(&[]),
        };
        less(&mut rec);
        atom.rec = Packed::of(&rec);
        Ok(atom)
    }

    pub(crate) fn hash8(&self) -> Result<&str, Refused> {
        if self.hash.get().is_none() {
            let _ = self.hash.set(sha1::hex(self.rec.text()?.as_bytes())[..8].to_string());
        }
        Ok(self.hash.get().expect("just set"))
    }

    /// From a dict of the kernel's own, a live message it shows ahead of the transcript: its place is where it is put.
    pub fn live(v: &Value) -> Result<Atom, Refused> {
        let Value::Object(o) = v else { return Err(Refused("an atom is not an object")) };
        let mut o: Rec = o.iter().filter(|(k, _)| k != "_seq").cloned().collect();
        o.push(("_seq".into(), Value::Int(0)));
        o.push(("_live".into(), Value::Bool(true)));
        Atom::new(Value::Object(o))
    }

    /// The same atom of the same record, by value.
    fn same(&self, b: &Atom) -> bool {
        (self.from, self.seq, self.result, self.skill) == (b.from, b.seq, b.result, b.skill) && self.rec == b.rec
    }

    pub fn t(&self) -> Num {
        self.t
    }

    pub(crate) fn seq(&self) -> Num {
        self.seq
    }

    pub(crate) fn assistant(&self) -> bool {
        self.assistant
    }

    pub(crate) fn boundary(&self) -> bool {
        self.boundary
    }

    /// `_is_opener`.
    pub(crate) fn opens(&self) -> bool {
        self.opener
    }

    pub fn is_user(&self) -> bool {
        self.user
    }

    /// `is_interrupt_record`.
    pub fn interrupts(&self) -> bool {
        self.interrupt
    }

    /// The `author` member, None when the atom has none.
    pub fn author(&self) -> Option<P<'_>> {
        self.rec.get("author")
    }

    /// `_text_of(_content(message))`.
    pub fn text(&self) -> Result<std::borrow::Cow<'_, str>, Refused> {
        self.rec.text()
    }

    /// Whether its uuid is `u`, null where it has none.
    pub(crate) fn is_uuid(&self, u: &Value) -> bool {
        match (self.rec.get("uuid"), u) {
            (None, u) => *u == Value::Null,
            (Some(v), Value::Str(u)) => v.is(u),
            (Some(v), u) => v.value() == *u,
        }
    }

    fn stop(&self) -> Num {
        self.end.unwrap_or(self.t)
    }
}

/// Python's `max` and `min` over numbers: the first of equals.
pub(crate) fn first_by(it: impl Iterator<Item = Num>, want: Ordering) -> Option<Num> {
    it.reduce(|a, b| if b.py_cmp(a) == want { b } else { a })
}

/// `segment_turns`, without the ids.
pub(crate) fn segment(atoms: &[Rc<Atom>], plant: Option<Plant>) -> Vec<Turn> {
    let mut order: Vec<&Rc<Atom>> = atoms.iter().collect();
    order.sort_by(|a, b| a.t.py_cmp(b.t).then_with(|| a.seq.py_cmp(b.seq)));
    let mut turns: Vec<Turn> = Vec::new();
    let mut ended = false;
    let open = |a: &Rc<Atom>, trigger: Option<Value>| Turn {
        id: String::new(),
        trigger,
        placed: None,
        echo: false,
        atoms: vec![a.clone()],
        t: a.t,
        end: a.t,
        ended: false,
    };
    for a in order {
        if a.boundary && plant != Some(Plant::BoundaryJoins) {
            turns.push(open(a, None));
            ended = true;
            continue;
        }
        match turns.last_mut() {
            Some(cur) if !(a.opener && ended) => cur.atoms.push(a.clone()),
            _ => {
                turns.push(open(a, a.opener.then(|| a.rec.get("uuid").map_or(Value::Null, P::value))));
                ended = false;
            }
        }
        if a.assistant {
            ended = a.stops;
        }
        if a.user && (a.command || (a.interrupt && plant != Some(Plant::InterruptOpen))) {
            ended = true;
        }
    }
    for turn in &mut turns {
        let (first, all) = (&turn.atoms[0], || turn.atoms.iter());
        turn.end = first_by(all().map(|a| a.stop()), Ordering::Greater).expect("a turn holds an atom");
        let last = all().rfind(|a| a.assistant);
        turn.ended = last.is_some_and(|a| a.stops)
            || (last.is_none() && (first.command || first.boundary))
            || (plant != Some(Plant::InterruptOpen)
                && all().rfind(|a| !a.command && !a.idle).is_some_and(|a| a.interrupt));
    }
    turns.sort_by(|a, b| a.t.py_cmp(b.t));
    turns
}

/// `_turn_id` for each turn.
pub(crate) fn name_turns(turns: &mut [Turn], rompuuid: &str) -> Result<(), Refused> {
    for t in turns {
        let named = match &t.trigger {
            Some(u) => t.atoms.iter().find(|a| a.is_uuid(u)),
            None => t.atoms.first(),
        };
        t.id = format!("{rompuuid}:{}:{}", t.t.percent_d(), named.expect("a turn holds its trigger").hash8()?);
    }
    Ok(())
}

/// `synthesize_idle`.
pub(crate) fn idle(p: &Parse, atoms: &[Rc<Atom>], sid: &Value) -> Result<Vec<Rc<Atom>>, Refused> {
    if p.now.is_some_and(|n| !n.as_f64().is_finite()) {
        return Err(Refused("the time now is not finite"));
    }
    let mut rows: Vec<(Num, bool)> = Vec::new();
    for r in p.states {
        let Value::Object(r) = r else { continue };
        match get(r, "t") {
            None | Some(Value::Null) => {}
            t => {
                let t = row_time(t)?;
                rows.push((t, is(get(r, "state"), "idle") || is(get(r, "state"), "waiting")));
            }
        }
    }
    let (Some(lo), Some(hi)) =
        (first_by(atoms.iter().map(|a| a.t), Ordering::Less), first_by(atoms.iter().map(|a| a.stop()), Ordering::Greater))
    else {
        return Ok(Vec::new());
    };
    rows.sort_by(|a, b| a.0.py_cmp(b.0));
    let limit = first_by([hi, p.now.filter(|n| n.truthy()).unwrap_or(hi)].into_iter(), Ordering::Greater).expect("two");
    let mut out = Vec::new();
    for (i, &(start, rest)) in rows.iter().enumerate() {
        let end = rows.get(i + 1).map_or(p.now.unwrap_or(hi), |r| r.0);
        if !rest || !start.py_lt(end) || limit.py_lt(start) || (start.py_lt(lo) && p.plant != Some(Plant::IdleBefore)) {
            continue;
        }
        out.push(Rc::new(Atom::new(object(vec![
            ("type", s("idle")),
            ("uuid", Value::Null),
            ("session_id", sid.clone()),
            ("t", value(start)),
            ("end", value(end)),
            ("_seq", value(late(start))),
        ]))?));
    }
    Ok(out)
}

fn s(v: &str) -> Value {
    Value::Str(v.to_string())
}

fn object(f: Vec<(&str, Value)>) -> Value {
    Value::Object(f.into_iter().map(|(k, v)| (k.to_string(), v)).collect())
}

/// `_file_head_t`: the stamp of a file's first uuid-bearing record, read by `\n` lines, a last one without its newline included.
pub(crate) fn head_t(path: &str) -> Result<Option<i64>, Refused> {
    let Ok(file) = std::fs::File::open(path) else { return Ok(None) };
    let mut file = std::io::BufReader::new(file);
    let mut held = Vec::new();
    loop {
        held.clear();
        match file.read_until(b'\n', &mut held) {
            Err(_) | Ok(0) => return Ok(None),
            Ok(_) => {}
        }
        let line = trim(&held);
        if line.is_empty() {
            continue;
        }
        let r = match decode(line) {
            Ok(Value::Object(r)) => r,
            Ok(_) => continue,
            Err(DecodeError::Syntax(_)) if line.iter().filter(|b| matches!(b, b'[' | b'{')).count() < 9000 => continue,
            Err(DecodeError::Syntax(_)) => return Err(Refused("nesting too deep")), // Python may raise RecursionError here
            Err(e) => return Err(Refused(e.reason())),
        };
        if truthy(get(&r, "uuid")) {
            return match get(&r, "timestamp") {
                Some(Value::Str(t)) => Ok(parse_z(t)?.filter(|&t| t != 0)),
                v if truthy(v) => Err(Refused("a timestamp is not a string")),
                _ => Ok(None),
            };
        }
    }
}

/// `bytes.strip()`.
fn trim(mut l: &[u8]) -> &[u8] {
    let space = |b: &u8| matches!(b, b' ' | b'\t' | b'\n' | b'\r' | 0x0b | 0x0c);
    while let [b, rest @ ..] = l
        && space(b)
    {
        l = rest;
    }
    while let [rest @ .., b] = l
        && space(b)
    {
        l = rest;
    }
    l
}

/// `synthesize_orphans` over `_orphan_rows_from`'s rows: replies that streamed and that the transcript never kept.
pub(crate) fn orphans(
    p: &Parse,
    heads: &mut dyn FnMut() -> Result<Option<i64>, Refused>,
    atoms: &[Rc<Atom>],
    landed: &dyn Fn(&str) -> bool,
    sid: &Value,
) -> Result<Vec<Rc<Atom>>, Refused> {
    struct Marker<'a> {
        t: Num,
        text: &'a str,
        uuid: &'a str,
    }
    let mut marks: Vec<Marker> = Vec::new();
    let mut any = false;
    for r in p.states {
        let Value::Object(r) = r else { continue };
        let Some(Value::Object(o)) = get(r, "orphanReply") else { continue };
        any = true;
        let t = match get(r, "t") {
            v if !truthy(v) => continue,
            v => row_time(v)?,
        };
        let text = str_or_none(get(o, "text"), "a salvaged reply's text is not a string")?.map_or("", strip);
        let uuid = str_or_none(get(o, "uuid"), "a salvaged reply's uuid is not a string")?.unwrap_or("");
        marks.push(Marker { t, text, uuid });
    }
    if !any {
        return Ok(Vec::new());
    }
    // no marker from before the conversation began (`_conversation_floor`)
    let floor = heads()?;
    if let Some(f) = floor {
        marks.retain(|m| !m.t.py_lt(Num::Int(f)));
    }
    if atoms.is_empty() || marks.is_empty() {
        return Ok(Vec::new());
    }
    let mut seen: FxSet<&str> = FxSet::default();
    let mut kept = Vec::new(); // the assistant texts
    for a in atoms {
        let t = a.rec.text()?;
        if let Some(u) = a.rec.get("uuid").and_then(P::str).filter(|_| !t.is_empty()) {
            seen.insert(u);
        }
        if a.assistant && !t.is_empty() {
            kept.push(t);
        }
    }
    let either = |a: &str, b: &str| a.starts_with(b) || b.starts_with(a);
    let mut turns: Option<Vec<Turn>> = None;
    let mut made: Vec<(i64, &str)> = Vec::new();
    let mut out = Vec::new();
    for m in &marks {
        let t = whole(m.t);
        if m.text.is_empty() || m.text.starts_with("API Error:") || m.text == "(no content)" {
            continue;
        }
        if !m.uuid.is_empty() && (landed(m.uuid) || seen.contains(m.uuid)) {
            continue;
        }
        if kept.iter().any(|k| either(m.text, k)) || made.iter().any(|(_, k)| either(m.text, k)) {
            if p.plant == Some(Plant::MatchFar) {
                continue;
            }
            if turns.is_none() {
                let mut all = atoms.to_vec();
                all.extend(idle(p, atoms, sid)?);
                turns = Some(segment(&all, None));
            }
            let tu = turns.as_ref().expect("just made");
            // the turn holding the first atom at or after the marker, and the one on each side
            let j = tu.iter().position(|x| {
                let end = if x.end.truthy() { x.end } else { x.t };
                !end.py_lt(Num::Int(t))
            });
            let j = j.unwrap_or(tu.len() - 1);
            let near = j.saturating_sub(1)..tu.len().min(j + 2);
            let turn_at = |t: i64| tu.partition_point(|x| !Num::Int(t).py_lt(x.t)).saturating_sub(1);
            let mut same = made.iter().any(|&(mt, k)| near.contains(&turn_at(mt)) && either(m.text, k));
            for a in tu[near].iter().flat_map(|x| &x.atoms).filter(|a| a.assistant) {
                let k = a.rec.text()?;
                same |= !k.is_empty() && either(m.text, &k);
            }
            if same {
                continue;
            }
        }
        let uuid = if m.uuid.is_empty() { format!("orphan:{t}") } else { m.uuid.to_string() };
        let block = object(vec![("type", s("text")), ("text", s(m.text))]);
        out.push(Rc::new(Atom::new(object(vec![
            ("type", s("assistant")),
            ("uuid", Value::Str(uuid)),
            ("session_id", sid.clone()),
            ("t", Value::Int(t)),
            ("fsid", Value::Null),
            ("parentUuid", Value::Null),
            ("orphaned", Value::Bool(true)),
            (
                "message",
                object(vec![("role", s("assistant")), ("content", Value::Array(vec![block])), ("stop_reason", s("end_turn"))]),
            ),
            ("_seq", value(late(Num::Int(t)))),
        ]))?));
        if !m.uuid.is_empty() {
            seen.insert(m.uuid);
        }
        made.push((t, m.text));
    }
    Ok(out)
}

/// `resume_fork_links(srows)`.
pub(crate) fn resume_links(states: &[Value]) -> Result<Vec<(String, String)>, Refused> {
    let mut out: Vec<(String, String)> = Vec::new();
    for r in states {
        let Value::Object(r) = r else { return Err(Refused("a state row is not an object")) };
        let Some(Value::Object(rf)) = get(r, "resumeFork") else { continue };
        const WHY: &str = "a resume row's session is not a string";
        let (Some(from), Some(to)) = (str_or_none(get(rf, "from"), WHY)?, str_or_none(get(rf, "to"), WHY)?) else { continue };
        match out.iter_mut().find(|(k, _)| k == to) {
            Some(l) => l.1 = from.to_string(),
            None => out.push((to.to_string(), from.to_string())),
        }
    }
    Ok(out)
}

/// `_lineage_closure`.
pub(crate) fn closure(leaf: &str, files: &[String], links: &[(String, String)]) -> Result<Vec<String>, Refused> {
    let mut out = files.to_vec();
    let mut have: Vec<String> = files.iter().map(|f| stem(f)).collect();
    let mut at = stem(leaf);
    for _ in 0..16 {
        let Some((_, from)) = links.iter().find(|(to, _)| *to == at) else { break };
        at = from.clone();
        if at.contains(['/', '\0']) || at.len() > 200 {
            return Err(Refused("a resume row's session is no file name")); // Path.with_name or the stat raises
        }
        let f: PathBuf = Path::new(leaf).with_file_name(format!("{at}.jsonl"));
        if !have.contains(&at) && f.exists() {
            out.push(f.to_string_lossy().into_owned());
            have.push(at.clone());
        }
    }
    Ok(out)
}

/// `str(Path(leaf).parent)`: repeated slashes and `.` parts dropped.
pub(crate) fn parent_dir(leaf: &str) -> Result<String, Refused> {
    if leaf.starts_with("//") {
        return Err(Refused("a path that begins with two slashes")); // POSIX keeps them apart, and so does Python
    }
    let parts = Path::new(leaf).parent().into_iter().flat_map(Path::components);
    let dir: PathBuf = parts.filter(|c| *c != std::path::Component::CurDir).collect();
    Ok(if dir.as_os_str().is_empty() { ".".into() } else { dir.to_string_lossy().into_owned() })
}

/// `_load_postal_index(rows)`.
pub fn postal_index(rows: &[Value]) -> Result<Postal, Refused> {
    let mut out = Postal::new();
    postal_more(&mut out, rows)?;
    Ok(out)
}

/// The rows after those `out` was made of: the first to name a message says who sent it.
pub fn postal_more(out: &mut Postal, rows: &[Value]) -> Result<(), Refused> {
    for r in rows {
        let Value::Object(r) = r else { continue };
        const WHY: &str = "a postal row's id is not a string";
        if let (Some(id), Some(from)) = (str_or_none(get(r, "id"), WHY)?, str_or_none(get(r, "from_id"), WHY)?) {
            out.entry(id.to_string()).or_insert_with(|| from.to_string());
        }
    }
    Ok(())
}

/// `parse_session` by its whole road.
pub fn parse(store: &mut Store, p: &Parse) -> Result<Tree, Refused> {
    Live::default().update(store, p, &postal_index(p.postal)?, 1)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn paths_as_pathlib_reads_them() {
        for (leaf, dir) in [("/w//a/./s.jsonl", "/w/a"), ("s.jsonl", "."), ("./x/s.jsonl", "x"), ("/s.jsonl", "/"), ("/w/../s.jsonl", "/w/..")] {
            assert_eq!(parent_dir(leaf).unwrap(), dir, "{leaf}");
        }
        assert!(parent_dir("//w/s.jsonl").is_err());
        for (name, st) in [("a/s0.jsonl", "s0"), ("s0.", "s0."), (".hid", ".hid"), ("a.b.c", "a.b"), ("plain", "plain")] {
            assert_eq!(stem(name), st, "{name}");
        }
    }

    #[test]
    fn a_time_past_the_range_is_refused() {
        assert!(row_time(Some(&Value::Float(1e20))).is_err());
        assert!(row_time(Some(&Value::Int(i64::MAX))).is_err());
        assert_eq!(row_time(Some(&Value::Float(5.5))), Ok(Num::Float(5.5)));
    }
}

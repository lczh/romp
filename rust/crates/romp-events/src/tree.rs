//! M2.3: a cold `parse_session`, from the files to the session tree: the lineage closure, `_assemble`'s whole road,
//! `synthesize_orphans`, `synthesize_idle`, `segment_turns`, `_finalize_turn`. No assembly entry, no restored document, no
//! tail-first window: those roads answer as the whole parse does, and stay Python's.
//!
//! The tree is `parse_session`'s dict, keys in Python's insertion order.

use crate::atoms::{self, Ask, Plant as AtomPlant};
use crate::author::Postal;
use crate::graph::{Graph, Input};
use crate::pytime::parse_z;
use crate::rec::{Blocks, Rec, get, is, str_or_none, truthy};
use crate::Refused;
use romp_json::Value;
use romp_transcript::{DecodeError, Store, decode};
use romp_views::fxhash::FxSet;
use romp_views::pystr::strip;
use romp_views::record::Num;
use romp_views::sha1;
use std::cmp::Ordering;
use std::path::{Path, PathBuf};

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
#[derive(Clone)]
struct Atom {
    rec: Rec, // without `_seq`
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
}

struct Turn {
    /// The trigger's uuid, for a turn an opener started.
    trigger: Option<Value>,
    atoms: Vec<usize>,
    t: Num,
    end: Num,
    ended: bool,
}

fn num(v: Option<&Value>) -> Option<Num> {
    match v {
        Some(Value::Int(i)) => Some(Num::Int(*i)),
        Some(Value::Float(f)) if f.is_finite() => Some(Num::Float(*f)),
        _ => None,
    }
}

fn value(n: Num) -> Value {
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

/// `int(t)`.
fn whole(t: Num) -> i64 {
    match t {
        Num::Int(i) => i,
        Num::Float(f) => f as i64,
    }
}

fn text(rec: &Rec) -> Result<std::borrow::Cow<'_, str>, Refused> {
    Blocks::of(get(rec, "message")).text()
}

impl Atom {
    fn new(v: Value) -> Result<Atom, Refused> {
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
        Ok(Atom {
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
            rec,
        })
    }

    fn stop(&self) -> Num {
        self.end.unwrap_or(self.t)
    }
}

/// Python's `max` and `min` over numbers: the first of equals.
fn first_by(it: impl Iterator<Item = Num>, want: Ordering) -> Option<Num> {
    it.reduce(|a, b| if b.py_cmp(a) == want { b } else { a })
}

/// `segment_turns`, turns by their atoms' places in `atoms`, without the ids.
fn segment(atoms: &[Atom], plant: Option<Plant>) -> Vec<Turn> {
    let mut order: Vec<usize> = (0..atoms.len()).collect();
    order.sort_by(|&a, &b| atoms[a].t.py_cmp(atoms[b].t).then_with(|| atoms[a].seq.py_cmp(atoms[b].seq)));
    let mut turns: Vec<Turn> = Vec::new();
    let mut ended = false;
    let open = |i: usize, trigger: Option<Value>| Turn { trigger, atoms: vec![i], t: Num::Int(0), end: Num::Int(0), ended: false };
    for i in order {
        let a = &atoms[i];
        if a.boundary && plant != Some(Plant::BoundaryJoins) {
            turns.push(open(i, None));
            ended = true;
            continue;
        }
        match turns.last_mut() {
            Some(cur) if !(a.opener && ended) => cur.atoms.push(i),
            _ => {
                turns.push(open(i, a.opener.then(|| get(&a.rec, "uuid").cloned().unwrap_or(Value::Null))));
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
        let at = |i: usize| &atoms[turn.atoms[i]];
        let all = || turn.atoms.iter().map(|&i| &atoms[i]);
        turn.t = at(0).t;
        turn.end = first_by(all().map(Atom::stop), Ordering::Greater).expect("a turn holds an atom");
        let last = all().rfind(|a| a.assistant);
        let worked = last.is_some();
        turn.ended = last.is_some_and(|a| a.stops)
            || (!worked && (at(0).command || at(0).boundary))
            || (plant != Some(Plant::InterruptOpen)
                && all().rfind(|a| !a.command && !a.idle).is_some_and(|a| a.interrupt));
    }
    turns.sort_by(|a, b| a.t.py_cmp(b.t));
    turns
}

/// `synthesize_idle`.
fn idle(p: &Parse, atoms: &[Atom], sid: &Value) -> Result<Vec<Atom>, Refused> {
    let mut rows: Vec<(Num, bool)> = Vec::new();
    for r in p.states {
        let Value::Object(r) = r else { continue };
        match get(r, "t") {
            None | Some(Value::Null) => {}
            t => {
                let t = num(t).ok_or(Refused("a state row's time is not a number"))?;
                rows.push((t, is(get(r, "state"), "idle") || is(get(r, "state"), "waiting")));
            }
        }
    }
    let (Some(lo), Some(hi)) =
        (first_by(atoms.iter().map(|a| a.t), Ordering::Less), first_by(atoms.iter().map(Atom::stop), Ordering::Greater))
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
        out.push(Atom::new(object(vec![
            ("type", s("idle")),
            ("uuid", Value::Null),
            ("session_id", sid.clone()),
            ("t", value(start)),
            ("end", value(end)),
            ("_seq", value(late(start))),
        ]))?);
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
fn head_t(path: &str) -> Result<Option<i64>, Refused> {
    let Ok(body) = std::fs::read(path) else { return Ok(None) };
    for line in body.split(|&b| b == b'\n') {
        let line = trim(line);
        if line.is_empty() {
            continue;
        }
        let r = match decode(line) {
            Ok(Value::Object(r)) => r,
            Ok(_) | Err(DecodeError::Syntax(_)) => continue,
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
    Ok(None)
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
fn orphans(p: &Parse, files: &[String], atoms: &[Atom], landed: &FxSet<&str>, sid: &Value) -> Result<Vec<Atom>, Refused> {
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
            v => num(v).ok_or(Refused("a state row's time is not a number"))?,
        };
        let text = str_or_none(get(o, "text"), "a salvaged reply's text is not a string")?.map_or("", strip);
        let uuid = str_or_none(get(o, "uuid"), "a salvaged reply's uuid is not a string")?.unwrap_or("");
        marks.push(Marker { t, text, uuid });
    }
    if !any {
        return Ok(Vec::new());
    }
    // no marker from before the conversation began: the earliest head, when every file has one
    let mut floor: Option<i64> = None;
    for (i, f) in files.iter().enumerate() {
        let Some(t) = head_t(f)? else {
            floor = None;
            break;
        };
        floor = Some(if i == 0 { t } else { floor.expect("set by the first").min(t) });
    }
    if let Some(f) = floor {
        marks.retain(|m| !m.t.py_lt(Num::Int(f)));
    }
    if atoms.is_empty() || marks.is_empty() {
        return Ok(Vec::new());
    }
    let mut seen: FxSet<&str> = FxSet::default();
    let mut kept: Vec<Option<String>> = Vec::with_capacity(atoms.len()); // an assistant atom's text, by its place
    for a in atoms {
        let t = text(&a.rec)?;
        if let Some(Value::Str(u)) = get(&a.rec, "uuid").filter(|_| !t.is_empty()) {
            seen.insert(u);
        }
        kept.push((a.assistant && !t.is_empty()).then(|| t.into_owned()));
    }
    let either = |a: &str, b: &str| a.starts_with(b) || b.starts_with(a);
    let mut turns: Option<(Vec<Atom>, Vec<Turn>)> = None;
    let mut made: Vec<(i64, &str)> = Vec::new();
    let mut out = Vec::new();
    for m in &marks {
        let t = whole(m.t);
        if m.text.is_empty() || m.text.starts_with("API Error:") || m.text == "(no content)" {
            continue;
        }
        if !m.uuid.is_empty() && (landed.contains(m.uuid) || seen.contains(m.uuid)) {
            continue;
        }
        if kept.iter().flatten().any(|k| either(m.text, k)) || made.iter().any(|(_, k)| either(m.text, k)) {
            if p.plant == Some(Plant::MatchFar) {
                continue;
            }
            if turns.is_none() {
                let mut all = atoms.to_vec();
                all.extend(idle(p, atoms, sid)?);
                let tu = segment(&all, None);
                turns = Some((all, tu));
            }
            let (_, tu) = turns.as_ref().expect("just made");
            // the turn holding the first atom at or after the marker, and the one on each side
            let j = tu.iter().position(|x| {
                let end = if x.end.truthy() { x.end } else { x.t };
                !end.py_lt(Num::Int(t))
            });
            let j = j.unwrap_or(tu.len() - 1);
            let near = j.saturating_sub(1)..tu.len().min(j + 2);
            let turn_at = |t: i64| tu.partition_point(|x| !Num::Int(t).py_lt(x.t)).saturating_sub(1);
            if made.iter().any(|&(mt, k)| near.contains(&turn_at(mt)) && either(m.text, k))
                || tu[near].iter().flat_map(|x| &x.atoms).any(|&i| {
                    kept.get(i).and_then(Option::as_ref).is_some_and(|k| either(m.text, k))
                })
            {
                continue;
            }
        }
        let uuid = if m.uuid.is_empty() { format!("orphan:{t}") } else { m.uuid.to_string() };
        let block = object(vec![("type", s("text")), ("text", s(m.text))]);
        out.push(Atom::new(object(vec![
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
        ]))?);
        if !m.uuid.is_empty() {
            seen.insert(m.uuid);
        }
        made.push((t, m.text));
    }
    Ok(out)
}

/// `resume_fork_links(srows)`.
fn resume_links(states: &[Value]) -> Result<Vec<(String, String)>, Refused> {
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
fn closure(leaf: &str, files: &[String], links: &[(String, String)]) -> Vec<String> {
    let stem = |f: &str| Path::new(f).file_stem().map(|x| x.to_string_lossy().into_owned()).unwrap_or_default();
    let mut out = files.to_vec();
    let mut have: Vec<String> = files.iter().map(|f| stem(f)).collect();
    let mut at = stem(leaf);
    for _ in 0..16 {
        let Some((_, from)) = links.iter().find(|(to, _)| *to == at) else { break };
        at = from.clone();
        let f: PathBuf = Path::new(leaf).with_file_name(format!("{at}.jsonl"));
        if !have.contains(&at) && f.exists() {
            out.push(f.to_string_lossy().into_owned());
            have.push(at.clone());
        }
    }
    out
}

/// `_load_postal_index(rows)`.
fn postal_index(rows: &[Value]) -> Result<Postal, Refused> {
    let mut out = Postal::new();
    for r in rows {
        let Value::Object(r) = r else { continue };
        const WHY: &str = "a postal row's id is not a string";
        if let (Some(id), Some(from)) = (str_or_none(get(r, "id"), WHY)?, str_or_none(get(r, "from_id"), WHY)?) {
            out.entry(id.to_string()).or_insert_with(|| from.to_string());
        }
    }
    Ok(out)
}

/// `parse_session` by its whole road.
pub fn parse(store: &mut Store, p: &Parse) -> Result<Value, Refused> {
    let leaf = Path::new(p.leaf);
    let leaf_stem = leaf.file_stem().map(|x| x.to_string_lossy().into_owned()).unwrap_or_default();
    let rompuuid = p.rompuuid.unwrap_or(&leaf_stem);
    let links = resume_links(p.states)?;
    let own = [p.leaf.to_string()];
    let files = closure(p.leaf, p.files.unwrap_or(&own), &links);
    let mut records = Vec::new();
    let input = Input { files: &files, leaf: p.leaf, leaf_override: p.leaf_override, resume_links: &links };
    let g = Graph::read(store, &input, None, Some(&mut records))?;
    let postal = postal_index(p.postal)?;
    let sid = s(rompuuid);
    let ask = Ask { session: sid.clone(), sdk_human: p.sdk_human, postal: &postal };
    let (made, carry) = atoms::atoms(&g, records, &ask, None::<AtomPlant>)?;
    let mut atoms = made.into_iter().map(Atom::new).collect::<Result<Vec<_>, _>>()?;
    let mut landed: Vec<&str> = g.landed_text().map(|u| g.name(u)).collect();
    landed.sort_unstable();
    let on_disk: FxSet<&str> = landed.iter().copied().collect();
    let mut lost = orphans(p, &files, &atoms, &on_disk, &sid)?;
    // a pending cut: no salvaged reply from after the cut record
    if let Some(u) = p.leaf_override.filter(|o| !o.is_empty()).and_then(|o| g.lookup(o)).filter(|&u| g.kind(u).is_some()) {
        let cut = g.place(u).0;
        if cut != 0 {
            lost.retain(|a| !Num::Int(cut).py_lt(a.t));
        }
    }
    atoms.extend(lost);
    let rest = idle(p, &atoms, &sid)?;
    atoms.extend(rest);
    let mut turns = Vec::new();
    let made = segment(&atoms, p.plant);
    let mut atoms: Vec<Option<Atom>> = atoms.into_iter().map(Some).collect();
    for t in made {
        let own: Vec<Atom> = t.atoms.iter().map(|&i| atoms[i].take().expect("one turn an atom")).collect();
        let named = match &t.trigger {
            Some(u) => own.iter().find(|a| get(&a.rec, "uuid").unwrap_or(&Value::Null) == u),
            None => own.first(),
        };
        let hash = &sha1::hex(named.map(|a| text(&a.rec)).transpose()?.unwrap_or_default().as_bytes())[..8];
        turns.push(object(vec![
            ("id", Value::Str(format!("{rompuuid}:{}:{hash}", t.t.percent_d()))),
            ("trigger", t.trigger.map_or(Value::Null, |u| object(vec![("uuid", u)]))),
            ("t", value(t.t)),
            ("end", value(t.end)),
            ("ended", Value::Bool(t.ended)),
            ("atoms", Value::Array(own.into_iter().map(|a| Value::Object(a.rec)).collect())),
        ]));
    }
    let dir = p.dir.map(str::to_string);
    let dir = dir.unwrap_or_else(|| match leaf.parent().map(|d| d.to_string_lossy().into_owned()) {
        Some(d) if !d.is_empty() => d,
        _ => ".".to_string(),
    });
    Ok(object(vec![
        ("rompUuid", sid),
        ("name", s(p.name.filter(|n| !n.is_empty()).unwrap_or(rompuuid))),
        ("dir", Value::Str(dir)),
        ("color", s(p.color)),
        ("leafFsid", Value::Str(leaf_stem.clone())),
        ("turns", Value::Array(turns)),
        ("landedTextUuids", Value::Array(landed.into_iter().map(s).collect())),
        ("skillLoads", carry.skill_loads(&g)),
    ]))
}

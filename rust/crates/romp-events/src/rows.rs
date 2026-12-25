//! M3.1: the tree as light rows, in the shape Python's assembly document has (em.asm_checkpoint_write): a turn with its scalars and its
//! segments; an atom with its fields and, for its body, where its record is and what the ids, the gates and the joins read of it.
//! Written from what the live tree holds, and nothing of it is kept.

use crate::Refused;
use crate::graph::{Id, Type};
use crate::live::Live;
use crate::rec::{Blocks, get, is, truthy};
use crate::text;
use crate::tree::{Atom, Turn, first_by, segment, value};
use romp_json::{Value, write_str, write_value};
use romp_transcript::Store;
use romp_views::fxhash::{FxMap, FxSet};
use romp_views::layer1::{romp_inject_search, scheduled_preamble_match};
use romp_views::pystr;
use romp_views::record::Num;
use romp_views::sha1;
use std::cmp::Ordering;
use std::path::Path;
use std::rc::Rc;

const NONE: Value = Value::Null;
/// The fields a restored atom has first: those a record's row says.
const HEAD: [&str; 6] = ["type", "uuid", "session_id", "t", "fsid", "parentUuid"];
/// What is no field of a light row: the body, and this side's own notes.
const BODY: [&str; 6] = ["message", "toolUseResult", "skillMd", "_mids", "_tools", "_live"];

fn s(v: &str) -> Value {
    Value::Str(v.to_string())
}

fn int(n: usize) -> Value {
    Value::Int(n as i64)
}

fn object(f: Vec<(&str, Value)>) -> Value {
    Value::Object(f.into_iter().map(|(k, v)| (k.to_string(), v)).collect())
}

impl Atom {
    fn field(&self, k: &str) -> &Value {
        get(&self.rec, k).unwrap_or(&NONE)
    }

    fn message(&self, k: &str) -> &Value {
        match self.field("message") {
            Value::Object(m) => get(m, k).unwrap_or(&NONE),
            _ => &NONE,
        }
    }

    /// `[[id, name]…]` of its tool calls, `[tool_use_id…]` of its tool results.
    fn calls(&self) -> Vec<Value> {
        let pair = |b: &[(String, Value)]| Value::Array(["id", "name"].iter().map(|k| get(b, k).cloned().unwrap_or(NONE)).collect());
        Blocks::of(get(&self.rec, "message")).typed("tool_use").map(pair).collect()
    }

    fn answers(&self) -> Vec<Value> {
        Blocks::of(get(&self.rec, "message")).typed("tool_result").map(|b| get(b, "tool_use_id").cloned().unwrap_or(NONE)).collect()
    }

    /// `atom_mids`.
    fn mids(&self) -> Vec<Value> {
        match self.field("_mids") {
            Value::Array(ids) => ids.clone(),
            _ => text::mids(self.message("content")).into_iter().map(Value::Str).collect(),
        }
    }

    /// `atom_prose_chars`.
    fn prose(&self) -> usize {
        if !self.assistant() || truthy(get(&self.rec, "isApiError")) {
            return 0;
        }
        let texts = Blocks::of(get(&self.rec, "message")).typed("text");
        texts.map(|b| if let Some(Value::Str(t)) = get(b, "text") { pystr::len(t) } else { 0 }).sum()
    }

    /// `atom_has_work`.
    fn works(&self) -> Result<bool, Refused> {
        Ok(self.assistant() && !truthy(get(&self.rec, "isApiError")) && (!self.text()?.is_empty() || !self.calls().is_empty()))
    }

    /// `_machine_written`.
    fn by_machine(&self) -> Result<bool, Refused> {
        let t = self.text()?;
        let fired = || match self.field("origin") {
            Value::Object(o) => is(get(o, "kind"), "task-notification") && is(get(o, "subkind"), "scheduled-trigger"),
            _ => false,
        };
        Ok(!t.is_empty() && (romp_inject_search(&t) || scheduled_preamble_match(&t) || fired()))
    }

    /// `_atom_kind`: what its body is made of again. None: it has none.
    fn kind(&self) -> Option<&'static str> {
        match self.field("type") {
            Value::Str(t) if t == "system" => None,
            _ if truthy(get(&self.rec, "absorbed")) => Some("b"),
            Value::Str(t) if t == "user" => Some(if truthy(get(&self.rec, "command")) { "c" } else { "u" }),
            _ if self.skill => Some("k"),
            _ if *self.field("command") == Value::Bool(true) => Some("o"),
            _ => Some("a"),
        }
    }

    /// `_lazy_of`.
    fn marker(&self, kind: &str) -> Result<Value, Refused> {
        let t = self.text()?;
        let mut lz = vec![("k", s(kind)), ("h", s(self.hash8()?)), ("nt", Value::Bool(!t.is_empty()))];
        if self.by_machine()? {
            lz.push(("mw", Value::Bool(true)));
        }
        if self.interrupts() {
            lz.push(("ir", Value::Bool(true)));
        }
        let (stop, model) = (self.message("stop_reason"), self.message("model"));
        if *stop != Value::Null {
            lz.push(("sr", stop.clone()));
        }
        if truthy(Some(model)) {
            lz.push(("mdl", model.clone()));
        }
        if self.result {
            lz.push(("tur", Value::Bool(true)));
        }
        for (k, ids) in [("tu", self.calls()), ("tr", self.answers())] {
            if !ids.is_empty() {
                lz.push((k, Value::Array(ids)));
            }
        }
        if kind == "c" {
            lz.push(("disp", s(&t)));
        }
        if self.prose() > 0 {
            lz.push(("pc", int(self.prose())));
        }
        let mids = self.mids();
        if !mids.is_empty() {
            lz.push(("mid", Value::Array(mids)));
        }
        Ok(object(lz))
    }

    /// `_atom_scalars`, written in the order a restored atom has them: those of its record first, where it has one.
    fn scalars(&self, recorded: bool, out: &mut String) {
        out.push('{');
        let first = out.len();
        let mut put = |k: &str, v: &Value| {
            if out.len() > first {
                out.push_str(", ");
            }
            write_str(out, k);
            out.push_str(": ");
            write_value(out, v);
        };
        if recorded {
            HEAD.iter().for_each(|k| put(k, self.field(k)));
        }
        for (k, v) in self.rec.iter().filter(|(k, _)| !BODY.contains(&k.as_str()) && !(recorded && HEAD.contains(&k.as_str()))) {
            put(k, v);
        }
        out.push('}');
    }
}

/// `_segment_id`, for a segment at `t` of these atoms, begun by `trigger`.
fn segment_id(session: &str, t: Num, atoms: &[&Atom], trigger: &Value) -> Result<String, Refused> {
    let opener = atoms.iter().find(|a| truthy(Some(trigger)) && a.field("uuid") == trigger);
    let anchor = opener.or(atoms.first());
    let mut texted = None;
    for a in opener.into_iter().chain(atoms.first()) {
        if texted.is_none() && !a.text()?.is_empty() {
            texted = Some(a);
        }
    }
    let h = match texted {
        Some(a) if !a.by_machine()? && !anchor.is_some_and(|a| a.interrupts()) => a.hash8()?.to_string(),
        _ => {
            let named = |a: &&Atom| if let Value::Str(u) = a.field("uuid") { Some(u.clone()).filter(|u| !u.is_empty()) } else { None };
            let basis = anchor.and_then(named).or_else(|| atoms.iter().find_map(named)).unwrap_or_default();
            sha1::hex8(basis.as_bytes())
        }
    };
    Ok(format!("{session}:{}:{h}", t.percent_d()))
}

/// `segments(turn)` with what a stored row says of each: id, trigger, t, end, first atom, atoms, whether any did work, the mail they
/// carry, whether its message is a person's.
fn segments(turn: &Turn) -> Result<Vec<Value>, Refused> {
    let atoms: Vec<&Atom> = turn.atoms.iter().map(|a| &**a).collect();
    let session = match atoms.first().map(|a| a.field("session_id")) {
        Some(Value::Str(id)) => id,
        _ => return Err(Refused("a turn without its session")),
    };
    let mut starts: Vec<usize> = (0..atoms.len()).filter(|&i| atoms[i].opens()).collect();
    let whole = starts.is_empty();
    if whole {
        starts.push(0);
    }
    let mut out = Vec::with_capacity(starts.len());
    for (k, &opens) in starts.iter().enumerate() {
        let from = if k == 0 { 0 } else { opens }; // what comes before the first input is the first one's
        let to = starts.get(k + 1).copied().unwrap_or(atoms.len());
        let part = &atoms[from..to];
        let t = if from < opens || whole { turn.t } else { atoms[opens].t() };
        let end = atoms.get(to).map_or(turn.end, |a| a.t());
        let trigger = if whole { turn.trigger.as_ref().unwrap_or(&NONE) } else { atoms[opens].field("uuid") };
        let mut work = false;
        for a in part {
            work = work || a.works()?;
        }
        let prompt = part.iter().find(|a| a.field("uuid") == trigger).or(part.first());
        let human = prompt.is_some_and(|a| is(a.author(), "human"));
        out.push(Value::Array(vec![
            s(&segment_id(session, t, part, trigger)?),
            trigger.clone(),
            value(t),
            value(end),
            int(from),
            int(part.len()),
            Value::Int(work.into()),
            Value::Array(part.iter().flat_map(|a| a.mids()).collect()),
            Value::Int(human.into()),
        ]));
    }
    Ok(out)
}

/// A turn's row. Its atoms are the next `uuids` of the rows.
pub fn turn(t: &Turn) -> Result<Value, Refused> {
    let atoms = || t.atoms.iter();
    let times = || atoms().map(|a| a.t()).filter(|t| t.truthy());
    let opt = |n: Option<Num>| n.map_or(NONE, value);
    let trigger = t.trigger.as_ref().and_then(|u| atoms().position(|a| a.field("uuid") == u));
    let said = atoms().filter(|a| a.is_user() && is(a.author(), "human") && !a.interrupts()).map(|a| a.t());
    let prose = atoms().filter(|a| truthy(get(&a.rec, "uuid")) && a.prose() > 0);
    Ok(object(vec![
        ("id", s(&t.id)),
        ("t", value(t.t)),
        ("end", value(t.end)),
        ("ended", Value::Bool(t.ended)),
        ("segs", Value::Array(segments(t)?)),
        ("uuids", Value::Array(atoms().map(|a| a.field("uuid").clone()).collect())),
        ("triggerAt", trigger.map_or(NONE, int)),
        ("lastT", opt(times().last())),
        ("maxT", opt(first_by(times(), Ordering::Greater))),
        ("lastModel", atoms().rfind(|a| a.assistant() && truthy(Some(a.message("model")))).map_or(NONE, |a| a.message("model").clone())),
        ("tools", Value::Array(atoms().filter(|a| a.assistant()).flat_map(|a| a.calls()).collect())),
        ("pcs", Value::Array(prose.map(|a| Value::Array(vec![a.field("uuid").clone(), int(a.prose())])).collect())),
        ("hT", opt(first_by(said, Ordering::Greater))),
    ]))
}

/// Where a document would cut (`asm_checkpoint_write`): the read order of the first record past it, the turns before it (None: they
/// do not hold what is before it exactly), and where the leaf's part past it begins.
#[derive(Debug, PartialEq, Eq)]
pub struct Cut {
    pub seq: u64,
    pub turns: Option<usize>,
    pub at: u64,
}

impl Live {
    /// The record an atom is read back from: its own, or that of the message absorbed into the turn.
    fn behind(&self, a: &Atom) -> Option<Id> {
        let g = self.g.as_ref()?;
        a.from.or_else(|| match a.field("uuid") {
            Value::Str(u) if truthy(get(&a.rec, "absorbed")) => g.lookup(u).filter(|&u| g.kind(u).is_some()),
            _ => None,
        })
    }

    /// An atom's row, as one line of JSON: the number of its record in its file and where that is, its fields, its order where it is not
    /// its record's, and the marker its body leaves (or the body, where no record has it).
    pub fn row(&self, store: &Store, a: &Atom, out: &mut String) -> Result<(), Refused> {
        let behind = self.behind(a);
        match behind {
            None => out.push_str(if truthy(get(&a.rec, "absorbed")) { "{\"i\": -1, \"s\": " } else { "{\"i\": -1, \"syn\": 1, \"s\": " }),
            Some(u) => {
                let (f, i) = self.source[u as usize];
                let e = store.get(Path::new(&self.files[f as usize].0)).ok_or(Refused("a file left the store"))?;
                let l = e.line(i as usize);
                out.push_str(&format!("{{\"i\": {i}, \"at\": [{}, {}], \"s\": ", l.offset(), l.len()));
            }
        }
        a.scalars(behind.is_some(), out);
        let mut put = |k: &str, v: &Value| {
            out.push_str(&format!(", \"{k}\": "));
            write_value(out, v);
        };
        if let Some(u) = behind {
            let own = Num::Int(self.g.as_ref().expect("a record's").place(u).1 as i64);
            if a.seq().py_cmp(own) != Ordering::Equal {
                put("seq", &value(a.seq()));
            }
        }
        match (behind, a.kind()) {
            (Some(_), Some(kind)) => put("lz", &a.marker(kind)?),
            (None, _) => {
                if let Some(m) = get(&a.rec, "message") {
                    put("m", m);
                }
            }
            _ => {}
        }
        out.push('}');
        Ok(())
    }

    /// The cut, or the writer's word for why there is none. `tree`: the turns `update` or `kept` gave last.
    pub fn cut(&self, store: &Store, tree: &[Turn]) -> Result<Cut, &'static str> {
        let g = self.g.as_ref().ok_or("noCut")?;
        let seq = |a: &Atom| self.behind(a).map(|u| g.place(u).1);
        // before the last turn that ended and has one after it, or the last compaction's, whichever is later
        let turns = segment(&self.atoms, None);
        let settled = (0..turns.len().saturating_sub(1)).rev().find(|&i| turns[i].ended);
        let mut last: Option<&Atom> = None;
        for a in self.atoms.iter().filter(|a| a.boundary()) {
            let later = |b: &Atom| a.t().py_cmp(b.t()).then_with(|| a.seq().py_cmp(b.seq())) == Ordering::Greater;
            if last.is_none_or(later) {
                last = Some(a);
            }
        }
        let compacted = last.and_then(|b| {
            let i = turns.iter().position(|t| t.atoms.iter().any(|a| a.field("uuid") == b.field("uuid")))?;
            Some(if b.from.is_some_and(|u| g.is_adopted(u)) { i.saturating_sub(1) } else { i }) // its /compact is the turn before
        });
        let from = settled.max(compacted).ok_or("noCut")?;

        // every copy of every uuid: its read order, and the parent it has (the last copy's as repaired)
        let mut records: Vec<(u64, Option<Id>)> = g.order().iter().map(|&u| (g.place(u).1, g.up(u))).collect();
        records.extend(g.shadowed.iter().map(|&(_, q, p)| (q, p)));
        records.sort_unstable_by_key(|r| r.0);
        let mut reused: FxMap<Id, u64> = FxMap::default();
        for &(u, q, _) in &g.shadowed {
            reused.entry(u).and_modify(|f| *f = q.min(*f)).or_insert(q);
        }
        let order_of = |p: Id| if g.kind(p).is_some() { g.place(p).1 } else { 0 };
        let by_order: FxMap<u64, Id> = g.order().iter().map(|&u| (g.place(u).1, u)).collect();
        let splices: Vec<u64> = g.splices.iter().map(|q| q.seq).collect();
        let (kept, on) = crate::atoms::kept_order(g);
        let times: Vec<(u64, i64)> = kept.iter().filter(|&&u| matches!(g.kind(u), Some(Type::User | Type::Assistant | Type::Boundary)))
            .map(|&u| (g.place(u).1, g.place(u).0)).collect();

        let mut least = vec![u64::MAX; turns.len() + 1]; // the first record of a turn and all after it
        for i in (0..turns.len()).rev() {
            least[i] = turns[i].atoms.iter().filter_map(|a| seq(a)).min().unwrap_or(u64::MAX).min(least[i + 1]);
        }
        let (mut found, mut reuse, mut closure) = (None, false, false);
        'turns: for &first in least[..=from].iter().rev().filter(|&&q| q != u64::MAX) {
            let mut at = first;
            loop {
                // the record at the cut must hang where it says it does, or the restore cannot prove the chain
                let moved = by_order.get(&at).is_some_and(|&u| g.kind(u) != Some(Type::Boundary) && g.up(u) != g.raw_parent(u));
                if !moved {
                    if reused.iter().any(|(&u, &first)| first < at && at <= order_of(u)) {
                        reuse = true;
                    } else if records.iter().take_while(|r| r.0 < at).any(|r| r.1.is_some_and(|p| order_of(p) >= at)) {
                        closure = true;
                    } else {
                        let before = times.iter().filter(|r| r.0 < at).map(|r| r.1).max();
                        let after = times.iter().filter(|r| r.0 >= at).map(|r| r.1).min();
                        if !before.zip(after).is_some_and(|(b, a)| b > a) {
                            found = Some(at);
                            break 'turns;
                        }
                    }
                }
                // what the CLI spliced in ahead of the turn's prompt is the turn's
                if !splices.contains(&(at - 1)) {
                    break;
                }
                at -= 1;
            }
        }
        // a parent on the path that no file holds counts as one before the cut, as in the writer
        let found = found.filter(|&at| at > 1 && (0..g.names() as Id).any(|u| on[u as usize] && order_of(u) < at));
        let Some(cut) = found else {
            return Err(if reuse { "reuse" } else if closure { "closure" } else { "unsplittable" });
        };

        // the turns before it, those of idle spans and salvaged replies alone by their time
        let past = kept.iter().filter(|&&u| g.place(u).1 >= cut).map(|&u| g.place(u).0).min();
        let before = |t: &&Turn| match t.atoms.iter().filter_map(|a| if matches!(a.field("uuid"), Value::Str(_)) { self.known(a) } else { None }).max() {
            Some(q) => q < cut,
            None => past.is_some_and(|p| t.t.py_lt(Num::Int(p))),
        };
        let ahead = tree.iter().take_while(before).count();
        // The writer's turns have to add up to its rows before the cut. Two atoms of one uuid, a message absorbed and a later record, are one
        // to it. Every message absorbed under no id is where the first of them is, and its turn finds it by its fields without the text.
        let bare = g.splices.iter().find(|q| q.uuid.is_none()).map(|q| q.seq);
        let (mut met, mut fields) = (FxSet::default(), FxSet::default());
        let once = |a: &&Rc<Atom>| match self.behind(a) {
            Some(u) => met.insert(u),
            None if truthy(get(&a.rec, "absorbed")) && bare.is_some_and(|q| q < cut) => {
                let mut f = String::new();
                a.scalars(false, &mut f);
                fields.insert(f)
            }
            None => false,
        };
        let held = tree[..ahead].iter().flat_map(|t| &t.atoms).filter(once).count();
        let all = self.atoms.iter().filter(|a| seq(a).or(bare).is_some_and(|q| q < cut)).count();
        let mut first = 1;
        let mut at = 0;
        for (path, _, read) in &self.files {
            let e = store.get(Path::new(path));
            let i = cut.saturating_sub(first) as usize;
            at = e.map_or(0, |e| if i < e.records() { e.line(i).offset() } else { e.size() });
            first += read.map_or(0, |(_, n)| n as u64);
        }
        Ok(Cut { seq: cut, turns: (held == all && ahead > 0).then_some(ahead), at })
    }

    /// The read order of the record that has an atom's uuid, a salvaged reply's too.
    fn known(&self, a: &Atom) -> Option<u64> {
        let Value::Str(u) = a.field("uuid") else { return None };
        let g = self.g.as_ref()?;
        g.lookup(u).filter(|&u| g.kind(u).is_some()).map(|u| g.place(u).1)
    }
}

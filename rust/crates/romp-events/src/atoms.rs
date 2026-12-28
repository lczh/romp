//! M2.2: the atoms of a cold parse, `FileAdapter.atoms`: `_prepass`, `_emit_fold` and `_absorbed` over the kept records in
//! (stamp, read order). What the pre-pass asks of a record is read once (`Facts`), so it can run again over everything kept, and
//! an atom names what it depends on (`Key`), so `live` makes it again only when that changed. Here, a cold parse: each kept record
//! is decoded once, by `Graph::read`, and its content moves into its atom.
//!
//! Atoms are `Value`s with their keys in Python's insertion order, `_seq` included, as `atoms()` returns them.

use crate::author::{Postal, author_of, record_origin};
use crate::graph::{Graph, Id, Splice, Type, Verdict};
use crate::rec::{Blocks, Rec, get, is, truthy};
use crate::{Refused, text};
use romp_json::Value;
use romp_views::fxhash::{FxHasher, FxMap, FxSet};
use romp_views::pystr::{is_space, strip};
use romp_views::sha1;
use std::cell::RefCell;
use std::collections::HashMap;
use std::hash::{Hash, Hasher};

const SUMMARY_CAP: usize = 8000;
const SKILL_MD_CAP: usize = 16000;
/// `TUR_CONSUMED_KEYS`: a structured tool result rides its atom only when it has one of these.
const TUR_KEYS: [&str; 4] = ["answers", "structuredPatch", "agentId", "isAsync"];

/// A deliberate defect, planted by the comparison to show it would catch one.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Plant {
    /// A boundary arms the replay window, not its summary.
    ArmAtBoundary,
    /// A splice sits at its send, not its landing.
    AtSend,
    /// The first postal marker names the author, not the last.
    FirstMarker,
    /// The raw twin of a slash command is kept.
    KeepTwin,
}

impl Plant {
    pub fn parse(s: &str) -> Option<Plant> {
        Some(match s {
            "arm-at-boundary" => Plant::ArmAtBoundary,
            "at-send" => Plant::AtSend,
            "first-marker" => Plant::FirstMarker,
            "keep-twin" => Plant::KeepTwin,
            _ => return None,
        })
    }
}

/// What the parse is told besides the files.
pub struct Ask<'a> {
    /// `rompuuid`, the atoms' `session_id`.
    pub session: Value,
    pub sdk_human: bool,
    pub postal: &'a Postal,
}

/// `_th(text)`: the first 16 hex digits of the text's SHA-1.
pub type Th = [u8; 8];

fn th(s: &str) -> Th {
    sha1::digest(s.as_bytes())[..8].try_into().expect("eight bytes")
}

/// `_emit_state()`, as a parse of everything kept leaves it.
#[derive(Default)]
pub struct Carry {
    replay: FxSet<Id>,
    last_boundary: Option<Id>,
    /// A boundary's summary record: the last one walked that owns it and has text.
    summaries: FxMap<Id, Id>,
    skill_ids: FxSet<Box<str>>,
    /// By prompt id, the slash commands it names.
    cmd_names: FxMap<Id, Vec<Box<str>>>,
    /// In the order they were met, as Python's dict.
    skill_loads: Vec<(Id, Box<str>)>,
    miss_rec: FxSet<Id>,
    miss_att: Vec<(i64, Th)>,
    max_ppt: i64,
}

/// What `_prepass` and the choice of an atom ask of a user, assistant or boundary record, read once when it is taken in.
#[derive(Default)]
pub struct Facts {
    /// A user prompt's text (not isMeta, not a summary, not empty), hashed; whether it is the CLI's stop record.
    said: Option<Th>,
    stop: bool,
    /// `isCompactSummary is True`, and its text, capped, when it has any.
    is_summary: bool,
    summary: Option<Box<str>>,
    /// The harness's own skill load.
    load: Option<Box<str>>,
    /// A slash command's wrapper: its prompt id and name.
    command: Option<(Id, Box<str>)>,
    /// The text names a message id, so the author hangs on the postal log.
    mail: bool,
    /// A user record's prompt id and `sourceToolUseID`; an assistant record's Skill calls.
    prompt: Option<Id>,
    link: Option<Box<str>>,
    skills: Box<[Box<str>]>,
}

/// The facts of all, by `Id`. Of twenty records nineteen have none, nor has any name that is no record's.
#[derive(Default)]
pub struct AllFacts(Vec<Option<Box<Facts>>>);

impl AllFacts {
    pub fn set(&mut self, u: Id, f: Facts) {
        self.0[u as usize] = (!f.blank()).then(|| Box::new(f));
    }

    /// Room for `n` names.
    pub fn cover(&mut self, n: usize) {
        cover(&mut self.0, n);
    }
}

impl std::ops::Index<usize> for AllFacts {
    type Output = Facts;

    fn index(&self, i: usize) -> &Facts {
        static NONE: std::sync::LazyLock<Facts> = std::sync::LazyLock::new(Facts::default);
        self.0[i].as_deref().unwrap_or(&NONE)
    }
}

/// `resize_with` to `n`, with an eighth of room beside and not as much again: these tables are as long as a transcript.
pub fn cover<T: Default>(v: &mut Vec<T>, n: usize) {
    if n > v.capacity() {
        v.reserve_exact(n - v.len() + n / 8);
    }
    if n > v.len() {
        v.resize_with(n, T::default);
    }
}

impl Facts {
    fn blank(&self) -> bool {
        let Facts { said, stop, is_summary, summary, load, command, mail, prompt, link, skills } = self;
        !(*stop || *is_summary || *mail) && said.is_none() && summary.is_none() && load.is_none() && command.is_none() && prompt.is_none() && link.is_none() && skills.is_empty()
    }

    pub fn of(g: &Graph, u: Id, r: &Rec) -> Result<Facts, Refused> {
        let mut f = Facts::default();
        match g.kind(u) {
            Some(Type::Assistant) => {
                let mut l = Vec::new();
                for b in Blocks::of(get(r, "message")).typed("tool_use").filter(|b| is(get(b, "name"), "Skill")) {
                    if let Some(Value::Str(i)) = get(b, "id").filter(|i| truthy(Some(i))) {
                        l.push(i.as_str().into());
                    }
                }
                f.skills = l.into();
            }
            Some(Type::User) => {
                let t = Blocks::of(get(r, "message")).text()?;
                f.prompt = g.prompt(u);
                if matches!(get(r, "sourceToolUseID"), Some(Value::Array(_) | Value::Object(_))) {
                    return Err(Refused("a sourceToolUseID is not a string")); // even an empty one: Python cannot hash it
                }
                f.is_summary = get(r, "isCompactSummary") == Some(&Value::Bool(true));
                if t.is_empty() {
                    return Ok(f); // no text: no replay, no command, no mail, and a skill's link needs one
                }
                if f.is_summary {
                    f.summary = Some(text::capped_with(&t, SUMMARY_CAP, "\n\n\u{2026}(summary truncated)").into());
                } else if !truthy(get(r, "isMeta")) {
                    f.said = Some(th(&t));
                    f.stop = t.starts_with("[Request interrupted by user");
                }
                if text::skill_load_wrapper(&t) {
                    let name = text::command_name_any(&t).map_or("", strip);
                    f.load = Some(if name.is_empty() { "skill" } else { name }.into());
                } else if let Some(pid) = f.prompt {
                    f.command = text::command_name(&t).map(|n| (pid, text::slashed(n).into()));
                }
                f.mail = t.contains("romp-msg-");
                if let Some(Value::Str(l)) = get(r, "sourceToolUseID") {
                    f.link = Some(l.as_str().into());
                }
            }
            _ => {}
        }
        Ok(f)
    }
}

/// Everything an atom depends on beside its own record: while it stands, so does the atom.
#[derive(Clone, Copy, Debug, Default, PartialEq, Eq)]
pub struct Key {
    replay: bool,
    linked: bool,
    /// A hash of the commands its prompt id names.
    names: u64,
    /// For a text that names a message: how often the postal log came to say something else of one that was asked about (`Live::epoch`).
    postal: u64,
    /// A boundary's or a refusal's repaired parent; a boundary's splice and its summary record.
    parent: Option<Id>,
    splice: Option<Id>,
    summary: Option<Id>,
}

/// An atom as it was made: under `key`, with whether its author is final. None: the record makes none.
pub struct Made<A> {
    pub key: Key,
    pub atom: Option<A>,
    pub done: bool,
}

pub struct Emit<'a> {
    g: &'a Graph,
    ask: &'a Ask<'a>,
    /// By `Id`.
    facts: &'a AllFacts,
    plant: Option<Plant>,
    pub st: Carry,
    /// The messages the texts name, and who sent each by the postal index, "" where it does not say.
    pub asked: RefCell<HashMap<String, String>>,
}

fn s(v: &str) -> Value {
    Value::Str(v.to_string())
}

fn obj<const N: usize>(fields: [(&str, Value); N]) -> Value {
    Value::Object(fields.into_iter().map(|(k, v)| (k.to_string(), v)).collect())
}

fn list_text(t: String) -> Value {
    Value::Array(vec![obj([("type", s("text")), ("text", Value::Str(t))])])
}

/// `r.get(k)`, null when absent.
fn raw(r: &[(String, Value)], k: &str) -> Value {
    get(r, k).cloned().unwrap_or(Value::Null)
}

/// `a or b` of two `get`s.
fn or(a: Option<&Value>, b: Option<&Value>) -> Value {
    if truthy(a) { a } else { b }.cloned().unwrap_or(Value::Null)
}

/// `r.get(k) or default`.
fn or_text(r: &Rec, k: &str, default: &str) -> Value {
    match get(r, k) {
        v if truthy(v) => v.cloned().expect("a truthy value is there"),
        _ => s(default),
    }
}

/// `_norm_message(r.get("message"))`, the content moved out of the record.
fn norm_message(r: &mut Rec) -> Value {
    let Some((_, Value::Object(m))) = r.iter_mut().find(|(k, _)| k == "message") else { return Value::Null };
    let role = raw(m, "role");
    let content = match m.iter_mut().find(|(k, _)| k == "content").map(|(_, v)| std::mem::replace(v, Value::Null)) {
        Some(Value::Str(t)) if !strip(&t).is_empty() => list_text(t),
        Some(Value::Array(a)) => Value::Array(a),
        _ => Value::Array(Vec::new()),
    };
    let mut out = vec![("role".to_string(), role), ("content".to_string(), content)];
    for k in ["model", "stop_reason", "usage", "id"] {
        if let Some((k, v)) = m.iter_mut().find(|(n, v)| n == k && *v != Value::Null) {
            out.push((k.clone(), std::mem::replace(v, Value::Null)));
        }
    }
    Value::Object(out)
}

/// The uuids whose records make atoms, in the order `_chrono` walks them.
pub fn kept_order(g: &Graph) -> (Vec<Id>, Vec<bool>) {
    let chain = g.chain_verdicts();
    let mut kept = chain.active;
    for &(u, v) in &chain.verdicts {
        kept[u as usize] |= matches!(v, Verdict::Active | Verdict::Broken | Verdict::Eclipsed);
    }
    let mut order: Vec<Id> = g.order().iter().copied().filter(|&u| kept[u as usize]).collect();
    order.sort_unstable_by_key(|&u| g.place(u));
    (order, kept)
}

/// The atoms and the carry they leave, from the graph and the records `Graph::read` kept.
pub fn atoms(g: &Graph, mut records: Vec<Rec>, ask: &Ask, plant: Option<Plant>) -> Result<(Vec<Value>, Carry), Refused> {
    let (order, kept) = kept_order(g);
    records.resize_with(g.names(), Vec::new);
    let mut facts = AllFacts::default();
    facts.cover(g.names());
    for u in 0..g.names() as Id {
        facts.set(u, Facts::of(g, u, &records[u as usize])?);
    }
    let mut e = Emit::new(g, ask, &facts, plant);
    e.prepass(&order);
    let mut out = Vec::with_capacity(order.len());
    for &u in &order {
        let (atom, done) = e.emit(u, &mut records[u as usize])?;
        out.extend(atom);
        if !done {
            e.st.miss_rec.insert(u);
        }
    }
    let ways: Vec<Option<(i64, Th)>> = g.splices.iter().map(splice_key).collect();
    for i in e.landed(&ways, &kept) {
        let q = &g.splices[i];
        // its record's parent and origin, which no emit moves out
        let (atom, done) = e.absorbed(q, q.uuid.map_or(&[], |u| records[u as usize].as_slice()));
        if !done {
            e.st.miss_att.push(ways[i].expect("a landed splice has a time"));
        }
        out.push(atom);
    }
    Ok((out, e.st))
}

/// `_absorbed`'s dedup key: the send time and the text with its whitespace collapsed; None for a splice with no time.
pub fn splice_key(q: &Splice) -> Option<(i64, Th)> {
    let words: Vec<&str> = q.text.split(is_space).filter(|w| !w.is_empty()).collect();
    Some((q.ts?, th(&words.join(" "))))
}

impl<'a> Emit<'a> {
    pub fn new(g: &'a Graph, ask: &'a Ask<'a>, facts: &'a AllFacts, plant: Option<Plant>) -> Emit<'a> {
        Emit { g, ask, facts, plant, st: Carry::default(), asked: RefCell::default() }
    }

    /// The splices that become atoms: a verbatim copy of an earlier one, or one on a dropped branch, does not.
    pub fn landed(&self, ways: &[Option<(i64, Th)>], kept: &[bool]) -> Vec<usize> {
        let mut seen = FxSet::default();
        let on = |i: usize| self.g.splices[i].uuid.is_none_or(|u| kept[u as usize]);
        (0..ways.len()).filter(|&i| on(i) && ways[i].is_some_and(|k| seen.insert(k))).collect()
    }

    /// `_summary_owner(u)`: the boundary a summary hangs off through attachments alone, by raw parent links.
    fn summary_owner(&self, u: Id) -> Option<Id> {
        let mut p = self.g.raw_parent(u);
        let mut seen = FxSet::default();
        while let Some(x) = p.filter(|&x| seen.len() < 256 && seen.insert(x)) {
            match self.g.kind(x)? {
                Type::Boundary => return Some(x),
                Type::Attachment => p = self.g.raw_parent(x),
                _ => return None,
            }
        }
        None
    }

    pub fn prepass(&mut self, order: &[Id]) {
        let g = self.g;
        let (mut seen_exact, mut seen_text) = (FxSet::<(i64, Th)>::default(), FxSet::<Th>::default());
        let (mut compacted, mut restoring) = (false, false);
        for &u in order {
            let f = &self.facts[u as usize];
            match g.kind(u).expect("kept records are read") {
                Type::Boundary => {
                    compacted = true;
                    self.st.last_boundary = Some(u);
                    restoring |= self.plant == Some(Plant::ArmAtBoundary);
                }
                Type::Assistant => {
                    restoring = false;
                    self.st.skill_ids.extend(f.skills.iter().cloned());
                }
                Type::User => {
                    if f.is_summary {
                        let own = self
                            .summary_owner(u)
                            .or_else(|| g.up(u).filter(|&p| g.kind(p) == Some(Type::Boundary)).or(self.st.last_boundary));
                        if let Some(own) = own {
                            if f.summary.is_some() {
                                self.st.summaries.insert(own, u);
                            }
                            restoring |= !g.is_adopted(own);
                        }
                    } else if let Some(h) = f.said {
                        restoring &= !f.stop;
                        let key = (g.place(u).0, h);
                        if seen_exact.contains(&key) || (compacted && restoring && seen_text.contains(&h)) {
                            self.st.replay.insert(u);
                        } else {
                            seen_exact.insert(key);
                            seen_text.insert(h);
                        }
                    }
                    // the slash commands' names by prompt, and the harness's own skill loads
                    if let Some(n) = &f.load {
                        self.st.skill_loads.push((u, n.clone()));
                    }
                    if let Some((pid, name)) = &f.command {
                        let l = self.st.cmd_names.entry(*pid).or_default();
                        if !l.contains(name) {
                            l.push(name.clone()); // a set in Python: a prompt id can name one command thousands of times
                        }
                    }
                }
                _ => {}
            }
        }
        let last = order.iter().rev().find(|&&u| matches!(g.kind(u), Some(Type::User | Type::Assistant | Type::Boundary)));
        self.st.max_ppt = last.map_or(0, |&u| g.place(u).0.max(0));
    }

    /// What `u`'s atom depends on, after the pre-pass.
    pub fn key(&self, u: Id, postal: u64) -> Key {
        let (g, f) = (self.g, &self.facts[u as usize]);
        match g.kind(u) {
            Some(Type::User) => Key {
                replay: self.st.replay.contains(&u),
                linked: self.linked(f),
                names: f.prompt.and_then(|p| self.st.cmd_names.get(&p)).map_or(0, |l| {
                    let mut h = FxHasher::default();
                    l.hash(&mut h);
                    h.finish() | 1
                }),
                postal: if f.mail { postal } else { 0 },
                ..Key::default()
            },
            Some(Type::Boundary) => Key {
                parent: g.up(u),
                splice: g.adopted_at(u),
                summary: self.st.summaries.get(&u).copied(),
                ..Key::default()
            },
            Some(Type::Refusal) => Key { parent: g.up(u), ..Key::default() },
            _ => Key::default(),
        }
    }

    fn linked(&self, f: &Facts) -> bool {
        f.link.as_ref().is_some_and(|l| self.st.skill_ids.contains(l))
    }

    /// `u`'s atom, its content moved out of `r`, and whether its author is final.
    pub fn emit(&self, u: Id, r: &mut Rec) -> Result<(Option<Value>, bool), Refused> {
        if self.g.kind(u) == Some(Type::User) {
            return self.emit_user(u, r);
        }
        Ok((self.emit_other(u, r)?, true))
    }

    fn emit_other(&self, u: Id, r: &mut Rec) -> Result<Option<Value>, Refused> {
        let g = self.g;
        let uuid = || s(g.name(u));
        let (ts, seq) = g.place(u);
        let fsid = || s(g.fsid(u));
        let sid = || self.ask.session.clone();
        match g.kind(u).expect("kept records are read") {
            Type::Assistant => {
                let mut a = vec![
                    ("type", s("assistant")),
                    ("uuid", uuid()),
                    ("session_id", sid()),
                    ("t", Value::Int(ts)),
                    ("fsid", fsid()),
                    ("parentUuid", raw(r, "parentUuid")),
                    ("message", norm_message(r)),
                    ("_seq", Value::Int(seq as i64)),
                ];
                if truthy(get(r, "isApiErrorMessage")) {
                    a.push(("isApiError", Value::Bool(true)));
                    if let Some(v @ (Value::Int(_) | Value::BigInt(_) | Value::Bool(_))) = get(r, "apiErrorStatus") {
                        a.push(("apiErrorStatus", v.clone())); // Python's bool is an int
                    }
                }
                Ok(Some(own(a)))
            }
            Type::Boundary => {
                if or(get(r, "parentUuid"), get(r, "logicalParentUuid")) == uuid() {
                    return Ok(None);
                }
                let (mut ts, mut at) = (ts, Value::Int(seq as i64));
                if let Some(sp) = g.adopted_at(u) {
                    let (t, q) = g.place(sp);
                    ts = ts.max(t);
                    at = Value::Float(q as f64 + 0.5);
                }
                let cm = match (get(r, "compactMetadata"), get(r, "compact_metadata")) {
                    (Some(Value::Object(m)), _) if !m.is_empty() => m.as_slice(),
                    (a, Some(Value::Object(m))) if !truthy(a) => m.as_slice(),
                    (a, b) if !truthy(a) && !truthy(b) => &[],
                    _ => return Err(Refused("a compact_boundary's metadata is not an object")),
                };
                let meta = obj([
                    ("trigger", get(cm, "trigger").cloned().unwrap_or(Value::Null)),
                    ("pre_tokens", or(get(cm, "preTokens"), get(cm, "pre_tokens"))),
                    ("post_tokens", or(get(cm, "postTokens"), get(cm, "post_tokens"))),
                ]);
                Ok(Some(obj([
                    ("type", s("system")),
                    ("subtype", s("compact_boundary")),
                    ("uuid", uuid()),
                    ("session_id", sid()),
                    ("t", Value::Int(ts)),
                    ("fsid", fsid()),
                    ("parentUuid", g.up(u).map_or(Value::Null, |p| s(g.name(p)))),
                    ("compact_metadata", meta),
                    ("summary", self.st.summaries.get(&u).and_then(|&x| self.facts[x as usize].summary.as_deref()).map_or(Value::Null, s)),
                    ("_seq", at),
                ])))
            }
            Type::Refusal => Ok(Some(obj([
                ("type", s("system")),
                ("subtype", s("model_refusal_fallback")),
                ("uuid", uuid()),
                ("session_id", sid()),
                ("t", Value::Int(ts)),
                ("fsid", fsid()),
                ("parentUuid", g.up(u).map_or(Value::Null, |p| s(g.name(p)))),
                ("content", or_text(r, "content", "")),
                ("fallback_from", or_text(r, "originalModel", "")),
                ("fallback_to", or_text(r, "fallbackModel", "")),
                ("refusal_category", or_text(r, "apiRefusalCategory", "")),
                ("refusal_explanation", or_text(r, "apiRefusalExplanation", "")),
                ("scope", or_text(r, "scope", "session")),
                ("_seq", Value::Int(seq as i64)),
            ]))),
            _ => Ok(None),
        }
    }

    fn emit_user(&self, u: Id, r: &mut Rec) -> Result<(Option<Value>, bool), Refused> {
        let g = self.g;
        let (ts, seq) = g.place(u);
        let t = Blocks::of(get(r, "message")).text()?.into_owned();
        let replay = self.st.replay.contains(&u);
        if text::skill_load_wrapper(&t) {
            return Ok((None, true));
        }
        let head = |ty: &str, r: &Rec| {
            vec![
                ("type", s(ty)),
                ("uuid", s(g.name(u))),
                ("session_id", self.ask.session.clone()),
                ("t", Value::Int(ts)),
                ("fsid", s(g.fsid(u))),
                ("parentUuid", raw(r, "parentUuid")),
            ]
        };
        let at = ("_seq", Value::Int(seq as i64));
        if !replay {
            if let Some(name) = text::command_name(&t) {
                let name = text::slashed(name);
                let args = text::command_args(&t).map_or("", strip);
                let shown = if args.is_empty() { name.clone() } else { format!("{name} {args}") };
                let mut a = head("user", r);
                a.extend([
                    at,
                    ("author", s("human")),
                    ("command", Value::Str(name)),
                    ("message", obj([("role", s("user")), ("content", list_text(shown))])),
                ]);
                return Ok((Some(own(a)), true));
            }
            if let Some(o) = text::command_output(&t) {
                let mut a = head("assistant", r);
                a.extend([
                    at,
                    ("command", Value::Bool(true)),
                    (
                        "message",
                        obj([
                            ("role", s("assistant")),
                            ("content", list_text(strip(&text::strip_ansi(o)).to_string())),
                            ("stop_reason", s("end_turn")),
                        ]),
                    ),
                ]);
                return Ok((Some(own(a)), true));
            }
        }
        let blocks = Blocks::of(get(r, "message"));
        let result = blocks.typed("tool_result").next().is_some();
        let empty = blocks.is_empty();
        if !result && self.plant != Some(Plant::KeepTwin) {
            let names = self.facts[u as usize].prompt.and_then(|p| self.st.cmd_names.get(&p));
            let twin = |n: &Box<str>| t.strip_prefix(&**n).is_some_and(|x| x.is_empty() || x.starts_with(' '));
            if names.is_some_and(|l| l.iter().any(twin)) {
                return Ok((None, true));
            }
        }
        if !t.is_empty() && !result && !replay {
            if self.linked(&self.facts[u as usize]) || text::skill_content(&t) {
                let mut a = head("assistant", r);
                a.extend([
                    at,
                    ("skillMd", Value::Str(text::capped_with(&t, SKILL_MD_CAP, "\n\n\u{2026}(skill content truncated)"))),
                    (
                        "message",
                        obj([("role", s("assistant")), ("content", Value::Array(vec![])), ("stop_reason", Value::Null)]),
                    ),
                ]);
                return Ok((Some(own(a)), true));
            }
        }
        if (text::image_echo(&t) && !result)
            || (get(r, "isMeta") == Some(&Value::Bool(true)) && !text::postal(&t))
            || get(r, "isCompactSummary") == Some(&Value::Bool(true))
            || replay
            || empty
            || text::command_wrap(&t)
        {
            return Ok((None, true));
        }
        let mut a = head("user", r);
        a.extend([("message", norm_message(r)), at]);
        if let Some(v @ Value::Object(o)) = get(r, "toolUseResult").filter(|_| result) {
            if o.iter().any(|(k, _)| TUR_KEYS.contains(&k.as_str())) {
                a.push(("toolUseResult", v.clone()));
            }
        }
        let source = get(r, "promptSource").filter(|v| truthy(Some(v)));
        if let Some(v) = source {
            a.push(("promptSource", v.clone()));
        }
        let origin = record_origin(r);
        if let Some(o) = &origin {
            a.push(("origin", o.clone()));
        }
        let (author, done) = self.author(&t, source, origin.as_ref());
        if author != Value::Null {
            a.push(("author", author));
        }
        if text::auto(&t) {
            a.push(("rompAuto", Value::Bool(true)));
        }
        Ok((Some(own(a)), done))
    }

    fn author(&self, t: &str, source: Option<&Value>, origin: Option<&Value>) -> (Value, bool) {
        if self.plant == Some(Plant::FirstMarker) {
            if let Some((mid, kind)) = romp_views::layer5::postal_pairs(t).into_iter().next() {
                return (obj([("peer", Value::Null), ("mid", Value::Str(mid)), ("kind", Value::Str(kind))]), true);
            }
        }
        if t.contains("romp-msg-") {
            let mut asked = self.asked.borrow_mut();
            for (mid, _) in romp_views::layer5::postal_pairs(t) {
                let from = self.ask.postal.get(&mid).cloned().unwrap_or_default();
                asked.insert(mid, from);
            }
        }
        author_of(t, source, self.ask.postal, self.ask.sdk_human, origin)
    }

    /// `_absorbed_atom`: a message sent mid-turn, placed where the model read it, `sentAt` when it was sent.
    pub fn absorbed(&self, q: &Splice, r: &[(String, Value)]) -> (Value, bool) {
        let (g, sent) = (self.g, q.ts.expect("a landed splice has a time"));
        let t = strip(&q.text);
        let origin = record_origin(r);
        let (author, done) = self.author(t, None, origin.as_ref());
        // `_landing_t` and `_landed_ts`: the stamp of the record written just before it, never before the send
        let i = g.witnesses.partition_point(|&(x, _)| x < q.seq);
        let landed = i.checked_sub(1).map_or(sent, |i| g.witnesses[i].1.max(sent));
        let mut a = vec![
            ("type", s("user")),
            ("uuid", q.uuid.map_or(Value::Null, |u| s(g.name(u)))),
            ("session_id", self.ask.session.clone()),
            ("t", Value::Int(if self.plant == Some(Plant::AtSend) { sent } else { landed })),
            ("sentAt", Value::Int(sent)),
            ("fsid", q.uuid.map_or(Value::Null, |u| s(g.fsid(u)))),
            ("parentUuid", raw(r, "parentUuid")),
            ("message", obj([("role", s("user")), ("content", list_text(q.text.clone()))])),
            ("author", author),
            ("absorbed", Value::Bool(true)),
            ("_seq", Value::Int(q.seq as i64)),
        ];
        if let Some(o) = origin {
            a.push(("origin", o));
        }
        if text::auto(&q.text) {
            a.push(("rompAuto", Value::Bool(true)));
        }
        (own(a), done)
    }
}

fn own(a: Vec<(&str, Value)>) -> Value {
    Value::Object(a.into_iter().map(|(k, v)| (k.to_string(), v)).collect())
}

impl Carry {
    /// `skill_loads` as a dict, uuid to name.
    pub fn skill_loads(&self, g: &Graph) -> Value {
        Value::Object(self.skill_loads.iter().map(|(u, n)| (g.name(*u).to_string(), s(n))).collect())
    }

    pub fn miss(&mut self, u: Id) {
        self.miss_rec.insert(u);
    }

    /// The parts a later step reads, as the comparison prints them (tools/rust-spike/dump_graph.py, `atoms_answer`).
    pub fn answer(&self, g: &Graph) -> Value {
        let name = |u: Id| s(g.name(u));
        let sorted = |it: &FxSet<Id>| {
            let mut v: Vec<&str> = it.iter().map(|&u| g.name(u)).collect();
            v.sort_unstable();
            Value::Array(v.into_iter().map(s).collect())
        };
        let mut miss: Vec<(i64, String)> =
            self.miss_att.iter().map(|(t, h)| (*t, h.iter().map(|b| format!("{b:02x}")).collect())).collect();
        miss.sort_unstable();
        obj([
            ("replay", sorted(&self.replay)),
            ("skillLoads", Value::Array(self.skill_loads.iter().map(|(u, n)| Value::Array(vec![name(*u), s(n)])).collect())),
            ("missRec", sorted(&self.miss_rec)),
            ("missAtt", Value::Array(miss.into_iter().map(|(t, h)| Value::Array(vec![Value::Int(t), Value::Str(h)])).collect())),
            ("maxPpt", Value::Int(self.max_ppt)),
            ("lastBoundary", self.last_boundary.map_or(Value::Null, name)),
        ])
    }
}

//! M2.2: the atoms of a cold parse, `FileAdapter.atoms`: `_prepass`, `_emit_fold` and `_absorbed` over the kept records in
//! (stamp, read order). One pass from an empty carry; the append fold, which carries it on, is a later step. Each kept record
//! is decoded once, by `Graph::read`, and its content moves into its atom.
//!
//! Atoms are `Value`s with their keys in Python's insertion order, `_seq` included, as `atoms()` returns them.

use crate::author::{Postal, author_of, record_origin};
use crate::graph::{Graph, Id, Splice, Type, Verdict};
use crate::rec::{Blocks, Rec, get, is, truthy};
use crate::{Refused, text};
use romp_json::Value;
use romp_views::fxhash::{FxMap, FxSet};
use romp_views::pystr::{is_space, strip};
use romp_views::sha1;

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
type Th = [u8; 8];

fn th(s: &str) -> Th {
    sha1::digest(s.as_bytes())[..8].try_into().expect("eight bytes")
}

/// `_emit_state()`, as a cold parse leaves it.
#[derive(Default)]
pub struct Carry {
    replay: FxSet<Id>,
    seen_exact: FxSet<(i64, Th)>,
    seen_text: FxSet<Th>,
    compacted: bool,
    restoring: bool,
    last_boundary: Option<Id>,
    summaries: FxMap<Id, String>,
    skill_ids: FxSet<String>,
    cmd_names: FxMap<String, Vec<String>>,
    /// In the order they were met, as Python's dict.
    skill_loads: Vec<(Id, String)>,
    absorbed: FxSet<(i64, Th)>,
    miss_rec: FxSet<Id>,
    miss_att: Vec<(i64, Th)>,
    max_ppt: i64,
}

struct Emit<'a> {
    g: &'a Graph,
    ask: &'a Ask<'a>,
    plant: Option<Plant>,
    st: Carry,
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

/// The atoms and the carry they leave, from the graph and the records `Graph::read` kept.
pub fn atoms(g: &Graph, mut records: Vec<Rec>, ask: &Ask, plant: Option<Plant>) -> Result<(Vec<Value>, Carry), Refused> {
    let chain = g.chain_verdicts();
    let mut kept = vec![false; g.names()];
    for (i, &a) in chain.active.iter().enumerate() {
        kept[i] = a;
    }
    for &(u, v) in &chain.verdicts {
        kept[u as usize] |= matches!(v, Verdict::Active | Verdict::Broken | Verdict::Eclipsed);
    }
    let mut order: Vec<Id> = g.order().iter().copied().filter(|&u| kept[u as usize]).collect();
    order.sort_unstable_by_key(|&u| g.place(u));
    records.resize_with(g.names(), Vec::new);
    let mut e = Emit { g, ask, plant, st: Carry::default() };
    e.prepass(&order, &records)?;
    let mut out = Vec::with_capacity(order.len());
    for &u in &order {
        if let Some(a) = e.emit(u, &mut records[u as usize])? {
            out.push(a);
        }
    }
    for q in &g.splices {
        if let Some(t) = q.ts {
            let key = (t, th(&q.text.split(is_space).filter(|w| !w.is_empty()).collect::<Vec<_>>().join(" ")));
            if e.st.absorbed.contains(&key) || q.uuid.is_some_and(|u| !kept[u as usize]) {
                continue;
            }
            e.st.absorbed.insert(key);
            // its record's parent and origin, which no emit moves out
            let (atom, done) = e.absorbed(q, t, q.uuid.map_or(&[], |u| records[u as usize].as_slice()));
            if !done {
                e.st.miss_att.push(key);
            }
            out.push(atom);
        }
    }
    Ok((out, e.st))
}

impl Emit<'_> {
    fn text(r: &Rec) -> Result<String, Refused> {
        Ok(Blocks::of(get(r, "message")).text()?.into_owned())
    }

    /// `_summary_owner(u)`: the boundary a summary hangs off through attachments alone, by raw parent links.
    fn summary_owner(&self, r: &Rec) -> Option<Id> {
        let mut p = match get(r, "parentUuid") {
            Some(Value::Str(p)) => self.g.lookup(p),
            _ => None,
        };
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

    fn prepass(&mut self, order: &[Id], recs: &[Rec]) -> Result<(), Refused> {
        let g = self.g;
        for &u in order {
            let r = &recs[u as usize];
            match g.kind(u).expect("kept records are read") {
                Type::Boundary => {
                    self.st.compacted = true;
                    self.st.last_boundary = Some(u);
                    if self.plant == Some(Plant::ArmAtBoundary) {
                        self.st.restoring = true;
                    }
                }
                Type::Assistant => {
                    self.st.restoring = false;
                    for b in Blocks::of(get(r, "message")).typed("tool_use").filter(|b| is(get(b, "name"), "Skill")) {
                        if let Some(Value::Str(i)) = get(b, "id").filter(|i| truthy(Some(i))) {
                            self.st.skill_ids.insert(i.clone());
                        }
                    }
                }
                Type::User => {
                    let t = Self::text(r)?;
                    if get(r, "isCompactSummary") == Some(&Value::Bool(true)) {
                        let own = self.summary_owner(r).or_else(|| {
                            g.up(u).filter(|&p| g.kind(p) == Some(Type::Boundary)).or(self.st.last_boundary)
                        });
                        if let Some(own) = own {
                            if !t.is_empty() {
                                let t = text::capped_with(&t, SUMMARY_CAP, "\n\n\u{2026}(summary truncated)");
                                self.st.summaries.insert(own, t);
                            }
                            if !g.is_adopted(own) {
                                self.st.restoring = true;
                            }
                        }
                    } else if !truthy(get(r, "isMeta")) && !t.is_empty() {
                        if t.starts_with("[Request interrupted by user") {
                            self.st.restoring = false;
                        }
                        let h = th(&t);
                        let key = (g.place(u).0, h);
                        if self.st.seen_exact.contains(&key)
                            || (self.st.compacted && self.st.restoring && self.st.seen_text.contains(&h))
                        {
                            self.st.replay.insert(u);
                        } else {
                            self.st.seen_exact.insert(key);
                            self.st.seen_text.insert(h);
                        }
                    }
                    // the slash commands' names by prompt, and the harness's own skill loads
                    if text::skill_load_wrapper(&t) {
                        let name = text::command_name_any(&t).map_or("", strip);
                        self.st.skill_loads.push((u, if name.is_empty() { "skill" } else { name }.to_string()));
                    } else if let Some(Value::Str(pid)) = get(r, "promptId").filter(|p| truthy(Some(p))) {
                        if let Some(name) = text::command_name(&t) {
                            self.st.cmd_names.entry(pid.clone()).or_default().push(text::slashed(name));
                        }
                    }
                }
                _ => {}
            }
        }
        let last = order.iter().rev().find(|&&u| matches!(g.kind(u), Some(Type::User | Type::Assistant | Type::Boundary)));
        self.st.max_ppt = last.map_or(0, |&u| g.place(u).0.max(0));
        Ok(())
    }

    fn emit(&mut self, u: Id, r: &mut Rec) -> Result<Option<Value>, Refused> {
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
            Type::User => self.emit_user(u, r),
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
                    ("summary", self.st.summaries.get(&u).map_or(Value::Null, |t| s(t))),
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

    fn emit_user(&mut self, u: Id, r: &mut Rec) -> Result<Option<Value>, Refused> {
        let g = self.g;
        let (ts, seq) = g.place(u);
        let t = Self::text(r)?;
        let replay = self.st.replay.contains(&u);
        if text::skill_load_wrapper(&t) {
            return Ok(None);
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
                return Ok(Some(own(a)));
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
                return Ok(Some(own(a)));
            }
        }
        let blocks = Blocks::of(get(r, "message"));
        let result = blocks.typed("tool_result").next().is_some();
        let empty = blocks.is_empty();
        if !result && self.plant != Some(Plant::KeepTwin) {
            let names = match get(r, "promptId") {
                Some(Value::Str(p)) => self.st.cmd_names.get(p),
                _ => None,
            };
            let twin = |n: &String| t.strip_prefix(n.as_str()).is_some_and(|x| x.is_empty() || x.starts_with(' '));
            if names.is_some_and(|l| l.iter().any(twin)) {
                return Ok(None);
            }
        }
        if !t.is_empty() && !result && !replay {
            let linked = matches!(get(r, "sourceToolUseID"), Some(Value::Str(i)) if self.st.skill_ids.contains(i));
            if linked || text::skill_content(&t) {
                let mut a = head("assistant", r);
                a.extend([
                    at,
                    ("skillMd", Value::Str(text::capped_with(&t, SKILL_MD_CAP, "\n\n\u{2026}(skill content truncated)"))),
                    (
                        "message",
                        obj([("role", s("assistant")), ("content", Value::Array(vec![])), ("stop_reason", Value::Null)]),
                    ),
                ]);
                return Ok(Some(own(a)));
            }
        }
        if (text::image_echo(&t) && !result)
            || (get(r, "isMeta") == Some(&Value::Bool(true)) && !text::postal(&t))
            || get(r, "isCompactSummary") == Some(&Value::Bool(true))
            || replay
            || empty
            || text::command_wrap(&t)
        {
            return Ok(None);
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
            if !done {
                self.st.miss_rec.insert(u);
            }
        }
        if text::auto(&t) {
            a.push(("rompAuto", Value::Bool(true)));
        }
        Ok(Some(own(a)))
    }

    fn author(&self, t: &str, source: Option<&Value>, origin: Option<&Value>) -> (Value, bool) {
        if self.plant == Some(Plant::FirstMarker) {
            if let Some((mid, kind)) = romp_views::layer5::postal_pairs(t).into_iter().next() {
                return (obj([("peer", Value::Null), ("mid", Value::Str(mid)), ("kind", Value::Str(kind))]), true);
            }
        }
        author_of(t, source, self.ask.postal, self.ask.sdk_human, origin)
    }

    /// `_absorbed_atom`: a message sent mid-turn, placed where the model read it, `sentAt` when it was sent.
    fn absorbed(&self, q: &Splice, sent: i64, r: &[(String, Value)]) -> (Value, bool) {
        let g = self.g;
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

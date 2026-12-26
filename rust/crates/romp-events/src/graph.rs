//! M2.1, the conversation graph: `FileAdapter.__init__`, `_ingest`, `_run_graph_passes` (the compaction stitch, the resume
//! forks, the adopted compactions), `active_path`, `chain_verdicts` and `_select_eclipsed_chains`. The Python docstrings
//! (kernel/event_model.py) say why each rule stands; this says only where the port differs in form:
//! - A uuid is an index (`Id`); a uuid only ever named as a parent has one too, with no record behind it.
//! - `by_uuid`'s order is `order`: a repeated uuid keeps its first place and takes the last record, as a dict does.
//! - A record is read once at ingest for the facts the walks ask of it, and dropped.

use crate::atoms::cover;
use crate::pytime::parse_z;
use crate::rec::{Blocks, Rec, get, is, str_or_none, truthy};
use crate::{Refused, text};
use romp_json::Value;
use romp_transcript::{Store, Window};
use romp_views::fxhash::{FxMap, FxSet};
use std::path::Path;
use std::rc::Rc;

pub type Id = u32;
/// The walks' step limit (event_model's `guard < 500000`).
const GUARD: usize = 500_000;

/// A deliberate defect, planted by the comparison to show it would catch one.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Plant {
    /// A parallel tool batch beside the spine is a rewound fork.
    NoBatch,
    /// Eclipsed branches are all kept.
    NoSelect,
    /// A repeated uuid moves to its last place.
    RepeatMoves,
    /// The last stdout of an episode, not the first, takes the splice.
    LastStdout,
}

impl Plant {
    pub fn parse(s: &str) -> Option<Plant> {
        Some(match s {
            "no-batch" => Plant::NoBatch,
            "no-select" => Plant::NoSelect,
            "repeat-moves" => Plant::RepeatMoves,
            "last-stdout" => Plant::LastStdout,
            _ => return None,
        })
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Verdict {
    Active,
    Rewind,
    Clear,
    Broken,
    Eclipsed,
}

impl Verdict {
    pub fn name(self) -> &'static str {
        match self {
            Verdict::Active => "active",
            Verdict::Rewind => "rewind",
            Verdict::Clear => "clear",
            Verdict::Broken => "broken",
            Verdict::Eclipsed => "eclipsed",
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Type {
    User,
    Assistant,
    Attachment,
    Boundary,
    ApiError,
    /// `system` / `model_refusal_fallback`.
    Refusal,
    Other,
}

/// What the walks ask of a record.
#[derive(Debug)]
struct Node {
    ty: Type,
    /// The file it came from (an index into `Graph::stems`), its read order and its placed stamp.
    file: u32,
    seq: u64,
    ts: i64,
    api_error_message: bool,
    /// `isCompactSummary is True`.
    summary: bool,
    /// `_sent_message`.
    sent: bool,
    /// Its text blocks hold more than whitespace.
    text: bool,
    /// Its first block is a tool_result.
    result_head: bool,
    prompt: Option<Id>,
    /// The record's own `parentUuid`, never its `logicalParentUuid`.
    raw_parent: Option<Id>,
    /// The episode it joins (`_compact_episode_pid`), whether its first tag names /compact, whether it is a stdout record.
    episode: Option<Id>,
    compact: bool,
    stdout: bool,
    message: Option<Id>,
    /// An assistant record's tool calls; a user record's answered calls (None for an answer that names none).
    calls: Box<[Id]>,
    answers: Box<[Option<Id>]>,
    /// A compact_boundary's `preservedSegment` candidates, tail, anchor, head.
    preserved: Box<[Id]>,
}

/// A queued_command splice (`FileAdapter.qatts`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Splice {
    pub uuid: Option<Id>,
    pub ts: Option<i64>,
    pub text: String,
    pub seq: u64,
}

#[derive(Default)]
struct Names {
    ids: FxMap<Rc<str>, Id>,
    of: Vec<Rc<str>>,
}

impl Names {
    fn id(&mut self, s: &str) -> Id {
        if let Some(&i) = self.ids.get(s) {
            return i;
        }
        let r: Rc<str> = s.into();
        let i = self.of.len() as Id;
        self.of.push(r.clone());
        self.ids.insert(r, i);
        i
    }
}

pub struct Graph {
    names: Names,
    /// By `Id`: the record, if one was read, and its parent.
    nodes: Vec<Option<Node>>,
    parent: Vec<Option<Id>>,
    /// `_pristine_parent` and `_pristine_leaf`: both before the repairs.
    pristine: (Vec<Option<Id>>, Option<Id>),
    order: Vec<Id>,
    stems: Vec<String>,
    leaf: Option<Id>,
    seq: u64,
    last_ts: i64,
    /// (seq, stamp) of every landing witness (`_seq_ts`).
    pub witnesses: Vec<(u64, i64)>,
    pub splices: Vec<Splice>,
    pub repaired: usize,
    prompt_ids: FxSet<Id>,
    boundary_pids: FxSet<Id>,
    summary_pids: Vec<(Id, Vec<Id>)>,
    skill_use_ids: FxSet<Id>,
    src_tool_links: FxSet<Id>,
    dangling: FxSet<Id>,
    /// Adopted boundaries and their splice records (`_adopted`), in adoption order.
    adopted: Vec<(Id, Id)>,
    /// The records a later one of the same uuid stands for: the uuid, their read order and `parentUuid`.
    pub(crate) shadowed: Vec<(Id, u64, Option<Id>)>,
    plant: Option<Plant>,
}

/// What a graph is built from (`FileAdapter.__init__`'s arguments, without a seed or private records).
pub struct Input<'a> {
    pub files: &'a [String],
    pub leaf: &'a str,
    pub leaf_override: Option<&'a str>,
    /// `{to_fsid: from_fsid}`, in order.
    pub resume_links: &'a [(String, String)],
}

/// The order files are read in: the leaf last, so its trailing uuid is where the walk starts. With whether each is the leaf
/// (another file of the leaf's name is left out for it).
pub fn read_order<'a>(files: &'a [String], leaf: &'a str) -> impl Iterator<Item = (&'a str, bool)> {
    let leaf_stem = stem(leaf);
    files.iter().map(String::as_str).filter(move |f| stem(f) != leaf_stem).map(|f| (f, false)).chain([(leaf, true)])
}

pub fn stem(p: &str) -> String {
    // `Path(p).stem`: a name that ends in its only later dot keeps it, where Rust's file_stem drops it
    let name = Path::new(p).file_name().map(|s| s.to_string_lossy().into_owned()).unwrap_or_default();
    match name.rfind('.') {
        Some(i) if i > 0 && i + 1 < name.len() => name[..i].to_string(),
        _ => name,
    }
}

impl Graph {
    pub fn build(store: &mut Store, input: &Input, plant: Option<Plant>) -> Result<Graph, Refused> {
        Graph::read(store, input, plant, None)
    }

    /// The graph, with each uuid's record left in `records` by `Id` (empty for a uuid no record has), for the atoms.
    pub fn read(
        store: &mut Store,
        input: &Input,
        plant: Option<Plant>,
        mut records: Option<&mut Vec<Rec>>,
    ) -> Result<Graph, Refused> {
        let mut g = Graph::empty(plant);
        for (f, is_leaf) in read_order(input.files, input.leaf) {
            store.read(Path::new(f));
            g.open_file(f);
            g.take(store, f, 0, is_leaf, &mut |_, u, r, _| {
                if let Some(keep) = records.as_deref_mut() {
                    keep.resize_with(keep.len().max(u as usize + 1), Vec::new);
                    keep[u as usize] = r; // a repeated uuid's last record stands
                }
            })?;
        }
        g.settle(input.resume_links, input.leaf_override);
        Ok(g)
    }

    pub fn empty(plant: Option<Plant>) -> Graph {
        Graph {
            names: Names::default(),
            nodes: Vec::new(),
            parent: Vec::new(),
            pristine: (Vec::new(), None),
            order: Vec::new(),
            stems: Vec::new(),
            leaf: None,
            seq: 0,
            last_ts: 0,
            witnesses: Vec::new(),
            splices: Vec::new(),
            repaired: 0,
            prompt_ids: FxSet::default(),
            boundary_pids: FxSet::default(),
            summary_pids: Vec::new(),
            skill_use_ids: FxSet::default(),
            src_tool_links: FxSet::default(),
            dangling: FxSet::default(),
            adopted: Vec::new(),
            shadowed: Vec::new(),
            plant,
        }
    }

    /// The records taken next are `path`'s.
    pub fn open_file(&mut self, path: &str) {
        self.stems.push(stem(path));
    }

    /// Take in `path`'s records from number `from` on, as the store holds them, giving `each` a uuid-bearing record: the
    /// graph, its `Id`, itself, and its (record number, whether its uuid was already known).
    pub fn take(
        &mut self,
        store: &Store,
        path: &str,
        from: usize,
        is_leaf: bool,
        each: &mut dyn FnMut(&mut Graph, Id, Rec, (usize, bool)),
    ) -> Result<(), Refused> {
        if let Some(e) = store.get(Path::new(path)) {
            let mut w = Window::default();
            for i in from..e.records() {
                let r = w.record(e, i).map_err(Refused)?;
                let Value::Object(r) = r else { return Err(Refused("a record is not an object")) };
                if let Some((u, known)) = self.ingest(&r, is_leaf)? {
                    each(self, u, r, (i, known));
                }
            }
        }
        let (nodes, dangling) = (&self.nodes, &mut self.dangling);
        dangling.retain(|&u| nodes[u as usize].is_none()); // a target that landed later in the read
        Ok(())
    }

    /// The records are in: keep the links as the records say them, then repair.
    pub fn settle(&mut self, resume_links: &[(String, String)], leaf_override: Option<&str>) {
        self.pristine = (self.parent.clone(), self.leaf);
        if let Some(&u) = leaf_override.filter(|o| !o.is_empty()).and_then(|o| self.names.ids.get(o)) {
            if self.nodes[u as usize].is_some() {
                self.leaf = Some(u);
            }
        }
        self.repair_compaction_stitches();
        self.stitch_resume_forks(resume_links);
        self.adopt_detached_compactions();
    }

    /// Undo the repairs, to take more records in.
    pub fn reopen(&mut self) {
        self.parent.clone_from(&self.pristine.0);
        self.leaf = self.pristine.1;
        self.adopted.clear();
    }

    fn id(&mut self, s: &str) -> Id {
        let i = self.names.id(s);
        if self.nodes.len() < self.names.of.len() {
            cover(&mut self.nodes, self.names.of.len());
            cover(&mut self.parent, self.names.of.len());
        }
        i
    }

    pub fn name(&self, u: Id) -> &str {
        &self.names.of[u as usize]
    }

    pub fn name_rc(&self, u: Id) -> Rc<str> {
        self.names.of[u as usize].clone()
    }

    fn node(&self, u: Id) -> Option<&Node> {
        self.nodes[u as usize].as_ref()
    }

    /// `parent_of.get(u)`, after the repairs.
    pub fn up(&self, u: Id) -> Option<Id> {
        self.parent[u as usize]
    }

    /// How many uuids are named, records and parents alike.
    pub fn names(&self) -> usize {
        self.nodes.len()
    }

    /// The records' uuids, in `by_uuid`'s order.
    pub fn order(&self) -> &[Id] {
        &self.order
    }

    pub fn lookup(&self, s: &str) -> Option<Id> {
        self.names.ids.get(s).copied()
    }

    /// A record's type, or None for a uuid no record has.
    pub fn kind(&self, u: Id) -> Option<Type> {
        self.node(u).map(|n| n.ty)
    }

    /// A record's `promptId`.
    pub fn prompt(&self, u: Id) -> Option<Id> {
        self.node(u).and_then(|n| n.prompt)
    }

    /// A record's (placed stamp, read order), the order `_chrono` sorts by.
    pub fn place(&self, u: Id) -> (i64, u64) {
        self.node(u).map_or((0, 0), |n| (n.ts, n.seq))
    }

    pub fn fsid(&self, u: Id) -> &str {
        self.node(u).map_or("", |n| self.stems[n.file as usize].as_str())
    }

    /// A record's `parentUuid` as it says it: before the repairs, and never its `logicalParentUuid`.
    pub fn raw_parent(&self, u: Id) -> Option<Id> {
        self.node(u).and_then(|n| n.raw_parent)
    }

    /// `landed_text_uuids()`: the assistant records with text, on any branch.
    pub fn landed_text(&self) -> impl Iterator<Item = Id> + '_ {
        self.order.iter().copied().filter(|&u| self.node(u).is_some_and(|n| n.ty == Type::Assistant && n.text))
    }

    pub fn is_adopted(&self, b: Id) -> bool {
        self.adopted_at(b).is_some()
    }

    /// The record an adopted boundary was spliced after.
    pub fn adopted_at(&self, b: Id) -> Option<Id> {
        self.adopted.iter().find(|&&(x, _)| x == b).map(|&(_, s)| s)
    }

    /// Take one record in; its uuid's `Id`, when it has one, and whether that uuid had a record already.
    fn ingest(&mut self, r: &[(String, Value)], is_leaf: bool) -> Result<Option<(Id, bool)>, Refused> {
        self.seq += 1;
        let seq = self.seq;
        let raw = match get(r, "timestamp") {
            Some(Value::Str(s)) => parse_z(s)?,
            v if truthy(v) => return Err(Refused("a timestamp is not a string")),
            _ => None,
        };
        let uuid = str_or_none(get(r, "uuid"), "a uuid is not a string")?;
        let ty = get(r, "type");
        let attachment = is(ty, "attachment");
        let mut own_ts = raw;
        let mut own_id = None;
        let mut repeated = false;
        if let Some(uuid) = uuid {
            let u = self.id(uuid);
            own_id = Some(u);
            match raw {
                Some(t) => self.last_ts = t,
                None => self.repaired += 1,
            }
            let ts = self.last_ts;
            own_ts = Some(ts);
            if !attachment {
                self.witnesses.push((seq, ts));
            }
            // `parentUuid or logicalParentUuid`: the second whatever it is, an empty string included
            let own_parent = str_or_none(get(r, "parentUuid"), "a parentUuid is not a string")?;
            let p = match own_parent {
                Some(p) => Some(p),
                None => match get(r, "logicalParentUuid") {
                    None | Some(Value::Null) => None,
                    Some(Value::Str(p)) => Some(p.as_str()),
                    _ => return Err(Refused("a logicalParentUuid is not a string")),
                },
            };
            let p = p.map(|p| self.id(p));
            let mut node = self.facts(r, ty, seq, ts)?;
            node.raw_parent = own_parent.and(p);
            let p = p.filter(|&p| p != u);
            let was = self.nodes[u as usize].replace(node);
            self.shadowed.extend(was.iter().map(|n| (u, n.seq, n.raw_parent)));
            let known = was.is_some();
            repeated = known;
            if known && self.plant == Some(Plant::RepeatMoves) {
                self.order.retain(|&x| x != u);
            }
            if !known || self.plant == Some(Plant::RepeatMoves) {
                self.order.push(u);
            }
            self.parent[u as usize] = p;
            if let Some(p) = p {
                if self.nodes[p as usize].is_none() && !self.name(p).is_empty() {
                    self.dangling.insert(p);
                }
            }
            if is_leaf {
                self.leaf = Some(u);
            }
            if is(ty, "user") {
                if let Some(pid) = self.node(u).and_then(|n| n.prompt) {
                    self.prompt_ids.insert(pid);
                    if self.node(u).is_some_and(|n| n.summary) {
                        self.boundary_pids.insert(pid);
                        match self.summary_pids.iter_mut().find(|(k, _)| *k == pid) {
                            Some((_, l)) => l.push(u),
                            None => self.summary_pids.push((pid, vec![u])),
                        }
                    }
                }
                if let Some(s) = str_or_none(get(r, "sourceToolUseID"), "a sourceToolUseID is not a string")? {
                    let s = self.id(s);
                    self.src_tool_links.insert(s);
                }
            } else if is(ty, "assistant") {
                for b in Blocks::of(get(r, "message")).typed("tool_use") {
                    if is(get(b, "name"), "Skill") {
                        if let Some(i) = str_or_none(get(b, "id"), "a tool call's id is not a string")? {
                            let i = self.id(i);
                            self.skill_use_ids.insert(i);
                        }
                    }
                }
            }
        }
        if attachment {
            if let Some(text) = splice_text(r)? {
                if uuid.is_none() && !matches!(get(r, "uuid"), None | Some(Value::Null)) {
                    return Err(Refused("a splice's uuid is empty but present")); // Python keeps it as the splice's own
                }
                self.splices.push(Splice { uuid: own_id, ts: own_ts, text, seq });
            }
        }
        Ok(own_id.map(|u| (u, repeated)))
    }

    fn facts(
        &mut self,
        r: &[(String, Value)],
        ty: Option<&Value>,
        seq: u64,
        ts: i64,
    ) -> Result<Node, Refused> {
        let system = is(ty, "system");
        let ty = match ty {
            _ if is(ty, "user") => Type::User,
            _ if is(ty, "assistant") => Type::Assistant,
            _ if system && is(get(r, "subtype"), "compact_boundary") => Type::Boundary,
            _ if system && is(get(r, "subtype"), "api_error") => Type::ApiError,
            _ if system && is(get(r, "subtype"), "model_refusal_fallback") => Type::Refusal,
            _ if is(ty, "attachment") => Type::Attachment,
            _ => Type::Other,
        };
        let prompt = str_or_none(get(r, "promptId"), "a promptId is not a string")?.map(|s| self.id(s));
        let mut n = Node {
            ty,
            file: self.stems.len() as u32 - 1,
            seq,
            ts,
            api_error_message: truthy(get(r, "isApiErrorMessage")),
            summary: matches!(get(r, "isCompactSummary"), Some(Value::Bool(true))),
            sent: false,
            text: false,
            result_head: false,
            prompt,
            raw_parent: None,
            episode: None,
            compact: false,
            stdout: false,
            message: None,
            calls: Box::default(),
            answers: Box::default(),
            preserved: Box::default(),
        };
        let message = get(r, "message");
        match ty {
            Type::Assistant => {
                let blocks = Blocks::of(message);
                n.text = !blocks.text()?.is_empty();
                let mut calls = Vec::new();
                for b in blocks.typed("tool_use") {
                    if let Some(i) = str_or_none(get(b, "id"), "a tool call's id is not a string")? {
                        calls.push(self.id(i));
                    }
                }
                n.calls = calls.into();
                if let Some(Value::Object(m)) = message {
                    n.message = str_or_none(get(m, "id"), "a message id is not a string")?.map(|s| self.id(s));
                }
            }
            Type::User => {
                let blocks = Blocks::of(message);
                let mut answers = Vec::new();
                for b in blocks.typed("tool_result") {
                    answers.push(match get(b, "tool_use_id") {
                        None | Some(Value::Null) => None,
                        Some(Value::Str(s)) => Some(self.id(s)),
                        _ => return Err(Refused("a tool result's id is not a string")),
                    });
                }
                let summary = truthy(get(r, "isCompactSummary"));
                n.result_head = blocks.opens_with_result();
                n.sent = !truthy(get(r, "isMeta")) && !summary && !blocks.is_empty() && answers.is_empty();
                n.answers = answers.into();
                if prompt.is_some() && !summary {
                    let t = blocks.text()?;
                    n.episode = prompt;
                    n.compact = text::command_name_any(&t).is_some_and(|c| text::slashed(c) == "/compact"); // its first tag
                    n.stdout = text::local_stdout(&t).is_some();
                }
            }
            Type::Boundary => {
                // `(r.get("compactMetadata") or {}).get("preservedSegment") or {}`
                let dict = |v: Option<&Value>| match v {
                    Some(Value::Object(o)) => Ok(o.clone()),
                    v if truthy(v) => Err(Refused("a compact_boundary's metadata is not an object")),
                    _ => Ok(Vec::new()),
                };
                let seg = dict(get(&dict(get(r, "compactMetadata"))?, "preservedSegment"))?;
                let mut c = Vec::new();
                for k in ["tailUuid", "anchorUuid", "headUuid"] {
                    if let Some(s) = str_or_none(get(&seg, k), "a preserved uuid is not a string")? {
                        c.push(self.id(s));
                    }
                }
                n.preserved = c.into();
            }
            Type::Attachment | Type::ApiError | Type::Refusal | Type::Other => {}
        }
        Ok(n)
    }

    fn repair_compaction_stitches(&mut self) {
        for &u in &self.order {
            let n = self.nodes[u as usize].as_ref().expect("ordered");
            let Some(target) = self.parent[u as usize] else { continue };
            if n.ty != Type::Boundary || self.nodes[target as usize].is_some() {
                continue;
            }
            if let Some(&c) = n.preserved.iter().find(|&&c| self.nodes[c as usize].is_some()) {
                self.parent[u as usize] = Some(c);
            }
        }
    }

    fn stitch_resume_forks(&mut self, links: &[(String, String)]) {
        if links.is_empty() {
            return;
        }
        // by stem, not by file: two files of one stem are one `fsid`
        let mut ends: FxMap<&str, (Id, Id)> = FxMap::default();
        for &u in &self.order {
            let f = self.nodes[u as usize].as_ref().expect("ordered").file;
            ends.entry(self.stems[f as usize].as_str()).and_modify(|e| e.1 = u).or_insert((u, u));
        }
        let mut set = Vec::new();
        for (to, from) in links {
            let (Some(&(head, _)), Some(&(_, tail))) = (ends.get(to.as_str()), ends.get(from.as_str())) else { continue };
            if head != tail && self.parent[head as usize].is_none() {
                set.push((head, tail)); // each link has its own `to`, so no link sees another's change to its head
            }
        }
        for (head, tail) in set {
            self.parent[head as usize] = Some(tail);
        }
    }

    /// The uuids from the leaf to the root, as flags by `Id`.
    fn active_path(&self) -> Vec<bool> {
        let mut active = vec![false; self.nodes.len()];
        let (mut u, mut guard) = (self.leaf, 0);
        while let Some(x) = u {
            if active[x as usize] || guard >= GUARD {
                break;
            }
            active[x as usize] = true;
            u = self.up(x);
            guard += 1;
        }
        active
    }

    fn adopt_detached_compactions(&mut self) {
        let mut active = self.active_path();
        let ty = |g: &Graph, u: Id| g.node(u).map(|n| n.ty);
        if !self.order.iter().any(|&u| ty(self, u) == Some(Type::Boundary) && !active[u as usize]) {
            return;
        }
        let mut child_of: FxMap<Id, Id> = FxMap::default();
        let mut u = self.leaf;
        while let Some(x) = u {
            let Some(p) = self.up(x).filter(|p| !child_of.contains_key(p)) else { break };
            child_of.insert(p, x);
            u = Some(p);
        }
        struct Episode {
            head_parent: Option<Id>,
            head_seq: u64,
            splice: Id,
            stdout: Option<Id>,
            compact: bool,
        }
        let mut at: FxMap<Id, usize> = FxMap::default();
        let mut episodes: Vec<Episode> = Vec::new();
        for &e in &self.order {
            let n = self.node(e).expect("ordered");
            let Some(pid) = n.episode else { continue };
            let k = *at.entry(pid).or_insert_with(|| {
                episodes.push(Episode { head_parent: self.up(e), head_seq: n.seq, splice: e, stdout: None, compact: false });
                episodes.len() - 1
            });
            let g = &mut episodes[k];
            g.compact |= n.compact;
            if n.stdout && (g.stdout.is_none() || self.plant == Some(Plant::LastStdout)) {
                g.stdout = Some(e);
            }
            g.splice = g.stdout.unwrap_or(e);
        }
        let mut boundaries: Vec<(u64, Id)> = self
            .order
            .iter()
            .filter_map(|&u| self.node(u).filter(|n| n.ty == Type::Boundary).map(|n| (n.seq, u)))
            .collect();
        boundaries.sort_unstable();
        for (seq, b) in boundaries {
            if active[b as usize] {
                continue;
            }
            let summary =
                self.order.iter().copied().find(|&s| self.up(s) == Some(b) && self.node(s).is_some_and(|n| n.summary));
            let ep = match summary.and_then(|s| self.node(s)).and_then(|n| n.prompt) {
                Some(pid) => at.get(&pid).map(|&k| &episodes[k]).filter(|e| e.compact),
                None => {
                    let anchor = self.up(b);
                    // the first of equals, as Python's min; two episodes never share a head
                    episodes
                        .iter()
                        .filter(|e| e.compact && e.head_parent == anchor && e.head_seq > seq)
                        .min_by_key(|e| e.head_seq)
                }
            };
            let Some(sp) = ep.map(|e| e.splice) else { continue };
            if !active[sp as usize] || sp == b || self.adopted.iter().any(|&(_, s)| s == sp) {
                continue;
            }
            let c = child_of.get(&sp).copied();
            let tail = summary.unwrap_or(b);
            self.parent[b as usize] = Some(sp);
            match c {
                Some(c) => self.parent[c as usize] = Some(tail),
                None => self.leaf = Some(tail),
            }
            active[b as usize] = true;
            child_of.insert(sp, b);
            if let Some(s) = summary {
                active[s as usize] = true;
                child_of.insert(b, s);
                if let Some(c) = c {
                    child_of.insert(s, c);
                }
            } else if let Some(c) = c {
                child_of.insert(b, c);
            }
            self.adopted.push((b, sp));
        }
    }

    /// `_batch_head`: whether `head`, off the spine under `fork`, is the rest of a parallel tool batch.
    fn batch_head(&self, fork: Id, head: Id) -> bool {
        if self.plant == Some(Plant::NoBatch) {
            return false;
        }
        let (Some(f), Some(h)) = (self.node(fork), self.node(head)) else { return false };
        if f.ty != Type::Assistant || f.calls.is_empty() {
            return false;
        }
        match h.ty {
            Type::Assistant => f.message.is_some() && h.message == f.message,
            Type::User => !h.answers.is_empty() && h.answers.iter().all(|a| a.is_some_and(|a| f.calls.contains(&a))),
            _ => false,
        }
    }

    pub fn chain_verdicts(&self) -> Chain {
        let active = self.active_path();
        let mut w = Walk {
            g: self,
            active: &active,
            spine_child: FxMap::default(),
            forks: FxMap::default(),
            verdict: vec![None; self.nodes.len()],
            batch_fork: FxMap::default(),
            on_path: vec![false; self.nodes.len()],
        };
        let (mut u, mut guard) = (self.leaf, 0);
        while let Some(x) = u {
            let Some(p) = self.up(x).filter(|p| guard < GUARD && !w.spine_child.contains_key(p)) else { break };
            w.spine_child.insert(p, x);
            u = Some(p);
            guard += 1;
        }
        let mut out: Vec<(Id, Verdict)> = Vec::with_capacity(self.order.len());
        for &u in &self.order {
            out.push((u, if active[u as usize] { Verdict::Active } else { w.classify(u) }));
        }
        let forks = w.forks;
        if self.plant != Some(Plant::NoSelect) {
            self.select_eclipsed(&mut out, &active, &forks);
        }
        Chain { active, verdicts: out }
    }

    fn select_eclipsed(&self, out: &mut [(Id, Verdict)], active: &[bool], forks: &FxMap<Id, (Verdict, Terminal)>) {
        let mut ecl: FxMap<Id, usize> = FxMap::default(); // the eclipsed uuids and their places in `out`
        for (i, &(u, v)) in out.iter().enumerate() {
            if v == Verdict::Eclipsed {
                ecl.insert(u, i);
            }
        }
        if ecl.is_empty() {
            return;
        }
        let mut children: FxMap<Id, Vec<Id>> = FxMap::default();
        let mut heads: FxMap<Id, Vec<Id>> = FxMap::default();
        for &u in ecl.keys() {
            let Some(p) = self.up(u) else { continue };
            children.entry(p).or_default().push(u);
            if active[p as usize] {
                heads.entry(p).or_default().push(u);
            }
        }
        // the branch under `from`, inside the eclipse set (a component is a union of such branches, so no other bound)
        let subtree = |from: &[Id]| -> FxSet<Id> {
            let (mut seen, mut stack) = (FxSet::default(), from.to_vec());
            while let Some(x) = stack.pop() {
                if ecl.contains_key(&x) && seen.insert(x) {
                    stack.extend(children.get(&x).into_iter().flatten());
                }
            }
            seen
        };
        let mut rewound = Vec::new();
        for (f, hs) in &heads {
            let mut best: Option<((u64, u64), FxSet<Id>)> = None;
            let mut user_heads = Vec::new();
            for &h in hs {
                let n = self.node(h).expect("eclipsed uuids have records");
                if n.ty == Type::User && !n.result_head {
                    user_heads.push(h);
                }
                if n.ty != Type::Assistant {
                    continue;
                }
                let sub = subtree(&[h]);
                let text = sub
                    .iter()
                    .filter_map(|&x| self.node(x))
                    .filter(|n| n.ty == Type::Assistant && n.text && !n.api_error_message)
                    .map(|n| n.seq)
                    .max();
                let Some(text) = text else { continue };
                if best.as_ref().is_none_or(|(k, _)| (text, n.seq) > *k) {
                    best = Some(((text, n.seq), sub));
                }
            }
            if let Some((_, keep)) = best {
                rewound.extend(subtree(hs).into_iter().filter(|u| !keep.contains(u)));
            } else if forks.get(f).is_some_and(|&(_, t)| t == Terminal::User) {
                rewound.extend(subtree(&user_heads));
            }
        }
        for u in rewound {
            out[ecl[&u]].1 = Verdict::Rewind;
        }
    }

    /// The graph and its verdicts as the comparison prints them (tools/rust-spike/dump_graph.py builds the same value).
    pub fn answer(&self) -> Value {
        let c = self.chain_verdicts();
        let s = |u: Id| Value::Str(self.name(u).to_string());
        let o = |u: Option<Id>| u.map_or(Value::Null, s);
        let int = |i: u64| Value::Int(i as i64);
        let sorted = |it: &mut dyn Iterator<Item = Id>| {
            let mut v: Vec<&str> = it.map(|u| self.name(u)).collect();
            v.sort_unstable();
            Value::Array(v.into_iter().map(|x| Value::Str(x.to_string())).collect())
        };
        let rows = c.verdicts.iter().map(|&(u, v)| {
            let n = self.node(u).expect("ordered");
            Value::Array(vec![
                s(u),
                Value::Str(self.stems[n.file as usize].clone()),
                int(n.seq),
                Value::Int(n.ts),
                o(self.up(u)),
                Value::Str(v.name().to_string()),
            ])
        });
        let pair = |a: Value, b: Value| Value::Array(vec![a, b]);
        let fields: Vec<(&str, Value)> = vec![
            ("rows", Value::Array(rows.collect())),
            ("leaf", o(self.leaf)),
            ("seq", int(self.seq)),
            ("lastTs", Value::Int(self.last_ts)),
            ("active", sorted(&mut (0..self.nodes.len() as Id).filter(|&u| c.active[u as usize]))),
            ("adopted", Value::Array(self.adopted.iter().map(|&(b, x)| pair(s(b), s(x))).collect())),
            ("seqTs", Value::Array(self.witnesses.iter().map(|&(q, t)| pair(int(q), Value::Int(t))).collect())),
            ("promptIds", sorted(&mut self.prompt_ids.iter().copied())),
            ("boundaryPids", sorted(&mut self.boundary_pids.iter().copied())),
            (
                "summaryPids",
                Value::Array(
                    self.summary_pids
                        .iter()
                        .map(|(p, l)| pair(s(*p), Value::Array(l.iter().map(|&u| s(u)).collect())))
                        .collect(),
                ),
            ),
            ("skillUseIds", sorted(&mut self.skill_use_ids.iter().copied())),
            ("srcToolLinks", sorted(&mut self.src_tool_links.iter().copied())),
            ("dangling", sorted(&mut self.dangling.iter().copied())),
            (
                "qatts",
                Value::Array(
                    self.splices
                        .iter()
                        .map(|q| {
                            let ts = q.ts.map_or(Value::Null, Value::Int);
                            Value::Array(vec![o(q.uuid), ts, Value::Str(q.text.clone()), int(q.seq)])
                        })
                        .collect(),
                ),
            ),
        ];
        Value::Object(fields.into_iter().map(|(k, v)| (k.to_string(), v)).collect())
    }

    pub fn len(&self) -> usize {
        self.order.len()
    }

    pub fn is_empty(&self) -> bool {
        self.order.is_empty()
    }
}

/// The verdicts, in `by_uuid`'s order, and the active set (which can hold a dangling last ancestor no row names).
pub struct Chain {
    pub active: Vec<bool>,
    pub verdicts: Vec<(Id, Verdict)>,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
enum Terminal {
    None,
    User,
    Exhausted,
}

struct Walk<'a> {
    g: &'a Graph,
    active: &'a [bool],
    spine_child: FxMap<Id, Id>,
    /// `_fork_memo` and `_fork_terminal`.
    forks: FxMap<Id, (Verdict, Terminal)>,
    verdict: Vec<Option<Verdict>>,
    batch_fork: FxMap<Id, Id>,
    on_path: Vec<bool>,
}

impl Walk<'_> {
    fn fork_kind(&mut self, f: Id) -> Verdict {
        if let Some(&(v, _)) = self.forks.get(&f) {
            return v;
        }
        let mut u = self.spine_child.get(&f).copied();
        let (mut saw_err, mut seen) = (false, FxSet::default());
        let ans = loop {
            let Some(x) = u.filter(|&x| seen.insert(x)) else {
                break if saw_err { (Verdict::Eclipsed, Terminal::Exhausted) } else { (Verdict::Rewind, Terminal::None) };
            };
            match self.g.node(x).map(|n| n.ty) {
                Some(Type::Assistant) => break (Verdict::Rewind, Terminal::None),
                Some(Type::User) if saw_err => break (Verdict::Eclipsed, Terminal::User),
                Some(Type::User) => break (Verdict::Rewind, Terminal::None),
                Some(Type::ApiError) => saw_err = true,
                _ => {}
            }
            u = self.spine_child.get(&x).copied();
        };
        self.forks.insert(f, ans);
        ans.0
    }

    fn classify(&mut self, start: Id) -> Verdict {
        let mut path: Vec<Id> = Vec::new();
        let mut fork = None;
        let mut u = start;
        let res = loop {
            if self.active[u as usize] {
                if self.g.batch_head(u, *path.last().expect("the start is off the spine")) {
                    fork = Some(u);
                    break Verdict::Active;
                }
                break self.fork_kind(u);
            }
            if let Some(v) = self.verdict[u as usize] {
                fork = self.batch_fork.get(&u).copied();
                break v;
            }
            if self.g.node(u).is_none() || self.on_path[u as usize] {
                break Verdict::Broken; // a parent no file holds, or a cycle
            }
            path.push(u);
            self.on_path[u as usize] = true;
            match self.g.up(u) {
                Some(p) => u = p,
                None => break Verdict::Clear,
            }
        };
        for &x in &path {
            self.on_path[x as usize] = false;
        }
        if let Some(fork) = fork {
            // the keep stops at a message someone sent: it and everything under it take the fork's own verdict
            let cut = path.iter().rposition(|&x| self.g.node(x).is_some_and(|n| n.sent));
            let below = cut.map(|_| self.fork_kind(fork));
            for (i, &x) in path.iter().enumerate() {
                if cut.is_some_and(|c| i <= c) {
                    self.verdict[x as usize] = below;
                } else {
                    self.verdict[x as usize] = Some(Verdict::Active);
                    self.batch_fork.insert(x, fork);
                }
            }
            return self.verdict[start as usize].expect("the start is on its own path, or was memoized");
        }
        for &x in &path {
            self.verdict[x as usize] = Some(res);
        }
        res
    }
}

/// `_splice_text`: the prompt of a queued_command attachment.
fn splice_text(r: &[(String, Value)]) -> Result<Option<String>, Refused> {
    let a = match get(r, "attachment") {
        Some(Value::Object(a)) => a,
        v if truthy(v) => return Err(Refused("an attachment is not an object")),
        _ => return Ok(None),
    };
    let prompt = get(a, "prompt");
    if !is(get(a, "type"), "queued_command") || !truthy(prompt) {
        return Ok(None);
    }
    match prompt {
        Some(Value::Str(s)) => Ok(Some(s.clone())),
        Some(Value::Array(l)) => Ok(Some(Blocks::List(l).text()?.into_owned())),
        _ => Err(Refused("a queued prompt is neither text nor blocks")),
    }
}

//! What an idle session waits on (kernel.py _session_awaiting and what it calls, for the feed's ask, which never passes `stamp`), and
//! which card a live task belongs to (_bg_placed_tops, _bg_split, _bg_owner_tops).
use crate::background::{agent_id, is_agent, word};
use crate::{get, int, list, s, text, truthy};
use romp_json::{Value, dumps};
use romp_transcript::Store as Files;
use romp_views::layer4::{Answered, peer_stamp_superseded};
use romp_views::pystr::strip;
use romp_views::record::{Num, OMap};
use romp_views::snapshot::Store;
use romp_views::tree::{Block, Content, Tree};
use romp_views::{layer1, layer2};
use std::cell::RefCell;
use std::collections::{BTreeMap, BTreeSet, HashMap, HashSet};
use std::path::{Path, PathBuf};

/// The top of a node's chain of parents, as Python walks it: a loop ends where it closes.
fn top_of(store: &Value, nid: &str) -> String {
    let nodes = get(store, "nodes");
    let (mut at, mut seen) = (nid, HashSet::new());
    while let Some(p) = text(get(get(nodes, at), "parentId")) {
        if !seen.insert(at) {
            break;
        }
        at = p;
    }
    at.to_string()
}

/// kernel._bg_placed_tops: a launch's tool use, the segment that made it, the node the planner placed that on, its top.
///
/// `last`: the segment the kernel saw a launch in last, by the call's id. One that has left the tree (a /clear, a branch rewound) stays
/// on its card.
pub fn placed_tops(tree: &Tree, typed: &Store, store: &Value, tids: &[String], last: &Value) -> Result<HashMap<String, String>, String> {
    let mut want: HashSet<&str> = tids.iter().map(String::as_str).filter(|t| !t.is_empty()).collect();
    let nodes = get(store, "nodes");
    let mut out = HashMap::new();
    if want.is_empty() || !truthy(nodes) {
        return Ok(out);
    }
    let Value::Object(placements) = get(store, "placements") else { return Ok(out) };
    let mut by_key: HashMap<String, &Value> = HashMap::new();
    for (k, v) in placements {
        by_key.entry(layer1::seg_key(k).into_owned()).or_insert(v);
    }
    let placed = |id: String| match get_in(placements, &id) {
        Some(v) => text(v),
        None => by_key.get(&*layer1::seg_key(&id)).and_then(|v| text(v)),
    };
    let top = |seg: &str| {
        let node = ["", "#live", "#p", "#d"].iter().find_map(|x| placed(format!("{seg}{x}")).filter(|v| !v.is_empty()))?;
        Some(top_of(store, node)).filter(|top| *get(nodes, top) != Value::Null)
    };
    for turn in tree.turns.iter().flatten().rev() {
        if want.is_empty() {
            break;
        }
        let segs = layer2::segs_seam(turn, Some(typed)).map_err(|e| format!("segments: {}", e.arg))?;
        for seg in &segs {
            let calls: Vec<&str> = seg.atoms.iter().filter(|a| a.kind.as_deref() == Some("assistant")).flat_map(|a| tool_uses(a)).collect();
            for id in calls.into_iter().filter(|id| want.contains(id)).collect::<Vec<_>>() {
                want.remove(id);
                if let Some(top) = top(&seg.id.to_string()) {
                    out.insert(id.to_string(), top);
                }
            }
        }
    }
    for id in want {
        if let Some(top) = text(get(last, id)).and_then(top) {
            out.insert(id.to_string(), top);
        }
    }
    Ok(out)
}

fn tool_uses(a: &romp_views::tree::Atom) -> Vec<&str> {
    let Some(Content::Blocks(blocks)) = a.message.as_ref().and_then(|m| m.as_ref()).and_then(|m| m.content.as_ref()) else { return vec![] };
    blocks.iter().filter_map(|b| match b {
        Block::Obj(o) if matches!(&o.kind, Some(Some(k)) if k == "tool_use") => o.id.as_ref()?.as_deref(),
        _ => None,
    }).collect()
}

fn get_in<'a>(o: &'a [(String, Value)], k: &str) -> Option<&'a Value> {
    o.iter().find(|(n, _)| n == k).map(|(_, v)| v)
}

/// kernel._session_stamped_tops: the tops with a live wait stamp under them that no peer's answer has overtaken.
pub fn stamped_tops(typed: &Store, store: &Value, answered: &Value) -> Result<HashSet<String>, String> {
    let (Value::Int(any), per) = (list(answered).first().unwrap_or(&Value::Null), list(answered).get(1).unwrap_or(&Value::Null)) else {
        return Err("no answer from the peers".into());
    };
    let per: OMap<Num> = serde_json::from_slice(dumps(per).as_bytes()).map_err(|e| e.to_string())?;
    let mut out = HashSet::new();
    for (nid, nd) in typed.nodes.iter().flat_map(|n| n.iter()) {
        let raw = get(get(store, "nodes"), nid);
        if truthy(get(raw, "awaitingWhy")) && !truthy(get(raw, "rolledUp")) && !peer_stamp_superseded(nd, &Answered::Pair(Num::Int(*any), &per)).truthy() {
            out.insert(top_of(store, nid));
        }
    }
    Ok(out)
}

/// kernel._bg_owner_tops
pub fn owner_tops(tasks: &[Value], placed: &HashMap<String, String>) -> Result<Value, String> {
    let mut out: Vec<(String, i64, Vec<Value>)> = Vec::new();
    for t in tasks {
        let Some(top) = text(get(t, "tid")).and_then(|id| placed.get(id)) else { continue };
        let at = match out.iter().position(|o| o.0 == *top) {
            Some(i) => i,
            None => {
                out.push((top.clone(), 0, vec![]));
                out.len() - 1
            }
        };
        out[at].1 = out[at].1.max(int(get(t, "t"))?);
        out[at].2.push(described(t));
    }
    Ok(Value::Object(out.into_iter().map(|(k, since, descs)| {
        (k, Value::Object(vec![("since".into(), Value::Int(since)), ("descs".into(), Value::Array(descs))]))
    }).collect()))
}

pub fn described(t: &Value) -> Value {
    Some(get(t, "desc")).filter(|d| truthy(d)).cloned().unwrap_or_else(|| s("background task"))
}

/// kernel._bg_split: (awaited, services).
pub fn split<'a>(tasks: &'a [Value], placed: &HashMap<String, String>, stamped: &HashSet<String>) -> (Vec<&'a Value>, Vec<&'a Value>) {
    tasks.iter().partition(|t| {
        let top = text(get(t, "tid")).and_then(|id| placed.get(id));
        let agent = text(get(t, "type")).is_some_and(|k| k.contains("agent"));
        !top.is_some_and(|top| !stamped.contains(top)) || agent
    })
}

#[derive(Clone)]
struct Row {
    kind: &'static str,
    id: String,
    label: String,
    since: Option<i64>,
    agent: Option<String>,
    detail: Option<String>,
    stoppable: bool,
    watch: Option<String>,
    waits: Vec<usize>,
}

impl Row {
    fn new(kind: &'static str, id: String, label: &str, since: &Value, agent: Option<String>) -> Result<Row, String> {
        let since = if truthy(since) { Some(int(since)?) } else { None };
        Ok(Row { kind, id, label: strip(label).to_string(), since, agent: agent.filter(|a| !a.is_empty()), detail: None, stoppable: false, watch: None, waits: vec![] })
    }
}

fn json(rows: &[Row], i: usize) -> Value {
    let r = &rows[i];
    let mut o = vec![("kind".to_string(), s(r.kind)), ("id".into(), s(&r.id)), ("label".into(), s(&r.label)), ("since".into(), r.since.map_or(Value::Null, Value::Int))];
    for (k, v) in [("agentId", &r.agent), ("detail", &r.detail)] {
        if let Some(v) = v {
            o.push((k.into(), s(v)));
        }
    }
    if r.stoppable {
        o.push(("stoppable".into(), Value::Bool(true)));
    }
    if let Some(w) = &r.watch {
        o.push(("watchId".into(), s(w)));
    }
    if !r.waits.is_empty() {
        o.push(("waits".into(), Value::Array(r.waits.iter().map(|w| json(rows, *w)).collect())));
    }
    Value::Object(o)
}

/// The subagents directory of a transcript and every directory under it, a parent before its children, by name.
fn tree(root: &Path) -> Vec<PathBuf> {
    let (mut out, mut stack) = (Vec::new(), Vec::new());
    if std::fs::symlink_metadata(root).is_ok_and(|m| m.is_dir()) {
        stack.push(root.to_path_buf());
    }
    while let Some(d) = stack.pop() {
        let mut subs: Vec<PathBuf> = std::fs::read_dir(&d).into_iter().flatten().flatten()
            .filter(|e| e.file_type().is_ok_and(|t| t.is_dir())).map(|e| e.path()).collect();
        subs.sort();
        stack.extend(subs.into_iter().rev());
        out.push(d);
    }
    out
}

pub fn beside(leaf: &Path) -> PathBuf {
    leaf.with_extension("").join("subagents")
}

/// What an answer read of the subagents folder: the folder itself, and the agents whose own files it looked for. The kernel keys the
/// part on both (kernel._feed_sub_record).
#[derive(Default)]
pub struct Looked {
    pub folder: bool,
    pub agents: BTreeSet<String>,
}

thread_local! {
    static LOOKED: RefCell<Looked> = RefCell::default();
}

/// What was read since this was last asked.
pub fn looked() -> Looked {
    LOOKED.take()
}

struct Side {
    agent: String,
    parent: Option<String>,
}

/// kernel._subagent_meta_map: a launch's tool use to its agent, from the sidecars.
fn sidecars(leaf: &Path) -> Vec<(String, Side)> {
    let mut out: Vec<(String, Side)> = Vec::new();
    LOOKED.with_borrow_mut(|l| l.folder = true);
    for d in tree(&beside(leaf)) {
        let mut names: Vec<String> = std::fs::read_dir(&d).into_iter().flatten().flatten().filter_map(|e| e.file_name().into_string().ok()).collect();
        names.sort();
        for n in names {
            let Some(aid) = n.strip_prefix("agent-").and_then(|n| n.strip_suffix(".meta.json")).filter(|a| agent_id(a)) else { continue };
            let Some(m) = std::fs::read(d.join(&n)).ok().and_then(|b| romp_transcript::decode(&b).ok()) else { continue };
            let Some(tid) = text(get(&m, "toolUseId")).filter(|t| !t.is_empty()) else { continue };
            let side = Side { agent: aid.into(), parent: text(get(&m, "parentAgentId")).filter(|p| !p.is_empty()).map(str::to_string) };
            match out.iter_mut().find(|(k, _)| k == tid) {
                Some((_, at)) => *at = side,
                None => out.push((tid.into(), side)),
            }
        }
    }
    out
}

/// What each agent launched itself, from its own transcript, carried as it grows.
#[derive(Default)]
pub struct Launches {
    files: Files,
    held: HashMap<PathBuf, (u64, usize, HashSet<String>)>,
}

impl Launches {
    fn of(&mut self, leaf: &Path, agent: &str) -> HashSet<String> {
        LOOKED.with_borrow_mut(|l| l.agents.insert(agent.into()));
        let Some(p) = agent_file(leaf, agent) else { return HashSet::new() };
        self.files.read(&p);
        let Some(e) = self.files.get(&p) else { return HashSet::new() };
        let h = self.held.entry(p.clone()).or_insert((e.generation(), 0, HashSet::new()));
        if h.0 != e.generation() || h.1 > e.records() {
            *h = (e.generation(), 0, HashSet::new());
        }
        for i in h.1..e.records() {
            let Some(o) = e.record(i) else { continue };
            if text(get(&o, "type")) != Some("assistant") {
                continue;
            }
            for b in list(get(get(&o, "message"), "content")).iter().filter(|b| text(get(b, "type")) == Some("tool_use")) {
                let Some(id) = text(get(b, "id")).filter(|i| !i.is_empty()) else { continue };
                let n = text(get(b, "name"));
                if matches!(n, Some("Agent" | "Task" | "Monitor")) || (n == Some("Bash") && truthy(get(get(b, "input"), "run_in_background"))) {
                    h.2.insert(id.into());
                }
            }
        }
        h.1 = e.records();
        let out = h.2.clone();
        self.files.release(&p, 0);
        out
    }
}

/// kernel._subagent_file: beside this transcript, or beside a sibling's when a /clear moved it.
fn agent_file(leaf: &Path, agent: &str) -> Option<PathBuf> {
    if !agent_id(agent) {
        return None;
    }
    let name = format!("agent-{agent}.jsonl");
    let within = |root: &Path| tree(root).into_iter().map(|d| d.join(&name)).find(|p| p.is_file());
    let own = beside(leaf);
    within(&own).or_else(|| {
        let mut sibs: Vec<PathBuf> = std::fs::read_dir(leaf.parent()?).ok()?.flatten().filter(|e| e.file_type().is_ok_and(|t| t.is_dir())).map(|e| e.path()).collect();
        sibs.sort();
        sibs.into_iter().map(|d| d.join("subagents")).filter(|d| *d != own).find_map(|d| within(&d))
    })
}

fn count(kind: &str, n: usize) -> String {
    let s = if n == 1 { "" } else { "s" };
    match kind {
        "agents" => format!("{n} background agent{s}"),
        "commands" => format!("{n} background command{s}"),
        _ => format!("{n} armed watch{}", if n == 1 { "" } else { "es" }),
    }
}

/// kernel._watch_awaiting's sentence and rows, for the watches this session armed.
fn watches(armed: &[Value], prs: &[Value]) -> Result<(String, Vec<Row>), String> {
    let (mut said, mut rows) = (Vec::new(), Vec::new());
    for w in armed {
        let (note, cmd) = (strip(&word(get(w, "note"))?).to_string(), word(get(w, "cmd"))?);
        let short = if cmd.chars().count() <= 80 { cmd.clone() } else { cmd.chars().take(77).collect::<String>() + "…" };
        said.push(if note.is_empty() { format!("a kernel watch: {short}") } else { note.clone() });
        let id = match get(w, "id") {
            Value::Null => "None".into(),
            v => plain(v),
        };
        let mut r = Row::new("watches", format!("watch:{id}"), if note.is_empty() { &short } else { &note }, get(w, "at"), None)?;
        r.detail = Some(cmd).filter(|c| !c.is_empty());
        r.watch = truthy(get(w, "id")).then_some(id);
        rows.push(r);
    }
    for p in prs {
        let (n, repo) = (plain(get(p, "pr")), plain(get(p, "repo")));
        let (desc, label) = match text(get(p, "sent")).filter(|t| !t.is_empty()) {
            Some(sent) => {
                let how = match sent {
                    "merged" | "closed" => sent,
                    _ => "gh unreadable",
                };
                let d = format!("PR #{n} ({repo}): {how} — mail pending");
                (d.clone(), d)
            }
            None => (format!("PR #{n} ({repo}) to land"), format!("PR #{n} ({repo})")),
        };
        said.push(desc);
        rows.push(Row::new("watches", format!("pr:{repo}#{n}"), &label, get(p, "at"), None)?);
    }
    let why = match said.as_slice() {
        [] => String::new(),
        [one] => format!("waiting on {one}"),
        [one, ..] => format!("waiting on {} armed watches — {one}, …", said.len()),
    };
    Ok((why, rows))
}

/// `"%s" % v` for a text, a number or None.
pub fn plain(v: &Value) -> String {
    match v {
        Value::Str(t) => t.clone(),
        Value::Null => "None".into(),
        v => dumps(v),
    }
}

pub struct Ask<'a> {
    pub leaf: &'a Path,
    pub live: &'a Value,
    pub tasks: &'a [Value],
    pub placed: &'a HashMap<String, String>,
    pub states: &'a [Value],
    pub watches: &'a [Value],
    pub pr_watches: &'a [Value],
}

/// kernel._session_awaiting(sid, path, True)
pub fn awaiting(a: &Ask, launches: &mut Launches) -> Result<Value, String> {
    // every row in one place, so that one may hold others by their number
    let mut rows: Vec<Row> = Vec::new();
    let (mut agents, mut commands): (Vec<usize>, Vec<usize>) = (vec![], vec![]);
    let mut hooked: HashMap<String, usize> = HashMap::new();
    for sub in list(get(a.live, "subagents")).iter().filter(|x| matches!(x, Value::Object(_))) {
        let aid = word(get(sub, "agentId"))?;
        let kind = word(get(sub, "type"))?;
        rows.push(Row::new("agents", aid.clone(), if kind.is_empty() { "agent" } else { &kind }, get(sub, "since"), Some(aid.clone()))?);
        if !aid.is_empty() {
            hooked.insert(aid, rows.len() - 1);
        }
        agents.push(rows.len() - 1);
    }
    let mut owner: HashMap<String, String> = HashMap::new();
    let mut meta: Option<Vec<(String, Side)>> = None;
    for t in a.tasks {
        let tid = word(get(t, "tid"))?;
        let pending = tid.is_empty() || !a.placed.contains_key(&tid);
        let (desc, stoppable) = (word(get(t, "desc"))?, truthy(get(t, "stoppable")));
        let named = Some(word(get(t, "agentId"))?).filter(|x| !x.is_empty());
        if !is_agent(text(get(t, "type")).unwrap_or("")) {
            if pending {
                let mut r = Row::new("commands", tid.clone(), if desc.is_empty() { "background command" } else { &desc }, get(t, "t"), None)?;
                r.stoppable = stoppable;
                rows.push(r);
                commands.push(rows.len() - 1);
                if let Some(o) = named {
                    owner.insert(tid, o);
                }
            }
            continue;
        }
        let aid = named.or_else(|| {
            if tid.is_empty() {
                return None;
            }
            meta.get_or_insert_with(|| sidecars(a.leaf)).iter().find(|(k, _)| *k == tid).map(|(_, m)| m.agent.clone())
        });
        if let Some(i) = aid.as_ref().and_then(|x| hooked.get(x)) {
            let r = &mut rows[*i];
            if !tid.is_empty() {
                r.id = tid;
            }
            if !desc.is_empty() {
                r.label = desc;
            }
            if truthy(get(t, "t")) {
                let at = int(get(t, "t"))?;
                if r.since.is_none_or(|x| x == 0 || at < x) {
                    r.since = Some(at);
                }
            }
            r.stoppable |= stoppable;
            continue;
        }
        if pending {
            let mut r = Row::new("agents", tid, if desc.is_empty() { "background agent" } else { &desc }, get(t, "t"), aid)?;
            r.stoppable = stoppable;
            rows.push(r);
            agents.push(rows.len() - 1);
        }
    }
    nest(&mut rows, &mut agents, &mut commands, &owner, a.leaf, launches);
    let (watch_why, watched) = watches(a.watches, a.pr_watches)?;
    let mut items: Vec<usize> = agents.iter().chain(&commands).copied().collect();
    items.extend(rows.len()..rows.len() + watched.len());
    rows.extend(watched);
    if items.is_empty() {
        return Ok(overlay(a.states));
    }
    let n = items.len();
    let kinds: Vec<&str> = ["agents", "commands", "watches"].into_iter().filter(|k| items.iter().any(|i| rows[*i].kind == *k)).collect();
    let (kind, why) = match kinds.as_slice() {
        ["agents"] => ("agents", format!("{} still working", count("agents", n))),
        ["commands"] => {
            let first = &rows[commands[0]].label;
            let said = |lead: &str, tail: &str| if first.is_empty() { String::new() } else { format!("{lead}{first}{tail}") };
            ("task", if n == 1 { format!("waiting on a background command{}", said(": ", "")) } else { format!("waiting on {}{}", count("commands", n), said(" — ", ", …")) })
        }
        ["watches"] => ("job", watch_why),
        _ => {
            let parts: Vec<String> = kinds.iter().map(|k| count(k, items.iter().filter(|i| rows[**i].kind == *k).count())).collect();
            let (last, head) = parts.split_last().expect("several kinds");
            ("mixed", format!("waiting on {} and {last}", head.join(", ")))
        }
    };
    let since = items.iter().filter_map(|i| rows[*i].since).filter(|t| *t != 0).min();
    let label = |i: &usize| if rows[*i].label.is_empty() { s("background work") } else { s(&rows[*i].label) };
    Ok(Value::Object(vec![
        ("kind".into(), s(kind)),
        ("why".into(), s(&why)),
        ("since".into(), since.map_or(Value::Null, Value::Int)),
        ("count".into(), Value::Int(n as i64)),
        ("items".into(), Value::Array(items.iter().map(|i| json(&rows, *i)).collect())),
        ("tasks".into(), Value::Array(items.iter().map(label).collect())),
    ]))
}

/// The states log's newest word that the session waits, unless it has worked since.
fn overlay(states: &[Value]) -> Value {
    let (mut last, mut worked) = (&Value::Null, false);
    for o in states {
        if matches!(o, Value::Object(f) if f.iter().any(|(k, _)| k == "awaiting")) {
            (last, worked) = (o, false);
        } else if text(get(o, "state")) == Some("working") {
            worked = true;
        }
    }
    if worked || !truthy(get(last, "awaiting")) {
        return Value::Null;
    }
    let known = ["agents", "task", "job", "peer", "timer", "mixed"];
    let or = |v: &Value, d: Value| if truthy(v) { v.clone() } else { d };
    let count = match get(last, "count") {
        Value::Int(n) if *n > 0 => Value::Int(*n),
        Value::Bool(true) => Value::Bool(true),
        _ => Value::Null,
    };
    Value::Object(vec![
        ("kind".into(), text(get(last, "kind")).filter(|k| known.contains(k)).map_or(Value::Null, s)),
        ("since".into(), or(get(last, "t"), Value::Null)),
        ("count".into(), count),
        ("why".into(), or(get(last, "why"), s("waiting on dispatched work"))),
        ("items".into(), Value::Array(vec![])),
    ])
}

/// kernel._awaiting_nest: what a live agent launched itself goes under that agent's row.
fn nest(rows: &mut [Row], agents: &mut Vec<usize>, commands: &mut Vec<usize>, owner: &HashMap<String, String>, leaf: &Path, launches: &mut Launches) {
    let mut by_agent: Vec<(String, usize)> = Vec::new();
    for i in agents.iter() {
        if let Some(a) = &rows[*i].agent
            && !by_agent.iter().any(|(k, _)| k == a)
        {
            by_agent.push((a.clone(), *i));
        }
    }
    if by_agent.is_empty() {
        return;
    }
    let live = |a: &str| by_agent.iter().any(|(k, _)| k == a);
    let mut sets: HashMap<String, HashSet<String>> = HashMap::new();
    let mut launcher = |id: &str, but: Option<&str>| -> Option<String> {
        if id.is_empty() {
            return None;
        }
        let mut hits = Vec::new();
        for (a, _) in by_agent.iter().filter(|(a, _)| Some(a.as_str()) != but) {
            if sets.entry(a.clone()).or_insert_with(|| launches.of(leaf, a)).contains(id) {
                hits.push(a.clone());
            }
        }
        if hits.len() == 1 { hits.pop() } else { None }
    };
    let mut owned: BTreeMap<usize, String> = BTreeMap::new();
    for i in commands.iter() {
        let id = &rows[*i].id;
        if let Some(o) = owner.get(id).cloned().or_else(|| launcher(id, None)).filter(|o| live(o)) {
            owned.insert(*i, o);
        }
    }
    if by_agent.len() > 1 {
        let side: HashMap<String, (String, Option<String>)> = sidecars(leaf).into_iter().map(|(tid, m)| (m.agent, (tid, m.parent))).collect();
        let mut above: Vec<(String, String)> = Vec::new();
        for (a, i) in &by_agent {
            let m = side.get(a);
            let up = m.and_then(|m| m.1.clone()).or_else(|| {
                let id = &rows[*i].id;
                let id = if !id.is_empty() && id != a { id.clone() } else { m.map(|m| m.0.clone()).unwrap_or_default() };
                launcher(&id, Some(a))
            });
            if let Some(o) = up.filter(|o| o != a && live(o)) {
                above.push((a.clone(), o));
            }
        }
        for a in above.iter().map(|x| x.0.clone()).collect::<Vec<_>>() {
            let (mut seen, mut at) = (HashSet::new(), a);
            while let Some((_, up)) = above.iter().find(|(k, _)| *k == at) {
                if !seen.insert(at.clone()) {
                    break;
                }
                at = up.clone();
            }
            if seen.contains(&at) {
                above.retain(|(k, _)| !seen.contains(k)); // a loop of owners is malformed: left flat
            }
        }
        for (a, o) in above {
            owned.insert(by_agent.iter().find(|(k, _)| *k == a).expect("live").1, o);
        }
    }
    for i in agents.iter().chain(commands.iter()) {
        if let Some(o) = owned.get(i) {
            let at = by_agent.iter().find(|(k, _)| k == o).expect("live").1;
            rows[at].waits.push(*i);
        }
    }
    agents.retain(|i| !owned.contains_key(i));
    commands.retain(|i| !owned.contains_key(i));
}

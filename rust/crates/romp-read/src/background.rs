//! Background work: which launches of the transcript are still out (event_model.py _bg_step), a session's live tasks
//! (kernel.py _bg_live_norm), and the tops the session itself started, set under the ask they belong to (_heal_session_tops).
use crate::waits::squeezed;
use crate::{get, int, list, s, text, truthy};
use romp_events::pytime::parse_z;
use romp_json::Value;
use romp_transcript::Entry;
use romp_views::pystr::strip;
use std::collections::{HashMap, HashSet};
use std::path::Path;

#[derive(Clone, Default)]
struct Task {
    running: bool,
    monitor: bool,
    t: Option<i64>,
    summary: String,
    launch: String,
    kind: String,
    agent: String,
    deadline: Option<f64>,
}

#[derive(Default)]
struct Dispatch {
    desc: String,
    launch: String,
    kind: &'static str,
}

/// The pairing of launches and returns, taken record by record; `all` keeps the returned ones too.
struct Pairing {
    all: bool,
    tasks: HashMap<String, Task>,
    order: Vec<String>,
    dispatch: HashMap<String, Dispatch>,
    done: HashSet<String>,
}

struct Note {
    status: String,
    has_status: bool,
    summary: String,
    tid: String,
}

fn note(t: &str) -> Option<Note> {
    if !t.contains("<task-notification>") {
        return None;
    }
    let field = |tag: &str| {
        let open = format!("<{tag}>");
        t.find(&open).map(|a| &t[a + open.len()..]).and_then(|r| r.find(&format!("</{tag}>")).map(|b| strip(&r[..b]).to_string())).unwrap_or_default()
    };
    let st = field("status");
    let has_status = !st.is_empty();
    Some(Note { status: if has_status { st.to_lowercase() } else { "completed".into() }, has_status, summary: field("summary"), tid: field("tool-use-id") })
}

/// `str(v or "")`, for what is a text.
pub fn word(v: &Value) -> Result<String, String> {
    match v {
        Value::Str(t) => Ok(t.clone()),
        v if !truthy(v) => Ok(String::new()),
        _ => Err("a launch's words that are no text".into()),
    }
}

fn first(it: &[&Value]) -> Result<String, String> {
    it.iter().find(|v| truthy(v)).map_or(Ok(String::new()), |v| word(v))
}

fn cut(t: &str, n: usize) -> String {
    t.chars().take(n).collect()
}

/// The meta object of a workflow's script, up to its closing brace.
fn meta(script: &str) -> String {
    let src: Vec<char> = script.chars().take(8000).collect();
    let is = |at: &mut usize, w: &str| {
        let ok = w.chars().enumerate().all(|(i, c)| src.get(*at + i) == Some(&c));
        if ok {
            *at += w.chars().count();
        }
        ok
    };
    let space = |at: &mut usize| {
        let from = *at;
        while src.get(*at).is_some_and(|c| romp_views::pystr::is_space(*c)) {
            *at += 1;
        }
        *at > from
    };
    let open = (0..src.len()).find_map(|i| {
        let mut at = i;
        let ok = is(&mut at, "export") && space(&mut at) && is(&mut at, "const") && space(&mut at) && is(&mut at, "meta");
        space(&mut at);
        let ok = ok && is(&mut at, "=");
        space(&mut at);
        (ok && is(&mut at, "{")).then_some(at)
    });
    let Some(from) = open else { return String::new() };
    let (mut depth, mut i) = (1, from);
    while i < src.len() && depth > 0 {
        match src[i] {
            '{' => depth += 1,
            '}' => depth -= 1,
            _ => {}
        }
        i += 1;
    }
    src[from..if depth == 0 { i - 1 } else { src.len() }].iter().collect()
}

/// `\b(description|name)\s*:\s*(['"])(.*?)\2` over the meta text, the last of each name standing.
fn meta_words(lit: &str) -> HashMap<&'static str, String> {
    let c: Vec<char> = lit.chars().collect();
    let wordy = |ch: char| ch.is_alphanumeric() || ch == '_';
    let mut out = HashMap::new();
    let mut i = 0;
    'next: while i < c.len() {
        if i == 0 || !wordy(c[i - 1]) {
            for name in ["description", "name"] {
                let n = name.len();
                if c[i..].len() >= n && c[i..i + n].iter().copied().eq(name.chars()) {
                    let mut at = i + n;
                    let skip = |at: &mut usize| while c.get(*at).is_some_and(|x| romp_views::pystr::is_space(*x)) { *at += 1 };
                    skip(&mut at);
                    if c.get(at) != Some(&':') {
                        continue;
                    }
                    at += 1;
                    skip(&mut at);
                    if let Some(q @ ('\'' | '"')) = c.get(at).copied()
                        && let Some(end) = c[at + 1..].iter().position(|x| *x == q)
                    {
                        out.insert(name, c[at + 1..at + 1 + end].iter().collect());
                        i = at + end + 2;
                        continue 'next;
                    }
                }
            }
        }
        i += 1;
    }
    out
}

fn launch_desc(name: Option<&str>, inp: &Value) -> Result<String, String> {
    let mut d = strip(&word(get(inp, "description"))?).to_string();
    if d.is_empty() && name == Some("Workflow") {
        let words = meta_words(&meta(&word(get(inp, "script"))?));
        d = strip(["description", "name"].iter().filter_map(|k| words.get(k)).find(|w| !w.is_empty()).map_or("", |w| w)).to_string();
        let path = word(get(inp, "scriptPath"))?;
        if d.is_empty() && !path.is_empty() {
            let base = path.rsplit('/').next().unwrap_or("");
            // os.path.splitext: the last dot, unless only dots stand before it
            let stem = base.rfind('.').filter(|n| base[..*n].chars().any(|c| c != '.')).map_or(base, |n| &base[..n]);
            d = stem.to_string();
        }
    }
    Ok(cut(&squeezed(&d), 200))
}

fn result_text(c: &Value) -> Result<String, String> {
    Ok(match c {
        Value::Str(t) => t.clone(),
        Value::Array(a) => {
            let mut parts = Vec::new();
            for b in a.iter().filter(|b| text(get(b, "type")) == Some("text")) {
                parts.push(word(get(b, "text"))?);
            }
            parts.join("\n")
        }
        _ => String::new(),
    })
}

impl Pairing {
    fn new(all: bool) -> Pairing {
        Pairing { all, tasks: HashMap::new(), order: Vec::new(), dispatch: HashMap::new(), done: HashSet::new() }
    }

    fn known(&self, tid: &str) -> bool {
        self.tasks.contains_key(tid) || self.done.contains(tid)
    }

    fn settle(&mut self, tid: &str) {
        if !self.all && self.tasks.get(tid).is_none_or(|t| !t.running) {
            self.done.insert(tid.to_string());
            self.tasks.remove(tid);
            self.order.retain(|x| x != tid);
        }
    }

    fn returned(&mut self, tid: &str, n: &Note) {
        let Some(t) = self.tasks.get_mut(tid) else { return };
        if t.monitor && !n.has_status {
            return; // an event of a watch still on
        }
        t.running = n.status == "running";
        if !n.summary.is_empty() {
            t.summary = n.summary.clone();
        }
        self.settle(tid);
    }

    fn step(&mut self, o: &Value) -> Result<(), String> {
        let c = get(get(o, "message"), "content");
        let when = || match get(o, "timestamp") {
            Value::Str(t) => parse_z(t).map_err(|e| e.0.to_string()),
            _ => Ok(None),
        };
        match (text(get(o, "type")), c) {
            (Some("assistant"), Value::Array(blocks)) => {
                for b in blocks.iter().filter(|b| text(get(b, "type")) == Some("tool_use")) {
                    let (inp, name) = (get(b, "input"), text(get(b, "name")));
                    let id = text(get(b, "id")).unwrap_or("");
                    if matches!(name, Some("Agent" | "Task" | "Workflow")) && !id.is_empty() && !self.known(id) {
                        let kind = if name == Some("Workflow") { "local_workflow" } else { "local_agent" };
                        self.dispatch.insert(id.into(), Dispatch { desc: strip(&word(get(inp, "description"))?).into(), launch: launch_desc(name, inp)?, kind });
                    }
                    let monitor = name == Some("Monitor");
                    if (monitor && truthy(get(inp, "persistent"))) || !(monitor || truthy(get(inp, "run_in_background"))) || id.is_empty() || self.known(id) {
                        continue;
                    }
                    let t = when()?;
                    let mut task = Task { running: true, monitor, t, launch: launch_desc(name, inp)?, ..Task::default() };
                    task.summary = first(&[get(inp, "description"), get(b, "name")])?;
                    if task.summary.is_empty() {
                        task.summary = "Background task".into();
                    }
                    if let Some(d) = self.dispatch.remove(id) {
                        task.kind = d.kind.into();
                    }
                    if monitor && let Some(t) = t.filter(|t| *t != 0) {
                        let ms = match get(inp, "timeout_ms") {
                            Value::Int(i) => *i as f64,
                            Value::Float(f) => *f,
                            Value::Bool(b) => *b as i64 as f64,
                            _ => 300_000.0,
                        };
                        task.deadline = Some(t as f64 + ms.max(1000.0).min(1_800_000.0) / 1000.0);
                    }
                    self.tasks.insert(id.into(), task);
                    self.order.push(id.into());
                }
            }
            (Some("user"), Value::Array(blocks)) => {
                let r = get(o, "toolUseResult");
                let ack = truthy(get(r, "isAsync")) || text(get(r, "status")) == Some("async_launched");
                for b in blocks.iter().filter(|b| text(get(b, "type")) == Some("tool_result")) {
                    let tid = text(get(b, "tool_use_id")).unwrap_or("");
                    if !ack {
                        self.dispatch.remove(tid);
                    }
                    let failed = truthy(get(b, "is_error"));
                    let agent = || match get(r, "agentId") {
                        v if !truthy(v) => Ok(String::new()),
                        v => word(v),
                    };
                    if ack && !tid.is_empty() && !self.known(tid) {
                        let d = self.dispatch.remove(tid).unwrap_or_default();
                        let flow = word(get(r, "workflowName"))?;
                        let flow = if flow.is_empty() { flow } else { format!("workflow {flow}") };
                        let or = |a: String, b: &str| if a.is_empty() { b.to_string() } else { a };
                        let desc = strip(&word(get(r, "description"))?).to_string();
                        self.tasks.insert(tid.into(), Task {
                            running: true,
                            t: when()?,
                            summary: or(or(or(first(&[get(r, "description"), get(r, "summary")])?, &d.desc), &flow), "Background agent"),
                            launch: or(or(d.launch, &desc), &flow),
                            kind: or(word(get(r, "taskType"))?, d.kind),
                            agent: agent()?,
                            ..Task::default()
                        });
                        self.order.push(tid.into());
                        continue;
                    }
                    let out = self.tasks.get(tid).is_some_and(|t| t.running);
                    if ack && !failed && out {
                        let (desc, kind, agent) = (word(get(r, "description"))?, word(get(r, "taskType"))?, agent()?);
                        let t = self.tasks.get_mut(tid).expect("out");
                        if t.launch.is_empty() {
                            t.launch = cut(strip(&desc), 200);
                        }
                        if !kind.is_empty() {
                            t.kind = kind;
                        }
                        if t.agent.is_empty() {
                            t.agent = agent;
                        }
                        continue;
                    }
                    if !self.tasks.contains_key(tid) {
                        continue;
                    }
                    if let Some(n) = note(&result_text(get(b, "content"))?) {
                        self.returned(tid, &n);
                    } else if failed && out {
                        self.tasks.get_mut(tid).expect("out").running = false;
                        self.settle(tid);
                    }
                }
            }
            (Some("user"), Value::Str(t)) => self.noted(t),
            (Some("queue-operation"), _) if text(get(o, "operation")) == Some("enqueue") => self.noted(text(get(o, "content")).unwrap_or("")),
            _ => {}
        }
        Ok(())
    }

    fn noted(&mut self, t: &str) {
        if let Some(n) = note(t).filter(|n| !n.tid.is_empty()) {
            let tid = n.tid.clone();
            self.returned(&tid, &n);
        }
    }
}

/// A transcript's pairings, both views, carried from one answer to the next.
#[derive(Default)]
pub struct Tasks {
    views: [Option<(u64, usize, Pairing)>; 2],
}

fn has(h: &[u8], n: &[u8]) -> bool {
    h.windows(n.len()).any(|w| w == n)
}

impl Tasks {
    fn view(&mut self, e: &Entry, all: bool) -> Result<&Pairing, String> {
        let v = &mut self.views[all as usize];
        let held = v.as_ref().is_some_and(|(g, n, _)| *g == e.generation() && *n <= e.records());
        let (_, from, mut p) = if held { v.take().expect("held") } else { (0, 0, Pairing::new(all)) };
        for i in from..e.records() {
            let l = e.line(i);
            let raw = l.raw();
            // what no launch and no return is written in is not decoded
            if has(raw, b"tool_use") || has(raw, b"task-notification") {
                if let Ok(o) = l.decode() {
                    p.step(&o)?;
                }
            }
        }
        Ok(&v.insert((e.generation(), e.records(), p)).2)
    }
}

/// The shape of an agent's own id. (`$` in Python also matches before a last newline; an id has none.)
pub fn agent_id(id: &str) -> bool {
    id.len() == 17 && id.starts_with('a') && id[1..].bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

pub fn is_agent(kind: &str) -> bool {
    kind.contains("agent") || kind == "local_workflow"
}

fn label(desc: &str, kind: &str) -> Value {
    let d = strip(desc);
    s(if is_agent(kind) { d.strip_prefix("Running ").map_or(d, strip) } else { d })
}

fn float(v: &Value) -> Option<f64> {
    match v {
        Value::Int(i) => Some(*i as f64),
        Value::Float(f) => Some(*f),
        _ => None,
    }
}

fn json(p: &Path) -> Value {
    std::fs::read(p).ok().and_then(|b| romp_transcript::decode(&b).ok()).unwrap_or(Value::Null)
}

/// kernel._bg_live_norm: the tasks the live backend lists, or, for a live CLI it has no list for yet, the transcript's.
pub fn live(sid: &str, row: &Value, state: &Path, e: Option<&Entry>, tasks: &mut Tasks) -> Result<Value, String> {
    let now = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).map_or(0.0, |d| d.as_secs_f64()); // a deadline is the clock's
    let Value::Object(fields) = row else { return Ok(Value::Array(vec![])) };
    let reg = json(&state.join("sdk").join(format!("{sid}.json")));
    let mut out = Vec::new();
    let row = |tid: Value, desc: Value, t: i64, kind: &str| {
        vec![("tid".to_string(), tid), ("desc".into(), desc), ("t".into(), Value::Int(t)), ("type".into(), s(kind))]
    };
    if let Some((_, listed)) = fields.iter().find(|(k, _)| k == "bgTasks") {
        let ledger: HashMap<&str, &Value> = list(get(&reg, "bgLedger")).iter().filter_map(|e| Some((text(get(e, "toolUseId")).filter(|t| !t.is_empty())?, e))).collect();
        for t in list(listed).iter().filter(|t| matches!(t, Value::Object(_))) {
            let kind = word(get(t, "type"))?;
            let mut r = row(get(t, "toolUseId").clone(), label(&word(get(t, "desc"))?, &kind), int(get(t, "since"))?, &kind);
            r.push(("stoppable".into(), Value::Bool(true)));
            let known = text(get(t, "toolUseId")).and_then(|id| ledger.get(id));
            if let Some(d) = known.map(|k| get(k, "deadlineEpoch")).filter(|d| truthy(d)) {
                let d = float(d).ok_or("a deadline that is no number")?;
                if now > d + 5.0 {
                    continue;
                }
                r.push(("deadline".into(), Value::Float(d)));
                r.push(("deadlineSrc".into(), s("hook")));
            }
            let id = word(get(t, "taskId"))?;
            if is_agent(&kind) && agent_id(&id) {
                r.push(("agentId".into(), s(&id)));
            } else if let Some(a) = known.map(|k| get(k, "agentId")).filter(|a| truthy(a)) {
                r.push(("agentId".into(), a.clone()));
            }
            out.push(Value::Object(r));
        }
        return Ok(Value::Array(out));
    }
    let Some(e) = e else { return Ok(Value::Array(vec![])) };
    // a launch from before this CLI, or before the session's recorded death, died with it
    let gone = json(&state.join("gone").join(format!("{sid}.json")));
    let epoch = float(get(&reg, "spawnedAt")).unwrap_or(0.0).max(float(get(&gone, "t")).unwrap_or(0.0));
    let p = tasks.view(e, false)?;
    for id in p.order.iter().rev().filter(|id| p.tasks[*id].running).take(60) {
        let t = &p.tasks[id];
        let at = t.t.unwrap_or(0);
        if (epoch != 0.0 && at != 0 && (at as f64) < epoch) || t.deadline.is_some_and(|d| now > d + 120.0) {
            continue;
        }
        let mut r = row(s(id), label(&t.summary, &t.kind), at, &t.kind);
        if !t.agent.is_empty() {
            r.push(("agentId".into(), s(&t.agent)));
        }
        out.push(Value::Object(r));
    }
    Ok(Value::Array(out))
}

const COMMON: [&str; 18] = ["the", "and", "for", "with", "over", "into", "from", "that", "this", "each", "then", "them", "they", "their", "your", "onto",
                            "about", ""];

fn tokens(t: &str) -> HashSet<String> {
    t.to_lowercase().split(|c: char| !matches!(c, 'a'..='z' | '0'..='9')).filter(|w| w.len() > 3 && !COMMON.contains(w)).map(str::to_string).collect()
}

/// judge._asks_user: a block under this node that romp did not file itself.
fn asks_user(nodes: &[(String, Value)], nid: &str) -> bool {
    let at: HashMap<&str, &Value> = nodes.iter().map(|(k, v)| (k.as_str(), v)).collect();
    let mut kids: HashMap<&str, Vec<&str>> = HashMap::new();
    for (k, v) in nodes {
        if let Some(p) = text(get(v, "parentId")).filter(|p| at.contains_key(p)) {
            kids.entry(p).or_default().push(k);
        }
    }
    let mut todo = vec![nid];
    let mut i = 0;
    while i < todo.len() && i < 100_000 {
        if let Some(n) = at.get(todo[i]).filter(|n| truthy(get(n, "blocked")) && !truthy(get(n, "cleared"))) {
            let src = list(get(n, "log")).iter().rev().find(|e| text(get(e, "kind")) == Some("block")).and_then(|e| text(get(e, "src")));
            if !matches!(src, Some("nudge" | "interrupt" | "romp")) {
                return true;
            }
        }
        todo.extend(kids.get(todo[i]).into_iter().flatten());
        i += 1;
    }
    false
}

/// kernel._heal_session_tops over the store.
pub fn session_tops(store: &Value, e: Option<&Entry>, tasks: &mut Tasks) -> Result<Value, String> {
    let Value::Object(nodes) = get(store, "nodes") else { return Ok(Value::Object(vec![])) };
    let status = get(store, "status");
    let peer = |n: &Value| truthy(get(get(n, "origin"), "peer"));
    let object = |v: &Value| matches!(v, Value::Object(_));
    let top = |n: &Value| *get(n, "parentId") == Value::Null && !truthy(get(n, "born"));
    let machine = |n: &Value| text(get(n, "askAnchor")) == Some("machine");
    let time = |n: &Value| float(get(n, "t")).unwrap_or(0.0);
    let by_time = |a: &&(String, Value), b: &&(String, Value)| time(&a.1).total_cmp(&time(&b.1)).then_with(|| a.0.cmp(&b.0));
    let mut found: Vec<&(String, Value)> = nodes.iter()
        .filter(|(_, n)| top(n) && !truthy(get(n, "cleared")) && !object(get(n, "handoff")) && !peer(n) && machine(n)).collect();
    if found.is_empty() {
        return Ok(Value::Object(vec![]));
    }
    found.sort_by(by_time);
    let launches: Vec<(HashSet<String>, String, bool)> = match e {
        None => vec![],
        Some(e) => {
            let p = tasks.view(e, true)?;
            p.order.iter().map(|id| &p.tasks[id]).filter(|t| is_agent(&t.kind)).filter_map(|t| {
                let words = if t.launch.is_empty() { &t.summary } else { &t.launch };
                (!words.is_empty()).then(|| (tokens(words), words.clone(), t.kind == "local_workflow"))
            }).collect()
        }
    };
    let mut hosts: Vec<&(String, Value)> = nodes.iter()
        .filter(|(_, n)| top(n) && !object(get(n, "handoff")) && !machine(n) && (truthy(get(n, "promptUuid")) || (peer(n) && object(get(n, "userAsk"))))).collect();
    hosts.sort_by(by_time);
    let mut out = Vec::new();
    for (nid, n) in found {
        let words = tokens(&word(get(n, "text"))?);
        let (mut best, mut hit) = (0.0, None);
        for l in &launches {
            let shared = words.intersection(&l.0).count();
            let share = if shared >= 2 { shared as f64 / words.len().min(l.0.len()) as f64 } else { 0.0 };
            if share > 0.5 && share > best {
                (best, hit) = (share, Some(l));
            }
        }
        let record = get(n, "askAnchorRecord");
        let skill = if text(get(record, "kind")) == Some("skill-load") {
            Some(Some(word(get(record, "skill"))?).filter(|k| !k.is_empty()).unwrap_or("skill".into()))
        } else {
            None
        };
        let via = match hit {
            Some(l) => if l.2 { "workflow" } else { "agent" },
            None => "work",
        };
        let why = match (hit, &skill) {
            (Some(l), _) => format!("matched a background {via} the session started ({})", cut(&squeezed(&l.1), 120)),
            (None, Some(k)) => format!("rooted in the {k} skill the harness loaded for the session, not in a request"),
            _ => "rooted in the session's own record (a peer's line, a report, its own turn), not in a request".into(),
        };
        let mut born = vec![("kind".to_string(), s("session")), ("via".into(), s(via)), ("why".into(), s(&why)), ("healed".into(), Value::Bool(true))];
        let nest = if skill.is_some() {
            !asks_user(nodes, nid) && !truthy(get(n, "followupAt"))
        } else {
            !(truthy(get(n, "blocked")) || text(get(status, nid)) == Some("blocked") || truthy(get(n, "clearWrap")))
        };
        let mut host = None;
        if nest {
            let open: Vec<_> = hosts.iter().filter(|h| time(&h.1) <= time(n) && h.0 != *nid).collect();
            host = open.last().copied();
            if let Some(l) = hit && open.len() > 1 {
                let mut most: Option<((usize, f64), &&(String, Value))> = None;
                for h in open {
                    let key = (tokens(&word(get(&h.1, "text"))?).intersection(&l.0).count(), time(&h.1));
                    if most.as_ref().is_none_or(|(k, _)| key.0 > k.0 || (key.0 == k.0 && key.1 > k.1)) {
                        most = Some((key, h));
                    }
                }
                host = most.map(|(_, h)| h);
            }
        }
        if let Some(h) = host {
            born.push(("parentText".into(), s(&cut(&word(get(&h.1, "text"))?, 120))));
        } else if nest && skill.is_some() {
            born.push(("hidden".into(), Value::Bool(true)));
        }
        out.push((nid.clone(), Value::Array(vec![host.map_or(Value::Null, |h| s(&h.0)), Value::Object(born)])));
    }
    Ok(Value::Object(out))
}

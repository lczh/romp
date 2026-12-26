//! One timeline lane's segment part (kernel._lane_segments): the wire bars, where each segment's work ended, the compactions and the
//! judges' marks, over the turns the feed's part is made of. What Python keeps between builds (the closed turns' bars, the captions'
//! index) is no part of the answer and is not kept here.
use crate::{get, list, num, obj, s, text, truthy};
use romp_json::Value;
use romp_views::layer3::{py_max, seg_anchors};
use romp_views::pystr::{is_space, strip};
use romp_views::record::Num;
use romp_views::snapshot::Store;
use romp_views::tree::{Atom, Author, Content, Turn};
use romp_views::{layer1, layer2, pyre};
use std::cmp::Ordering;
use std::collections::HashMap;
use std::path::Path;
use std::rc::Rc;

pub struct Ask<'a> {
    pub sid: &'a str,
    pub turns: &'a [Turn],
    /// The goal store and the captions, as read.
    pub store: &'a Value,
    pub typed: &'a Store,
    pub captions: &'a Value,
    pub live: bool,
    /// Where a fork begins: what is not after it is its parent's.
    pub branch: Option<Num>,
    /// The host's sleeps.
    pub naps: &'a [(Num, Num)],
    pub state: &'a Path,
}

/// A lane as a page keeps it: a tenth of what it is as decoded.
pub struct Made {
    pub last_t: Value,
    pub compactions: Value,
    pub lane: Rc<crate::frame::Lane>,
}

impl Made {
    /// Of `[bars, ends, last_t, compactions, captions, others, prompts]`.
    pub fn of(all: &Value) -> Result<Made, String> {
        let [bars, _ends, last_t, compactions, captions, others, prompts] = list(all) else { return Err("a lane of another shape".into()) };
        Ok(Made { last_t: last_t.clone(), compactions: compactions.clone(), lane: Rc::new(crate::frame::Lane::of(bars, prompts)?.marked(captions, others)?) })
    }
}

fn n(v: Num) -> Value {
    match v {
        Num::Int(i) => Value::Int(i),
        Num::Float(f) => Value::Float(f),
    }
}

fn le(a: Num, b: Num) -> bool {
    a.py_cmp(b) != Ordering::Greater
}

fn py_min(a: Num, b: Num) -> Num {
    if b.py_lt(a) { b } else { a }
}

/// `v or w`.
fn or<'v>(v: &'v Value, w: &'v Value) -> &'v Value {
    if truthy(v) { v } else { w }
}

/// The captions, by id and by jd._seg_key, each key's in the rows' order.
struct Captions<'a> {
    rows: &'a [(String, Value)],
    by_id: HashMap<&'a str, usize>,
    by_key: HashMap<String, Vec<usize>>,
}

const NONE: Value = Value::Null;

impl<'a> Captions<'a> {
    fn of(v: &'a Value) -> Captions<'a> {
        let rows: &[_] = if let Value::Object(o) = v { o } else { &[] };
        let mut by_key: HashMap<String, Vec<usize>> = HashMap::new();
        for (i, (k, _)) in rows.iter().enumerate() {
            by_key.entry(layer1::kernel_seg_key(k).into_owned()).or_default().push(i);
        }
        Captions { rows, by_id: rows.iter().enumerate().map(|(i, (k, _))| (k.as_str(), i)).collect(), by_key }
    }

    fn near(&self, id: &str) -> &[usize] {
        self.by_key.get(&*layer1::kernel_seg_key(id)).map_or(&[], Vec::as_slice)
    }

    /// kernel._seg_work_caption: the row of this id, else the nearest in time of its key.
    fn work(&self, id: &str) -> Result<&'a Value, String> {
        if let Some(i) = self.by_id.get(id) {
            return Ok(get(&self.rows[*i].1, "caption"));
        }
        let parts: Vec<&str> = id.split(':').collect();
        let Some(at) = (parts.len() >= 3).then(|| parts[parts.len() - 2].parse::<i64>().ok()).flatten() else { return Ok(&NONE) };
        let mut best: Option<(Num, &Value)> = None;
        for i in self.near(id) {
            let row = &self.rows[*i].1;
            if text(get(row, "grain")) != Some("segment") {
                continue;
            }
            let gap = match or(get(row, "t"), &Value::Int(0)) {
                Value::Int(t) => Num::Int((t - at).abs()),
                Value::Float(t) => Num::Float((t - at as f64).abs()),
                _ => return Err("a caption's time is no number".into()),
            };
            if best.is_none_or(|(d, _)| gap.py_lt(d)) {
                best = Some((gap, row));
            }
        }
        Ok(best.map_or(&NONE, |(_, r)| get(r, "caption")))
    }

    /// kernel._seg_caption: the ask's own row.
    fn ask(&self, id: &str) -> &'a Value {
        let id = format!("{id}#p");
        let hit = self.by_id.get(id.as_str()).or_else(|| self.near(&id).iter().find(|i| self.rows[**i].0.ends_with("#p")));
        hit.map_or(&NONE, |i| get(&self.rows[*i].1, "caption"))
    }
}

/// kernel._awake_spans: the segment without the host's sleeps, and of the pieces only those something happened in.
fn awake(start: Num, end: Num, acts: &[Num], naps: &[(Num, Num)]) -> Vec<(Num, Num)> {
    if le(end, start) {
        return vec![(start, end)];
    }
    let mut cut: Vec<(Num, Num)> = naps.iter().filter(|(a, b)| a.py_lt(end) && start.py_lt(*b)).map(|(a, b)| (py_max(start, *a), py_min(end, *b))).collect();
    cut.sort_by(|a, b| a.0.py_cmp(b.0).then_with(|| a.1.py_cmp(b.1)));
    let (mut spans, mut cur) = (Vec::new(), start);
    for (a, b) in cut {
        if cur.py_lt(a) {
            spans.push((cur, a));
        }
        cur = py_max(cur, b);
    }
    if cur.py_lt(end) {
        spans.push((cur, end));
    }
    if spans.is_empty() {
        return vec![(start, end)];
    }
    if !acts.is_empty() {
        let first = spans[0];
        spans.retain(|(a, b)| acts.iter().any(|t| le(*a, *t) && le(*t, *b)));
        if spans.is_empty() {
            spans.push(first);
        }
    }
    spans
}

/// kernel._seg_prompt: the text that opened the segment.
fn prompt(seg: &layer2::Segment) -> String {
    let opened = seg.trigger.filter(|t| !t.is_empty()).and_then(|t| seg.atoms.iter().find(|a| a.uuid() == Some(t)));
    let Some(a) = opened.or_else(|| seg.atoms.iter().find(|a| a.kind() == "user")) else { return String::new() };
    match a.message().and_then(|m| m.content.as_ref()) {
        Some(Content::Blocks(b)) => {
            let texts: Vec<&str> = b.iter().filter_map(|b| b.obj()).filter(|b| b.is("text")).map(|b| b.text_or_empty()).collect();
            strip(&texts.join(" ")).to_string()
        }
        Some(Content::Text(t)) => t.clone(),
        None => String::new(),
    }
}

/// `<!--\s*romp-[\s\S]*?-->`, all of them taken out.
fn unmarked(t: &str) -> String {
    let (mut out, mut rest) = (String::with_capacity(t.len()), t);
    while let Some(at) = rest.find("<!--") {
        let inside = rest[at + 4..].trim_start_matches(is_space);
        let end = inside.strip_prefix("romp-").and_then(|r| r.find("-->").map(|e| &r[e + 3..]));
        match end {
            Some(after) => {
                out.push_str(&rest[..at]);
                rest = after;
            }
            None => {
                out.push_str(&rest[..at + 4]);
                rest = &rest[at + 4..];
            }
        }
    }
    out + rest
}

/// `t.lower()` by Python's tables, not this toolchain's; None where a sigma's place in its word would decide.
fn lower(t: &str) -> Option<String> {
    (!t.contains('Σ')).then(|| t.chars().flat_map(|c| if c == 'İ' { vec!['i', '\u{307}'] } else { vec![pyre::lower(c)] }).collect())
}

/// kernel._wire_prompt, over kernel._collapse_repeat.
fn wire(t: &str) -> Result<String, String> {
    const MOST: usize = 400;
    let mut t = unmarked(t);
    let label = t.trim_start_matches(is_space);
    if label.get(..6).is_some_and(|l| l.eq_ignore_ascii_case("[romp]")) {
        t = label[6..].trim_start_matches(is_space).to_string();
    }
    let toks: Vec<&str> = t.split(is_space).filter(|x| !x.is_empty()).collect();
    if toks.len() > 1 {
        let first = lower(toks[0]);
        let mut same = true;
        for x in &toks[1..] {
            if x == &toks[0] {
                continue;
            }
            let (Some(a), Some(b)) = (&first, lower(x)) else { return Err("a repeated word with a capital sigma".into()) };
            if *a != b {
                same = false;
                break;
            }
        }
        if same {
            t = format!("{} ×{}", toks[0], toks.len());
        }
    }
    let first = t.split('\n').map(strip).find(|l| !l.is_empty()).unwrap_or("");
    Ok(match first.char_indices().nth(MOST) {
        Some((at, _)) => format!("{}…", first[..at].trim_end_matches(is_space)),
        None => first.to_string(),
    })
}

/// kernel._derive_judging_marks, less the captioner's: (the time the horizon asks about, the mark).
fn marks(a: &Ask, ended: &[(Num, Num)]) -> Result<Vec<Value>, String> {
    let done = |t: &Value| num(t).and_then(|t| ended.iter().find(|(at, _)| at.py_cmp(t) == Ordering::Equal)).map_or(t.clone(), |(_, e)| n(*e));
    let zero = Value::Int(0);
    let mut out = Vec::new();
    let mut put = |at: &Value, judge: &str, t: Value, kind: Value, text: Value| {
        // the horizon compares it: Python gives up the lane's marks over one it cannot
        if !matches!(at, Value::Int(_) | Value::Float(_) | Value::Bool(_)) {
            return Err("a mark's time is no number".to_string());
        }
        out.push(Value::Array(vec![at.clone(), obj(vec![("judge", s(judge)), ("sid", s(a.sid)), ("t", t), ("kind", kind), ("text", text)])]));
        Ok(())
    };
    let nodes: &[_] = if let Value::Object(o) = get(a.store, "nodes") { o } else { &[] };
    for (_, nd) in nodes {
        let t = get(nd, "t");
        if !truthy(t) {
            continue;
        }
        let blank = s("");
        let said = nd.has("text").then(|| get(nd, "text")).unwrap_or(&blank);
        let mt = or(get(nd, "mt"), t);
        let go = get(nd, "groupOp");
        if matches!(go, Value::Object(_)) {
            put(or(get(go, "t"), &zero), "grouper", get(go, "t").clone(), or(get(go, "kind"), &s("group")).clone(), said.clone())?;
        }
        if truthy(get(nd, "origin")) {
            put(t, "courier", t.clone(), s("plant"), said.clone())?;
        } else if truthy(get(nd, "umbrella")) {
            put(mt, "grouper", mt.clone(), s("group"), said.clone())?;
        } else {
            put(t, "planner", t.clone(), s(if truthy(get(nd, "parentId")) { "sub" } else { "mint" }), said.clone())?;
        }
        for e in list(get(nd, "log")) {
            let (Some(src @ ("planner" | "closer")), Some(kind @ ("done" | "block"))) = (text(get(e, "src")), text(get(e, "kind"))) else { continue };
            if truthy(get(e, "synth")) {
                continue;
            }
            let kind = if kind == "block" { "block" } else if src == "planner" { "done" } else { "close" };
            put(or(get(e, "ev_t"), &zero), src, done(get(e, "ev_t")), s(kind), or(get(e, "why"), said).clone())?;
        }
        for (at, kind, line) in [("distilledMt", "distill", "summary"), ("briefedMt", "brief", "blockSummary")] {
            let at = get(nd, at);
            if truthy(at) {
                put(at, "distiller", done(at), s(kind), or(get(nd, line), said).clone())?;
            }
        }
    }
    if let Ok(b) = std::fs::read(a.state.join("archive").join(format!("{}.json", a.sid)))
        && let Ok(v) = romp_transcript::decode(String::from_utf8_lossy(&b).as_bytes())
    {
        if !matches!(v, Value::Object(_)) {
            return Err("an archive that is no object".into());
        }
        if truthy(get(&v, "t")) {
            put(get(&v, "t"), "archiver", get(&v, "t").clone(), s("index"), v.has("headline").then(|| get(&v, "headline").clone()).unwrap_or(s("")))?;
        }
    }
    Ok(out)
}

trait Has {
    fn has(&self, k: &str) -> bool;
}

impl Has for Value {
    fn has(&self, k: &str) -> bool {
        matches!(self, Value::Object(o) if o.iter().any(|(n, _)| n == k))
    }
}

/// kernel._cap_marks_build: the captioner's marks, by time.
fn captioner(a: &Ask) -> Result<Vec<Value>, String> {
    let rows: &[_] = if let Value::Object(o) = a.captions { o } else { &[] };
    let mut timed = Vec::new();
    for (_, c) in rows.iter().filter(|(_, c)| truthy(get(c, "t"))) {
        timed.push((num(get(c, "t")).ok_or("a caption's time is no number")?, c));
    }
    timed.sort_by(|a, b| a.0.py_cmp(b.0));
    let given = |c: &Value, k: &str, or: &str| if c.has(k) { get(c, k).clone() } else { s(or) };
    Ok(timed.into_iter().map(|(t, c)| {
        obj(vec![("judge", s("captioner")), ("sid", s(a.sid)), ("t", n(t)), ("kind", given(c, "grain", "segment")), ("text", given(c, "caption", ""))])
    }).collect())
}

/// `[bars, [[a segment's start, its work's end]…], last_t, compactions, the captioner's marks, [[at, mark]…], {bar id: whole prompt}]`
pub fn lane(a: &Ask) -> Result<Value, String> {
    let caps = Captions::of(a.captions);
    let branch = a.branch.filter(|b| b.truthy());
    let before = |t: Num| branch.is_some_and(|b| le(t, b));
    let (mut bars, mut ended, mut last, mut compactions): (_, Vec<(Num, Num)>, Option<Num>, _) = (Vec::new(), Vec::new(), None, Vec::new());
    let mut place: HashMap<u64, usize> = HashMap::new(); // a start's place in `ended`, by its value
    let mut prompts: Vec<(String, Value)> = Vec::new();
    let mut prompt_at: HashMap<String, usize> = HashMap::new();
    for (i, turn) in a.turns.iter().enumerate() {
        let atoms = turn.atoms.as_deref().unwrap_or_default();
        for x in atoms.iter().filter(|x| x.kind() == "system" && x.subtype() == Some("compact_boundary")) {
            let t = x.t.expect("required at load");
            if t.truthy() && !before(t) {
                compactions.push(obj(vec![("t", n(t))]));
            }
        }
        if turn.echo_turn.as_ref().is_some_and(romp_views::record::py_truthy) {
            continue;
        }
        let turn_end = turn.end.expect("required at load");
        let floor = if turn_end.truthy() { turn_end } else { Num::Int(0) };
        let open = a.live && i + 1 == a.turns.len() && turn.ended != Some(true) && !atoms.iter().any(|x| x.kind() == "idle")
            && !a.naps.iter().any(|(at, _)| floor.py_lt(*at));
        let segs = layer2::segs_seam(turn, Some(a.typed)).map_err(|e| format!("segments: {}", e.arg))?;
        let most = segs.len();
        for (si, seg) in segs.iter().enumerate() {
            if before(if seg.end.truthy() { seg.end } else { seg.t }) {
                continue;
            }
            let acts: Vec<Num> = seg.atoms.iter().map(|x| x.t.expect("required at load")).collect();
            let mut end = seg.end;
            if seg.atoms.iter().any(|x| x.kind() == "idle" && x.end.is_some_and(|e| e.py_cmp(seg.end) == Ordering::Equal)) {
                end = py_max(seg.t, acts.iter().copied().reduce(py_max).unwrap_or(seg.end));
            }
            let spans = awake(seg.t, end, &acts, a.naps);
            let work_end = spans.last().expect("one at least").1;
            last = Some(py_max(last.filter(|l| l.truthy()).unwrap_or(Num::Int(0)), work_end));
            match place.get(&seg.t.as_f64().to_bits()) {
                Some(k) => ended[*k].1 = work_end,
                None => {
                    place.insert(seg.t.as_f64().to_bits(), ended.len());
                    ended.push((seg.t, work_end));
                }
            }
            let (cap, ask) = (caps.work(&seg.id)?, caps.ask(&seg.id));
            let (work, reply) = seg_anchors(&seg.atoms);
            let whole = prompt(seg);
            let line = wire(&whole)?;
            match prompt_at.get(&seg.id) {
                Some(k) => prompts[*k].1 = Value::Str(whole),
                None => {
                    prompt_at.insert(seg.id.clone(), prompts.len());
                    prompts.push((seg.id.clone(), Value::Str(whole)));
                }
            }
            let opener: Option<&Atom> = seg.atoms.iter().copied().find(|x| x.uuid() == seg.trigger);
            let author = opener.and_then(|x| x.author.as_ref()).and_then(Option::as_ref);
            let mids: Vec<Value> = seg.atoms.iter().flat_map(|x| x.mids()).map(|m| s(m)).collect();
            let pieces = spans.len();
            for (j, (from, to)) in spans.into_iter().enumerate() {
                let mut bar = vec![("id", s(&seg.id)), ("start", n(from)), ("end", n(to))];
                for (k, v) in [("p", seg.trigger), ("w", work), ("r", reply), ("q", Some(&*line))] {
                    if let Some(v) = v.filter(|v| !v.is_empty()) {
                        bar.push((k, s(v)));
                    }
                }
                for (k, v) in [("c", cap), ("m", ask)] {
                    if truthy(v) {
                        bar.push((k, v.clone()));
                    }
                }
                if matches!(author, Some(Author::Peer(_))) {
                    bar.push(("s", s("queued")));
                }
                if !mids.is_empty() {
                    bar.push(("d", Value::Array(mids.clone())));
                }
                for (k, yes) in [
                    ("u", open && si + 1 == most && j + 1 == pieces && to.py_cmp(end) == Ordering::Equal),
                    ("t", j > 0),
                    ("a", opener.is_some_and(|x| x.romp_auto.as_deref().is_some_and(romp_views::record::py_truthy))),
                    ("o", matches!(author, Some(Author::Name(w)) if w == "romp")),
                ] {
                    if yes {
                        bar.push((k, Value::Bool(true)));
                    }
                }
                bars.push(obj(bar));
            }
        }
    }
    let (caps, others) = (captioner(a)?, marks(a, &ended)?);
    let ended = ended.into_iter().map(|(t, e)| Value::Array(vec![n(t), n(e)])).collect();
    Ok(Value::Array(vec![Value::Array(bars), Value::Array(ended), last.map_or(Value::Null, n), Value::Array(compactions), Value::Array(caps),
                         Value::Array(others), Value::Object(prompts)]))
}


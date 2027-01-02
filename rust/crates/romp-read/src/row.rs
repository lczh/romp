//! One session's row on the timeline (kernel.build_timeline's loop): its state, what it waits for, its colors, the stretches it waited
//! on a person or compacted in, its comments. What only the kernel's memory knows comes with the question: the live row, the clicks
//! not yet answered, the names of peers, and the fields nobody else reads (a bell, a mute, a branch).
use crate::awaiting;
use crate::helpers::World;
use crate::{get, int, list, num, obj, s, text, truthy};
use romp_events::tree::Turn;
use romp_json::Value;
use romp_views::layer3::TURN_OPEN_STATES;
use romp_views::layer4::{self, Answered, Ns};
use romp_views::layer5::{PromptIndex, dictated_prompt_uuid, pure_delegation_top};
use romp_views::layer7::{ramp, stops_for};
use romp_views::record::{Num, OMap};
use std::cmp::Ordering;
use std::collections::{HashMap, HashSet};

/// kernel.TL_HORIZON, FADED_S, and how long a click on compact stands for a compaction.
const HORIZON: i64 = 48 * 3600;
const FADED_S: f64 = 3600.0;
const COMPACT_S: f64 = 180.0;
/// kernel._MODEL_RANK and _EFFORT_RANK.
const MODELS: [(&str, f64); 4] = [("fable", 1.0), ("opus", 2.0 / 3.0), ("sonnet", 1.0 / 3.0), ("haiku", 0.0)];
const EFFORTS: [(&str, f64); 6] = [("low", 0.0), ("medium", 0.2), ("high", 0.4), ("xhigh", 0.6), ("max", 0.8), ("ultracode", 1.0)];

type Res<T> = Result<T, String>;

fn n(v: Num) -> Value {
    match v {
        Num::Int(i) => Value::Int(i),
        Num::Float(f) => Value::Float(f),
    }
}

fn le(a: Num, b: Num) -> bool {
    a.py_cmp(b) != Ordering::Greater
}

fn rgb(c: [i64; 3]) -> Value {
    Value::Array(c.iter().map(|x| Value::Int(*x)).collect())
}

/// colormap.tone_rgb: a hue at a strength from 0 to 1.
fn tone(hue: f64, light: (f64, f64), v: f64) -> [i64; 3] {
    let v = v.clamp(0.0, 1.0);
    let (h, s, l) = ((hue % 360.0) / 360.0, 0.42 + 0.48 * v, light.0 + light.1 * v);
    let q = if l < 0.5 { l * (1.0 + s) } else { l + s - l * s };
    let p = 2.0 * l - q;
    let ch = |t: f64| {
        let t = t.rem_euclid(1.0);
        if t < 1.0 / 6.0 {
            p + (q - p) * 6.0 * t
        } else if t < 1.0 / 2.0 {
            q
        } else if t < 2.0 / 3.0 {
            p + (q - p) * (2.0 / 3.0 - t) * 6.0
        } else {
            p
        }
    };
    [h + 1.0 / 3.0, h, h - 1.0 / 3.0].map(|x| (ch(x) * 255.0).round_ties_even() as i64)
}

const MODEL: (f64, (f64, f64)) = (28.0, (0.52, 0.16));
const EFFORT: (f64, (f64, f64)) = (258.0, (0.66, 0.12));
const CONTEXT: (f64, (f64, f64)) = (200.0, (0.52, 0.16));

/// colormap.context_rgb: how full, in percent.
fn fullness(pct: f64) -> [i64; 3] {
    let p = pct.clamp(0.0, 100.0);
    if p >= 88.0 {
        [192, 57, 43]
    } else if p >= 70.0 {
        [215, 162, 58]
    } else {
        tone(CONTEXT.0, CONTEXT.1, p / 100.0)
    }
}

/// kernel._session_working, of the turns as shown; `state` is the live row's.
pub fn working(turns: &[Turn], naps: &[(Num, Num)], state: &str) -> bool {
    let Some(last) = turns.last() else { return false };
    let mut i = last.atoms.len();
    while i > 0 && last.atoms[i - 1].rec.has("command") {
        i -= 1;
    }
    if last.ended || (i > 0 && last.atoms[i - 1].rec.get("type").is_some_and(|t| t.is("idle"))) {
        return false;
    }
    let at = if last.end.truthy() { last.end } else { Num::Int(0) };
    TURN_OPEN_STATES.contains(&state) || !naps.iter().any(|(start, _)| at.py_lt(*start))
}

/// Whether a compaction ended at or after `t`.
fn compacted(turns: &[Turn], t: Num) -> bool {
    turns.iter().flat_map(|x| &x.atoms).any(|a| {
        let is = |k: &str, v: &str| a.rec.get(k).is_some_and(|x| x.is(v));
        is("type", "system") && is("subtype", "compact_boundary") && !a.t().py_lt(t)
    })
}

/// kernel._state_intervals: the stretches in one of these states, since the horizon; the last is open where nothing came after it.
fn stretches(ev: &[(Num, &str)], want: &[&str], now: Num, cutoff: Num) -> Value {
    let mut out = Vec::new();
    for (i, (t, state)) in ev.iter().enumerate() {
        if !want.contains(state) {
            continue;
        }
        let next = ev.get(i + 1).map(|e| e.0);
        let end = next.unwrap_or(now);
        if end.py_lt(cutoff) {
            continue;
        }
        let from = if t.py_lt(cutoff) { cutoff } else { *t };
        out.push(Value::Array([n(from), n(end)].into_iter().chain(next.is_none().then_some(Value::Bool(true))).collect()));
    }
    Value::Array(out)
}

/// A JSON file of the state directory, null without one.
fn json(p: &std::path::Path) -> Value {
    std::fs::read(p).ok().and_then(|b| romp_transcript::decode(&b).ok()).unwrap_or(Value::Null)
}

/// kernel._comment_markers
fn comments(w: &World) -> Value {
    let threads = json(&w.state.join("comments").join(format!("{}.json", w.sid)));
    Value::Array(list(get(&threads, "threads")).iter().filter_map(|t| {
        let status = Some(get(t, "status")).filter(|v| truthy(v)).cloned().unwrap_or(s("open"));
        let or = |a: &str, b: &str| [get(t, a), get(t, b)].into_iter().find(|v| truthy(v)).cloned();
        matches!(text(&status), Some("open" | "resolved")).then(|| obj(vec![
            ("t", or("anchorT", "createdT").unwrap_or(Value::Int(0))),
            ("uuid", or("anchorUuid", "").unwrap_or(s(""))),
            ("tid", get(t, "tid").clone()),
            ("status", status),
        ]))
    }).collect())
}

/// The times of the /clears: every head of the episodes' log but the first.
fn clears(w: &World) -> Value {
    let body = std::fs::read(w.state.join("episodes").join(format!("{}.jsonl", w.sid))).unwrap_or_default();
    let heads = body.split(|b| *b == b'\n').filter_map(|l| romp_transcript::decode(l.trim_ascii()).ok()).filter(|r| truthy(get(r, "head")));
    Value::Array(heads.skip(1).filter(|r| truthy(get(r, "t"))).map(|r| obj(vec![("t", get(&r, "t").clone())])).collect())
}

struct Row<'a, 'w> {
    w: &'a World<'w>,
    ask: &'a Value,
    /// The backend's tasks and the cards they stand on.
    tasks: Vec<Value>,
    placed: HashMap<String, String>,
    status: HashMap<&'a str, &'a str>,
}

impl<'a> Row<'a, '_> {
    /// kernel._owned_yield_why: a command running since after the block it is owned by.
    fn yielded(&self, ns: &Ns) -> Res<Option<String>> {
        let owned = awaiting::owner_tops(&self.tasks, &self.placed)?;
        let Value::Object(owned) = owned else { return Ok(None) };
        let mut kids: HashMap<&str, Vec<&str>> = HashMap::new();
        for (id, nd) in ns.iter() {
            if let Some(Some(p)) = &nd.parent_id {
                kids.entry(p).or_default().push(id);
            }
        }
        let mut best: Option<(i64, String)> = None;
        for (top, own) in &owned {
            if !ns.contains(top) || self.status.get(top.as_str()) != Some(&"blocked") {
                continue;
            }
            let (mut under, mut stack, mut seen) = (Vec::new(), vec![top.as_str()], HashSet::new());
            while let Some(x) = stack.pop() {
                let Some(nd) = ns.get(x) else { continue };
                if seen.insert(x) {
                    if nd.blocked == Some(true) && nd.node_complete != Some(true) && nd.cleared != Some(true) {
                        under.push(x.to_string());
                    }
                    stack.extend(kids.get(x).into_iter().flatten());
                }
            }
            let since = int(get(own, "since"))?;
            if !layer4::newest_block_ev_t(ns, &under).is_some_and(|b| b.truthy() && le(b, Num::Int(since))) {
                continue;
            }
            let cand = (since, text(&list(get(own, "descs"))[0]).ok_or("a task named by no text")?.to_string());
            best = best.filter(|b| *b >= cand).or(Some(cand));
        }
        Ok(best.map(|(_, d)| format!("waiting on a background command{}", if d.is_empty() { d } else { format!(": {d}") })))
    }

    fn identities(&self, peers: impl Iterator<Item = String>) -> Res<Vec<Value>> {
        let known = get(self.ask, "identities");
        let mut out = peers.map(|p| match get(known, &p) {
            Value::Null => Err("a peer the kernel did not name".to_string()),
            v => Ok(v.clone()),
        }).collect::<Res<Vec<_>>>()?;
        out.sort_by(|a, b| text(get(a, "name")).cmp(&text(get(b, "name"))));
        Ok(out)
    }

    /// kernel._session_awaiting past what runs and what a hook said: a command of a blocked card, and unless the session is stopped
    /// (an API error, a start that failed), the judge's word and work handed on.
    fn judged(&self) -> Res<Value> {
        let Some(both) = self.w.store else { return Ok(Value::Null) };
        let none = OMap::default();
        let ns = Ns::new(both.typed.nodes.as_ref().unwrap_or(&none));
        if !self.tasks.is_empty()
            && let Some(why) = self.yielded(&ns)?
        {
            return Ok(obj(vec![("kind", s("task")), ("why", s(&why)), ("since", Value::Null), ("count", Value::Int(1)), ("items", Value::Array(vec![]))]));
        }
        if self.w.stopped()? {
            return Ok(Value::Null);
        }
        let peers = |ids: &[Value]| Value::Array(ids.iter().map(|d| {
            let name = text(get(d, "name")).unwrap_or("");
            obj(vec![("kind", s("peer")), ("id", s(&format!("peer:{name}"))), ("label", s(romp_views::pystr::strip(if name.is_empty() { "a peer" } else { name }))), ("since", Value::Null)])
        }).collect());
        // the newest stamp of a card at work
        let answered = self.w.waits.map(|x| x.answered(self.w.sid)).map_err(String::clone)?;
        let [Value::Int(any), Value::Object(per)] = list(&answered) else { return Err("the answers of peers".into()) };
        let per = OMap(per.iter().map(|(k, v)| Ok((k.clone(), Num::Int(int(v)?)))).collect::<Res<Vec<_>>>()?);
        let answered = Answered::Pair(Num::Int(*any), &per);
        let mut best = None::<(Num, &str)>;
        for (id, nd) in ns.iter() {
            let said = matches!(&nd.awaiting_why, Some(Some(w)) if !w.is_empty()) && !nd.rolled_up.as_ref().is_some_and(romp_views::record::py_truthy);
            if !said || layer4::peer_stamp_superseded(nd, &answered).truthy() {
                continue;
            }
            let (mut top, mut seen) = (id, HashSet::new());
            while let Some(Some(Some(p))) = ns.get(top).map(|x| x.parent_id.as_ref().map(|p| p.as_deref()))
                && seen.insert(top)
            {
                top = p;
            }
            if self.status.get(top).is_some_and(|x| *x != "working") {
                continue;
            }
            let at = nd.awaiting_at.flatten().filter(|t| t.truthy()).unwrap_or(Num::Int(0));
            if best.is_none_or(|(t, i)| t.py_cmp(at).then_with(|| i.cmp(id)) == Ordering::Less) {
                best = Some((at, id));
            }
        }
        if let Some((at, id)) = best {
            let nd = ns.get(id).expect("one of its own");
            let named = nd.awaiting_peers.as_ref().and_then(|p| p.as_deref()).unwrap_or_default();
            let kind = nd.awaiting_kind.as_ref().and_then(|k| k.as_deref());
            let mut out = vec![("kind", kind.map_or(Value::Null, s)), ("why", s(nd.awaiting_why.as_ref().and_then(|w| w.as_deref()).unwrap_or(""))),
                               ("since", if at.truthy() { n(at) } else { Value::Null }),
                               ("count", if named.is_empty() { Value::Null } else { Value::Int(named.len() as i64) }), ("items", Value::Array(vec![]))];
            if kind == Some("peer") && !named.is_empty() {
                let who = self.identities(named.iter().cloned())?;
                out[4].1 = peers(&who);
                out.push(("peers", Value::Array(who)));
            }
            return Ok(obj(out));
        }
        // every open leaf of a card in another session's hands
        let index = PromptIndex::new(self.w.typed.clone().ok());
        let mut to: Vec<String> = Vec::new();
        for (id, nd) in ns.iter() {
            if matches!(nd.parent_id, Some(Some(_))) || nd.node_complete == Some(true) || nd.cleared == Some(true) || !layer4::all_outstanding_delegated(&ns, id)
                || pure_delegation_top(&ns, id, &mut |p| dictated_prompt_uuid(&index, true, Some(p)))
            {
                continue;
            }
            to.extend(layer4::open_leaves(&ns, id).iter().filter_map(|x| ns.get(x)?.handoff.as_ref()?.as_ref()?.peer.clone()?).filter(|p| !p.is_empty()));
        }
        to.sort();
        to.dedup();
        if to.is_empty() {
            return Ok(Value::Null);
        }
        let who = self.identities(to.into_iter())?;
        let mut names: Vec<String> = who.iter().map(|d| {
            let (host, name) = (text(get(d, "host")).unwrap_or(""), text(get(d, "name")).unwrap_or(""));
            if host.is_empty() { name.to_string() } else { format!("{host}:{name}") }
        }).collect();
        names.sort();
        names.dedup();
        Ok(obj(vec![("kind", s("peer")), ("why", s(&format!("delegated to {}; waiting on their result", names.join(", ")))), ("since", Value::Null),
                    ("items", peers(&who)), ("count", Value::Int(who.len() as i64)), ("peers", Value::Array(who))]))
    }
}

/// The row. `naps`: the host's sleeps. `ask`: `now`, `cmap`, `lastT`; `clicked`, when a compaction was asked for, `word`, what the backend says of one, and
/// `clearing`; `identities` of the peers its waits name; `keys`, the row's in order, and `row`, the values not made here.
pub fn row(w: &World, ask: &Value, naps: &[(Num, Num)]) -> Res<Value> {
    let now = num(get(ask, "now")).ok_or("no clock")?;
    let cutoff = match now {
        Num::Int(i) => Num::Int(i - HORIZON),
        Num::Float(f) => Num::Float(f - HORIZON as f64),
    };
    let live = truthy(w.live);
    let tm = |k: &str| get(w.live, k);
    let store = w.store.map_or(&Value::Null, |b| &b.json);
    let status: HashMap<&str, &str> = if let Value::Object(o) = get(store, "status") { o.iter().filter_map(|(k, v)| Some((k.as_str(), text(v)?))).collect() } else { HashMap::new() };
    let given = get(ask, "row");
    let (mut state, mut wait, mut items, mut described) = ("idle", Value::Null, Value::Array(vec![]), Value::Array(vec![]));
    if live {
        let st = text(tm("state")).unwrap_or("");
        let open = working(&w.shown.turns, naps, st);
        let tasks = w.live_tasks()?;
        let placed = w.placed(&tasks)?;
        let runs = w.running(&tasks, &placed)?;
        let r = Row { w, ask, tasks, placed, status };
        // the rows of what runs stand in both turn states; as a wait they count once the turn is over
        items = get(&runs, "items").clone();
        if items == Value::Null {
            items = Value::Array(vec![]);
        }
        if !open {
            wait = if truthy(&runs) { runs } else { r.judged()? };
            items = get(&wait, "items").clone();
            items = if items == Value::Null { Value::Array(vec![]) } else { items };
        }
        let since = num(tm("since")).filter(|t| t.truthy()).unwrap_or(Num::Int(0));
        let asked = num(get(ask, "clicked")).filter(|t| !compacted(&w.shown.turns, *t) && now.as_f64() - t.as_f64() <= COMPACT_S).is_some();
        let compacting = match get(ask, "word") {
            Value::Bool(b) => *b,
            _ => (st == "compacting" || asked) && !working(&w.shown.turns, naps, "") && !compacted(&w.shown.turns, since),
        };
        state = if truthy(get(ask, "clearing")) {
            "clearing"
        } else if compacting {
            "compacting"
        } else if w.interrupting()? == Value::Bool(true) {
            "interrupting"
        } else if !open && !truthy(&wait) && w.stopped()? {
            "blocked"
        } else if matches!(st, "permission" | "picker") {
            "needsInput"
        } else if st == "retrying" {
            "retrying"
        } else if open {
            "working"
        } else if truthy(get(ask, "login")) {
            "needsLogin"
        } else if truthy(&wait) {
            "awaitingBg"
        } else {
            "ready"
        };
        if truthy(get(&wait, "why")) {
            described = w.awaited()?;
        }
    } else if status.values().any(|x| *x == "blocked") && !truthy(get(given, "hideFromFeed")) {
        state = "needsInput";
    }
    let since = if truthy(tm("since")) { tm("since").clone() } else { get(ask, "lastT").clone() };
    let faded = !live || (state == "ready" && truthy(tm("since")) && now.as_f64() - num(tm("since")).ok_or("a start that is no number")?.as_f64() > FADED_S);
    let stops = stops_for(text(get(ask, "cmap")));
    let word = |k: &str| match tm(k) {
        Value::Str(t) => Ok(t.clone()),
        Value::Null if !live => Ok(String::new()),
        v if !truthy(v) => Ok(String::new()),
        _ => Err(format!("a {k} that is no text")),
    };
    let (model, effort) = (word("model")?.to_lowercase(), word("effort")?.to_lowercase());
    let model = MODELS.iter().find(|(m, _)| model.contains(m)).map(|x| x.1);
    let effort = EFFORTS.iter().find(|(e, _)| *e == romp_views::pystr::strip(&effort)).map(|x| x.1);
    let context = num(tm("context")).map(|c| c.as_f64());
    let mut ev: Vec<(Num, &str)> = w.states.iter().filter(|o| truthy(get(o, "t")) && truthy(get(o, "state")))
        .map(|o| Ok((num(get(o, "t")).ok_or("a state's time is no number")?, text(get(o, "state")).ok_or("a state that is no text")?))).collect::<Res<_>>()?;
    ev.sort_by(|a, b| a.0.py_cmp(b.0));
    let null = |v: Option<Value>| v.unwrap_or(Value::Null);
    let empty = |v: &Value| if truthy(v) { v.clone() } else { Value::Array(vec![]) };
    let mut out = Vec::new();
    for k in list(get(ask, "keys")).iter().filter_map(text) {
        let v = match k {
            "state" => s(state),
            "awaitingBg" => get(&wait, "why").clone(),
            "awaitingKind" => get(&wait, "kind").clone(),
            "awaitingCount" => Some(get(&wait, "count")).filter(|v| matches!(v, Value::Int(_) | Value::Bool(_))).cloned().unwrap_or(Value::Null),
            "awaitingItems" => items.clone(),
            "awaitingPeers" => Some(get(&wait, "peers")).filter(|v| truthy(v)).cloned().unwrap_or(Value::Null),
            "awaitingTasks" => described.clone(),
            "since" => since.clone(),
            "model" | "effort" => if live { tm(k).clone() } else { s("") },
            "modelFallback" => tm("modelFallback").clone(),
            "modelColor" => null(model.map(|v| rgb(ramp(v, stops)))),
            "effortColor" => null(effort.map(|v| rgb(ramp(v, stops)))),
            "modelTone" => null(model.map(|v| rgb(tone(MODEL.0, MODEL.1, v)))),
            "effortTone" => null(effort.map(|v| rgb(tone(EFFORT.0, EFFORT.1, v)))),
            "ctxTone" => null(context.map(|c| rgb(fullness(c)))),
            "context" => tm("context").clone(),
            "ctxColor" => null(context.map(|c| rgb(ramp(c / 100.0, stops)))),
            "subagents" => empty(tm("subagents")),
            "awaiting" => stretches(&ev, &["permission", "picker"], now, cutoff),
            "compacting" => stretches(&ev, &["compacting"], now, cutoff),
            "clears" => clears(w),
            "faded" => Value::Bool(faded),
            "comments" => comments(w),
            k => match given {
                Value::Object(o) => o.iter().find(|(n, _)| n == k).map(|(_, v)| v.clone()).ok_or_else(|| format!("no value for the row's {k}"))?,
                _ => return Err("no values beside".into()),
            },
        };
        out.push((k.to_string(), v));
    }
    Ok(Value::Object(out))
}

#[cfg(test)]
mod tests {
    use super::*;
    use romp_events::tree::Atom;
    use std::rc::Rc;

    fn turn(kinds: &[(&str, bool)], end: i64, ended: bool) -> Vec<Turn> {
        let atom = |(kind, command): &(&str, bool)| {
            let mut o = vec![("type", s(kind)), ("uuid", Value::Null), ("t", Value::Int(100)), ("end", Value::Int(end))];
            if *command {
                o.push(("command", s("/model")));
            }
            Rc::new(Atom::live(&obj(o)).unwrap())
        };
        vec![Turn { id: "t".into(), trigger: None, atoms: kinds.iter().map(atom).collect(), t: Num::Int(100), end: Num::Int(end), ended, placed: None, echo: false }]
    }

    #[test]
    fn a_turn_is_at_work_until_it_ends_idles_or_a_sleep_ended_it() {
        let naps = [(Num::Int(110), Num::Int(200))];
        let open = [("user", false), ("assistant", false)];
        assert!(working(&turn(&open, 110, false), &[], "") && working(&turn(&open, 110, false), &naps, ""), "a sleep begun as it last spoke is not after it");
        assert!(!working(&turn(&open, 109, false), &naps, "idle") && !working(&turn(&open, 110, true), &[], "working") && !working(&[], &[], "working"));
        assert!(working(&turn(&open, 109, false), &naps, "working"), "the command it runs goes on after the sleep");
        assert!(!working(&turn(&[("user", false), ("idle", false)], 110, false), &[], "working"));
        assert!(!working(&turn(&[("user", false), ("idle", false), ("user", true), ("system", true)], 110, false), &[], ""), "a command after the idle stretch is no work");
        assert!(working(&turn(&[("user", true)], 110, false), &[], ""));
    }

    #[test]
    fn the_colors_are_pythons() {
        // what colormap.tone_rgb and context_rgb say of these
        assert_eq!([0.0, 1.0 / 3.0, 1.0].map(|v| tone(MODEL.0, MODEL.1, v)), [[184, 129, 81], [209, 142, 83], [247, 169, 100]]);
        assert_eq!([0.0, 0.4, 1.0].map(|v| tone(EFFORT.0, EFFORT.1, v)), [[154, 132, 205], [162, 135, 226], [179, 148, 249]]);
        assert_eq!([0.0, 12.0, 69.9].map(fullness), [[81, 150, 184], [81, 156, 194], [90, 185, 232]]);
        assert_eq!((fullness(70.0), fullness(88.0), fullness(140.0)), ([215, 162, 58], [192, 57, 43], [192, 57, 43]));
        assert_eq!(fullness(-3.0), fullness(0.0));
    }
}

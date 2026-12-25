//! What the judges are asked about: a session cut into units, each with the text a model reads of it (jd.plan_units).
use crate::{get, num, s, text, truthy};
use romp_json::Value;
use romp_views::layer1::{atom_tool_uses, has_text, jd_atom_text, seg_key};
use romp_views::layer2::{self, Segment};
use romp_views::layer5::{comment_marker, seg_command, seg_command_worked, seg_followup, seg_human, seg_slash_shaped, seg_system, seg_trig, strip_comments};
use romp_views::pystr::{is_space, len, skip_space, strip};
use romp_views::record::{Num, py_truthy};
use romp_views::snapshot::Store;
use romp_views::tree::{Atom, Author, Turn};
use std::collections::{HashMap, HashSet};

pub struct Ask<'a> {
    pub turns: &'a [Turn],
    /// The store the judge holds, which its pass may have changed since the file was read: its placements and seams, and of its nodes
    /// `cleared` (or on the user's cleared list) and `parentId`. None: judged without one.
    pub store: Option<(&'a Value, &'a Store)>,
    /// Where this conversation begins: for the units, as the pass was given it, and as the log of the /clears has it.
    pub floor: Num,
    pub epoch: Num,
    /// Leave a unit's text to be written when it is asked for (`lazy_text`).
    pub lazy: bool,
}

type Res<T> = Result<T, String>;

/// jd._PlacementIndex
struct Placed<'a> {
    keys: HashSet<&'a str>,
    by_key: HashMap<String, Vec<(&'a str, Option<f64>)>>,
    /// The segments there are: a recorded key that is one of them is not another's under an older time.
    live: Option<HashSet<String>>,
    floor: Num,
}

fn bare(key: &str) -> &str {
    key.split('#').next().unwrap_or("")
}

/// jd._key_t
fn time_of(id: &str) -> Option<f64> {
    let parts: Vec<&str> = id.split(':').collect();
    if parts.len() < 3 { None } else { parts[parts.len() - 2].parse().ok() }
}

impl<'a> Placed<'a> {
    fn of(placements: &'a Value, live: Option<HashSet<String>>, floor: Num) -> Placed<'a> {
        let rows: &[_] = if let Value::Object(o) = placements { o } else { &[] };
        let mut by_key: HashMap<String, Vec<_>> = HashMap::new();
        for (k, _) in rows {
            by_key.entry(seg_key(k).into_owned()).or_default().push((bare(k), time_of(bare(k))));
        }
        Placed { keys: rows.iter().map(|(k, _)| k.as_str()).collect(), by_key, live, floor }
    }

    fn has(&self, key: &str) -> bool {
        self.keys.contains(key)
            || self.by_key.get(&*seg_key(key)).is_some_and(|same| {
                same.iter().any(|(id, t)| {
                    *id == bare(key) || !(self.live.as_ref().is_some_and(|l| l.contains(*id)) || t.is_some_and(|t| t < self.floor.as_f64()))
                })
            })
    }
}

/// jd._unit_key
fn key(id: &str, phase: &str) -> String {
    match phase {
        "work" | "nudge" => id.into(),
        "delegation" => format!("{id}#d"),
        "live" => format!("{id}#live"),
        _ => format!("{id}#p"),
    }
}

/// jd._cleared_under: the card a node is on left the board, by itself or with one above it.
fn cleared_under(nodes: &Value, id: &str) -> bool {
    let (mut seen, mut at) = (HashSet::new(), Some(id));
    while let Some(x) = at.filter(|x| seen.insert(*x)) {
        let nd = get(nodes, x);
        if *nd == Value::Null || truthy(get(nd, "cleared")) {
            return true;
        }
        at = text(get(nd, "parentId"));
    }
    false
}

/// `_FOLLOWUP_MARKER_RE.sub("", t)`: romp's own marks, which are no words of the user's.
fn unmarked(t: &str) -> String {
    let (mut out, mut rest) = (String::with_capacity(t.len()), t);
    while let Some(at) = rest.find("<!--") {
        let inside = skip_space(&rest[at + 4..]).strip_prefix("romp-");
        let end = inside.and_then(|r| {
            if let Some(r) = r.strip_prefix("injected") {
                return skip_space(r).strip_prefix("-->");
            }
            // anything but a `>` up to the first one, which must close the mark
            let r = r.strip_prefix("goal-id:").or_else(|| r.strip_prefix("note:"))?;
            let close = r.find('>')?;
            r[..close].ends_with("--").then(|| &r[close + 1..])
        });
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

fn author(a: &Atom) -> Option<&Author> {
    a.author.as_ref().and_then(Option::as_ref)
}

fn named(a: &Atom, who: &str) -> bool {
    matches!(author(a), Some(Author::Name(n)) if n == who)
}

fn error(a: &Atom) -> bool {
    a.is_api_error.flatten() == Some(true)
}

fn said(a: &Atom) -> String {
    strip(&unmarked(&jd_atom_text(a))).to_string()
}

/// jd._shape: the head and the tail of a long text.
fn shape(t: String, head: usize, tail: usize) -> String {
    let n = len(&t);
    if n <= head + tail {
        return t;
    }
    let at = |i: usize| t.char_indices().nth(i).map_or(t.len(), |(b, _)| b);
    format!("{} […] {}", t[..at(head)].trim_end_matches(is_space), t[at(n - tail)..].trim_start_matches(is_space))
}

/// jd._unit_text, without a marker.
fn unit_text(atoms: &[&Atom]) -> Res<String> {
    let (mut user, mut agent, mut reported, mut tools): (Vec<String>, Vec<String>, Vec<String>, Vec<&str>) = Default::default();
    for a in atoms {
        if a.kind() == "user" && author(a).is_some() {
            let t = said(a);
            if !t.is_empty() {
                if named(a, "system") || named(a, "teammate") { &mut reported } else { &mut user }.push(t);
            }
        } else if a.kind() == "assistant" && !error(a) {
            let t = jd_atom_text(a);
            if !t.is_empty() {
                agent.push(t.into_owned());
            }
            for label in a.tool_labels.iter().flatten() {
                let label = label.as_deref().ok_or("a tool's key argument that is no plain value")?;
                if !tools.contains(&label) {
                    tools.push(label);
                }
            }
        }
    }
    let mut out = Vec::new();
    if !user.is_empty() {
        out.push(format!("USER ASKED: {}", shape(user.join(" | "), 1200, 1800)));
    }
    if !reported.is_empty() {
        out.push(format!("BACKGROUND REPORTED (not the user): {}", shape(reported.join(" | "), 600, 900)));
    }
    if !agent.is_empty() {
        out.push(format!("ASSISTANT SAID: {}", shape(agent.join(" "), 2500, 5500)));
    }
    if !tools.is_empty() {
        let (mut picked, mut total) = (Vec::new(), 0);
        for t in tools.into_iter().take(15) {
            if !picked.is_empty() && total + len(t) + 2 > 400 {
                break;
            }
            total += len(t) + 2;
            picked.push(t);
        }
        out.push(format!("TOOLS USED: {}", picked.join(", ")));
    }
    Ok(strip(&out.join("\n")).to_string())
}

/// jd._unit_nonempty: whether there is a text, without writing it.
fn nonempty(atoms: &[&Atom]) -> bool {
    atoms.iter().any(|a| a.kind() == "assistant" && !error(a) && (has_text(a) || atom_tool_uses(a).iter().any(|(_, n)| n.is_some_and(|n| !n.is_empty()))))
        || atoms.iter().any(|a| a.kind() == "user" && author(a).is_some() && has_text(a) && !said(a).is_empty())
}

/// jd._seg_work, over the atoms.
fn worked(atoms: &[&Atom]) -> bool {
    atoms.iter().any(|a| a.kind() == "assistant" && !error(a) && (has_text(a) || !atom_tool_uses(a).is_empty()))
}

/// jd._prompt_text
fn prompt_text(atoms: &[&Atom]) -> String {
    atoms.iter().find(|a| a.kind() == "user" && named(a, "human")).map_or(String::new(), |a| said(a))
}

/// jd._strip_cmd_prefix
fn without_command(t: String, seg: &Segment) -> String {
    let name = seg_trig(seg).and_then(|a| a.command.as_ref()).and_then(|c| c.as_str()).filter(|n| !n.is_empty());
    match name.and_then(|n| skip_space(&t).strip_prefix(n)).map(skip_space) {
        Some(rest) if !rest.is_empty() => rest.to_string(),
        _ => t,
    }
}

/// jd._seg_anchor, by way of jd._prompt_anchor_uuid
fn anchor<'a>(seg: &Segment<'a>) -> Option<&'a str> {
    let id = |a: &&'a Atom| a.uuid().filter(|u| !u.is_empty());
    match seg.trigger.filter(|t| !t.is_empty()) {
        Some(t) => {
            let attached = seg.atoms.iter().find(|a| a.uuid() == Some(t)).is_some_and(|a| a.kind() == "attachment");
            attached.then(|| seg.atoms.iter().filter(|a| a.kind() == "user").find_map(id)).flatten().or(Some(t))
        }
        None => seg.atoms.iter().filter(|a| !matches!(a.kind(), "idle" | "attachment")).find_map(id),
    }
}

/// jd._mint_quote
fn quote(seg: &Segment) -> String {
    let Some(a) = seg_trig(seg).filter(|a| a.kind() == "user") else { return String::new() };
    let t = jd_atom_text(a);
    let t = strip_comments(&t);
    let kept: Vec<&str> = t.split('\n').filter(|l| !skip_space(l).starts_with('>')).collect();
    kept.join(" ").split(is_space).filter(|w| !w.is_empty()).collect::<Vec<_>>().join(" ")
}

const RESUMED: &str = "Note: this stretch was triggered by an automated romp notice (a kernel restart or session resume), not by the user. If it is merely resuming, re-verifying, or tidying up after the interruption, **skip** it — file nothing and mint nothing. Only work that advances an open goal, or a genuinely **new** thread of work, belongs on the board.\n\n";
const WRAPPED: &str = "Note: this stretch is the one-time wrap-up of goals the user just **cleared** off their board — a dismissal, not a completion. Never re-create or reopen the cleared goals themselves. The wrap-up asks for NO reply (the user 2026-07-29), so the DEFAULT is to **skip**: file nothing and mint nothing. A session that merely stops, or reports what it parked, or says nothing is pending, files nothing. Mint exactly **one** new top-level goal, blocked on the user, ONLY when the session raises something that genuinely needs them: an explicit question it is waiting on, or a warning that the dismissal looks premature. The why is that question, naming where any parked work is.\n\n";

/// jd._work_note
fn note(seg: &Segment) -> &'static str {
    let marked = |w: &str| seg_trig(seg).is_some_and(|a| comment_marker(&jd_atom_text(a), w));
    if seg_system(seg) { RESUMED } else if marked("romp-clear-wrap") { WRAPPED } else { "" }
}

/// jd._seam_text
fn seam_text(seg: &Segment) -> Res<String> {
    let t = unit_text(&seg.atoms)?;
    if t.is_empty() || !seg.seam {
        return Ok(t);
    }
    let of = seg.seam_of.as_ref().and_then(|o| o.text).filter(|t| !t.is_empty()).unwrap_or("?");
    Ok(format!("Note: everything below happened **after** the goal \"{of}\" was already completed and closed. If it is merely wrap-up, verification, or cleanup of that finished goal, **skip** it — do not reopen. Only if it is a genuinely **new** or different thread of work, mint a goal for it.\n\n{t}"))
}

/// `[[segment, phase, t, text, human, follow-up, anchor, quote]…]`
pub fn units(a: &Ask) -> Res<Value> {
    let cut: Vec<Vec<Segment>> = a.turns.iter().map(|t| match a.store {
        Some((_, typed)) => layer2::segs_seam(t, Some(typed)),
        None => layer2::segments(t),
    }.map_err(|e| format!("segments: {}", e.arg))).collect::<Res<_>>()?;
    let none = Value::Null;
    let placements = a.store.map_or(&none, |(v, _)| get(v, "placements"));
    let all = || cut.iter().flatten().map(|g| g.id.clone()).collect();
    let index = truthy(placements).then(|| Placed::of(placements, Some(all()), a.floor));
    let placed = |id: &str, phase: &str| index.as_ref().is_some_and(|i| i.has(&key(id, phase)));
    let loose = Placed::of(placements, None, a.epoch); // as jd._placed_key asks, which knows of no live segments
    let mut out = Vec::new();
    for (ti, (turn, segs)) in a.turns.iter().zip(&cut).enumerate() {
        let open = ti + 1 == a.turns.len() && turn.ended != Some(true) && !turn.atoms.iter().flatten().any(|x| x.kind() == "idle");
        for (si, seg) in segs.iter().enumerate() {
            let command = seg_command(seg);
            if command && !seg_command_worked(seg) {
                continue;
            }
            let there = || if a.lazy { Ok(nonempty(&seg.atoms)) } else { seam_text(seg).map(|t| !t.is_empty()) };
            if !["work", "prompt", "delegation", "live"].iter().any(|p| placed(&seg.id, p)) && !there()? {
                continue;
            }
            let last = open && si + 1 == segs.len();
            let (human, follow) = (seg_human(seg), seg_followup(seg));
            let nudge = seg_trig(seg).is_some_and(|x| comment_marker(&jd_atom_text(x), "romp-injected"));
            let peer = match seg_trig(seg).and_then(author) {
                Some(Author::Peer(p)) => Some(p.get("peer").is_some_and(py_truthy)),
                _ => None,
            };
            let mut put = |phase: &str, write: &dyn Fn() -> Res<String>, human: bool, follow: Option<&str>| -> Res<()> {
                let mut row = |t: Value, q: Value| {
                    let or = |v: Option<&str>| v.map_or(Value::Null, s);
                    let at = match seg.t {
                        Num::Int(i) => Value::Int(i),
                        Num::Float(f) => Value::Float(f),
                    };
                    out.push(Value::Array(vec![s(&seg.id), s(phase), at, t, Value::Bool(human), or(follow), or(anchor(seg)), q]));
                };
                if placed(&seg.id, phase) || (a.lazy && phase != "prompt" && there()?) {
                    row(Value::Null, Value::Null);
                } else if !(a.lazy && phase != "prompt") {
                    let t = write()?;
                    if !t.is_empty() {
                        row(Value::Str(t), Value::Str(quote(seg)));
                    }
                }
                Ok(())
            };
            let prompt = || {
                let t = prompt_text(&seg.atoms);
                Ok(if command { without_command(t, seg) } else { t })
            };
            let whole = || seam_text(seg);
            let noted = || Ok(whole()?).map(|t| if t.is_empty() { t } else { format!("{}{t}", note(seg)) });
            // jd._seg_followup's answer is asked for its truth
            let tagged = follow.as_deref().is_some_and(|f| !f.is_empty());
            if !last && !worked(&seg.atoms) {
                if human && !tagged && !nudge && peer.is_none() {
                    put("prompt", &prompt, true, None)?;
                } else if tagged && !nudge && peer.is_none() {
                    put("work", &noted, human, follow.as_deref())?;
                }
                continue;
            }
            if peer == Some(true) {
                if !last {
                    put("delegation", &whole, false, None)?;
                }
                continue;
            }
            if last {
                if human && !tagged && !seg_slash_shaped(seg) {
                    put("prompt", &prompt, human, follow.as_deref())?;
                }
                if let Some((store, _)) = a.store.filter(|_| human && !nudge) {
                    // jd._live_anchor_gone: what the segment was filed under has left the board while it still runs
                    let filed = || {
                        let (want, rows) = (format!("{}#p", seg.id), get(store, "placements"));
                        let rows: &[_] = if let Value::Object(o) = rows { o } else { &[] };
                        let hit = rows.iter().find(|(k, _)| *k == want).or_else(|| rows.iter().find(|(k, _)| seg_key(k) == seg_key(&want)));
                        hit.and_then(|(_, v)| text(v)).map(str::to_string)
                    };
                    let under = if tagged { follow.clone() } else { filed() };
                    if !loose.has(&format!("{}#live", seg.id)) && !loose.has(&seg.id)
                        && under.filter(|u| !u.is_empty()).is_some_and(|u| cleared_under(get(store, "nodes"), &u))
                    {
                        put("live", &whole, human, follow.as_deref())?;
                    }
                }
                continue;
            }
            if nudge && tagged {
                put("nudge", &whole, false, follow.as_deref())?;
            } else {
                put("work", &noted, human, follow.as_deref())?;
            }
        }
    }
    Ok(Value::Array(out))
}

/// The number asked with, 0 for none.
pub fn floor(v: &Value) -> Num {
    num(v).unwrap_or(Num::Int(0))
}

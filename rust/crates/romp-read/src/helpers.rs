//! The kernel helpers a session's part of the feed asks, answered here from the files, the parsed transcript and the session's live
//! row (kernel.py; kernel/rust_shadow.py RECORDED has their list). The few facts that are nowhere but in the kernel's memory come
//! with the message as plain values ("mem"). Each answer is compared with the one Python gave and used where they agree; the ones
//! not here yet stay Python's.
use crate::awaiting::{self, Launches};
use crate::background::{self, Tasks};
use crate::inputs::Both;
use crate::waits::Waits;
use crate::{get, int, list, s, text, truthy};
use romp_events::author::author_of;
use romp_events::pytime::{parse_us, parse_z};
use romp_events::rec::Blocks;
use romp_events::tree::{Atom, Tree};
use romp_json::Value;
use romp_transcript::{Entry, Store as Transcripts};
use romp_views::snapshot::Store;
use romp_views::pystr::strip;
use romp_views::record::Num;
use std::cell::RefCell;
use std::collections::HashMap;
use std::path::{Path, PathBuf};

/// What the helpers read, for one session.
pub struct World<'a> {
    pub sid: &'a str,
    pub leaf: &'a str,
    /// The live row (`live_map[sid]`), null without one.
    pub live: &'a Value,
    pub mem: &'a Value,
    pub now: f64,
    pub tree: &'a Tree,
    /// The same with the live messages the kernel shows ahead of the transcript: what the session's own state is read from.
    pub shown: &'a Tree,
    pub store: Option<&'a Both<Store>>,
    pub states: &'a [Value],
    pub files: &'a Transcripts,
    pub states_path: &'a str,
    pub goal_path: String,
    /// The state directory.
    pub state: PathBuf,
    pub waits: Result<&'a Waits, &'a String>,
    pub tasks: RefCell<&'a mut Tasks>,
    pub launches: RefCell<&'a mut Launches>,
    /// The tree in romp-views' types.
    pub typed: Result<&'a romp_views::tree::Tree, String>,
}

type Answer = Result<Value, String>;

const KEYS: [&str; 14] = ["closerPending", "interrupting", "sessionRetrying", "sessionAwaiting", "bgLive", "apiError", "interruptedBy", "peerAnswered",
                          "healSessionTops", "awaitingTaskDescs", "warmWanted", "capSwitchOffer", "bgOwnerTops", "bgServiceDescs"];

fn float(v: &Value) -> Option<f64> {
    match v {
        Value::Int(i) => Some(*i as f64),
        Value::Float(f) => Some(*f),
        _ => None,
    }
}

fn num(n: Num) -> Value {
    match n {
        Num::Int(i) => Value::Int(i),
        Num::Float(f) => Value::Float(f),
    }
}

fn obj(f: Vec<(&str, Value)>) -> Value {
    Value::Object(f.into_iter().map(|(k, v)| (k.to_string(), v)).collect())
}

fn mtime(p: &str) -> f64 {
    std::fs::metadata(p).map(|m| romp_transcript::py_mtime(&m)).unwrap_or(0.0)
}

const SPEND: [&str; 3] = ["spend limit", "spending", "limit"];

fn spend_limit(low: &str) -> bool {
    low.contains(SPEND[0]) || (low.contains("raise") && low.contains("settings/usage")) || (low.contains(SPEND[1]) && low.contains(SPEND[2]))
}

fn model_limit(low: &str) -> bool {
    low.contains("limit") && (low.contains("/usage-credits") || low.contains("switch models"))
}

fn auth_error(low: &str) -> bool {
    ["not logged in", "api key is invalid", "invalid x-api-key", "failed to authenticate", "authentication_error"].iter().any(|w| low.contains(w))
        || (low.contains("oauth token") && (low.contains("expired") || low.contains("revoked")))
}

fn refusal(low: &str) -> bool {
    low.contains("safeguards flagged") || low.contains("anthropic.com/legal/aup")
}

/// A record's `message.content` as the API error scan reads it: the text blocks joined by `sep`, or the bare string.
fn joined(c: &Value, sep: &str) -> Result<Option<String>, String> {
    match c {
        Value::Str(t) => Ok(Some(t.clone())),
        Value::Array(a) => {
            let mut parts = Vec::new();
            for b in a.iter().filter(|b| text(get(b, "type")) == Some("text")) {
                match get(b, "text") {
                    Value::Str(t) => parts.push(t.as_str()),
                    Value::Null if matches!(b, Value::Object(o) if !o.iter().any(|(k, _)| k == "text")) => parts.push(""),
                    _ => return Err("a text block without its text".into()),
                }
            }
            Ok(Some(parts.join(sep)))
        }
        _ => Ok(None),
    }
}

/// What an assistant record is to the scan.
enum Said {
    Error(String),
    Output,
    Nothing,
}

fn said(o: &Value) -> Result<Said, String> {
    let c = get(get(o, "message"), "content");
    if truthy(get(o, "isApiErrorMessage")) {
        return Ok(Said::Error(strip(&joined(c, " ")?.unwrap_or_default()).to_string()));
    }
    let output = match c {
        Value::Array(a) => a.iter().any(|b| matches!(text(get(b, "type")), Some("text" | "tool_use" | "thinking"))),
        Value::Str(t) => !strip(t).is_empty(),
        _ => false,
    };
    Ok(if output { Said::Output } else { Said::Nothing })
}

fn prompt(o: &Value) -> bool {
    !matches!(get(get(o, "message"), "content"), Value::Array(a) if a.iter().any(|b| text(get(b, "type")) == Some("tool_result")))
}

const RETRY: &str = "retry\n\n<!-- romp-injected -->";

/// Records from the newest back, those the scan reads: ones that say `"type"` and are JSON.
fn back(e: &Entry, from: usize) -> impl Iterator<Item = Result<(usize, Value), String>> + '_ {
    (0..from).rev().filter_map(move |i| {
        match e.text(i) {
            Err(x) => return Some(Err(x.to_string())),
            Ok(raw) if std::str::from_utf8(&raw).is_err() => return Some(Err("a transcript line that is not UTF-8".to_string())),
            _ => {}
        }
        e.record(i).filter(|v| matches!(v, Value::Object(_))).map(|v| Ok((i, v)))
    })
}

/// Whether the error at record `at` answers romp's own retry of a spend-cap record (`afterRetry`): the newest thing before it that
/// settles it, going back.
fn after_retry(e: &Entry, at: usize) -> Result<bool, String> {
    for r in back(e, at) {
        let (i, o) = r?;
        let side = truthy(get(&o, "isSidechain"));
        match text(get(&o, "type")) {
            Some("assistant") => {
                if let Said::Output = said(&o)?
                    && !side
                    && text(get(get(&o, "message"), "model")) != Some("<synthetic>")
                {
                    return Ok(false);
                }
            }
            Some("user") if prompt(&o) && !side && !truthy(get(&o, "isMeta")) => {
                let c = get(get(&o, "message"), "content");
                if strip(&joined(c, "")?.unwrap_or_default()).ends_with(RETRY) {
                    // the record that stood when it was sent: the newest of the assistant's before it, whoever's
                    for r in back(e, i) {
                        let (_, p) = r?;
                        if text(get(&p, "type")) == Some("assistant") {
                            match said(&p)? {
                                Said::Error(t) => return Ok(spend_limit(&t.to_lowercase())),
                                Said::Output => return Ok(false),
                                Said::Nothing => {}
                            }
                        }
                    }
                    return Ok(false);
                }
                let m = Some(get(&o, "message"));
                let t = Blocks::of(m).text().map_err(|e| e.0.to_string())?;
                if t.starts_with("[Request interrupted by user") {
                    continue;
                }
                // _prompt_is_the_persons reads the text of a blank string too, which has none either way
                let field = |k: &str| Some(get(&o, k)).filter(|v| !matches!(v, Value::Null));
                if author_of(&t, field("promptSource"), &Default::default(), true, field("origin")).0 == Value::Str("human".into()) {
                    return Ok(false);
                }
            }
            _ => {}
        }
    }
    Ok(false)
}

impl World<'_> {
    pub fn mem(&self, k: &str) -> Result<&Value, String> {
        match self.mem {
            Value::Object(o) => o.iter().find(|(n, _)| n == k).map(|(_, v)| v).ok_or_else(|| format!("no {k} in the message")),
            _ => Err("no facts from the kernel".into()),
        }
    }

    fn store(&self) -> &Value {
        self.store.map_or(&Value::Null, |b| &b.json)
    }

    fn typed_store(&self) -> Result<&Store, String> {
        self.store.map(|b| &*b.typed).ok_or("no store".into())
    }

    pub fn live_tasks(&self) -> Result<Vec<Value>, String> {
        match background::live(self.sid, self.live, &self.state, self.entry(), &mut self.tasks.borrow_mut())? {
            Value::Array(a) => Ok(a),
            _ => Err("no list of tasks".into()),
        }
    }

    pub fn placed(&self, tasks: &[Value]) -> Result<HashMap<String, String>, String> {
        let ids: Vec<String> = tasks.iter().filter_map(|t| text(get(t, "tid"))).map(str::to_string).collect();
        if ids.is_empty() {
            return Ok(HashMap::new());
        }
        if self.store.is_none() {
            return Ok(HashMap::new());
        }
        awaiting::placed_tops(self.typed.clone()?, self.typed_store()?, self.store(), &ids, get(self.mem, "launched"))
    }

    /// kernel._awaiting_task_descs, or the services beside them; or with another `say` something else of each task.
    pub fn split(&self, awaited: bool, say: fn(&Value) -> Value) -> Answer {
        let tasks = self.live_tasks()?;
        if tasks.is_empty() {
            return Ok(Value::Array(vec![]));
        }
        let answered = self.waits.map(|w| w.answered(self.sid)).map_err(String::clone)?;
        let stamped = awaiting::stamped_tops(self.typed_store()?, self.store(), &answered)?;
        let (yes, no) = awaiting::split(&tasks, &self.placed(&tasks)?, &stamped);
        Ok(Value::Array(if awaited { yes } else { no }.into_iter().map(say).collect()))
    }

    /// kernel._awaiting_task_descs
    pub fn awaited(&self) -> Answer {
        self.split(true, awaiting::described)
    }

    /// kernel._session_awaiting of a turn that is over, as far as what runs beside it and what a hook said go.
    pub fn running(&self, tasks: &[Value], placed: &HashMap<String, String>) -> Answer {
        awaiting::awaiting(&awaiting::Ask { leaf: Path::new(self.leaf), live: self.live, tasks, placed, states: self.states,
                                            watches: list(self.mem("watches")?), pr_watches: list(self.mem("prWatches")?) },
                           &mut self.launches.borrow_mut())
    }

    /// kernel._session_awaiting for each way it was asked.
    fn session_awaiting(&self, handed: &Value) -> Answer {
        let Value::Object(asked) = handed else { return Err("asked in no way".into()) };
        let mut out = Vec::new();
        for (how, _) in asked {
            let v = match how.as_str() {
                "idle=false" => Value::Null,
                "idle=true" => {
                    let tasks = self.live_tasks()?;
                    let placed = self.placed(&tasks)?;
                    self.running(&tasks, &placed)?
                }
                _ => return Err(format!("asked with {how}")),
            };
            out.push((how.clone(), v));
        }
        Ok(Value::Object(out))
    }

    fn entry(&self) -> Option<&Entry> {
        self.files.get(Path::new(self.leaf))
    }

    fn users(&self) -> impl Iterator<Item = &Atom> {
        self.shown.turns.iter().flat_map(|t| &t.atoms).map(|a| &**a).filter(|a| a.is_user())
    }

    /// kernel._session_retrying
    pub fn session_retrying(&self) -> Answer {
        if !truthy(self.live) || text(get(self.live, "state")) != Some("retrying") {
            return Ok(Value::Null);
        }
        let mut since = Value::Null;
        for o in self.states {
            let st = get(o, "state");
            if !truthy(st) {
                continue;
            }
            if text(st) == Some("retrying") {
                if since == Value::Null {
                    since = get(o, "t").clone();
                }
            } else {
                since = Value::Null;
            }
        }
        let info = get(self.live, "retryInfo");
        let count = match get(self.live, "retryCount") {
            Value::Str(_) => return Err("a retry count that is a text".into()),
            v => int(v).unwrap_or(0),
        };
        Ok(obj(vec![("since", since), ("count", Value::Int(count)), ("max", get(info, "max").clone()), ("status", get(info, "status").clone()),
                    ("networkDown", get(info, "networkDown").clone()), ("rateLimitType", get(info, "rateLimitType").clone())]))
    }

    /// kernel._interrupting, for the click the kernel remembers (null: none).
    pub fn interrupting(&self) -> Answer {
        let clicked = self.mem("clicked")?;
        let Some(t0) = float(clicked) else { return Ok(Value::Bool(false)) };
        let inflight = get(self.live, "interrupting");
        let snap = float(get(self.live, "snapT"));
        if *inflight != Value::Null && !snap.is_some_and(|t| t < t0) {
            return Ok(Value::Bool(truthy(inflight) && self.now - t0 <= 120.0));
        }
        let landed = self.users().any(|a| a.interrupts() && a.t().as_f64() >= t0.trunc());
        Ok(Value::Bool(!landed && self.now - t0 <= 120.0))
    }

    /// kernel._warm_wanted
    pub fn warm_wanted(&self) -> Answer {
        let boot = float(self.mem("boot")?).ok_or("no boot time")?;
        let moved = [self.leaf, self.states_path, &self.goal_path].iter().any(|p| mtime(p) > boot);
        Ok(Value::Bool(moved || matches!(text(get(self.live, "state")), Some("working" | "compacting" | "retrying"))))
    }

    /// kernel._closer_pending: the newest turn has no verdict of its present size yet.
    pub fn closer_pending(&self) -> Answer {
        if !truthy(self.mem("closerOn")?) {
            return Ok(Value::Bool(false));
        }
        let Some(turn) = self.tree.turns.last() else { return Ok(Value::Bool(false)) };
        let closed = Some(get(self.store(), "closedTurns")).filter(|v| truthy(v)).unwrap_or(get(self.store(), "sweptTurns"));
        let settled = list(closed).iter().any(|c| text(c) == Some(&turn.id))
            && match get(self.store(), "closedSig") {
                Value::Object(sig) => sig.iter().find(|(k, _)| *k == turn.id).is_none_or(|(_, n)| float(n) == Some(turn.atoms.len() as f64)),
                _ => true,
            };
        Ok(Value::Bool(!settled))
    }

    /// kernel._api_error: the transcript's last word is the API's refusal. Read from the end, as far as what settles it.
    pub fn api_error(&self) -> Answer {
        let Some(e) = self.files.get(Path::new(self.leaf)) else { return Ok(Value::Null) };
        let mut refusals: Vec<Value> = Vec::new(); // the parents of the refusal records after it
        for r in back(e, e.records()) {
            let (i, o) = r?;
            match text(get(&o, "type")) {
                Some("system") if matches!(text(get(&o, "subtype")), Some("model_refusal_no_fallback" | "model_refusal_fallback")) => {
                    refusals.push(get(&o, "parentUuid").clone());
                }
                Some("user") if prompt(&o) => return Ok(Value::Null),
                Some("assistant") => match said(&o)? {
                    Said::Nothing => {}
                    Said::Output => return Ok(Value::Null),
                    Said::Error(t) => {
                        let low = t.to_lowercase();
                        let stamp = text(get(&o, "timestamp"));
                        let at = |f: fn(&str) -> Result<Option<i64>, romp_events::Refused>| match stamp {
                            Some(x) => f(x).map(|v| v.unwrap_or(0)).map_err(|e| e.0.to_string()),
                            None => Ok(0),
                        };
                        let exact = at(parse_us)?;
                        let parent = get(&o, "parentUuid").clone();
                        let category = Some(get(&o, "error")).filter(|v| truthy(v)).cloned().unwrap_or_else(|| s("unknown"));
                        let flag = |b: bool| Value::Bool(b);
                        return Ok(obj(vec![
                            ("text", s(&t)),
                            ("status", get(&o, "apiErrorStatus").clone()),
                            ("category", category),
                            ("uuid", get(&o, "uuid").clone()),
                            ("t", Value::Int(at(parse_z)?)),
                            ("tExact", Value::Float(exact as f64 / 1e6)),
                            ("tooLong", flag(low.contains("too long"))),
                            ("spendLimit", flag(spend_limit(&low))),
                            ("modelLimit", flag(model_limit(&low))),
                            ("authErr", flag(auth_error(&low))),
                            ("parentUuid", parent.clone()),
                            ("refusal", flag(refusal(&low) || refusals.contains(&parent))),
                            ("noRetry", flag(truthy(get(&o, "rompNoRetry")))),
                            ("afterRetry", flag(after_retry(e, i)?)),
                        ]));
                    }
                },
                _ => {}
            }
        }
        Ok(Value::Null)
    }

    /// kernel._stopped_on: the API error, or the start that failed, which the live row says.
    pub fn stopped(&self) -> Result<bool, String> {
        Ok(truthy(get(self.live, "launchStop")) || truthy(&self.api_error()?))
    }

    /// kernel._cap_switch_offer, over the API error above.
    pub fn cap_switch_offer(&self) -> Answer {
        let err = self.api_error()?;
        if !truthy(&err) || ["tooLong", "spendLimit", "modelLimit", "authErr", "refusal"].iter().any(|k| truthy(get(&err, k))) {
            return Ok(Value::Null);
        }
        let auth = Some(get(self.live, "authLive")).filter(|v| truthy(v)).unwrap_or(get(self.live, "auth"));
        if text(auth) != Some("login") || !truthy(self.mem("keyPresent")?) || truthy(get(self.live, "authPending")) {
            return Ok(Value::Null);
        }
        let usage = text(self.mem("usage")?).unwrap_or("");
        let Some(u) = std::fs::read(usage).ok().and_then(|b| romp_transcript::decode(&b).ok()) else { return Ok(Value::Null) };
        for k in ["five_hour", "seven_day"] {
            let w = get(&u, k);
            let reset = float(get(w, "resets_at")).unwrap_or(0.0);
            if float(get(w, "pct")).unwrap_or(0.0) >= 100.0 && reset > self.now {
                return Ok(obj(vec![("resetsAt", Value::Int(reset as i64)), ("window", s(k))]));
            }
        }
        Ok(Value::Null)
    }

    /// kernel._interrupted_by: the newest act on the thread is a stop that counts, and whose it was.
    pub fn interrupted_by(&self) -> Answer {
        let cut = self.states.iter().rev().find(|o| truthy(get(o, "machineCut")));
        let cut_t = cut.map_or(0.0, |o| float(get(o, "t")).unwrap_or(0.0));
        // an atom whose author is a null of its own is a record without text: neither a stop nor a prompt
        let users: Vec<&Atom> = self.users().filter(|a| !a.author().is_some_and(|x| x.null())).collect();
        let by = |a: &Atom, who: &str| a.author().is_some_and(|x| x.is(who));
        let machine = |i: usize| -> Result<bool, String> {
            let mut engaged = false;
            for n in &users[i + 1..] {
                if by(n, "romp") {
                    let body = n.text().map_err(|e| e.0.to_string())?;
                    if body.contains("kernel restarted and cut") || body.contains("died mid-turn") {
                        return Ok(true);
                    }
                    engaged = true;
                } else if n.interrupts() {
                    if engaged {
                        return Ok(false);
                    }
                } else if by(n, "human") {
                    return Ok(false);
                }
            }
            Ok(cut.is_some() && users[i].t().as_f64() <= cut_t)
        };
        let (mut stop, mut human) = (Num::Int(0), Num::Int(0));
        for (i, a) in users.iter().enumerate() {
            if a.interrupts() {
                if !machine(i)? && stop.py_lt(a.t()) {
                    stop = a.t();
                }
            } else if by(a, "human") && human.py_lt(a.t()) {
                human = a.t();
            }
        }
        if !human.py_lt(stop) {
            return Ok(Value::Bool(false));
        }
        // the spend guard's own record of a cut names the stop that followed it
        let mut cuts: Vec<f64> = self.states.iter().filter(|o| matches!(get(o, "spendCut"), Value::Object(_)) && truthy(get(o, "t")))
            .filter_map(|o| float(get(o, "t"))).collect();
        cuts.sort_by(f64::total_cmp);
        let prompts = |a: &Atom| by(a, "human") || by(a, "romp");
        for c in cuts.iter().map(|c| c.trunc()).filter(|c| *c > 0.0) {
            let mut hit = None;
            for (i, a) in users.iter().enumerate().filter(|(_, a)| (a.interrupts() || prompts(a)) && a.t().as_f64() >= c) {
                if a.interrupts() {
                    hit = Some(i);
                    break;
                }
                if a.t().as_f64() > c {
                    break;
                }
            }
            let Some(i) = hit else { continue };
            if users[i..].iter().take_while(|a| a.interrupts()).any(|a| num(a.t()) == num(stop)) {
                return Ok(s("spend"));
            }
        }
        Ok(Value::Bool(true))
    }

    /// Every helper's answer from here, for the part to be derived over; the kernel's own, for one refused, unless this is an `ask`,
    /// which has none.
    pub fn all(&self, handed: &Value, ask: bool) -> Result<Value, String> {
        let both = Value::Object(vec![("idle=true".into(), Value::Null), ("idle=false".into(), Value::Null)]);
        let mut out = Vec::new();
        for k in KEYS {
            let was = get(handed, k);
            match self.answer(k, if k == "sessionAwaiting" { &both } else { was }).expect("a helper of ours") {
                Ok(v) => out.push((k.to_string(), v)),
                Err(e) if ask => return Err(format!("{k}: {e}")),
                Err(_) if matches!(handed, Value::Object(o) if o.iter().any(|(n, _)| n == k)) => out.push((k.to_string(), was.clone())),
                Err(_) => {} // the part raises if it asks
            }
        }
        Ok(Value::Object(out))
    }

    /// The answer to one helper by its key in the snapshot.
    pub fn answer(&self, key: &str, handed: &Value) -> Option<Answer> {
        Some(match key {
            "sessionRetrying" => self.session_retrying(),
            "interrupting" => self.interrupting(),
            "warmWanted" => self.warm_wanted(),
            "closerPending" => self.closer_pending(),
            "apiError" => self.api_error(),
            "capSwitchOffer" => self.cap_switch_offer(),
            "interruptedBy" => self.interrupted_by(),
            "sessionAwaiting" => self.session_awaiting(handed),
            "peerAnswered" => self.waits.map(|w| w.answered(self.sid)).map_err(String::clone),
            "bgLive" => self.live_tasks().map(Value::Array),
            "bgOwnerTops" => self.live_tasks().and_then(|t| awaiting::owner_tops(&t, &self.placed(&t)?)),
            "awaitingTaskDescs" => self.awaited(),
            "bgServiceDescs" => self.split(false, awaiting::described),
            "healSessionTops" => background::session_tops(self.store(), self.entry(), &mut self.tasks.borrow_mut()),
            _ => return None,
        })
    }
}

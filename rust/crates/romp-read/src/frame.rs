//! The timeline's frame (kernel.build_timeline) over bars that are made already: the arrows between sessions
//! (_postal_messages, _bind_message_execs), the judges' band (_run_judging, _compact_judging) and the frame around them. The two
//! logs they come from only grow, so each is read here, up to the very record or byte the kernel had read; the rest is given.
use crate::{get, list, num, obj, s, text, truthy};
use romp_json::{Value, dumps, write_float};
use romp_transcript::store::Store;
use romp_views::layer7::{ramp, stops_for};
use romp_views::pystr::strip;
use romp_views::record::Num;
use std::cmp::Ordering;
use std::collections::{HashMap, HashSet};
use std::path::Path;

/// kernel._JUDGING_ROW_CAP and _JUDGING_TEXT_MAX.
const BAND_MOST: usize = 20_000;
const TEXT_MOST: usize = 90;
/// _bind_message_execs' MSG_MAX_LAG.
const LAG: i64 = 3600;
/// A log's bytes kept behind its index: its lines are folded as they are read.
const KEEP: usize = 1 << 16;

#[derive(Default)]
pub struct Logs {
    store: Option<Store>,
    mail: Mail,
    usage: Usage,
}

/// kernel._postal_log_step over the first `rows` records of one generation of the postal log.
#[derive(Default)]
struct Mail {
    at: (u64, usize),
    sent: Vec<Sent>,
    of: HashMap<String, usize>,
    read: HashMap<String, (Value, Value)>,
    ended: HashSet<String>,
    /// When the last row was sent that is not as romp writes one: no frame that could hold it is made.
    odd: Option<Num>,
}

struct Sent {
    id: String,
    from: Value,
    from_name: Option<Value>,
    to: Value,
    to_sid: Value,
    to_name: Value,
    t: Value,
    body: String,
    origin: Value,
}

/// The rows of judge-usage.jsonl that ended at or after `floor`, in the log's order. (Python lets go of rows a month older than the
/// log's last; none of those is in a horizon of two days.)
#[derive(Default)]
struct Usage {
    at: (u64, usize),
    floor: Option<Num>,
    runs: Vec<Run>,
}

struct Run {
    sid: String,
    judge: Value,
    start: Num,
    end: Num,
    sent: Value,
    recv: Value,
    /// `ms`, `in` and `out`, or why the row is not one romp writes.
    counts: Result<[i64; 3], String>,
}

/// A record of a log the kernel has read. One that is there and cannot be decoded (a lone surrogate) is a refusal, not a row less.
fn row(e: &romp_transcript::store::Entry, i: usize) -> Result<Value, String> {
    let raw = e.text(i).map_err(|e| format!("a log's line: {e}"))?;
    romp_transcript::decode(raw.trim_ascii()).map_err(|e| format!("a log's line: {}", e.reason()))
}

/// A time as romp writes one, or none.
fn time(v: &Value) -> Result<Option<Num>, String> {
    match v {
        Value::Bool(_) | Value::BigInt(_) => Err("a time of another type".into()),
        Value::Float(f) if !f.is_finite() || f.abs() > 9e15 => Err("a time past reading".into()),
        Value::Int(i) if i.unsigned_abs() > 9_000_000_000_000_000 => Err("a time past reading".into()),
        v => Ok(num(v)),
    }
}

fn first(v: &str, n: usize) -> &str {
    v.char_indices().nth(n).map_or(v, |(i, _)| &v[..i])
}

fn n(v: Num) -> Value {
    match v {
        Num::Int(i) => Value::Int(i),
        Num::Float(f) => Value::Float(f),
    }
}

fn plus(v: Num, by: i64) -> Num {
    match v {
        Num::Int(i) => Num::Int(i + by),
        Num::Float(f) => Num::Float(f + by as f64),
    }
}

/// `str(v or "")` of what is a text or nothing.
fn str_or(v: &Value) -> Result<String, String> {
    match v {
        Value::Str(t) => Ok(t.clone()),
        v if !truthy(v) => Ok(String::new()),
        _ => Err("a name or an id that is no text".into()),
    }
}

/// kernel._JUDGE_FAMILY.
fn family(judge: &Value) -> Value {
    s(match text(judge) {
        Some("gister") => "captioner",
        Some("opener" | "prompt-planner" | "placer") => "planner",
        Some("briefer" | "staller") => "distiller",
        Some("consolidator") => "grouper",
        _ => return judge.clone(),
    })
}

/// `(session, judge)`: a judge may be null, in rows older than the field.
fn whose(sid: &str, judge: &Value) -> (String, String) {
    (sid.to_string(), dumps(judge))
}

impl Mail {
    fn step(&mut self, row: &Value) -> Result<(), String> {
        let id = match get(row, "id") {
            Value::Str(id) if !id.is_empty() => id.clone(),
            v if !truthy(v) => return Ok(()),
            _ => return Err("an id that is no text".into()),
        };
        match text(get(row, "ev")) {
            Some("sent") => {
                let Value::Object(o) = row else { return Ok(()) };
                let sent = Sent {
                    from: get(row, "from_id").clone(), from_name: o.iter().find(|(k, _)| k == "from").map(|(_, v)| v.clone()),
                    to: get(row, "to_id").clone(), to_sid: get(row, "to_sid").clone(), to_name: get(row, "toName").clone(), t: get(row, "t").clone(),
                    body: first(strip(&str_or(get(row, "body"))?), 240).to_string(), origin: get(row, "originMid").clone(), id: id.clone(),
                };
                match self.of.get(&id) {
                    Some(i) => self.sent[*i] = sent,       // a dict keeps the place its key first had
                    None => {
                        self.of.insert(id, self.sent.len());
                        self.sent.push(sent);
                    }
                }
            }
            Some("exec") => {
                self.read.insert(id, (get(row, "t").clone(), get(row, "dmid").clone()));
            }
            Some("unexec") => {
                self.read.remove(&id);
            }
            Some("recall" | "bounced") => {
                self.ended.insert(id);
            }
            _ => {}
        }
        Ok(())
    }

    /// Up to record `upto`, as the kernel's own fold stood.
    fn bring(&mut self, store: &mut Store, path: &str, upto: usize) -> Result<(), String> {
        store.read(Path::new(path));
        let Some(e) = store.get(Path::new(path)) else {
            *self = Mail::default();
            return if upto == 0 { Ok(()) } else { Err("the postal log is gone".into()) };
        };
        if self.at.0 != e.generation() || self.at.1 > upto {
            *self = Mail { at: (e.generation(), 0), ..Mail::default() };
        }
        if e.records() < upto {
            return Err("the postal log is shorter than the kernel read it".into());
        }
        for i in self.at.1..upto {
            let row = row(e, i)?;
            if matches!(row, Value::Object(_)) && self.step(&row).is_err() {
                let t = num(get(&row, "t")).unwrap_or(Num::Float(f64::MAX));
                self.odd = self.odd.filter(|o| t.py_lt(*o)).or(Some(t));
            }
            self.at.1 = i + 1;
        }
        store.release(Path::new(path), KEEP);
        Ok(())
    }
}

impl Usage {
    /// Up to byte `upto`, without the rows that ended before `t0`: they are out of every later band too.
    fn bring(&mut self, store: &mut Store, path: &str, upto: u64, t0: Num) -> Result<(), String> {
        store.read(Path::new(path));
        let Some(e) = store.get(Path::new(path)) else {
            *self = Usage::default();
            return if upto == 0 { Ok(()) } else { Err("the usage log is gone".into()) };
        };
        let past = |i: usize| i > 0 && e.line(i - 1).offset() >= upto;
        if self.at.0 != e.generation() || past(self.at.1) || self.floor.is_some_and(|f| t0.py_lt(f)) {
            *self = Usage { at: (e.generation(), 0), ..Usage::default() };
        }
        if e.offset() < upto {
            return Err("the usage log is shorter than the kernel read it".into());
        }
        self.floor = Some(t0);
        self.runs.retain(|r| !r.end.py_lt(t0));
        while self.at.1 < e.records() && e.line(self.at.1).offset() < upto {
            let row = row(e, self.at.1)?;
            self.at.1 += 1;
            let Some(sid) = text(get(&row, "fsid")) else { continue };
            let (sent, recv, judge) = (get(&row, "sent"), get(&row, "recv"), get(&row, "judge"));
            let times = || Ok::<_, String>((time(sent)?, time(recv)?, time(get(&row, "t"))?));
            let (start, end, odd) = match times() {
                Ok((sent, recv, t)) => {
                    let Some(start) = sent.or(t) else { continue };
                    (start, recv.unwrap_or(start), None)
                }
                Err(why) => (t0, Num::Float(f64::MAX), Some(why)), // in every horizon: a frame with its lane is refused
            };
            if end.py_lt(t0) {
                continue;
            }
            let odd = odd.or_else(|| (text(judge).is_none() && *judge != Value::Null).then(|| "a judge that is no text".to_string()));
            let count = |k: &str| match get(&row, k) {
                Value::Float(f) if f.abs() > 9e18 => Err(format!("a run's {k} past reading")),
                v => crate::int(v).map_err(|_| format!("a run's {k} is no number")),
            };
            let counts = || odd.map_or_else(|| Ok([count("ms")?, count("in")?, count("out")?]), Err);
            self.runs.push(Run {
                sid: sid.to_string(), judge: family(judge), start, end, sent: sent.clone(), recv: recv.clone(), counts: counts(),
            });
        }
        store.release(Path::new(path), KEEP);
        Ok(())
    }
}

/// What the lanes are: every one's name, in the kernel's order, and the living.
struct Lanes<'a> {
    names: HashMap<&'a str, &'a Value>,
    live: HashSet<&'a str>,
}

/// kernel._postal_messages, before _bind_message_execs: the arrow and the name its sender's row had.
fn arrows(mail: &Mail, ask: &Value, lanes: &Lanes, t0: Num) -> Result<Vec<(Num, String, Vec<(&'static str, Value)>)>, String> {
    let (said, anchors) = (get(ask, "captions"), get(ask, "anchors"));
    let home = |sid: &str| match get(anchors, sid) {
        Value::Array(a) if a.len() == 3 => Some((&a[0], &a[1], &a[2])),
        _ => None,
    };
    if mail.odd.is_some_and(|t| !t.py_lt(t0)) {
        return Err("a mail's row of another shape".into());
    }
    let mut out = Vec::new();
    for e in &mail.sent {
        let relay = text(&e.to).is_some_and(|t| t.starts_with("peer:"));
        let (to, to_name) = if relay && truthy(&e.to_sid) { (Value::Str(str_or(&e.to_sid)?), str_or(&e.to_name)?) } else { (e.to.clone(), String::new()) };
        if !truthy(&e.from) || !truthy(&to) {
            continue;
        }
        let (Some(f), Some(t)) = (text(&e.from), text(&to)) else { return Err("an end of a message is no text".into()) };
        let local = lanes.names.contains_key(f) || lanes.names.contains_key(t) || home(f).is_some() || home(t).is_some();
        if !local || f == t || !truthy(&e.t) {
            continue;
        }
        let Some(at) = num(&e.t) else { return Err("a message's time is no number".into()) };
        if at.py_lt(t0) {
            continue;
        }
        let none = (Value::Null, Value::Null);
        let (read, dmid) = mail.read.get(&e.id).unwrap_or(&none);
        let from_name = e.from_name.clone().unwrap_or_else(|| s(""));
        let called = |sid: &str| lanes.names.get(sid).map(|v| (*v).clone());
        let reachable = lanes.live.contains(t) || home(t).is_some_and(|(p, _, _)| text(p).is_some_and(|p| lanes.live.contains(p))) || relay;
        let first_name = str_or(&e.from_name.clone().unwrap_or_else(|| called(f).unwrap_or_else(|| s(f))))?;
        let mut row = vec![
            ("id", s(&e.id)), ("fromId", s(f)), ("toId", s(t)), ("from", called(f).unwrap_or(from_name)),
            ("to", called(t).filter(truthy).unwrap_or(Value::Str(to_name))), ("sent", e.t.clone()),
            ("exec", if truthy(read) { read.clone() } else { e.t.clone() }), ("hasExec", Value::Bool(*read != Value::Null)),
            ("pending", Value::Bool(*read == Value::Null && !mail.ended.contains(&e.id) && reachable)), ("text", s(&e.body)), ("summary", get(said, &e.id).clone()),
        ];
        if truthy(dmid) {
            row.push(("dmid", dmid.clone()));
        }
        if truthy(&e.origin) {
            row.push(("originMid", Value::Str(str_or(&e.origin)?)));
        }
        for (who, id, name, pin) in [(f, "fromId", "from", "fromThreadT"), (t, "toId", "to", "toThreadT")] {
            if let Some((p, at, called)) = home(who) {
                set(&mut row, id, p.clone());
                if truthy(called) {
                    set(&mut row, name, called.clone());
                }
                row.push((pin, at.clone()));
            }
        }
        out.push((at, first_name, row));
    }
    out.sort_by(|a, b| a.0.py_cmp(b.0));
    Ok(out)
}

fn set(row: &mut [(&'static str, Value)], key: &str, to: Value) {
    if let Some(e) = row.iter_mut().find(|(k, _)| *k == key) {
        e.1 = to;
    }
}

fn of<'a>(row: &'a [(&'static str, Value)], key: &str) -> &'a Value {
    row.iter().find(|(k, _)| *k == key).map_or(&Value::Null, |(_, v)| v)
}

fn starts(bar: &Value) -> Result<Num, String> {
    num(get(bar, "start")).ok_or_else(|| "a bar without its start".to_string())
}

/// kernel._bind_message_execs: an arrow ends where the work it began starts: the bar that names the message, else the first soon
/// after it whose prompt names the sender.
fn bind(rows: &mut [(Num, String, Vec<(&'static str, Value)>)], turns: &Value, prompts: &Value) -> Result<(), String> {
    let lanes: &[(String, Value)] = if let Value::Object(o) = turns { o } else { return Err("no bars".into()) };
    let mut named: HashMap<(&str, &str), (Num, &Value)> = HashMap::new();
    for (sid, bars) in lanes {
        for bar in list(bars) {
            let mids = if truthy(get(bar, "d")) { get(bar, "d") } else { get(bar, "mids") };
            for mid in list(mids).iter().filter_map(text) {
                let at = starts(bar)?;
                let held = named.entry((mid, sid)).or_insert((at, get(bar, "start")));
                if at.py_lt(held.0) {
                    *held = (at, get(bar, "start"));
                }
            }
        }
    }
    let full: HashMap<&str, &Value> = if let Value::Object(o) = prompts { o.iter().map(|(k, v)| (k.as_str(), v)).collect() } else { HashMap::new() };
    let mut sorted: HashMap<&str, Vec<(Num, &Value)>> = HashMap::new();
    for (sent, first_name, row) in rows {
        let to = text(of(row, "toId")).unwrap_or("").to_string();
        let mut began = text(of(row, "id")).and_then(|id| named.get(&(id, to.as_str()))).map(|(_, v)| (*v).clone());
        if began.is_none()
            && let Some((sid, bars)) = lanes.iter().find(|(k, _)| *k == to)
        {
            if !sorted.contains_key(sid.as_str()) {
                let mut by = list(bars).iter().map(|b| starts(b).map(|t| (t, b))).collect::<Result<Vec<_>, _>>()?;
                by.sort_by(|a, b| a.0.py_cmp(b.0));
                sorted.insert(sid, by);
            }
            let shown = str_or(of(row, "from"))?;
            for (at, bar) in &sorted[sid.as_str()] {
                if plus(*sent, LAG).py_lt(*at) {
                    break;
                }
                let own = text(get(bar, "id")).and_then(|id| full.get(id).copied());
                let said = own.into_iter().chain([get(bar, "q"), get(bar, "prompt")]).find(|v| truthy(v)).and_then(text).unwrap_or("");
                if !at.py_lt(plus(*sent, -5)) && !said.is_empty() && (said.contains(first_name.as_str()) || said.contains(&shown)) {
                    began = Some(get(bar, "start").clone());
                    break;
                }
            }
        }
        if let Some(at) = began {
            set(row, "exec", at);
            set(row, "pending", Value::Bool(false));
        }
    }
    Ok(())
}

/// kernel._js_num: a whole number without its ".0".
fn js_num(v: Num) -> String {
    match v {
        Num::Float(f) if f.fract() == 0.0 => v.percent_d(),
        Num::Float(f) => {
            let mut t = String::new();
            write_float(&mut t, f);
            t
        }
        Num::Int(i) => i.to_string(),
    }
}

/// kernel._run_judging and _compact_judging: every judge call where it ran, with the words of the newest mark of the same judge
/// up to then, by lane; the calls still running after them.
fn band(usage: &Usage, ask: &Value, lanes: &Lanes, t0: Num) -> Result<Value, String> {
    let mut marks: HashMap<(String, String), Vec<(Num, &Value)>> = HashMap::new();
    for m in list(get(ask, "marks")) {
        let (Some(sid), Some(t)) = (text(get(m, "sid")), num(get(m, "t"))) else { return Err("a mark without its session or time".into()) };
        marks.entry(whose(sid, get(m, "judge"))).or_default().push((t, m));
    }
    marks.values_mut().for_each(|v| v.sort_by(|a, b| a.0.py_cmp(b.0)));
    let words = |key: &(String, String), upto: Num| {
        let src = marks.get(key).and_then(|v| v[..v.partition_point(|(t, _)| t.py_cmp(upto) != Ordering::Greater)].last()).map_or(&Value::Null, |(_, m)| *m);
        let kind = if *src == Value::Null { "run".to_string() } else { str_or(get(src, "kind"))? };
        Ok::<_, String>((kind, first(&str_or(get(src, "text"))?, TEXT_MOST).to_string()))
    };
    let mut out: Vec<(Num, String, Value)> = Vec::new();
    let mut entry = |sid: &str, judge: &Value, t: Num, t1: Num, (kind, said): (String, String), counts: [i64; 3], sent: &Value, recv: &Value, open: bool| {
        let name = text(judge).unwrap_or("None");
        let mut c = vec![("k", Value::Str(format!("{}\x1f{name}", js_num(t)))), ("t", n(t)), ("j", judge.clone()), ("t1", n(t1))];
        if !kind.is_empty() && kind != "run" {
            c.push(("kd", Value::Str(kind)));
        }
        if !said.is_empty() {
            c.push(("x", Value::Str(said)));
        }
        c.extend(["ms", "in", "out"].into_iter().zip(counts).filter(|(_, v)| *v != 0).map(|(k, v)| (k, Value::Int(v))));
        c.extend([("s", sent), ("r", recv)].into_iter().filter(|(_, v)| **v != Value::Null).map(|(k, v)| (k, v.clone())));
        if open {
            c.push(("u", Value::Bool(true)));
        }
        out.push((t, sid.to_string(), obj(c)));
    };
    let mut done: HashSet<(String, String, u64)> = HashSet::new();
    let bits = |v: Num| (v.as_f64() + 0.0).to_bits();
    for r in &usage.runs {
        if !lanes.names.contains_key(r.sid.as_str()) {
            continue;
        }
        let key = whose(&r.sid, &r.judge);
        let said = words(&key, plus(r.end, 1))?;
        if let Some(sent) = num(&r.sent) {
            done.insert((key.0, key.1, bits(sent)));
        }
        entry(&r.sid, &r.judge, r.start, r.end, said, r.counts.clone()?, &r.sent, &r.recv, false);
    }
    let clock = num(get(ask, "clock")).ok_or("no clock for the running calls")?;
    for run in list(get(ask, "runs")) {
        let (Some(sid), judge, Some(sent)) = (text(get(run, "fsid")), family(get(run, "judge")), num(get(run, "sent"))) else { continue };
        let key = whose(sid, &judge);
        if !lanes.names.contains_key(sid) || sent.py_lt(t0) || done.contains(&(key.0.clone(), key.1.clone(), bits(sent))) {
            continue;
        }
        entry(sid, &judge, sent, clock, words(&key, plus(clock, 1))?, [0; 3], get(run, "sent"), &Value::Null, true);
    }
    if out.len() > BAND_MOST {
        out.sort_by(|a, b| a.0.py_cmp(b.0));
        out.drain(..out.len() - BAND_MOST);
    }
    let (mut by, mut at): (Vec<(String, Vec<Value>)>, HashMap<String, usize>) = (Vec::new(), HashMap::new());
    for (_, sid, c) in out {
        let i = *at.entry(sid.clone()).or_insert_with(|| {
            by.push((sid, Vec::new()));
            by.len() - 1
        });
        by[i].1.push(c);
    }
    Ok(Value::Object(by.into_iter().map(|(k, v)| (k, Value::Array(v))).collect()))
}

/// The frame. `ask`: `now`; `t0`, where the horizon stands; `clock`, the band's own; `cmap`, a colormap's name; `lanes`, `[sid,
/// name, alive]` each; `mail`, `[path, records]`; `usage`, `[path, bytes]`; `captions` of mail by id; `anchors`, a comment
/// thread's `[parent, time, name]`; `runs`, the calls in flight; `marks`, the judges'; `turns`, the bars by lane; `prompts` by bar;
/// `keys`, the frame's in order; `frame`, the values not made here.
pub fn compose(logs: &mut Logs, ask: &Value) -> Result<Value, String> {
    let t0 = num(get(ask, "t0")).ok_or("no horizon")?;
    let lanes: Vec<(&str, &Value, bool)> = list(get(ask, "lanes")).iter().map(|l| {
        let [sid, name, live] = list(l) else { return Err("a lane is not three things") };
        Ok((text(sid).ok_or("a lane without its session")?, name, truthy(live)))
    }).collect::<Result<_, _>>()?;
    let lanes = Lanes { live: lanes.iter().filter(|l| l.2).map(|l| l.0).collect(), names: lanes.iter().map(|l| (l.0, l.1)).collect() };
    let ([mail, Value::Int(records)], [usage, Value::Int(bytes)]) = (list(get(ask, "mail")), list(get(ask, "usage"))) else {
        return Err("a log without its path and place".into());
    };
    let (Some(mail), Some(usage)) = (text(mail), text(usage)) else { return Err("a log without its path".into()) };
    let store = logs.store.get_or_insert_with(Store::new);
    logs.mail.bring(store, mail, (*records).max(0) as usize)?;
    logs.usage.bring(store, usage, (*bytes).max(0) as u64, t0)?;
    let turns = get(ask, "turns");
    let mut messages = arrows(&logs.mail, ask, &lanes, t0)?;
    bind(&mut messages, turns, get(ask, "prompts"))?;
    let messages = Value::Array(messages.into_iter().map(|(_, _, row)| obj(row)).collect());
    let mut judging = Some(band(&logs.usage, ask, &lanes, t0)?);
    let mut messages = Some(messages);
    let stops = stops_for(text(get(ask, "cmap")));
    let sweep = || Value::Array([0.12, 0.34, 0.56, 0.78, 1.0].iter().map(|v| Value::Array(ramp(*v, stops).iter().map(|c| Value::Int(*c)).collect())).collect());
    let given: HashMap<&str, &Value> = if let Value::Object(o) = get(ask, "frame") { o.iter().map(|(k, v)| (k.as_str(), v)).collect() } else { HashMap::new() };
    let mut out = Vec::new();
    for k in list(get(ask, "keys")).iter().filter_map(text) {
        let v = match k {
            "now" => get(ask, "now").clone(),
            "turns" => turns.clone(),
            "messages" => messages.take().ok_or("two of one key")?,
            "judging" => judging.take().ok_or("two of one key")?,
            "cmapGrad" => sweep(),
            k => (*given.get(k).ok_or_else(|| format!("no value for the frame's {k}"))?).clone(),
        };
        out.push((k.to_string(), v));
    }
    Ok(Value::Object(out))
}

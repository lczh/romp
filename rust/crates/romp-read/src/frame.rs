//! The timeline's frame (kernel.build_timeline) over bars that are made already: the arrows between sessions
//! (_postal_messages, _bind_message_execs), the judges' band (_run_judging, _compact_judging) and the frame around them. The two
//! logs they come from only grow, so each is read here, up to the very record or byte the kernel had read; the rest is given.
use crate::{get, list, num, obj, s, text, truthy};
use romp_json::{Value, dumps, write_float, write_str, write_value};
use romp_transcript::store::Store;
use romp_views::layer7::{ramp, stops_for};
use romp_views::pystr::strip;
use romp_views::record::Num;
use std::cmp::Ordering;
use std::collections::{HashMap, HashSet};
use std::path::Path;
use std::rc::Rc;

/// kernel._JUDGING_ROW_CAP and _JUDGING_TEXT_MAX.
const BAND_MOST: usize = 20_000;
const TEXT_MOST: usize = 90;
/// kernel.JUDGE_CAP_LIMIT: of the captioner's marks this many of a lane.
const CAPTIONS: usize = 80;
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

/// Where a text stands among a lane's words.
type Span = (u32, u32);

/// A judge's mark on a lane, as much of it as the band reads.
struct Mark {
    /// As `whose` has it.
    sid: Span,
    judge: Span,
    /// None: a verdict that was written without one, which no horizon takes in.
    t: Option<Num>,
    /// The kind, and the text cut to what is shown; None: no text at all, for a call that would show it.
    kind: Option<Span>,
    said: Option<Span>,
}

/// What a page needs of a lane: its bars as they are written, and beside them what the arrows and the band look for. The texts are one
/// block, not thousands.
#[derive(Default)]
pub struct Lane {
    bars: String,
    /// Where each bar stands among them, and its id.
    each: Vec<(Span, Option<Span>)>,
    /// Two bars have one id, or one has none: their keys depend on where the lane stands (`draw`).
    pub odd: bool,
    words: String,
    /// The judges, kinds and sessions among the words, each there once.
    known: Vec<Span>,
    /// When each bar begins, its id, and what it shows of its prompt; by time.
    begun: Vec<(Num, Span, Span)>,
    /// The first bar each message is named by.
    named: Vec<(Span, Num)>,
    /// The whole prompts by bar.
    prompts: Vec<(Span, Span)>,
    /// The captioner's marks, and the others' with the time each is chosen by (kernel._judging_assemble); None: chosen already.
    captions: Vec<Mark>,
    others: Vec<(Option<Num>, Mark)>,
}

impl Lane {
    fn word(&self, at: Span) -> &str {
        &self.words[at.0 as usize..at.1 as usize]
    }

    fn put(&mut self, word: &str) -> Result<Span, String> {
        let from = self.words.len();
        self.words.push_str(word);
        let at = |n: usize| u32::try_from(n).map_err(|_| "a lane of more than 4 GB".to_string());
        Ok((at(from)?, at(self.words.len())?))
    }

    fn once(&mut self, word: &str) -> Result<Span, String> {
        if let Some(at) = self.known.iter().find(|at| self.word(**at) == word) {
            return Ok(*at);
        }
        let at = self.put(word)?;
        self.known.push(at);
        Ok(at)
    }

    fn mark(&mut self, m: &Value) -> Result<Mark, String> {
        let (sid, t) = (text(get(m, "sid")).ok_or("a mark without its session")?, num(get(m, "t")));
        let (sid, judge) = whose(sid, get(m, "judge"));
        let kind = str_or(get(m, "kind")).ok().map(|k| self.once(&k)).transpose()?;
        let said = str_or(get(m, "text")).ok().map(|t| self.put(first(&t, TEXT_MOST))).transpose()?;
        Ok(Mark { sid: self.once(&sid)?, judge: self.once(&judge)?, t, kind, said })
    }

    /// Of its bars, and the prompts by bar.
    pub fn of(bars: &Value, prompts: &Value) -> Result<Lane, String> {
        let mut lane = Lane::default();
        if let Value::Object(p) = prompts {
            for (id, whole) in p {
                let whole = text(whole).ok_or("a prompt that is no text")?;
                let said = (lane.put(id)?, lane.put(whole)?);
                lane.prompts.push(said);
            }
        }
        let (mut named, mut ids): (HashMap<&str, usize>, HashSet<&str>) = (HashMap::new(), HashSet::new());
        lane.bars.push('[');
        for bar in list(bars) {
            if lane.bars.len() > 1 {
                lane.bars.push_str(", ");
            }
            let from = lane.bars.len();
            write_value(&mut lane.bars, bar);
            let wrote = (from, lane.bars.len());
            let at = num(get(bar, "start")).ok_or("a bar without its start")?;
            let mids = if truthy(get(bar, "d")) { get(bar, "d") } else { get(bar, "mids") };
            for mid in list(mids).iter().filter_map(text) {
                match named.get(mid) {
                    Some(&i) if at.py_lt(lane.named[i].1) => lane.named[i].1 = at,
                    Some(_) => {}
                    None => {
                        named.insert(mid, lane.named.len());
                        let word = lane.put(mid)?;
                        lane.named.push((word, at));
                    }
                }
            }
            let id = text(get(bar, "id")).unwrap_or("");
            let shown = [get(bar, "q"), get(bar, "prompt")].into_iter().find(|v| truthy(v)).and_then(text).unwrap_or("");
            let (id, shown) = (lane.put(id)?, lane.put(shown)?);
            lane.begun.push((at, id, shown));
            let own = text(get(bar, "id")).filter(|t| !t.is_empty());
            lane.odd |= own.is_none_or(|t| !ids.insert(t));
            let small = |n: usize| u32::try_from(n).map_err(|_| "a lane of more than 4 GB".to_string());
            lane.each.push(((small(wrote.0)?, small(wrote.1)?), own.map(|_| id)));
        }
        lane.bars.push(']');
        lane.begun.sort_by(|a, b| a.0.py_cmp(b.0));
        Ok(lane)
    }

    /// Its bars one by one: the id and the text.
    pub fn each(&self) -> impl ExactSizeIterator<Item = (Option<&str>, &str)> {
        self.each.iter().map(|(at, id)| (id.map(|i| self.word(i)), &self.bars[at.0 as usize..at.1 as usize]))
    }

    /// The captioner's marks, and the other judges', `[chosen by, mark]` each.
    pub fn marked(mut self, captions: &Value, others: &Value) -> Result<Lane, String> {
        for m in list(captions) {
            let m = self.mark(m)?;
            self.captions.push(m);
        }
        for p in list(others) {
            let [at, m] = list(p) else { return Err("a mark without the time it is chosen by".into()) };
            let (at, m) = (num(at).ok_or("a mark chosen by no time")?, self.mark(m)?);
            self.others.push((Some(at), m));
        }
        Ok(self)
    }

    /// Marks chosen already.
    pub fn chosen(mut self, marks: &Value) -> Result<Lane, String> {
        for m in list(marks) {
            let m = self.mark(m)?;
            self.others.push((None, m));
        }
        Ok(self)
    }

    /// kernel._judging_assemble: of the marks those since the horizon, of the captioner's the last of them.
    fn marks(&self, t0: Num) -> impl Iterator<Item = (&Lane, &Mark)> {
        let captions: Vec<&Mark> = self.captions.iter().filter(|m| m.t.is_some_and(|t| !t.py_lt(t0))).collect();
        let from = captions.len().saturating_sub(CAPTIONS);
        captions.into_iter().skip(from).chain(self.others.iter().filter(move |(at, _)| at.is_none_or(|t| !t.py_lt(t0))).map(|(_, m)| m)).map(move |m| (self, m))
    }
}

/// kernel._bind_message_execs: an arrow ends where the work it began starts: the bar that names the message, else the first soon
/// after it whose prompt names the sender.
fn bind(rows: &mut [(Num, String, Vec<(&'static str, Value)>)], page: &Page) -> Result<(), String> {
    let named: HashMap<(&str, &str), Num> = page.turns.iter().flat_map(|(sid, lane)| lane.named.iter().map(move |(mid, at)| ((lane.word(*mid), *sid), *at))).collect();
    let mut full: Option<HashMap<&str, &str>> = None;
    for (sent, first_name, row) in rows {
        let to = text(of(row, "toId")).unwrap_or("").to_string();
        let mut began = text(of(row, "id")).and_then(|id| named.get(&(id, to.as_str()))).copied();
        if began.is_none()
            && let Some((_, lane)) = page.turns.iter().find(|(sid, _)| *sid == to)
        {
            let full = full.get_or_insert_with(|| page.all().flat_map(|lane| lane.prompts.iter().map(move |(id, p)| (lane.word(*id), lane.word(*p)))).collect());
            let shown = str_or(of(row, "from"))?;
            for (at, id, q) in &lane.begun[lane.begun.partition_point(|(at, ..)| at.py_lt(plus(*sent, -5)))..] {
                if plus(*sent, LAG).py_lt(*at) {
                    break;
                }
                let said = full.get(lane.word(*id)).copied().filter(|p| !p.is_empty()).unwrap_or(lane.word(*q));
                if !said.is_empty() && (said.contains(first_name.as_str()) || said.contains(&shown)) {
                    began = Some(*at);
                    break;
                }
            }
        }
        if let Some(at) = began {
            set(row, "exec", n(at));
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
fn band<'a>(usage: &Usage, ask: &Value, made: impl Iterator<Item = (&'a Lane, &'a Mark)>, lanes: &Lanes, t0: Num) -> Result<Vec<(String, Vec<Value>)>, String> {
    let mut marks: HashMap<(&str, &str), Vec<(Num, &Lane, &Mark)>> = HashMap::new();
    for (lane, m) in made {
        marks.entry((lane.word(m.sid), lane.word(m.judge))).or_default().push((m.t.ok_or("a mark without its time")?, lane, m));
    }
    marks.values_mut().for_each(|v| v.sort_by(|a, b| a.0.py_cmp(b.0)));
    let words = |key: &(String, String), upto: Num| {
        match marks.get(&(key.0.as_str(), key.1.as_str())).and_then(|v| v[..v.partition_point(|(t, ..)| t.py_cmp(upto) != Ordering::Greater)].last()) {
            Some((_, lane, m)) => {
                let word = |at: Option<Span>| at.map(|at| lane.word(at).to_string()).ok_or("a mark's kind or text that is no text");
                Ok::<_, String>((word(m.kind)?, word(m.said)?))
            }
            None => Ok(("run".to_string(), String::new())),
        }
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
    Ok(by)
}

/// What the lanes give the page.
#[derive(Default)]
pub struct Page<'a> {
    /// `(session, name, alive)`.
    pub lanes: Vec<(&'a str, &'a Value, bool)>,
    pub turns: Vec<(&'a str, Rc<Lane>)>,
    /// Prompts and marks of all of them, where they came so.
    pub beside: Lane,
    /// The sessions' rows as text; None: the question has them.
    pub sessions: Option<String>,
}

impl<'a> Page<'a> {
    /// Of a question that says all of it: `lanes`, `[sid, name, alive]` each; `turns`, the bars by lane; `prompts` by bar; `marks`.
    pub fn of(ask: &'a Value) -> Result<Page<'a>, String> {
        let lanes = list(get(ask, "lanes")).iter().map(|l| {
            let [sid, name, live] = list(l) else { return Err("a lane is not three things") };
            Ok((text(sid).ok_or("a lane without its session")?, name, truthy(live)))
        }).collect::<Result<_, _>>()?;
        let Value::Object(turns) = get(ask, "turns") else { return Err("no bars".into()) };
        let turns = turns.iter().map(|(sid, bars)| Ok((sid.as_str(), Rc::new(Lane::of(bars, &Value::Null)?)))).collect::<Result<_, String>>()?;
        Ok(Page { lanes, turns, beside: Lane::of(&Value::Null, get(ask, "prompts"))?.chosen(get(ask, "marks"))?, sessions: None })
    }

    fn all(&self) -> impl Iterator<Item = &Lane> {
        self.turns.iter().map(|(_, lane)| &**lane).chain([&self.beside])
    }
}

/// What is made here of a page beside its lanes and rows.
pub struct Made {
    /// The arrows, and the band by lane.
    pub messages: Vec<Value>,
    pub judging: Vec<(String, Vec<Value>)>,
    pub sweep: Value,
}

/// `ask`: `now`; `t0`, where the horizon stands; `clock`, the band's own; `cmap`, a colormap's name; `mail`, `[path,
/// records]`; `usage`, `[path, bytes]`; `captions` of mail by id; `anchors`, a comment thread's `[parent, time, name]`; `runs`, the
/// calls in flight.
pub fn make(logs: &mut Logs, ask: &Value, page: &Page) -> Result<Made, String> {
    let t0 = num(get(ask, "t0")).ok_or("no horizon")?;
    let lanes = Lanes { live: page.lanes.iter().filter(|l| l.2).map(|l| l.0).collect(), names: page.lanes.iter().map(|l| (l.0, l.1)).collect() };
    let ([mail, Value::Int(records)], [usage, Value::Int(bytes)]) = (list(get(ask, "mail")), list(get(ask, "usage"))) else {
        return Err("a log without its path and place".into());
    };
    let (Some(mail), Some(usage)) = (text(mail), text(usage)) else { return Err("a log without its path".into()) };
    let store = logs.store.get_or_insert_with(Store::new);
    logs.mail.bring(store, mail, (*records).max(0) as usize)?;
    logs.usage.bring(store, usage, (*bytes).max(0) as u64, t0)?;
    let mut messages = arrows(&logs.mail, ask, &lanes, t0)?;
    bind(&mut messages, page)?;
    let messages = messages.into_iter().map(|(_, _, row)| obj(row)).collect();
    let judging = band(&logs.usage, ask, page.all().flat_map(|lane| lane.marks(t0)), &lanes, t0)?;
    let stops = stops_for(text(get(ask, "cmap")));
    let sweep = Value::Array([0.12, 0.34, 0.56, 0.78, 1.0].iter().map(|v| Value::Array(ramp(*v, stops).iter().map(|c| Value::Int(*c)).collect())).collect());
    Ok(Made { messages, judging, sweep })
}

/// The frame, as text: over what `make` asks for, `keys`, the frame's in order; `frame`, the values not made here.
pub fn compose(logs: &mut Logs, ask: &Value, page: &Page) -> Result<String, String> {
    let made = make(logs, ask, page)?;
    let mut out = String::with_capacity(page.turns.iter().map(|(_, lane)| lane.bars.len()).sum::<usize>() * 5 / 4 + (1 << 16));
    out.push('{');
    for (i, k) in list(get(ask, "keys")).iter().filter_map(text).enumerate() {
        if i > 0 {
            out.push_str(", ");
        }
        write_str(&mut out, k);
        out.push_str(": ");
        match k {
            "now" => write_value(&mut out, get(ask, "now")),
            "turns" => {
                out.push('{');
                for (i, (sid, lane)) in page.turns.iter().enumerate() {
                    if i > 0 {
                        out.push_str(", ");
                    }
                    write_str(&mut out, sid);
                    out.push_str(": ");
                    out.push_str(&lane.bars);
                }
                out.push('}');
            }
            "messages" => write_list(&mut out, &made.messages),
            "judging" => {
                out.push('{');
                for (i, (sid, calls)) in made.judging.iter().enumerate() {
                    if i > 0 {
                        out.push_str(", ");
                    }
                    write_str(&mut out, sid);
                    out.push_str(": ");
                    write_list(&mut out, calls);
                }
                out.push('}');
            }
            "cmapGrad" => write_value(&mut out, &made.sweep),
            "sessions" if page.sessions.is_some() => out.push_str(page.sessions.as_deref().unwrap_or("")),
            k => write_value(&mut out, given(ask, k)?),
        }
    }
    out.push('}');
    Ok(out)
}

fn write_list(out: &mut String, of: &[Value]) {
    out.push('[');
    for (i, v) in of.iter().enumerate() {
        if i > 0 {
            out.push_str(", ");
        }
        write_value(out, v);
    }
    out.push(']');
}

/// A value of the frame that came with the question.
pub fn given<'a>(ask: &'a Value, k: &str) -> Result<&'a Value, String> {
    let Value::Object(given) = get(ask, "frame") else { return Err("no values beside".into()) };
    given.iter().find(|(n, _)| n == k).map(|(_, v)| v).ok_or_else(|| format!("no value for the frame's {k}"))
}

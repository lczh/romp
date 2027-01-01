//! The rows of a range of turns: build_session's loop, up to where it stamps the whole list. A row's path links, previews, pins, task
//! outputs and queue ids are left out: the kernel adds them, from the disk and from its backend, to the row as it is.
use super::{text, tools};
use crate::{get, int, list, num, obj, s, text as word, truthy};
use romp_json::Value;
use romp_views::pyre::is_decimal;
use romp_views::pystr::{is_space, strip};
use romp_views::record::Num;
use std::cmp::Ordering;
use std::collections::{HashMap, HashSet};

/// A turn as the loop reads it: its times and, for one that is rendered, its atoms, whole.
pub struct Turn {
    pub t: Num,
    pub end: Num,
    pub atoms: Option<Vec<Value>>,
}

/// The kernel's notes with a time and no place in the transcript, each list by time: replies the transcript lost, storms of retries that ended
/// well or not, commands and effort changes.
pub struct Notes<'a> {
    pub orphans: &'a [Value],
    pub recoveries: &'a [Value],
    pub gaveups: &'a [Value],
    pub gestures: &'a [Value],
    pub efforts: &'a [Value],
}

pub struct Ask<'a> {
    pub turns: &'a [Turn],
    /// The atoms of a turn that is not, for what its replies say.
    pub other: &'a dyn Fn(usize) -> Vec<Value>,
    /// The commands whose live chip still stands: (its second, its text).
    pub chips: HashSet<(i64, String)>,
    /// The turns to render: from `lo`, the page's to `hi`, and to `ext` for what a late result fills in.
    pub lo: usize,
    pub hi: usize,
    pub ext: usize,
    pub notes: Notes<'a>,
    /// How far each list was read before `lo`: recoveries, gaveups, efforts, orphans, gestures.
    pub cursors: [usize; 5],
    pub last_t: Value,
    pub last_model: Value,
    /// Whether the last row before these that is no thought is an interruption, and whether a skill's call before these still wants its text.
    pub after_interrupt: bool,
    pub open_skill: bool,
    /// By record, which of its thinking blocks are notes to the person (kernel/narration.py).
    pub narration: &'a Value,
    pub landed: &'a dyn Fn(&str) -> bool,
    /// Whether the notes past the last atom are wanted too ("late"): a page has none.
    pub after: bool,
    /// Whether a prompt's row says what it was sent as ("_texts": its time and its blocks): the backend finds the queue's ids by that.
    pub texts: bool,
}

type Res<T> = Result<T, String>;

fn put(row: &mut Value, k: &str, v: Value) {
    if let Value::Object(o) = row {
        match o.iter_mut().find(|(n, _)| n == k) {
            Some((_, at)) => *at = v,
            None => o.push((k.to_string(), v)),
        }
    }
}

fn is(v: &Value, k: &str, w: &str) -> bool {
    word(get(v, k)) == Some(w)
}

/// `text[:n]`, by code points.
fn head(t: &str, n: usize) -> &str {
    t.char_indices().nth(n).map_or(t, |(i, _)| &t[..i])
}

/// `v or ""`, for what must be a text where it is anything.
fn or_blank<'v>(v: &'v Value, what: &str) -> Res<&'v str> {
    match v {
        Value::Str(t) => Ok(t),
        v if !truthy(v) => Ok(""),
        _ => Err(format!("{what} that is no text")),
    }
}

/// `b.get("text", "")` in a join: anything but a text raises in Python.
fn said<'v>(b: &'v Value) -> Res<&'v str> {
    match b {
        Value::Object(o) => match o.iter().find(|(k, _)| k == "text") {
            None => Ok(""),
            Some((_, Value::Str(t))) => Ok(t),
            Some(_) => Err("a text block whose text is none".into()),
        },
        _ => Err("a block that is no object".into()),
    }
}

/// kernel._atom_md
fn atom_md(a: &Value) -> Res<String> {
    match get(get(a, "message"), "content") {
        Value::Str(t) => Ok(t.clone()),
        Value::Array(b) => b.iter().filter(|b| is(b, "type", "text")).map(said).collect(),
        _ => Ok(String::new()),
    }
}

/// `re.sub(r"[ \t]{2,}", " ", re.sub(r"\[Image #\d+\]\s?", "", prompt)).strip()`
fn without_images(t: &str) -> String {
    let (mut out, mut rest) = (String::new(), t);
    while let Some(at) = rest.find("[Image #") {
        let digits = &rest[at + 8..];
        let after = digits.trim_start_matches(is_decimal);
        match after.strip_prefix(']').filter(|_| after.len() < digits.len()) {
            Some(a) => {
                out.push_str(&rest[..at]);
                rest = a.strip_prefix(is_space).unwrap_or(a);
            }
            None => {
                out.push_str(&rest[..at + 8]);
                rest = digits;
            }
        }
    }
    out.push_str(rest);
    let mut thin = String::with_capacity(out.len());
    let mut run = String::new();
    for c in out.chars().map(Some).chain([None]) {
        match c {
            Some(c @ (' ' | '\t')) => run.push(c),
            c => {
                thin.push_str(if run.len() > 1 { " " } else { &run });
                run.clear();
                thin.extend(c);
            }
        }
    }
    strip(&thin).to_string()
}

struct Rows<'a> {
    a: &'a Ask<'a>,
    out: Vec<Value>,
    tools: HashMap<Option<String>, usize>,
    counted: HashSet<String>,
    at: [usize; 5],
    texts: HashMap<usize, HashSet<String>>,
}

impl Rows<'_> {
    fn texts_of(&mut self, i: usize) -> Res<&HashSet<String>> {
        if !self.texts.contains_key(&i) {
            let mut got = HashSet::new();
            let other;
            let atoms = match &self.a.turns[i].atoms {
                Some(a) => a,
                None => {
                    other = (self.a.other)(i);
                    &other
                }
            };
            for a in atoms.iter().filter(|a| is(a, "type", "assistant") && !truthy(get(a, "isApiError"))) {
                let t = strip(&atom_md(a)?).to_string();
                if !t.is_empty() {
                    got.insert(t);
                }
            }
            self.texts.insert(i, got);
        }
        Ok(&self.texts[&i])
    }

    /// Whether the transcript kept this reply, in the turn around its time or beside it.
    fn kept(&mut self, t: Num, said: &str) -> Res<bool> {
        let turns = self.a.turns;
        let j = turns.iter().position(|u| t.py_cmp(if u.end.truthy() { u.end } else { u.t }) != Ordering::Greater).unwrap_or(turns.len().saturating_sub(1));
        for i in j.saturating_sub(1)..turns.len().min(j + 2) {
            if self.texts_of(i)?.iter().any(|d| d == said || d.starts_with(said) || said.starts_with(d.as_str())) {
                return Ok(true);
            }
        }
        Ok(false)
    }

    /// The notes stamped at or before `upto` that no row holds yet.
    fn notes(&mut self, upto: Num) -> Res<()> {
        let n = &self.a.notes;
        let next = |rows: &'_ [Value], at: &mut usize| -> Res<Option<(usize, Num)>> {
            let Some(row) = rows.get(*at) else { return Ok(None) };
            let t = num(get(row, "t")).ok_or("a note's time is no number")?;
            if t.py_cmp(upto) == Ordering::Greater {
                return Ok(None);
            }
            *at += 1;
            Ok(Some((*at, t)))
        };
        let key = |kind: &str, t: Num, at: usize| s(&format!("{kind}:{}:{at}", t.percent_d()));
        while let Some((at, t)) = next(n.orphans, &mut self.at[3])? {
            let o = &n.orphans[at - 1];
            let (id, md) = (or_blank(get(o, "uuid"), "a lost reply's id")?, word(get(o, "text")).ok_or("a lost reply that is no text")?);
            if (!id.is_empty() && (self.a.landed)(id)) || self.kept(t, strip(md))? {
                continue;
            }
            let of = if id.is_empty() { Value::Null } else { s(id) };
            self.out.push(obj(vec![("kind", s("assistant")), ("md", s(md)), ("orphaned", Value::Bool(true)), ("orphanOf", of), ("uuid", key("orphan", t, at)), ("ts", s(&tools::iso(t)))]));
        }
        while let Some((at, t)) = next(n.recoveries, &mut self.at[0])? {
            self.out.push(obj(vec![("kind", s("retried")), ("retries", get(&n.recoveries[at - 1], "retries").clone()), ("ts", s(&tools::iso(t))), ("uuid", key("retried", t, at))]));
        }
        while let Some((at, t)) = next(n.gaveups, &mut self.at[1])? {
            let g = &n.gaveups[at - 1];
            self.out.push(obj(vec![("kind", s("retryGaveUp")), ("retries", get(g, "retries").clone()), ("errorKind", get(g, "errorKind").clone()), ("ts", s(&tools::iso(t))), ("uuid", key("gaveup", t, at))]));
        }
        while let Some((at, t)) = next(n.gestures, &mut self.at[4])? {
            let cmd = word(get(&n.gestures[at - 1], "cmd")).ok_or("a command that is no text")?;
            // the live chip still shows it; Python compares the note's time as it is with the chip's whole second
            let live = match t {
                Num::Int(i) => self.a.chips.contains(&(i, cmd.to_string())),
                Num::Float(f) => f.fract() == 0.0 && self.a.chips.contains(&(f as i64, cmd.to_string())),
            };
            if !live {
                self.out.push(obj(vec![("kind", s("cmdGesture")), ("cmd", s(cmd)), ("ts", s(&tools::iso(t))), ("uuid", key("cmdg", t, at))]));
            }
        }
        while let Some((at, t)) = next(n.efforts, &mut self.at[2])? {
            self.out.push(obj(vec![("kind", s("effortApplied")), ("effort", get(&n.efforts[at - 1], "effort").clone()), ("ts", s(&tools::iso(t))), ("uuid", key("effort", t, at))]));
        }
        Ok(())
    }

    /// A user record that carries results: each fills its tool's row.
    fn results(&mut self, a: &Value, results: Vec<&Value>) -> Res<()> {
        let tur = get(a, "toolUseResult");
        let tur = if matches!(tur, Value::Object(_)) && truthy(tur) { Some(tur) } else { None };
        for r in results {
            let id = match get(r, "tool_use_id") {
                Value::Null => None,
                Value::Str(t) => Some(t.clone()),
                _ => return Err("a result whose tool's id is no text".into()),
            };
            let Some(row) = self.tools.get(&id).map(|i| &mut self.out[*i]) else { continue };
            let c = get(r, "content");
            let whole = word(c).map_or_else(|| romp_json::dumps(c), str::to_string);
            put(row, "output", s(head(&whole, 16000)));
            put(row, "isError", Value::Bool(truthy(get(r, "is_error"))));
            put(row, "resultUuid", get(a, "uuid").clone());
            let Some(tur) = tur else { continue };
            if matches!(word(get(row, "name")), Some("Agent" | "Task")) {
                match get(tur, "agentId") {
                    Value::Str(id) if !id.is_empty() => put(row, "agentId", s(id)),
                    v if !truthy(v) => {}
                    _ => return Err("an agent's id that is no text".into()),
                }
                if truthy(get(tur, "isAsync")) || is(tur, "status", "async_launched") {
                    put(row, "agentAsync", Value::Bool(true));
                }
            }
            if truthy(get(tur, "structuredPatch")) && truthy(get(row, "diff")) && get(tur, "filePath") == get(row, "file") {
                let rows = tools::patch_rows(get(tur, "structuredPatch"))?;
                if !rows.is_empty() {
                    put(row, "diffRows", Value::Array(rows));
                }
            }
            if truthy(get(row, "askAnswer")) && matches!(get(tur, "answers"), Value::Object(_)) {
                let mut asked = get(row, "askAnswer").clone();
                let n = tools::ask_fill_answers(&mut asked, get(tur, "answers"))?;
                put(row, "askAnswer", asked);
                if n > 0 {
                    put(row, "askAnswerFilled", Value::Bool(true));
                }
            }
        }
        Ok(())
    }

    /// A prompt, or what another session or the harness sent.
    fn prompt(&mut self, a: &Value, blocks: &[Value], ts: &Value) -> Res<()> {
        let (author, origin, uuid) = (get(a, "author"), get(a, "origin"), get(a, "uuid"));
        let human = word(author) == Some("human");
        let texts = || blocks.iter().filter(|b| is(b, "type", "text"));
        let text = if !blocks.is_empty() {
            if blocks.iter().any(|b| !matches!(b, Value::Object(_))) {
                return Err("a block that is no object".into());
            }
            strip(&texts().map(said).collect::<Res<Vec<_>>>()?.join(" ")).to_string()
        } else {
            word(get(get(a, "message"), "content")).unwrap_or("").to_string()
        };
        if text.is_empty() {
            return Ok(());
        }
        if word(author) == Some("teammate") {
            let mut said = text::parse_teammate_message(&text);
            if said.is_empty() {
                let body = match get(origin, "body") {
                    v if truthy(v) => v.clone(),
                    _ => Value::Str(text::strip_harness_preamble(&text::split_reminders(&text).0).0),
                };
                let id = [get(origin, "name"), get(origin, "from")].into_iter().find(|v| truthy(v)).cloned().unwrap_or(s(""));
                said = vec![obj(vec![("id", id), ("summary", s("")), ("body", body)])];
            }
            let mut row = obj(vec![("kind", s("teammate")), ("uuid", uuid.clone()), ("ts", ts.clone()), ("blocks", Value::Array(said))]);
            let src = text::injected_source(author, origin, &[], "")?;
            if truthy(&src) {
                put(&mut row, "source", src);
            }
            self.out.push(row);
            return Ok(());
        }
        let (mut prompt, reminders) = text::split_reminders(&text);
        let mut preamble = String::new();
        if !human {
            (prompt, preamble) = text::strip_harness_preamble(&prompt);
        }
        let images = text::user_images(blocks, &prompt, human)?;
        if !images.is_empty() && !prompt.is_empty() {
            prompt = without_images(&prompt);
        }
        let (mut goal, mut quote) = (None, None);
        if human {
            prompt = text::strip_fork_opener(&prompt);
            let (g, body, is, ctx) = text::split_followup(&prompt);
            (goal, quote) = (g, ctx);
            if is {
                prompt = body;
            }
        }
        if prompt.is_empty() && reminders.is_empty() && images.is_empty() {
            return Ok(());
        }
        let mut row = obj(vec![("kind", s("user")), ("md", s(&prompt)), ("uuid", uuid.clone()), ("ts", ts.clone()), ("human", Value::Bool(human || !images.is_empty())),
                               ("reminders", Value::Array(reminders.iter().map(|r| s(r)).collect()))]);
        let yes = Value::Bool(true);
        let src = text::injected_source(author, origin, &reminders, &preamble)?;
        if truthy(&src) {
            put(&mut row, "source", src);
        }
        if !preamble.is_empty() {
            put(&mut row, "preamble", s(&preamble));
        }
        if truthy(get(a, "absorbed")) {
            put(&mut row, "absorbed", yes.clone());
            if truthy(get(a, "sentAt")) {
                put(&mut row, "sentAt", Value::Int(int(get(a, "sentAt"))?));
            }
        }
        let id = word(uuid).unwrap_or("");
        if self.a.texts && !id.is_empty() && !id.starts_with("echo:") && !truthy(get(a, "_echo_text")) {
            let mut sent: Vec<&str> = texts().map(said).collect::<Res<_>>()?;
            sent.retain(|t| !strip(t).is_empty());
            let sent = if sent.is_empty() { vec![text.as_str()] } else { sent };
            put(&mut row, "_texts", Value::Array(vec![get(a, "t").clone(), Value::Array(sent.into_iter().map(s).collect())]));
        }
        let pieces: Vec<Value> = texts().map(|b| Ok(text::echo_text_key(said(b)?))).collect::<Res<Vec<_>>>()?.into_iter().filter(|t| !t.is_empty()).map(Value::Str).collect();
        if pieces.len() >= 2 {
            put(&mut row, "blocks", Value::Array(pieces));
        }
        if strip(&prompt).starts_with("[Request interrupted by user") {
            put(&mut row, "interruptMarker", yes.clone());
        }
        if truthy(get(a, "dropped")) && truthy(get(a, "_echo_text")) {
            put(&mut row, "undelivered", yes.clone());
            put(&mut row, "echoT", get(a, "t").clone());
        }
        if goal.is_some() || (human && text.contains("romp-goal-id")) {
            put(&mut row, "followUp", yes.clone());
            if let Some(g) = goal.filter(|g| !g.is_empty()) {
                put(&mut row, "goal", s(&g));
            }
            if let Some(c) = quote.filter(|c| !c.is_empty()) {
                put(&mut row, "fuCtx", s(&c));
            }
        }
        if human && text.contains("<!-- romp-canned: continue -->") {
            put(&mut row, "canned", s("continue"));
        }
        if human && let Some(tag) = text::msg_tag(&text) {
            put(&mut row, "tag", s(&tag));
        }
        if word(author) == Some("romp") {
            put(&mut row, "romp", yes.clone());
            if truthy(get(a, "rompAuto")) {
                put(&mut row, "rompAuto", yes.clone());
            }
            if text.contains("<!-- romp-system -->") {
                put(&mut row, "rompSystem", yes.clone());
                if let Some(g) = text::romp_system_gist(&text)?.filter(|g| !g.is_empty()) {
                    put(&mut row, "gist", s(&g));
                }
                if text::spend_ceiling(&text) {
                    put(&mut row, "spendGuard", yes);
                }
            }
        }
        if !images.is_empty() {
            put(&mut row, "images", Value::Array(images));
        }
        self.out.push(row);
        Ok(())
    }

    /// The thinking a message cost, on the first row that tells of it.
    fn tokens(&mut self, msg: &Value) -> Res<i64> {
        match word(get(msg, "id")) {
            Some(id) if !id.is_empty() && self.counted.insert(id.to_string()) => tools::thinking_tokens(msg),
            _ => Ok(0),
        }
    }

    fn reply(&mut self, a: &Value, blocks: &[Value], ts: &Value) -> Res<()> {
        let (msg, uuid) = (get(a, "message"), get(a, "uuid"));
        if truthy(get(a, "skillMd")) {
            let row = self.out.iter_mut().rev().find(|r| is(r, "kind", "tool") && is(r, "name", "Skill") && !truthy(get(r, "skillMd")));
            match row {
                Some(r) => put(r, "skillMd", get(a, "skillMd").clone()),
                None if self.a.open_skill => return Err("a skill's text whose call is in an earlier turn".into()),
                None => {}
            }
            return Ok(());
        }
        let marked = word(uuid).map(|u| list(get(self.a.narration, u))).unwrap_or(&[]);
        let mut nth = -1;
        for b in blocks {
            match word(get(b, "type")) {
                Some("thinking") => {
                    nth += 1;
                    let thought = or_blank(get(b, "thinking"), "a thought")?;
                    let blank = strip(thought).is_empty();
                    let note = !blank && marked.contains(&Value::Int(nth));
                    let mut row = if note {
                        obj(vec![("kind", s("assistant")), ("md", s(thought)), ("uuid", uuid.clone()), ("ts", ts.clone()), ("narration", Value::Bool(true))])
                    } else {
                        let given = if matches!(b, Value::Object(o) if o.iter().any(|(k, _)| k == "thinking")) { get(b, "thinking").clone() } else { s("") };
                        obj(vec![("kind", s("thinking")), ("text", given), ("encrypted", Value::Bool(truthy(get(b, "signature")) && blank)), ("uuid", uuid.clone()), ("ts", ts.clone())])
                    };
                    let n = self.tokens(msg)?;
                    if n != 0 {
                        put(&mut row, "thinkTokens", Value::Int(n));
                    }
                    self.out.push(row);
                }
                Some("text") => {
                    let mut t = said(b)?.to_string();
                    if strip(&t).is_empty() {
                        continue;
                    }
                    let command = truthy(get(a, "command"));
                    if command {
                        t = text::strip_hook_notices(&t);
                        if t.is_empty() || strip(&t).to_lowercase() == "compacted" {
                            continue;
                        }
                    }
                    if truthy(get(a, "isApiError")) {
                        self.out.push(obj(vec![("kind", s("apiErrorNote")), ("md", s(&t)), ("status", get(a, "apiErrorStatus").clone()), ("uuid", uuid.clone()), ("ts", ts.clone())]));
                        continue;
                    }
                    let mut row = obj(vec![("kind", s("assistant")), ("md", s(&t)), ("uuid", uuid.clone()), ("ts", ts.clone())]);
                    if command {
                        put(&mut row, "command", Value::Bool(true));
                    }
                    // the row before these, where nothing here but thoughts came yet
                    let bare = self.out.iter().all(|r| is(r, "kind", "thinking"));
                    let settle = tools::interrupt_settle(&self.out, &t, word(get(msg, "model")))
                        || (bare && self.a.after_interrupt && strip(&t) == "No response requested.");
                    if settle {
                        put(&mut row, "interruptSettle", Value::Bool(true));
                    }
                    self.out.push(row);
                }
                Some("tool_use") if !matches!(word(get(b, "name")), Some("TaskCreate" | "TaskUpdate")) => {
                    let id = match get(b, "id") {
                        Value::Null => None,
                        Value::Str(t) => Some(t.clone()),
                        _ => return Err("a tool's id that is no text".into()),
                    };
                    self.tools.insert(id, self.out.len());
                    self.out.push(tools::tool_row(b, uuid, word(ts))?);
                }
                _ => {}
            }
        }
        Ok(())
    }

    fn system(&mut self, a: &Value, ts: &Value) {
        let (uuid, meta) = (get(a, "uuid"), get(a, "compact_metadata"));
        let or = |k: &str, d: &str| if truthy(get(a, k)) { get(a, k).clone() } else { s(d) };
        match word(get(a, "subtype")) {
            Some("compact_boundary") => self.out.push(obj(vec![
                ("kind", s("compact")), ("uuid", uuid.clone()), ("ts", ts.clone()), ("trigger", get(meta, "trigger").clone()), ("preTokens", get(meta, "pre_tokens").clone()),
                ("postTokens", get(meta, "post_tokens").clone()), ("summary", get(a, "summary").clone()),
            ])),
            Some("model_refusal_fallback") => self.out.push(obj(vec![
                ("kind", s("modelFallback")), ("uuid", uuid.clone()), ("ts", ts.clone()), ("from", or("fallback_from", "")), ("to", or("fallback_to", "")), ("md", or("content", "")),
                ("category", or("refusal_category", "")), ("explanation", or("refusal_explanation", "")), ("scope", or("scope", "session")),
            ])),
            _ => {}
        }
    }
}

/// `{"events", "starts": where each turn's begin, "page": where the turns past `hi` begin (null: none), "last_t", "last_model", "cursors"}`
pub fn rows(a: &Ask) -> Res<Value> {
    let mut r = Rows { a, out: vec![], tools: HashMap::new(), counted: HashSet::new(), at: a.cursors, texts: HashMap::new() };
    let (mut last_t, mut last_model, mut starts, mut page) = (a.last_t.clone(), a.last_model.clone(), Vec::new(), Value::Null);
    for i in a.lo..a.ext.min(a.turns.len()) {
        if i == a.hi {
            page = Value::Int(r.out.len() as i64);
        }
        starts.push(Value::Int(r.out.len() as i64));
        for x in a.turns[i].atoms.as_deref().ok_or("a turn to render without its atoms")? {
            let t = get(x, "t");
            let ts = if truthy(t) { s(&tools::iso(num(t).ok_or("an atom's time is no number")?)) } else { Value::Null };
            if truthy(t) {
                r.notes(num(t).expect("just read"))?;
                last_t = t.clone();
            }
            let msg = get(x, "message");
            let blocks = list(get(msg, "content"));
            match word(get(x, "type")) {
                Some("user") => {
                    let results: Vec<&Value> = blocks.iter().filter(|b| is(b, "type", "tool_result")).collect();
                    if results.is_empty() { r.prompt(x, blocks, &ts)? } else { r.results(x, results)? }
                }
                Some("assistant") => {
                    if truthy(get(msg, "model")) {
                        last_model = get(msg, "model").clone();
                    }
                    r.reply(x, blocks, &ts)?;
                }
                Some("system") => r.system(x, &ts),
                _ => {}
            }
        }
    }
    let at = r.at.iter().map(|n| Value::Int(*n as i64)).collect();
    let made = r.out.len();
    if a.after {
        r.notes(Num::Float(f64::INFINITY))?;
    }
    let late = r.out.split_off(made);
    Ok(obj(vec![("events", Value::Array(r.out)), ("late", Value::Array(late)), ("starts", Value::Array(starts)), ("page", page), ("last_t", last_t), ("last_model", last_model), ("cursors", Value::Array(at))]))
}

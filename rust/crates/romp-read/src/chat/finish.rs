//! What build_session does to a range's rows once the loop has made them: the stamps the kernel holds of the agents, mail in place of
//! the tool calls and prompts that carried it, why a stop came, where each row stands on the timeline, and a page's own end.
//! What is only in the kernel's memory or its backend comes along as plain facts: the agents' stamps, the mail log's rows, names and
//! colors, whether the turn is open, the fork's cut.
use super::book::Book;
use super::tools;
use crate::{get, list, num, obj, put, s, text, truthy};
use romp_events::pytime::parse_z;
use romp_events::tree::Tree;
use romp_json::Value;
use romp_views::pyre::is_word;
use romp_views::pystr::{is_space, skip_space, strip};
use romp_views::record::Num;
use romp_views::snapshot::Store;
use romp_views::tree as t;
use romp_views::{layer2, layer3};
use std::cmp::Ordering;
use std::collections::{HashMap, HashSet};

type Res<T> = Result<T, String>;

pub struct Ask<'a> {
    /// `{"agents", "cuts", "open", "seams", "mail", "streamed", "branch"}`
    pub facts: &'a Value,
    pub sid: &'a str,
    pub tree: &'a Tree,
    pub typed: &'a [t::Turn],
    pub seams: &'a Store,
    /// The turns the rows are of; `page`: they are a page's, which ends at `hi`.
    pub lo: usize,
    pub hi: usize,
    pub ext: usize,
    pub page: bool,
    /// Where each turn's rows begin.
    pub starts: &'a [usize],
    /// The mail log, where its rows do not come along with the facts.
    pub book: Option<&'a Book>,
}

fn is(v: &Value, k: &str, w: &str) -> bool {
    text(get(v, k)) == Some(w)
}

/// `v or ""`, of a text.
fn or_blank<'v>(v: &'v Value, what: &str) -> Res<&'v str> {
    if truthy(v) { text(v).ok_or_else(|| format!("{what} that is no text")) } else { Ok("") }
}

/// em.POSTAL_RE.findall: `<!--\s*romp-msg-id:\s*(\S+?)\s*-->`
pub fn mail_ids(t: &str) -> Vec<&str> {
    let (mut out, mut from) = (vec![], 0);
    while let Some(at) = t[from..].find("<!--") {
        let open = from + at + 4;
        from = open;
        let Some(r) = skip_space(&t[open..]).strip_prefix("romp-msg-id:").map(skip_space) else { continue };
        for (i, c) in r.char_indices() {
            if is_space(c) {
                break;
            }
            let end = i + c.len_utf8();
            if let Some(rest) = skip_space(&r[end..]).strip_prefix("-->") {
                out.push(&r[..end]);
                from = t.len() - rest.len();
                break;
            }
        }
    }
    out
}

const KINDS: [&str; 3] = ["delegate", "coordinate", "question"];

/// kernel._postal_intent; the pattern is `<!--\s*romp-msg-kind:\s*(delegate|coordinate|question)\s*-->`.
pub fn intent(kind: &Value, body: &str) -> Res<String> {
    let k = strip(or_blank(kind, "a message's kind")?).to_lowercase();
    if KINDS.contains(&k.as_str()) {
        return Ok(k);
    }
    for (at, _) in body.match_indices("<!--") {
        let Some(r) = skip_space(&body[at + 4..]).strip_prefix("romp-msg-kind:").map(skip_space) else { continue };
        if let Some(k) = KINDS.iter().find(|k| r.strip_prefix(**k).is_some_and(|r| skip_space(r).starts_with("-->"))) {
            return Ok(k.to_string());
        }
    }
    Ok(String::new())
}

/// `\s+`
fn spaced(t: &str) -> Option<&str> {
    let r = skip_space(t);
    (r.len() < t.len()).then_some(r)
}

/// kernel._CLI_SEND_RE.search: the kind, the peer and the rest of the command.
pub fn cli_send(t: &str) -> Option<(Option<&str>, &str, &str)> {
    let peer = |r| -> Option<(&str, &str)> {
        let r: &str = r;
        let n = r.find(|c: char| !(c.is_ascii_alphanumeric() || "._-".contains(c))).unwrap_or(r.len());
        let (who, rest) = r.split_at(n);
        let body = spaced(rest)?;
        if who.is_empty() {
            return None;
        }
        if !body.is_empty() {
            return Some((who, body));
        }
        // nothing but spaces: the pattern gives the last one back as the body
        let last = rest.char_indices().last().filter(|(i, _)| *i > 0)?;
        Some((who, &rest[last.0..]))
    };
    t.match_indices("romp").find_map(|(at, _)| {
        if t[..at].chars().next_back().is_some_and(is_word) {
            return None;
        }
        let r = spaced(&t[at + 4..])?;
        let r = spaced(r.strip_prefix("--").unwrap_or(r).strip_prefix("mail")?)?;
        let r = spaced(r.strip_prefix("send")?)?;
        let with = r.strip_prefix("--kind").and_then(spaced).and_then(|r| KINDS.iter().find_map(|k| Some((*k, spaced(r.strip_prefix(*k)?)?))));
        with.and_then(|(k, r)| peer(r).map(|(p, b)| (Some(k), p, b))).or_else(|| peer(r).map(|(p, b)| (None, p, b)))
    })
}

/// kernel._shell_unquote
pub fn unquote(t: &str) -> Option<String> {
    let t = strip(t);
    let body = |r: &str, q: char| -> Option<String> {
        let mut out = String::new();
        let mut it = r.char_indices();
        while let Some((i, c)) = it.next() {
            if c == q {
                return strip(&r[i + 1..]).is_empty().then_some(out);
            }
            if c == '\\' && q == '"' {
                let (_, n) = it.next()?;
                if !"$`\"\\\n".contains(n) {
                    out.push('\\');
                }
                out.push(n);
            } else {
                out.push(c);
            }
        }
        None
    };
    match t.chars().next()? {
        '"' => body(&t[1..], '"'),
        '\'' => body(&t[1..], '\''),
        _ => (!t.contains(|c| "|&;<>$`\"'\\".contains(c))).then(|| t.to_string()),
    }
}

/// `re.search(words, t, re.I)`, of plain words: the letters beyond ASCII that match an ASCII one without its case are folded with it.
fn says(t: &str, words: &[&str]) -> bool {
    let low: String = t.chars().map(|c| match c {
        '\u{17f}' => 's',
        '\u{212a}' => 'k',
        '\u{130}' | '\u{131}' => 'i',
        c => c.to_ascii_lowercase(),
    }).collect();
    words.iter().any(|w| low.contains(w))
}

/// Whether a tool is this one, bare or behind an MCP server's prefix: `(?:^|__)name$`.
fn tool(name: &str, which: &str) -> bool {
    let n = name.strip_suffix('\n').unwrap_or(name);
    n.strip_suffix(which).is_some_and(|r| r.is_empty() || r.ends_with("__"))
}

/// kernel._bash_command
fn command(input: &str) -> Res<String> {
    Ok(match read(input)? {
        Some(v) if text(get(&v, "command")).is_some() => text(get(&v, "command")).unwrap_or("").to_string(),
        _ => input.to_string(),
    })
}

/// `json.loads`; None where it raises.
fn read(t: &str) -> Res<Option<Value>> {
    use romp_transcript::DecodeError::*;
    match romp_transcript::decode(t.as_bytes()) {
        Ok(v) => Ok(Some(v)),
        Err(Syntax(_)) => Ok(None),
        Err(e) => Err(format!("a tool's input: {}", e.reason())),
    }
}

/// kernel._CLI_MAIL_READ_RE.search
pub fn cli_read(t: &str) -> bool {
    t.match_indices("romp").any(|(at, _)| {
        let before = t[..at].trim_end_matches(is_space);
        let begins = before.is_empty() || before.ends_with([';', '&', '|']) || t[before.len()..at].contains('\n');
        let r = &t[at + 4..];
        let mail = r.strip_prefix("-postal-service").or_else(|| {
            let r = spaced(r)?;
            r.strip_prefix("--").unwrap_or(r).strip_prefix("mail")
        });
        begins && mail.and_then(spaced).is_some_and(|r| {
            ["inbox", "recv", "peek", "drain"].iter().any(|w| r.strip_prefix(w).is_some_and(|r| !r.starts_with(is_word)))
        })
    })
}

/// kernel._reads_mail
pub fn reads_mail(row: &Value) -> Res<bool> {
    if !is(row, "kind", "tool") {
        return Ok(false);
    }
    let name = or_blank(get(row, "name"), "a tool's name")?;
    if tool(name, "check_inbox") {
        return Ok(true);
    }
    let input = or_blank(get(row, "input"), "a tool's input")?;
    Ok(name == "Bash" && input.contains("romp") && cli_read(&command(input)?))
}

struct Mail<'a> {
    facts: &'a Value,
    sid: &'a str,
    book: Option<&'a Book>,
}

impl Mail<'_> {
    fn of(&self, table: &str, key: &str) -> &Value {
        get(get(self.facts, table), key)
    }

    fn letter(&self, id: &str) -> Res<Value> {
        match self.book {
            Some(b) => Ok(b.letter(id)?.unwrap_or(Value::Null)),
            None => Ok(self.of("index", id).clone()),
        }
    }

    /// kernel._postal_out_card, of a send_message call.
    fn tool_card(&self, row: &Value) -> Res<Option<Value>> {
        let Some(args) = read(or_blank(get(row, "input"), "a tool's input")?)? else { return Ok(None) };
        let (Some(to), Some(body)) = (text(get(&args, "to")), text(get(&args, "body"))) else { return Ok(None) };
        let parked = or_blank(get(row, "output"), "a tool's output")?.to_lowercase().contains("parked");
        let status = if truthy(get(row, "isError")) { Value::Null } else { s(if parked { "parked" } else { "delivered" }) };
        self.out(row, to, body, get(&args, "kind"), status).map(Some)
    }

    /// kernel._cli_send_card, of a `romp mail send`.
    fn cli_card(&self, row: &Value) -> Res<Option<Value>> {
        let input = or_blank(get(row, "input"), "a tool's input")?;
        if !input.contains("mail") {
            return Ok(None);
        }
        let Some((kind, peer, rest)) = cli_send(input) else { return Ok(None) };
        let Some(body) = unquote(rest).filter(|b| !strip(b).is_empty()) else { return Ok(None) };
        let out = or_blank(get(row, "output"), "a tool's output")?;
        if truthy(get(row, "isError")) || !says(out, &["delivered to", "parked as a handoff"]) {
            return Ok(None);
        }
        let status = s(if says(out, &["parked"]) { "parked" } else { "delivered" });
        self.out(row, peer, &body, &kind.map_or(Value::Null, s), status).map(Some)
    }

    /// An outgoing card, joined to its row in the log by its text and the nearest time.
    fn out(&self, row: &Value, to: &str, body: &str, kind: &Value, status: Value) -> Res<Value> {
        let mut card = obj(vec![("kind", s("postal-service")), ("direction", s("out")), ("peer", s(to)), ("color", self.of("byName", to).clone()), ("body", s(body)),
                                ("intent", s(&intent(kind, body)?)), ("status", status), ("ts", get(row, "ts").clone()), ("uuid", get(row, "uuid").clone())]);
        let all = self.book.map_or_else(|| Ok(list(self.of("bodies", body)).to_vec()), |b| b.of_words(body))?;
        if all.is_empty() {
            return Ok(card);
        }
        let at = parse_z(or_blank(get(row, "ts"), "a row's time")?).map_err(|e| e.0.to_string())?.unwrap_or(0);
        let mut recs = Vec::new(); // each with how far in time it is; without a time to go by they are all as near
        for r in &all {
            let d = if at == 0 { 0.0 } else { (num(get(r, "t")).ok_or("a message's time is no number held here")?.as_f64() - at as f64).abs() };
            if d.is_nan() {
                return Err("a message's time that is no time".into());
            }
            recs.push((d, r));
        }
        let near = recs.iter().map(|r| r.0).fold(f64::INFINITY, f64::min);
        recs.retain(|r| r.0 <= near + 60.0);
        // the same words to several sessions are several letters: those to this peer, by id or name, else by a short id or a name without
        // its host, or all of them when none is
        let bare = to.rsplit(':').next().unwrap_or("");
        let rank = |r: &Value| {
            let (id, far) = (text(get(r, "toId")).unwrap_or(""), text(get(r, "toName")).unwrap_or(""));
            let own = text(self.of("names", id));
            let is_short = bare.chars().count() > 7 && id.starts_with(bare);
            match () {
                _ if id == to || far == to || own == Some(to) => 0,
                _ if far.rsplit(':').next() == Some(bare) || own == Some(bare) || is_short => 1,
                _ => 2,
            }
        };
        let best = recs.iter().map(|r| rank(r.1)).min();
        recs.retain(|r| Some(rank(r.1)) == best);
        let rec = if at == 0 { recs[recs.len() - 1].1 } else { recs.iter().fold(recs[0], |a, b| if b.0 < a.0 { *b } else { a }).1 };
        put(&mut card, "mid", get(rec, "id").clone());
        let said = self.of("captions", text(get(rec, "id")).ok_or("a message's id that is no text")?);
        if truthy(said) {
            put(&mut card, "summary", said.clone());
        }
        let mut receipt = obj(vec![]);
        for k in ["read", "relayed", "bounced", "recalled"] {
            if truthy(get(rec, k)) {
                put(&mut receipt, k, get(rec, k).clone());
            }
        }
        if truthy(get(rec, "bouncedWhy")) {
            put(&mut receipt, "why", get(rec, "bouncedWhy").clone());
        }
        if text(get(rec, "toId")).is_some_and(|t| t.starts_with("peer:")) {
            put(&mut receipt, "remote", Value::Bool(true));
        }
        if truthy(&receipt) && *get(&card, "status") != Value::Null {
            put(&mut card, "receipt", receipt);
        }
        Ok(card)
    }

    /// An arrived message's card.
    fn arrived(&self, row: &Value, rec: &Value) -> Res<Value> {
        let from = or_blank(get(rec, "fromId"), "a sender's id")?;
        let host = or_blank(get(rec, "fromHost"), "a sender's host")?;
        let mut who = or_blank(get(rec, "from"), "a sender's name")?.to_string();
        if matches!(who.as_str(), "" | "?" | "unknown") {
            who = or_blank(self.of("names", from), "a session's name")?.to_string();
            if who.is_empty() {
                let short: String = from.chars().take(8).collect();
                who = format!("{host}{}{}", if host.is_empty() { "" } else { ":" }, if from.is_empty() { "?" } else { &short });
            }
        }
        let or_null = |v: &Value| if truthy(v) { v.clone() } else { Value::Null };
        let id = text(get(rec, "id")).ok_or("a message's id that is no text")?;
        let body = or_blank(get(rec, "body"), "a message's text")?;
        let mut card = obj(vec![("kind", s("postal-service")), ("direction", s("in")), ("peer", s(&who)), ("color", if from.is_empty() { Value::Null } else { self.of("colors", from).clone() }),
                                ("body", get(rec, "body").clone()), ("summary", self.of("captions", id).clone()), ("intent", s(&intent(get(rec, "kind"), body)?)), ("mid", s(id)),
                                ("t", or_null(get(rec, "t"))), ("park", get(rec, "park").clone()), ("ts", get(row, "ts").clone()), ("uuid", get(row, "uuid").clone())]);
        if *get(rec, "fromHost") != Value::Null {
            put(&mut card, "peerHost", get(rec, "fromHost").clone());
        }
        Ok(card)
    }

    /// kernel._hydrate_postal. With each row, its place among those given while it is still that very row.
    fn hydrate(&self, rows: Vec<Value>) -> Res<Vec<(Value, Option<usize>)>> {
        let mut out = Vec::with_capacity(rows.len());
        for (i, mut row) in rows.into_iter().enumerate() {
            if is(&row, "kind", "tool") {
                let name = or_blank(get(&row, "name"), "a tool's name")?;
                let card = if tool(name, "send_message") { self.tool_card(&row)? } else if name == "Bash" { self.cli_card(&row)? } else { None };
                if let Some(card) = card {
                    out.push((card, None));
                    continue;
                }
            }
            let said = if is(&row, "kind", "user") { get(&row, "md") } else if reads_mail(&row)? { get(&row, "output") } else { &Value::Null };
            let ids: Vec<String> = mail_ids(or_blank(said, "a row's text")?).into_iter().map(str::to_string).collect();
            if ids.is_empty() {
                out.push((row, Some(i)));
                continue;
            }
            let mut recs: Vec<Value> = Vec::new();
            for m in &ids {
                let rec = self.letter(m)?;
                let to = or_blank(get(&rec, "toId"), "a message's recipient")?;
                if rec != Value::Null && (to.is_empty() || self.sid.is_empty() || to == self.sid) {
                    recs.push(rec);
                }
            }
            if recs.len() == ids.len() {
                for rec in &recs {
                    out.push((self.arrived(&row, rec)?, None));
                }
                continue;
            }
            put(&mut row, "mid", s(&ids[0]));
            put(&mut row, "mids", Value::Array(ids.into_iter().map(Value::Str).collect()));
            out.push((row, None));
        }
        Ok(out)
    }
}

/// kernel._last_stop_iso
fn last_stop(tree: &Tree) -> Res<String> {
    let field = |a: &romp_events::tree::Atom, k: &str| a.rec.get(k).map_or(Value::Null, |v| v.value());
    for turn in tree.turns.iter().rev().filter(|t| !t.echo) {
        let mut best = Num::Int(0);
        for a in &turn.atoms {
            if (text(&field(a, "type")) == Some("idle")) || turn.ended {
                let t = field(a, "t");
                let t = if truthy(&t) { num(&t).ok_or("an atom's time is no number")? } else { Num::Int(0) };
                if t.py_cmp(best) == Ordering::Greater {
                    best = t;
                }
            }
        }
        if best.truthy() {
            return Ok(tools::iso(best));
        }
    }
    Ok(String::new())
}

/// The rows as the chat shows them. `rows`: the loop's, with the notes that come after the last of them.
pub fn finish(a: &Ask, mut rows: Vec<Value>) -> Res<Vec<Value>> {
    for one in list(get(a.facts, "agents")) {
        let [at, stamps] = list(one) else { return Err("an agent's stamps without their row".into()) };
        let row = num(at).and_then(|n| rows.get_mut(n.as_f64() as usize)).ok_or("an agent's row that is not there")?;
        if let Value::Object(o) = stamps {
            o.iter().for_each(|(k, v)| put(row, k, v.clone()));
        }
    }
    if a.book.is_some() {
        // the kernel stamps the agents of a page that is shown: of several calls under one id the last alone, be it past the page's end, be it
        // one the mail replaces below
        let mut last: HashMap<Option<String>, usize> = HashMap::new();
        let id = |r: &Value| text(get(r, "toolUseId")).map(str::to_string);
        last.extend(rows.iter().enumerate().filter(|(_, r)| is(r, "kind", "tool")).map(|(i, r)| (id(r), i)));
        for (i, r) in rows.iter_mut().enumerate() {
            if is(r, "kind", "tool") && matches!(text(get(r, "name")), Some("Agent" | "Task")) && last.get(&id(r)) != Some(&i) {
                put(r, "_past", Value::Bool(true));
            }
        }
    }
    // which turn each row was made in; a row the mail replaced is found by its record
    let turn_of = |i: usize| (a.lo + a.starts.partition_point(|s| *s <= i)).saturating_sub(1).max(a.lo);
    let mut by_uuid: HashMap<String, usize> = HashMap::new();
    for (i, r) in rows.iter().enumerate() {
        if let Some(u) = text(get(r, "uuid")).filter(|u| !u.is_empty()) {
            by_uuid.entry(u.to_string()).or_insert_with(|| turn_of(i));
        }
    }
    let mut rows: Vec<Value> = Mail { facts: get(a.facts, "mail"), sid: a.sid, book: a.book }.hydrate(rows)?.into_iter().map(|(mut r, at)| {
        let turn = at.map(turn_of).or_else(|| text(get(&r, "uuid")).and_then(|u| by_uuid.get(u).copied()));
        put(&mut r, "_turn", turn.map_or(Value::Null, |t| Value::Int(t as i64)));
        r
    }).collect();
    tools::stamp_interrupt_causes(&mut rows, list(get(a.facts, "cuts")))?;
    let turns: Vec<Option<usize>> = rows.iter_mut().map(|r| {
        let Value::Object(o) = r else { return None };
        let at = o.iter().position(|(k, _)| k == "_turn")?;
        if let (_, Value::Int(t)) = o.remove(at) { Some(t as usize) } else { None }
    }).collect();

    // the timeline's bar of each record: the segment it is in, with that one's opening prompt and first reply
    let mut seg_of: HashMap<&str, &str> = HashMap::new();
    let mut ends: HashMap<&str, (Option<&str>, Option<&str>)> = HashMap::new();
    let mut segs = Vec::new();
    for turn in a.typed.get(a.lo..a.ext.min(a.typed.len())).unwrap_or_default() {
        segs.extend(layer2::segs_seam(turn, Some(a.seams)).map_err(|e| format!("the segments: {e:?}"))?);
    }
    for seg in &segs {
        ends.insert(&seg.id, (seg.trigger, layer3::seg_anchors(&seg.atoms).0));
        for u in seg.atoms.iter().filter_map(|x| x.uuid()).filter(|u| !u.is_empty()) {
            seg_of.insert(u, &seg.id);
        }
    }
    let mut n = -1i64; // a turn of unsent messages alone is none of the parse's
    let numbered: Vec<i64> = a.tree.turns.iter().map(|t| { n += i64::from(!t.echo); n }).collect();
    for (row, turn) in rows.iter_mut().zip(&turns) {
        let seg = text(get(row, "uuid")).and_then(|u| seg_of.get(u)).copied();
        let prompt = is(row, "kind", "user") || is(row, "kind", "teammate") || (is(row, "kind", "postal-service") && is(row, "direction", "in"));
        let place = seg.and_then(|g| ends.get(g)).and_then(|(p, w)| if prompt { *p } else { *w }).filter(|u| !u.is_empty()).or(seg);
        put(row, "tlId", place.map_or(Value::Null, s));
        if let Some(n) = turn.and_then(|t| numbered.get(t)).filter(|n| **n >= 0) {
            put(row, "turn", Value::Int(*n));
        }
        if truthy(get(row, "askAnswer")) && !truthy(get(row, "askAnswerFilled")) {
            let out = or_blank(get(row, "output"), "a tool's output")?.to_string();
            let Value::Object(o) = row else { continue };
            if let Some((_, ask)) = o.iter_mut().find(|(k, _)| k == "askAnswer") {
                tools::ask_fill_chosen(ask, &out)?;
            }
        }
    }
    tools::stamp_running_tools(&mut rows, &last_stop(a.tree)?, *get(a.facts, "open") == Value::Bool(true));
    let streamed: HashSet<&str> = list(get(a.facts, "streamed")).iter().filter_map(text).collect();
    for r in rows.iter_mut() {
        if text(get(r, "uuid")).is_some_and(|u| streamed.contains(u)) {
            put(r, "streamed", Value::Bool(true));
        }
    }
    if a.page {
        if a.ext > a.hi && let Some(end) = turns.iter().position(|t| t.unwrap_or(a.lo) >= a.hi) {
            rows.truncate(end);
        }
        let fork = get(a.facts, "branch");
        let cut = or_blank(get(fork, "cut"), "a fork's cut")?;
        if !cut.is_empty() && let Some(at) = rows.iter().position(|r| is(r, "uuid", cut)) {
            let when = get(fork, "t");
            let ts = if truthy(when) { s(&tools::iso(num(when).ok_or("a fork's time is no number")?)) } else { Value::Null };
            rows.insert(at + 1, obj(vec![("kind", s("branch")), ("uuid", s(&format!("branch:{cut}"))), ("fromSid", get(fork, "fromSid").clone()),
                                         ("fromName", get(fork, "fromName").clone()), ("cut", s(cut)), ("ts", ts)]));
        }
        if a.book.is_none() {
            tools::uniq_event_uuids(&mut rows)?; // of a page that is shown the kernel's, once it has added what it adds: a key may be a digest of the row
        }
    }
    Ok(rows)
}

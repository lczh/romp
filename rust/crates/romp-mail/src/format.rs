//! What a reader is shown: the inbox, the sessions, the receipts, in postal_service.py's own layout. The two marker comments after a
//! message's body are read by the kernel's transcript readers; everything else is prose.
use crate::json::{Look, Value, given, string};
use crate::py::{self, fill};
use crate::{sys, texts};

fn shown(v: Option<&Value>, none: &str) -> String {
    v.map_or_else(|| none.to_string(), Look::str)
}

/// The mail a drain or a read hands over; `me` is the reader's own id. "" for none.
pub fn inbox(mail: &[Value], me: &str) -> String {
    if mail.is_empty() {
        return String::new();
    }
    let mut out = vec![texts::INBOX_HEAD.to_string()];
    for m in mail {
        let date = given(m, "date").map(|d| fill(texts::INBOX_DATE, &[&d.str()])).unwrap_or_default();
        let mut parked = String::from(if given(m, "park").is_some() { texts::INBOX_PARKED } else { "" });
        // mail from oneself would else read as somebody's answer
        if !me.is_empty() && m.text("from_id") == me {
            parked.push_str(texts::INBOX_OWN);
        }
        let mark = |text, name| given(m, name).map(|v| fill(text, &[&v.str()])).unwrap_or_default();
        let marks = mark(texts::MARK_ID, "id") + &mark(texts::MARK_KIND, "kind");
        out.push(fill(texts::INBOX_ROW, &[&sender(m), &date, &parked, &shown(m.get("body"), ""), &marks]));
    }
    out.push(format!("\n{}", texts::REPLY_HINT));
    out.join("\n")
}

/// The sender's name as a banner shows it: never the `unknown` or `?` of a sender that did not know itself.
pub fn sender(m: &Value) -> String {
    let name = given(m, "from").map(Look::str).unwrap_or_default();
    let name = py::strip(&name);
    if name.is_empty() || name.to_lowercase() == "unknown" || name == "?" { texts::FROM_NOBODY.into() } else { name.into() }
}

/// The sessions one can write to, one a line; the reader's own is known by its id, and by its name only without one.
pub fn agents(rows: &[Value], name: Option<&str>, id: Option<&str>) -> String {
    if rows.is_empty() {
        return texts::AGENTS_NONE.into();
    }
    let line = |a: &Value| {
        let called = shown(a.get("name"), "");
        let mine = match id.filter(|i| !i.is_empty()) {
            Some(id) => a.get("id") == Some(&string(id)),
            None => name.is_some_and(|n| a.get("name") == Some(&string(n))),
        };
        let remote = given(a, "remote").is_some();
        let mut tag = if mine { texts::AGENT_YOU } else if remote { texts::AGENT_REMOTE } else { "" }.to_string();
        if given(a, "thread").is_some() && !mine {
            let parent = rows.iter().find(|x| x.get("id") == a.get("parent")).and_then(|x| given(x, "name")).map(Look::str);
            tag = fill(texts::AGENT_THREAD, &[parent.as_deref().unwrap_or(texts::AGENT_THREAD_ANY)]);
        }
        let full = given(a, "id").map(Look::str).unwrap_or_default();
        let host = full.split_once(':').filter(|_| remote).map_or("", |(h, _)| h);
        let whole = if !host.is_empty() && !called.starts_with(&format!("{host}:")) { format!("{host}:{called}") } else { called };
        let short = py::first(full.rsplit(':').next().unwrap_or(""), 8);
        let short = if short.is_empty() { String::new() } else { fill(texts::AGENT_ID, &[short]) };
        let branch = given(a, "branch").map(|b| fill(texts::AGENT_BRANCH, &[&b.str()])).unwrap_or_default();
        // a note is a claim, and one that only a session at work still makes
        let stale = given(a, "state").is_some_and(|s| *s != string("working"));
        let note = given(a, "working").map(|w| fill(texts::AGENT_WORKING, &[&w.str(), if stale { texts::AGENT_STALE } else { "" }])).unwrap_or_default();
        format!("  {whole}{tag}{short}{branch}{note}")
    };
    rows.iter().map(line).collect::<Vec<_>>().join("\n")
}

/// A moment as this machine's clock shows it, `?` for what is none.
pub fn hhmm(t: &Value) -> String {
    let epoch = match t {
        Value::Int(n) => Some(*n),
        Value::Bool(b) => Some(*b as i64),
        Value::Float(f) if f.is_finite() => Some(*f as i64),
        Value::Str(s) => py::strip(s).parse().ok(),
        _ => None,
    };
    epoch.and_then(sys::local).map_or_else(|| "?".into(), |t| format!("{:02}:{:02}", t.hour, t.minute))
}

/// The last fifteen messages sent, and what became of each.
pub fn receipts(rows: &[Value]) -> String {
    if rows.is_empty() {
        return texts::SENT_NONE.into();
    }
    let mut out = vec![texts::SENT_HEAD.to_string()];
    for r in &rows[rows.len().saturating_sub(15)..] {
        let id = shown(r.get("id"), "?");
        let at = |name| given(r, name).map(hhmm);
        let state = if let Some(t) = at("exec") {
            fill(texts::SENT_READ, &[&t])
        } else if let Some(t) = at("recalled") {
            fill(texts::SENT_RECALLED, &[&t])
        } else if let Some(t) = at("bounced") {
            let why = given(r, "bouncedWhy").map(Look::str).unwrap_or_default();
            // a refusal here is the whole story; a peer's comes back as a note
            if texts::REFUSAL_WHYS.iter().any(|w| why.starts_with(w)) { fill(texts::SENT_REFUSED, &[&t, &why]) } else { fill(texts::SENT_BOUNCED, &[&t]) }
        } else if let Some(host) = given(r, "parked").map(Look::str) {
            match (at("carried"), r.get("parkedUp")) {
                (Some(t), _) => fill(texts::SENT_LEFT, &[&host, &t, &id]),
                (None, Some(up)) if up.truthy() => fill(texts::SENT_QUEUED, &[&host, &id]),
                (None, Some(_)) => fill(texts::SENT_PARKED_DOWN, &[&host, &id]),
                (None, None) => fill(texts::SENT_PARKED, &[&host, &id]),
            }
        } else if let Some(t) = at("relayed") {
            fill(texts::SENT_DELIVERED, &[&t, &id])
        } else {
            fill(texts::SENT_PENDING, &[&id])
        };
        let behalf = if given(r, "onBehalf").is_some() { texts::SENT_ON_BEHALF } else { "" };
        out.push(fill(texts::SENT_ROW, &[&shown(r.get("to"), "?"), &hhmm(r.get("sent").unwrap_or(&Value::Null)), &state, behalf]));
    }
    out.join("\n")
}

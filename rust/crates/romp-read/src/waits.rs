//! Who still waits on whom, from the postal log (kernel.py _postal_wait_maps, _peer_answered; judge.py _learn_return, _alias_at).
//! A question or a delegated piece of work opens a wait on its pair; the reply ends it, and so does the message coming back.
use crate::{get, int, text, truthy};
use romp_json::Value;
use romp_views::pystr::{is_space, skip_space};
use std::collections::HashMap;

type Pair = (String, String);

#[derive(Default)]
pub struct Waits {
    /// The latest message of a pair, of any kind.
    last_any: HashMap<Pair, i64>,
    /// The latest one that needs a reply.
    last_await: HashMap<Pair, i64>,
    /// When a pair's returned sends came back, by when each was sent.
    returned: HashMap<Pair, HashMap<i64, i64>>,
}

/// `^\s*(?:QUESTION|ASK|Q)\b`, any case.
fn asks(body: &str) -> bool {
    let b = skip_space(body);
    ["question", "ask", "q"].iter().any(|w| {
        b.get(..w.len()).is_some_and(|h| h.eq_ignore_ascii_case(w)) && !b[w.len()..].chars().next().is_some_and(|c| c.is_alphanumeric() || c == '_')
    })
}

fn word(o: &Value, k: &str) -> Result<Option<String>, String> {
    match get(o, k) {
        Value::Str(t) if !t.is_empty() => Ok(Some(t.clone())),
        v if !truthy(v) => Ok(None),
        _ => Err(format!("a mail row whose {k} is no text")),
    }
}

impl Waits {
    pub fn of(rows: &[Value]) -> Result<Waits, String> {
        let mut alias: HashMap<String, Vec<(i64, String)>> = HashMap::new();
        let mut back: HashMap<String, i64> = HashMap::new();
        let rows: Vec<&Value> = rows.iter().filter(|o| matches!(o, Value::Object(_))).collect();
        for o in &rows {
            if let (Some(h), Some(f), Some(id)) = (word(o, "from_host")?, word(o, "from")?, word(o, "from_id")?) {
                alias.entry(format!("{h}:{f}")).or_default().push((int(get(o, "t"))?, id));
            }
            let ev = text(get(o, "ev"));
            if matches!(ev, Some("bounced" | "recall"))
                && let Some(id) = word(o, "id")?
                && !(ev == Some("recall") && id.starts_with("px-"))
            {
                let at = int(get(o, "t"))?;
                let e = back.entry(id).or_insert(0);
                *e = (*e).max(at);
            }
        }
        for h in alias.values_mut() {
            h.sort_by_key(|e| e.0);
            h.dedup_by(|b, a| a.1 == b.1);
        }
        let mut w = Waits::default();
        for o in &rows {
            let (Some(f), Some(mut to)) = (word(o, "from_id")?, word(o, "to_id")?) else { continue };
            if !truthy(get(o, "t")) {
                continue;
            }
            let ts = int(get(o, "t"))?;
            if to.starts_with("peer:") {
                if let Some(sid) = word(o, "to_sid")? {
                    to = sid;
                } else if let Some(name) = word(o, "toName")? {
                    // the name's wearer when it was sent, else the first ever seen, else the name itself
                    to = match alias.get(&name) {
                        Some(h) => h.iter().take_while(|e| e.0 <= ts).last().unwrap_or(&h[0]).1.clone(),
                        None => format!("peer:{name}"),
                    };
                }
            }
            let kind = word(o, "kind")?;
            let awaits = match &kind {
                Some(k) => k == "question" || k == "delegate",
                None => asks(&word(o, "body")?.unwrap_or_default()),
            };
            let pair = (f, to);
            if let Some(at) = word(o, "id")?.and_then(|id| back.get(&id)) {
                if awaits {
                    let e = w.returned.entry(pair).or_default().entry(ts).or_insert(0);
                    *e = (*e).max(*at);
                }
                continue;
            }
            for (map, yes) in [(&mut w.last_any, true), (&mut w.last_await, awaits)] {
                if yes {
                    let e = map.entry(pair.clone()).or_insert(0);
                    *e = (*e).max(ts);
                }
            }
        }
        Ok(w)
    }

    /// kernel._peer_answered: the newest time a peer this session waited on answered, and that time per peer.
    pub fn answered(&self, sid: &str) -> Value {
        let mut per: Vec<(String, Value)> = Vec::new();
        let mut best = 0;
        let mut peers: Vec<&String> = self.last_await.keys().chain(self.returned.keys()).filter(|(f, _)| f == sid).map(|(_, t)| t).collect();
        peers.sort();
        peers.dedup();
        for t in peers {
            let out = (sid.to_string(), t.clone());
            let sent = self.last_await.get(&out).copied().unwrap_or(0);
            let reply = self.last_any.get(&(t.clone(), sid.to_string())).copied().unwrap_or(0);
            if sent != 0 && reply < sent {
                continue;
            }
            let back = self.returned.get(&out).and_then(|r| r.values().max()).copied().unwrap_or(0);
            let ended = back.max(if sent != 0 { reply } else { 0 });
            if ended != 0 {
                per.push((t.clone(), Value::Int(ended)));
                best = best.max(ended);
            }
        }
        Value::Array(vec![Value::Int(best), Value::Object(per)])
    }
}

/// `" ".join(text.split())`.
pub fn squeezed(t: &str) -> String {
    t.split(is_space).filter(|w| !w.is_empty()).collect::<Vec<_>>().join(" ")
}

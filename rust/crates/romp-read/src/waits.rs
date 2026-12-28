//! Who still waits on whom, from the postal log (kernel.py _postal_wait_maps, _peer_answered; judge.py _learn_return, _alias_at).
//! A question or a delegated piece of work opens a wait on its pair; the reply ends it, and so does the message coming back.
use crate::{get, int, text, truthy};
use romp_json::Value;
use romp_views::pystr::{is_space, skip_space};
use std::collections::HashMap;

type Pair = (String, String);

#[derive(Default)]
#[cfg_attr(test, derive(PartialEq, Debug))]
pub struct Waits {
    /// The latest message of a pair, of any kind.
    last_any: HashMap<Pair, i64>,
    /// The latest one that needs a reply.
    last_await: HashMap<Pair, i64>,
    /// When a pair's returned sends came back, by when each was sent.
    returned: HashMap<Pair, HashMap<i64, i64>>,
    /// Who wore each name, by when; and the messages that came back, when they did.
    alias: HashMap<String, Vec<(i64, String)>>,
    back: HashMap<String, i64>,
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

/// Who wore a name at a host, and when: `("host:name", at, id)`.
fn named(o: &Value) -> Result<Option<(String, i64, String)>, String> {
    let (Some(h), Some(f), Some(id)) = (word(o, "from_host")?, word(o, "from")?, word(o, "from_id")?) else { return Ok(None) };
    Ok(Some((format!("{h}:{f}"), int(get(o, "t"))?, id)))
}

/// A message that was returned, and when.
fn came_back(o: &Value) -> Result<Option<(String, i64)>, String> {
    let ev = text(get(o, "ev"));
    if !matches!(ev, Some("bounced" | "recall")) {
        return Ok(None);
    }
    let Some(id) = word(o, "id")?.filter(|id| !(ev == Some("recall") && id.starts_with("px-"))) else { return Ok(None) };
    Ok(Some((id, int(get(o, "t"))?)))
}

impl Waits {
    pub fn of(rows: &[Value]) -> Result<Waits, String> {
        let mut w = Waits::default();
        for o in rows.iter().filter(|o| matches!(o, Value::Object(_))) {
            if let Some((name, at, id)) = named(o)? {
                w.alias.entry(name).or_default().push((at, id));
            }
            if let Some((id, at)) = came_back(o)? {
                let e = w.back.entry(id).or_insert(0);
                *e = (*e).max(at);
            }
        }
        for h in w.alias.values_mut() {
            h.sort_by_key(|e| e.0);
            h.dedup_by(|b, a| a.1 == b.1);
        }
        for o in rows {
            w.send(o)?;
        }
        Ok(w)
    }

    /// Take in the rows that came after those it was made of. False: they say something of earlier ones, a name's new wearer or a message
    /// that came back, and it is to be made over.
    pub fn more(&mut self, rows: &[Value]) -> Result<bool, String> {
        for o in rows.iter().filter(|o| matches!(o, Value::Object(_))) {
            let worn = |(name, at, id): (String, i64, String)| self.alias.get(&name).and_then(|h| h.last()).is_some_and(|l| l.0 <= at && l.1 == id);
            if !named(o)?.is_none_or(worn) || came_back(o)?.is_some() {
                return Ok(false);
            }
        }
        for o in rows {
            self.send(o)?;
        }
        Ok(true)
    }

    fn send(&mut self, o: &Value) -> Result<(), String> {
        if !matches!(o, Value::Object(_)) {
            return Ok(());
        }
        let (Some(f), Some(mut to)) = (word(o, "from_id")?, word(o, "to_id")?) else { return Ok(()) };
        if !truthy(get(o, "t")) {
            return Ok(());
        }
        let ts = int(get(o, "t"))?;
        if to.starts_with("peer:") {
            if let Some(sid) = word(o, "to_sid")? {
                to = sid;
            } else if let Some(name) = word(o, "toName")? {
                // the name's wearer when it was sent, else the first ever seen, else the name itself
                to = match self.alias.get(&name) {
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
        if let Some(at) = word(o, "id")?.and_then(|id| self.back.get(&id).copied()) {
            if awaits {
                let e = self.returned.entry(pair).or_default().entry(ts).or_insert(0);
                *e = (*e).max(at);
            }
            return Ok(());
        }
        for (map, yes) in [(&mut self.last_any, true), (&mut self.last_await, awaits)] {
            if yes {
                let e = map.entry(pair.clone()).or_insert(0);
                *e = (*e).max(ts);
            }
        }
        Ok(())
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

#[cfg(test)]
mod tests {
    use super::*;

    /// A log taken in row by row, or a few at a time, is the log read at once; and where a row says something of an earlier one that is
    /// not passed over.
    #[test]
    fn letters_taken_in_as_they_come() {
        let mut x = 0x9E37_79B9_7F4A_7C15u64;
        let mut below = |n: usize| {
            x ^= x >> 12;
            x ^= x << 25;
            x ^= x >> 27;
            (x.wrapping_mul(0x2545_F491_4F6C_DD1D) >> 33) as usize % n
        };
        let (mut grown, mut over) = (0, 0);
        for _ in 0..400 {
            let mut t = 100;
            let rows: Vec<Value> = (0..40).map(|i| {
                t += [0, 1, 5, -7][below(4)];
                let who = |k: usize| ["a", "b", "c"][k % 3];
                let (f, to, h) = (below(3), below(3), below(12));
                let mut r = vec![("ev", ["sent", "sent", "sent", "exec", if h == 0 { "bounced" } else { "sent" }, if h == 1 { "recall" } else { "sent" }][below(6)].to_string()),
                                 ("id", if h == 2 { format!("px-{}", below(6)) } else { format!("m{}", below(i + 3)) }), ("from_id", who(f).into())];
                r.push(("to_id", if h < 4 { "peer:x".into() } else { who(to).into() }));
                if h < 3 {
                    r.push((["to_sid", "toName", "toName"][h], ["c", "h:n", "h:o"][h].into()));
                }
                if below(5) == 0 {
                    r.extend([("from_host", "h".to_string()), ("from", ["n", "n", "o"][below(3)].into())]);
                }
                if below(3) > 0 {
                    r.push(("kind", ["question", "delegate", "coordinate"][below(3)].into()));
                } else {
                    r.push(("body", ["ASK me", "so be it"][below(2)].into()));
                }
                let mut o: Vec<(String, Value)> = r.into_iter().map(|(k, v)| (k.to_string(), Value::Str(v))).collect();
                o.push(("t".into(), Value::Int(t)));
                if below(25) == 0 { Value::Null } else { Value::Object(o) }
            }).collect();
            let mut at = below(20);
            let mut w = Waits::of(&rows[..at]).unwrap();
            while at < rows.len() {
                let to = (at + 1 + below(3)).min(rows.len());
                if w.more(&rows[at..to]).unwrap() {
                    grown += 1;
                } else {
                    (w, over) = (Waits::of(&rows[..to]).unwrap(), over + 1);
                }
                assert_eq!(w, Waits::of(&rows[..to]).unwrap(), "{:?}", &rows[..to]);
                at = to;
            }
        }
        assert!(grown > 1000 && over > 1000, "{grown} {over}");
    }
}

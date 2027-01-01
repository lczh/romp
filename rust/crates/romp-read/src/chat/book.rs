//! The mail log as the chat's cards read it: each letter with what came of it, by its id and by its words (kernel._postal_index,
//! _postal_body_map). Kept as the log grows, from the first page on that asks for it: each letter as text, made a value when a page names it.
use crate::{get, num, obj, put, s, text, truthy};
use romp_json::Value;
use std::collections::HashMap;
use std::hash::{BuildHasher, RandomState};

type Res<T> = Result<T, String>;

/// A letter as it was sent, or why it cannot be read as Python reads it: then a page that needs it is Python's.
type Sent = Result<Box<str>, &'static str>;

#[derive(Default)]
pub struct Book {
    letters: Vec<Sent>,
    by_id: HashMap<Box<str>, u32>,
    /// By the hash of its words: a letter's own say whether it is one of these.
    by_body: HashMap<u64, Vec<u32>>,
    hash: RandomState,
    /// What came of each, in the log's order; of one whose own row is still to come too.
    later: HashMap<Box<str>, Vec<(&'static str, Value, Box<str>)>>,
}

/// `o.get(k, d)`
fn or_absent(o: &Value, k: &str, d: Value) -> Value {
    match o {
        Value::Object(f) => f.iter().find(|(n, _)| n == k).map_or(d, |(_, v)| v.clone()),
        _ => d,
    }
}

/// `re.sub(r"[\x00-\x1f\x7f]+", " ", why)[:200]`
fn plain(why: &str) -> String {
    let mut out = String::new();
    let mut gap = false;
    for c in why.chars() {
        let bad = c < ' ' || c == '\x7f';
        if !bad {
            out.push(c);
        } else if !gap {
            out.push(' ');
        }
        gap = bad;
    }
    out.chars().take(200).collect()
}

const OUTCOMES: [&str; 5] = ["exec", "unexec", "relayed", "bounced", "recall"];
/// An outcome that Python reads another way than this does.
const ODD: &str = "odd";

fn came(letter: &mut Value, ev: &str, t: &Value, why: &str) -> Res<()> {
    match ev {
        "exec" => put(letter, "read", t.clone()),
        "unexec" => {
            if let Value::Object(o) = letter {
                o.retain(|(k, _)| k != "read");
            }
        }
        "recall" => put(letter, "recalled", t.clone()),
        ODD => return Err("what came of a letter: a time or a reason of another kind".into()),
        ev => {
            put(letter, ev, t.clone());
            if ev == "bounced" && !why.is_empty() {
                put(letter, "bouncedWhy", s(&plain(why)));
            }
        }
    }
    Ok(())
}

impl Book {
    /// The log's next rows.
    pub fn more(&mut self, rows: &[Value]) {
        for o in rows.iter().filter(|o| matches!(o, Value::Object(_))) {
            let (ev, id) = (text(get(o, "ev")).unwrap_or(""), get(o, "id"));
            let (t, why) = (get(o, "t"), get(o, "why"));
            let timed = !matches!(t, Value::Bool(_) | Value::BigInt(_));
            if let Some(ev) = OUTCOMES.iter().find(|x| **x == ev) {
                let Some(id) = text(id).filter(|i| !i.is_empty()) else { continue };   // no text: no letter a page names
                if !timed || (*ev == "bounced" && truthy(why) && text(why).is_none()) {
                    self.later.entry(id.into()).or_default().push((ODD, Value::Null, "".into()));
                } else if num(t).is_some() {
                    self.later.entry(id.into()).or_default().push((ev, t.clone(), text(why).unwrap_or("").into()));
                }
                continue;
            }
            if ev != "sent" || !truthy(id) {
                continue;
            }
            let body = or_absent(o, "body", s(""));
            let letter = obj(vec![("id", id.clone()), ("from", or_absent(o, "from", s("?"))), ("fromId", or_absent(o, "from_id", s(""))), ("fromHost", get(o, "from_host").clone()),
                                  ("toId", or_absent(o, "to_id", s(""))), ("body", body.clone()), ("kind", or_absent(o, "kind", s(""))), ("toName", get(o, "toName").clone()),
                                  ("t", if num(t).is_some() { t.clone() } else { Value::Int(0) }), ("park", Value::Bool(truthy(get(o, "park"))))]);
            let sent: Sent = match (timed, text(id)) {
                (false, _) => Err("a letter whose time is no time"),
                (_, None) => Err("a letter whose id is no text"),
                _ => Ok(romp_json::dumps(&letter).into()),
            };
            // one sent again stands in the first one's place, as in a dict; it may be found by the first one's words, which then are not its own
            let known = text(id).and_then(|i| self.by_id.get(i).copied());
            let at = known.unwrap_or(self.letters.len() as u32);
            match known {
                Some(i) => self.letters[i as usize] = sent,
                None => self.letters.push(sent),
            }
            if let (None, Some(i)) = (known, text(id)) {
                self.by_id.insert(i.into(), at);
            }
            if let Some(b) = text(&body) {
                let those = self.by_body.entry(self.hash.hash_one(b)).or_default();
                if let Err(i) = those.binary_search(&at) {
                    those.insert(i, at);
                }
            }
        }
    }

    fn whole(&self, sent: &Sent) -> Res<Value> {
        let sent = sent.as_ref().map_err(|e| e.to_string())?;
        let mut letter = romp_transcript::decode(sent.as_bytes()).map_err(|e| e.reason().to_string())?;
        for (ev, t, why) in text(get(&letter, "id")).and_then(|i| self.later.get(i)).into_iter().flatten() {
            came(&mut letter, ev, t, why)?;
        }
        Ok(letter)
    }

    pub fn letter(&self, id: &str) -> Res<Option<Value>> {
        self.by_id.get(id).map(|i| self.whole(&self.letters[*i as usize])).transpose()
    }

    /// Those of these very words, in the log's order.
    pub fn of_words(&self, body: &str) -> Res<Vec<Value>> {
        let those = self.by_body.get(&self.hash.hash_one(body)).into_iter().flatten().map(|i| self.whole(&self.letters[*i as usize]));
        those.filter(|l| l.as_ref().map_or(true, |l| text(get(l, "body")) == Some(body))).collect()
    }
}

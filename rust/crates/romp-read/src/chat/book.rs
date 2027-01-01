//! The mail log as the chat's cards read it: each letter with what came of it, by its id and by its words (kernel._postal_index,
//! _postal_body_map). Kept as the log grows, from the first page on that asks for it.
use crate::{get, num, obj, put, s, text, truthy};
use romp_json::Value;
use std::collections::HashMap;

type Res<T> = Result<T, String>;

#[derive(Default)]
pub struct Book {
    letters: Vec<Value>,
    by_id: HashMap<String, usize>,
    by_body: HashMap<String, Vec<usize>>,
    /// What came of each, in the log's order; of one whose own row is still to come too.
    later: HashMap<String, Vec<(String, Value, String)>>,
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

fn came(letter: &mut Value, ev: &str, t: &Value, why: &str) {
    match ev {
        "exec" => put(letter, "read", t.clone()),
        "unexec" => {
            if let Value::Object(o) = letter {
                o.retain(|(k, _)| k != "read");
            }
        }
        "recall" => put(letter, "recalled", t.clone()),
        ev => {
            put(letter, ev, t.clone());
            if ev == "bounced" && !why.is_empty() {
                put(letter, "bouncedWhy", s(&plain(why)));
            }
        }
    }
}

impl Book {
    /// The log's next rows.
    pub fn more(&mut self, rows: &[Value]) -> Res<()> {
        let mut again = false;
        for o in rows.iter().filter(|o| matches!(o, Value::Object(_))) {
            let (ev, id) = (text(get(o, "ev")).unwrap_or(""), get(o, "id"));
            if !truthy(id) || !matches!(ev, "sent" | "exec" | "unexec" | "relayed" | "bounced" | "recall") {
                continue;
            }
            let id = text(id).ok_or("a letter's id that is no text")?;
            let t = get(o, "t");
            if matches!(t, Value::Bool(_) | Value::BigInt(_)) {
                return Err("a letter's time that is no time".into());
            }
            if ev != "sent" {
                let why = get(o, "why");
                let why = if truthy(why) { text(why).ok_or("a letter's refusal that is no text")? } else { "" };
                if num(t).is_some() {
                    self.later.entry(id.into()).or_default().push((ev.into(), t.clone(), why.into()));
                    if let Some(i) = self.by_id.get(id) {
                        came(&mut self.letters[*i], ev, t, why);
                    }
                }
                continue;
            }
            let mut letter = obj(vec![("id", s(id)), ("from", or_absent(o, "from", s("?"))), ("fromId", or_absent(o, "from_id", s(""))), ("fromHost", get(o, "from_host").clone()),
                                      ("toId", or_absent(o, "to_id", s(""))), ("body", or_absent(o, "body", s(""))), ("kind", or_absent(o, "kind", s(""))), ("toName", get(o, "toName").clone()),
                                      ("t", if num(t).is_some() { t.clone() } else { Value::Int(0) }), ("park", Value::Bool(truthy(get(o, "park"))))]);
            for (ev, t, why) in self.later.get(id).into_iter().flatten() {
                came(&mut letter, ev, t, why);
            }
            match self.by_id.get(id) {
                Some(i) => {
                    again |= get(&self.letters[*i], "body") != get(&letter, "body");
                    self.letters[*i] = letter; // in its first place, as in a dict
                }
                None => {
                    self.by_id.insert(id.into(), self.letters.len());
                    if let Some(b) = text(get(&letter, "body")) {
                        self.by_body.entry(b.into()).or_default().push(self.letters.len());
                    }
                    self.letters.push(letter);
                }
            }
        }
        if again {
            self.by_body.clear();
            for (i, l) in self.letters.iter().enumerate() {
                if let Some(b) = text(get(l, "body")) {
                    self.by_body.entry(b.into()).or_default().push(i);
                }
            }
        }
        Ok(())
    }

    pub fn letter(&self, id: &str) -> Option<&Value> {
        self.by_id.get(id).map(|i| &self.letters[*i])
    }

    /// Those of these very words, in the log's order.
    pub fn of_words(&self, body: &str) -> Vec<&Value> {
        self.by_body.get(body).into_iter().flatten().map(|i| &self.letters[*i]).collect()
    }
}

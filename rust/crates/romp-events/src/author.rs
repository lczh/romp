//! M2.2: who wrote a user record (`author_of`, `_record_origin`, `_author_final`).

use crate::rec::{get, is};
use crate::text;
use romp_json::Value;
use romp_views::layer1::{romp_inject_search, scheduled_preamble_match};
use romp_views::layer5::postal_pairs;
use std::collections::HashMap;

/// `_RESULT_CAP`.
const RESULT_CAP: usize = 16000;
const ORIGIN_KEYS: [&str; 7] = ["kind", "subkind", "name", "from", "server", "senderTaskId", "body"];

/// The postal log's index: a message id to its sender's rompUuid (an empty one is as good as absent).
pub type Postal = HashMap<String, String>;

/// `_record_origin(rec)`: the provenance stamp the atom carries, a dict with at least `kind`.
pub fn record_origin(rec: &[(String, Value)]) -> Option<Value> {
    let kind_only;
    let o = match get(rec, "origin") {
        Some(Value::Object(o)) => o.as_slice(),
        _ => {
            if !is(get(rec, "type"), "attachment") {
                return None;
            }
            let Some(Value::Object(att)) = get(rec, "attachment") else { return None };
            match get(att, "origin") {
                Some(Value::Object(o)) => o.as_slice(),
                _ if is(get(att, "commandMode"), "task-notification") => {
                    kind_only = [("kind".to_string(), Value::Str("task-notification".into()))];
                    &kind_only
                }
                _ => return None,
            }
        }
    };
    if !matches!(get(o, "kind"), Some(Value::Str(k)) if k != "human") {
        return None;
    }
    let mut out = Vec::new();
    for k in ORIGIN_KEYS {
        if let Some(Value::Str(v)) = get(o, k) {
            let v = if k == "body" { text::capped(v, RESULT_CAP) } else { v };
            out.push((k.to_string(), Value::Str(v.to_string())));
        }
    }
    Some(Value::Object(out))
}

/// `author_of(blocks, prompt_source, postal_index, sdk_human, origin)` over `t = _text_of(blocks)`, with whether it is final
/// (`_author_final`).
pub fn author_of(t: &str, source: Option<&Value>, postal: &Postal, sdk_human: bool, origin: Option<&Value>) -> (Value, bool) {
    let field = |k: &str| match origin {
        Some(Value::Object(o)) => match get(o, k) {
            Some(Value::Str(s)) => Some(s.as_str()),
            _ => None,
        },
        _ => None,
    };
    let (kind, sub) = (field("kind"), field("subkind"));
    let s = |v: &str| (Value::Str(v.to_string()), true);
    let peer_stamp = kind == Some("peer") || (kind == Some("task-notification") && sub == Some("peer-send-message"));
    if kind == Some("task-notification") && !peer_stamp {
        return s(if sub == Some("scheduled-trigger") { "sdk" } else { "system" });
    }
    if !t.is_empty() {
        if !peer_stamp && text::system_wrapper(t) {
            return s("system");
        }
        if !peer_stamp && scheduled_preamble_match(t) {
            return s("sdk");
        }
        if text::teammate(t) {
            return s("teammate");
        }
        let pairs = postal_pairs(t);
        if let Some(last) = pairs.last() {
            // the trailing marker is the sender's own; an earlier one speaks only when it alone is known
            let known = pairs.iter().rev().find_map(|p| Some((p, postal.get(&p.0).filter(|x| !x.is_empty())?)));
            let ((mid, kind), peer) = known.map_or((last, None), |(p, x)| (p, Some(x)));
            let done = peer.is_some() && *mid == last.0;
            let author = vec![
                ("peer".to_string(), peer.map_or(Value::Null, |p| Value::Str(p.clone()))),
                ("mid".to_string(), Value::Str(mid.clone())),
                ("kind".to_string(), Value::Str(kind.clone())),
            ];
            return (Value::Object(author), done);
        }
        if romp_inject_search(t) {
            return s("romp");
        }
    }
    if kind.is_some_and(|k| !k.is_empty() && k != "human") {
        return s(if peer_stamp { "teammate" } else { "sdk" });
    }
    match source {
        Some(Value::Str(x)) if x == "sdk" => return s(if sdk_human { "human" } else { "sdk" }),
        Some(Value::Str(x)) if x == "system" => return s("system"),
        Some(Value::Str(x)) if x == "typed" || x == "queued" => return s("human"),
        _ => {}
    }
    if t.is_empty() { (Value::Null, true) } else { s("human") }
}

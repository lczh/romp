//! The session files this side reads for itself: the goal store with its override journal, the captions, the name and the flags,
//! of the session and of the peers its part names. Each is read as Python reads it (kernel/judge.py load_goals, kernel.py
//! _captions, _names_parts, _session_flags) and compared with what the kernel handed over; the part is derived over these.
//!
//! The journal of the user's gestures is replayed onto the store at every load, and nearly always changes nothing: the save it
//! was written beside survived. That much is decided here, row by row (judge._replay_overrides); a row that WOULD change the
//! store is refused by name, because what follows it (the verdict fold, the rollup) is not ported.
use crate::{get, list, s, text};
use romp_json::{Value, dumps};
use romp_transcript::decode;
use std::collections::HashMap;
use std::path::PathBuf;
use std::time::UNIX_EPOCH;

/// judge.PLACEMENTS_V, what a session without a store file is born with.
const PLACEMENTS_V: i64 = 18;

pub struct Own<'a> {
    pub goals: &'a str,
    pub overrides: &'a str,
    pub captions: &'a str,
    pub names: &'a str,
    pub flags: &'a str,
}

pub enum Read {
    /// The value, and the files it stands on.
    Is(Value, Vec<PathBuf>),
    Refused(String),
}

fn bytes(p: &PathBuf) -> Result<Option<Vec<u8>>, String> {
    match std::fs::read(p) {
        Ok(b) => Ok(Some(b)),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e.kind().to_string()),
    }
}

fn truthy(v: &Value) -> bool {
    match v {
        Value::Null | Value::Bool(false) | Value::Int(0) => false,
        Value::Float(f) => *f != 0.0,
        Value::Str(t) => !t.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
        _ => true,
    }
}

/// `int(v or 0)`.
fn int(v: &Value) -> Result<i64, String> {
    match v {
        Value::Null => Ok(0),
        Value::Bool(b) => Ok(*b as i64),
        Value::Int(i) => Ok(*i),
        Value::Float(f) if f.is_finite() => Ok(*f as i64),
        v if !truthy(v) => Ok(0),
        _ => Err("a time that is no number".into()),
    }
}

/// A file's lines as Python's splitlines gives them for the text romp writes, which holds no other line break.
fn lines(b: &[u8]) -> Result<Vec<&str>, String> {
    let t = std::str::from_utf8(b).map_err(|_| "not UTF-8".to_string())?;
    if t.contains(['\r', '\u{b}', '\u{c}', '\u{1c}', '\u{1d}', '\u{1e}', '\u{85}', '\u{2028}', '\u{2029}']) {
        return Err("another line break".into());
    }
    Ok(t.lines().collect())
}

/// Ok when replaying the journal leaves the store as it is.
pub fn idle(store: &Value, journal: &[Value]) -> Result<(), String> {
    let seal = |v: &Value| matches!(text(get(v, "op")), Some("clear" | "unclear")) && truthy(get(v, "node"));
    let (mut last, mut last_at) = (HashMap::new(), HashMap::new());
    for ev in journal {
        if !matches!(ev, Value::Object(_)) {
            return Err("a journal row that is no object".into());
        }
        if seal(ev) {
            let node = text(get(ev, "node")).ok_or("a node that is no text")?;
            let op = text(get(ev, "op")).expect("a seal");
            last.insert(node, op);
            last_at.insert((node, int(get(ev, "t"))?), op);
        }
    }
    let nodes = get(store, "nodes");
    for ev in journal {
        let (op, t) = (text(get(ev, "op")).unwrap_or(""), int(get(ev, "t"))?);
        if op == "restore" {
            if let Value::Object(back) = get(ev, "nodes")
                && back.iter().any(|(id, _)| matches!(get(nodes, id), Value::Null))
            {
                return Err("a restore of a card the store lacks".into());
            }
            continue;
        }
        let Some(node) = text(get(ev, "node")) else { continue };
        let nd = get(nodes, node);
        if matches!(nd, Value::Null) {
            continue;
        }
        let log = list(get(nd, "log"));
        let mut user = Vec::new();
        for e in log.iter().filter(|e| text(get(e, "src")) == Some("user")) {
            user.push((e, int(get(e, "ev_t"))?));
        }
        let kind = |e: &Value, k: &str| text(get(e, "kind")) == Some(k);
        let later = user.iter().any(|(_, at)| *at > t);
        let newest = || -> Result<Option<&str>, String> {
            let mut best: Option<(i64, &str)> = None;
            for (e, at) in &user {
                let k = if kind(e, "clear") { "clear" } else if kind(e, "reopen") && truthy(get(e, "undo")) { "reopen" } else { continue };
                if *at == t {
                    let when = int(get(e, "at"))?;
                    if best.is_none_or(|(b, _)| when >= b) {
                        best = Some((when, k)); // ties in log order: the last one stands
                    }
                }
            }
            Ok(best.map(|(_, k)| k))
        };
        let at_second = last_at.get(&(node, t)).copied();
        let nothing = match op {
            "resolve" => truthy(get(nd, "nodeComplete")) || later || user.iter().any(|(e, at)| *at == t && kind(e, "done")),
            "followup" | "move" => {
                later || user.iter().any(|(e, at)| *at == t && kind(e, "reopen") && truthy(get(e, "msg")) == (op == "followup") && !truthy(get(e, "undo")))
            }
            "unclear" => {
                at_second != Some("unclear") || newest()? == Some("reopen") || last.get(node) == Some(&"clear")
                    || user.iter().any(|(e, at)| *at > t && kind(e, "clear"))
            }
            "clear" => {
                truthy(get(nd, "cleared")) || at_second != Some("clear") || newest()? == Some("clear") || last.get(node) != Some(&"clear")
                    || user.iter().any(|(e, at)| *at > t && kind(e, "reopen"))
            }
            "block" => {
                let src = if truthy(get(ev, "src")) { dumps(get(ev, "src")) } else { "\"nudge\"".into() };
                let mut own = false;
                for e in log.iter().filter(|e| kind(e, "block") && dumps(get(e, "src")) == src) {
                    own |= int(get(e, "ev_t"))? == t;
                }
                later || own || user.iter().any(|(_, at)| *at == t)
            }
            "redistill" => {
                let failed = ["summary-failed", "brief-failed", "stall-failed"];
                let warns: Vec<&Value> = list(get(nd, "warns")).iter().filter(|w| text(get(w, "kind")).is_some_and(|k| failed.contains(&k))).collect();
                let mut newest = 0;
                for w in &warns {
                    newest = newest.max(int(get(w, "t"))?);
                }
                let arms = [("summary", "distilledMt", failed[0]), ("blockSummary", "briefedMt", failed[1]), ("stallSummary", "stalledMt", failed[2])];
                newest > t || !arms.iter().any(|(k, stamp, warn)| {
                    let line = get(nd, k);
                    text(line) == Some("")
                        || truthy(line) && warns.iter().any(|w| text(get(w, "kind")) == Some(*warn)) && !matches!(get(nd, stamp), Value::Null)
                })
            }
            _ => true,
        };
        if !nothing {
            return Err(format!("the journal's {op} is not in the store yet"));
        }
    }
    Ok(())
}

fn refused(what: &str, why: String) -> Read {
    Read::Refused(format!("{what}: {why}"))
}

impl Own<'_> {
    pub fn store(&self, sid: &str) -> Read {
        let (p, j) = (PathBuf::from(self.goals).join(format!("{sid}.json")), PathBuf::from(self.overrides).join(format!("{sid}.jsonl")));
        let read = || -> Result<Value, String> {
            let store = match bytes(&p)? {
                Some(b) => decode(&b).map_err(|e| e.reason().to_string())?,
                None => Value::Object(vec![("rompUuid".into(), s(sid)), ("seq".into(), Value::Int(0)), ("nodes".into(), Value::Object(vec![])),
                                           ("placements".into(), Value::Object(vec![])), ("status".into(), Value::Object(vec![])),
                                           ("placementsV".into(), Value::Int(PLACEMENTS_V))]),
            };
            if !matches!(store, Value::Object(_)) {
                return Err("no object".into());
            }
            if let (Some(b), true) = (bytes(&j)?, p.exists()) {
                // a row that does not parse is passed by, as Python does
                let rows: Vec<Value> = lines(&b)?.into_iter().filter_map(|l| decode(l.as_bytes()).ok()).collect();
                idle(&store, &rows)?;
            }
            Ok(store)
        };
        match read() {
            Ok(v) => Read::Is(v, vec![p, j]),
            Err(e) => refused("store", e),
        }
    }

    /// The last row of each id, in the place of its first.
    pub fn captions(&self, sid: &str) -> Read {
        let p = PathBuf::from(self.captions).join(format!("{sid}.jsonl"));
        let read = || -> Result<Value, String> {
            let (mut out, mut at): (Vec<(String, Value)>, HashMap<String, usize>) = Default::default();
            let b = bytes(&p)?.unwrap_or_default();
            for l in b.split(|c| *c == b'\n').filter(|l| !l.is_empty()) {
                let Ok(row) = decode(l) else { continue };
                if !truthy(get(&row, "id")) {
                    continue;
                }
                let id = text(get(&row, "id")).ok_or("an id that is no text")?.to_string();
                match at.get(&id) {
                    Some(n) => out[*n].1 = row,
                    None => {
                        at.insert(id.clone(), out.len());
                        out.push((id, row));
                    }
                }
            }
            Ok(Value::Object(out))
        };
        match read() {
            Ok(v) => Read::Is(v, vec![p]),
            Err(e) => refused("captions", e),
        }
    }

    pub fn names(&self, sid: &str) -> Read {
        let p = PathBuf::from(self.names).join(sid);
        let read = || -> Result<Value, String> {
            let Some(b) = bytes(&p)? else { return Ok(Value::Null) };
            let t = String::from_utf8(b).map_err(|_| "not UTF-8".to_string())?;
            if t.contains('\r') {
                return Err("another line break".into());
            }
            Ok(Value::Array(t.trim_end_matches('\n').split('\t').map(s).collect()))
        };
        match read() {
            Ok(v) => Read::Is(v, vec![p]),
            Err(e) => refused("names", e),
        }
    }

    pub fn flags(&self, sid: &str) -> Read {
        let p = PathBuf::from(self.flags);
        let read = || -> Result<Value, String> {
            let Some(b) = bytes(&p)? else { return Ok(Value::Null) };
            Ok(get(&decode(&b).map_err(|e| e.reason().to_string())?, sid).clone())
        };
        match read() {
            Ok(v) => Read::Is(v, vec![p]),
            Err(e) => refused("flags", e),
        }
    }
}

/// Whether any of the files changed after `since`: Python may have read the version before.
pub fn moved(files: &[PathBuf], since: f64) -> bool {
    files.iter().any(|p| {
        let at = std::fs::metadata(p).and_then(|m| m.modified()).ok().and_then(|t| t.duration_since(UNIX_EPOCH).ok());
        at.is_some_and(|t| t.as_secs_f64() > since)
    })
}

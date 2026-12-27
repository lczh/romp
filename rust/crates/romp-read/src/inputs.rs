//! The session files this side reads for itself: the goal store with its override journal, the captions, the name and the flags,
//! of the session and of the peers its part names. Each is read as Python reads it (kernel/judge.py load_goals, kernel.py
//! _captions, _names_parts, _session_flags) and compared with what the kernel handed over; the part is derived over these.
//!
//! The journal of the user's gestures is replayed onto the store at every load, and nearly always changes nothing: the save it
//! was written beside survived. That much is decided here, row by row (judge._replay_overrides); a row that WOULD change the
//! store is refused by name, because what follows it (the verdict fold, the rollup) is not ported.
use crate::{get, int, list, num, s, text, truthy};
use romp_json::{Value, dumps};
use romp_transcript::decode;
use romp_views::record::{Num, OMap};
use romp_views::snapshot::{CaptionRow, Store};
use std::collections::HashMap;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::rc::Rc;

/// judge.PLACEMENTS_V, what a session without a store file is born with.
const PLACEMENTS_V: i64 = 18;

/// A file as last read.
pub type Stamp = Option<(i64, i64, u64, u64)>;

pub fn stamp(p: &Path) -> Stamp {
    std::fs::metadata(p).ok().map(|m| (m.mtime(), m.mtime_nsec(), m.len(), m.ino()))
}

/// A reading in both its forms: as JSON, which the helpers walk, and in romp-views' types, which the part is derived over.
pub struct Both<T> {
    pub json: Rc<Value>,
    pub typed: Rc<T>,
}

impl<T> Clone for Both<T> {
    fn clone(&self) -> Self {
        Both { json: self.json.clone(), typed: self.typed.clone() }
    }
}

type Cache<T> = HashMap<String, (Vec<Stamp>, Result<Both<T>, String>)>;

/// The files read, each kept until its stamp moves.
#[derive(Default)]
pub struct Files {
    stores: Cache<Store>,
    captions: Cache<OMap<CaptionRow>>,
    flags: Option<(Stamp, Result<Rc<Value>, String>)>,
    names: HashMap<String, (Stamp, Value)>,
    slept: Option<(PathBuf, Stamp, Rc<Vec<Nap>>)>,
}

/// A sleep of the host, from when to when.
pub type Nap = (Num, Num);

/// Sessions' readings kept; past it all are let go and read again as asked for.
const MOST: usize = 256;

fn kept<T: serde::de::DeserializeOwned>(
    cache: &mut Cache<T>, sid: &str, files: &[PathBuf], check: impl FnOnce(&T) -> Result<(), String>, read: impl FnOnce() -> Result<Value, String>,
) -> Result<Both<T>, String> {
    let now: Vec<Stamp> = files.iter().map(|p| stamp(p)).collect(); // before the read: what is read is that or newer
    if let Some((_, got)) = cache.get(sid).filter(|(at, _)| *at == now) {
        return got.clone();
    }
    let got = read().and_then(|v| {
        let text = dumps(&v);
        romp_views::load::refuse_big_ints(text.as_bytes())?;
        let typed = serde_json::from_slice(text.as_bytes()).map_err(|e| e.to_string())?;
        check(&typed)?;
        Ok(Both { json: Rc::new(v), typed: Rc::new(typed) })
    });
    if cache.len() >= MOST {
        cache.clear();
    }
    cache.insert(sid.to_string(), (now, got.clone()));
    got
}

/// Whether the port reads this store as Python does: asked once of each version, since a part of a session looks at its peers' too.
pub fn fit(st: &Store) -> Result<(), String> {
    romp_views::snapshot::validate_store("store", st)?;
    romp_views::layer6::validate_store("store", st)
}

pub struct Own<'a> {
    pub goals: &'a str,
    pub overrides: &'a str,
    pub captions: &'a str,
    pub names: &'a str,
    pub flags: &'a str,
}

impl<'a> Own<'a> {
    /// Where the files are, as a question says.
    pub fn of(o: &'a Value) -> Own<'a> {
        let dir = |k: &str| text(get(o, k)).unwrap_or("");
        Own { goals: dir("goals"), overrides: dir("overrides"), captions: dir("captions"), names: dir("names"), flags: dir("flags") }
    }
}

fn bytes(p: &PathBuf) -> Result<Option<Vec<u8>>, String> {
    match std::fs::read(p) {
        Ok(b) => Ok(Some(b)),
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(None),
        Err(e) => Err(e.kind().to_string()),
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

impl Files {
    /// The host's sleeps, oldest first: as many as the kernel knew of, from the log it adds each to (kernel._record_suspend). A row
    /// Python's reader passes over is passed over.
    pub fn slept(&mut self, state: &Path, known: &Value) -> Result<(Rc<Vec<Nap>>, usize), String> {
        let Value::Int(n) = known else { return Err("how often the host slept is no number".into()) };
        let n = usize::try_from(*n).map_err(|_| "how often the host slept is below nothing")?;
        if n == 0 {
            return Ok((Rc::default(), 0));
        }
        let path = state.join("kernel-downtime.jsonl");
        let now = stamp(&path);
        if self.slept.as_ref().is_none_or(|(p, at, _)| *p != path || *at != now) {
            let read = bytes(&path)?.unwrap_or_default();
            let mut all = Vec::new();
            for row in lines(&read)?.iter().filter_map(|l| decode(l.as_bytes()).ok()) {
                match (get(&row, "start"), get(&row, "end")) {
                    (Value::Null, _) | (_, Value::Null) => {}
                    (a, b) => all.push(num(a).zip(num(b)).ok_or("a sleep's time is no number")?),
                }
            }
            self.slept = Some((path, now, Rc::new(all)));
        }
        let all = self.slept.as_ref().map(|(_, _, v)| v.clone()).unwrap_or_default();
        if all.len() < n { Err("the log of the host's sleeps is behind the kernel".into()) } else { Ok((all, n)) }
    }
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

impl Own<'_> {
    pub fn store_files(&self, sid: &str) -> [PathBuf; 2] {
        [PathBuf::from(self.goals).join(format!("{sid}.json")), PathBuf::from(self.overrides).join(format!("{sid}.jsonl"))]
    }

    pub fn store(&self, files: &mut Files, sid: &str) -> Result<Both<Store>, String> {
        let [p, j] = self.store_files(sid);
        kept(&mut files.stores, sid, &[p.clone(), j.clone()], fit, || {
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
        })
        .map_err(|e| format!("store: {e}"))
    }

    /// The last row of each id, in the place of its first.
    pub fn captions_file(&self, sid: &str) -> PathBuf {
        PathBuf::from(self.captions).join(format!("{sid}.jsonl"))
    }

    pub fn captions(&self, files: &mut Files, sid: &str) -> Result<Both<OMap<CaptionRow>>, String> {
        let p = self.captions_file(sid);
        kept(&mut files.captions, sid, std::slice::from_ref(&p), |_| Ok(()), || {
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
        })
        .map_err(|e| format!("captions: {e}"))
    }

    pub fn names(&self, files: &mut Files, sid: &str) -> Result<Value, String> {
        let p = PathBuf::from(self.names).join(sid);
        let now = stamp(&p);
        if let Some((at, v)) = files.names.get(sid)
            && *at == now
        {
            return Ok(v.clone());
        }
        let read = || -> Result<Value, String> {
            let Some(b) = bytes(&p)? else { return Ok(Value::Null) };
            let t = String::from_utf8(b).map_err(|_| "not UTF-8".to_string())?;
            if t.contains('\r') {
                return Err("another line break".into());
            }
            Ok(Value::Array(t.trim_end_matches('\n').split('\t').map(s).collect()))
        };
        let v = read().map_err(|e| format!("names: {e}"))?;
        files.names.insert(sid.to_string(), (now, v.clone()));
        Ok(v)
    }

    pub fn flags(&self, files: &mut Files, sid: &str) -> Result<Value, String> {
        let p = PathBuf::from(self.flags);
        let now = stamp(&p);
        if files.flags.as_ref().is_none_or(|(at, _)| *at != now) {
            let read = || match bytes(&p)? {
                Some(b) => decode(&b).map(Rc::new).map_err(|e| e.reason().to_string()),
                None => Ok(Rc::new(Value::Null)),
            };
            files.flags = Some((now, read()));
        }
        match &files.flags.as_ref().expect("just read").1 {
            Ok(v) => Ok(get(v, sid).clone()),
            Err(e) => Err(format!("flags: {e}")),
        }
    }
}

/// Whether any of the files changed after `since`: Python may have read the version before.
pub fn moved(files: &[PathBuf], since: f64) -> bool {
    files.iter().any(|p| {
        // the change time too: a file written aside and then put in place is as old as its writing, and changes as it is renamed
        std::fs::metadata(p).is_ok_and(|m| {
            let at = |s: i64, n: i64| s as f64 + n as f64 / 1e9;
            at(m.mtime(), m.mtime_nsec()).max(at(m.ctime(), m.ctime_nsec())) > since
        })
    })
}

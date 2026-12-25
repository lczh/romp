//! What the mail service asks of the kernel, which owns the sessions: the live listing, one session by an old transcript's id, and the
//! small posts. A kernel that refuses, one that did not answer and one that is not there are three things, and callers rely on it.
use crate::halves::carried;
use crate::http::{Answer, Fault, ask};
use crate::json::{self, Look, Value, given, object, string};
use crate::log::say;
use crate::state::{State, var};
use crate::{Odd, format, mbox, py, texts};
use std::collections::HashSet;
use std::path::Path;
use std::sync::Mutex;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

/// The listing's wait. With the 15 s a client gives the bus it is one budget: a refusal takes the bus two of these.
pub const LISTING_WAIT: Duration = Duration::from_secs(6);
const POST_WAIT: Duration = Duration::from_secs(2);
const QUOTE: usize = 400;

pub struct Kernel {
    port: u16,
    token: String,
    /// A file of the listing's rows in place of a kernel, for tests; the other questions then find no kernel.
    seam: Option<String>,
    refusing_since: Mutex<Option<i64>>,
    misses: Mutex<HashSet<String>>,
}

#[derive(Debug, PartialEq)]
pub enum Listing {
    Rows(Vec<Value>),
    /// It answered that it cannot list. No session is dead on that, nor on the next.
    Refused { status: u16, error: String },
    Silent,
}

impl Listing {
    /// Why nobody's liveness can be told, for the reader of a refusal. None when the listing answered.
    pub fn unanswered(&self) -> Option<String> {
        match self {
            Listing::Rows(_) => None,
            Listing::Refused { status, error } => {
                let said = if error.is_empty() { py::fill(texts::LISTING_NO_REASON, &[&status.to_string()]) } else { py::fill(texts::LISTING_SAID, &[error]) };
                Some(py::fill(texts::LISTING_REFUSED_WHY, &[&said]))
            }
            Listing::Silent => Some(texts::LISTING_SILENT_WHY.into()),
        }
    }
}

#[derive(Debug, PartialEq)]
pub enum Posted {
    Answer(Value),
    Refused { status: u16 },
    /// It went out and no answer came: the kernel may have acted on it.
    Unanswered,
    /// It did not go out, or what came back is no answer.
    Unreached,
}

pub fn now() -> i64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map_or(0, |d| d.as_secs() as i64)
}

/// A refusal's reason, from a bounded piece of its body; as it came, not carried.
fn reason(a: &Answer, most: usize) -> String {
    py::squeeze(&String::from_utf8_lossy(&a.body[..a.body.len().min(most)]))
}

impl Kernel {
    pub fn new(st: &State) -> Kernel {
        Kernel { port: st.kernel_port, token: st.token.clone(), seam: var("ROMP_SESSIONS_FILE"), refusing_since: Mutex::new(None), misses: Mutex::default() }
    }

    /// GET, for an answer that has a wait of its own.
    pub fn get(&self, target: &str, wait: Duration) -> Result<Answer, Fault> {
        ask(self.port, "GET", target, &self.token, None, wait)
    }

    /// The live sessions as the kernel lists them; `threads` adds the comment threads. The wait and the time are the caller's, for the
    /// bus's own are a test's to set (bus/clock.rs).
    pub fn sessions(&self, threads: bool, wait: Duration, now: i64) -> Listing {
        if let Some(file) = &self.seam {
            let Ok(Value::Array(mut rows)) = json::read(Path::new(file)) else { return Listing::Rows(Vec::new()) };
            rows.retain(|r| threads || given(r, "thread").is_none());
            return Listing::Rows(rows);
        }
        let Ok(a) = self.get(if threads { "/sessions?threads=1" } else { "/sessions" }, wait) else { return Listing::Silent };
        let mut since = self.refusing_since.lock().unwrap_or_else(|e| e.into_inner());
        if !a.is_ok() {
            let text = reason(&a, 4096);
            let mut error = match json::loads(&text).map(|v| v.get("error").cloned()) {
                Ok(Some(Value::Str(said))) => py::squeeze(&said),
                _ => carried(&text),
            };
            if error.chars().count() > QUOTE {
                error = py::first(&error, QUOTE - 1).to_string() + "…";
            }
            if since.is_none() {
                *since = Some(now);
                say(&py::fill(texts::LISTING_REFUSED, &[&a.status.to_string(), &error]));
            }
            return Listing::Refused { status: a.status, error };
        }
        // an answer without a body is none, and says nothing of who lives
        let Some(rows) = a.json().ok().filter(|_| !a.body.is_empty()) else { return Listing::Silent };
        if let Some(t) = since.take() {
            say(&py::fill(texts::LISTING_BACK, &[&format::hhmm(&Value::Int(t))]));
        }
        Listing::Rows(if let Value::Array(rows) = rows { rows } else { Vec::new() })
    }

    /// The row of the live session that has owned transcript `fsid`, which a process started before a /clear still carries. None when no
    /// session claims it, more than one does, or the kernel is no help. A 404 is the usual miss, said once.
    pub fn session_by_fsid(&self, fsid: &str) -> Result<Option<Value>, Odd> {
        if self.seam.is_some() {
            return Ok(None);
        }
        let target = format!("/sessions/by-fsid?fsid={}", py::quote(fsid, ""));
        let Ok(a) = self.get(&target, LISTING_WAIT) else { return Ok(None) };
        if !a.is_ok() {
            if a.status != 404 || self.misses.lock().unwrap_or_else(|e| e.into_inner()).insert(target.clone()) {
                say(&py::fill(texts::KERNEL_REFUSED_GET, &[&target, &a.status.to_string(), &carried(&reason(&a, 512))]));
            }
            return Ok(None);
        }
        match a.json() {
            Ok(row @ Value::Object(_)) if row.get("ok") != Some(&Value::Bool(false)) => {
                Ok(agents(&[row])?.pop().filter(|r| mbox::is_safe_id(r.text("id"))))
            }
            _ => Ok(None),
        }
    }

    pub fn post(&self, path: &str, body: &Value, wait: Duration) -> Posted {
        if self.seam.is_some() {
            return Posted::Unreached;
        }
        let a = match ask(self.port, "POST", path, &self.token, Some(&json::dumps(body)), wait) {
            Ok(a) => a,
            Err(Fault::Unanswered(_)) => return Posted::Unanswered,
            Err(_) => return Posted::Unreached,
        };
        if !a.is_ok() {
            say(&py::fill(texts::KERNEL_REFUSED_POST, &[path, &a.status.to_string(), &carried(&reason(&a, 512))]));
            return Posted::Refused { status: a.status };
        }
        match a.json() {
            Ok(Value::Null) => Posted::Unreached,
            Ok(v) => Posted::Answer(v),
            Err(Fault::Unanswered(_)) => Posted::Unanswered,
            Err(_) => Posted::Unreached,
        }
    }

    /// Whether this machine's kernel is up at all: a bus with no local session stays while it is. It asks no token for this.
    pub fn is_up(&self, wait: Duration) -> bool {
        self.seam.is_none() && ask(self.port, "GET", "/healthz", "", None, wait).is_ok_and(|a| a.is_ok())
    }

    /// Publish or clear a session's working note, which the kernel keeps: its answer, None when it did not take the note or did not say.
    pub fn publish_working(&self, sid: &str, text: &Value) -> Option<Value> {
        match self.post("/working", &object([("id", string(sid)), ("text", text.clone())]), POST_WAIT) {
            Posted::Answer(v) => Some(v),
            _ => None,
        }
    }
}

/// The listing's rows as the mail service's own, in the order `/agents` writes their fields.
pub fn agents(rows: &[Value]) -> Result<Vec<Value>, Odd> {
    let mut out = Vec::new();
    for row in rows {
        if !matches!(row, Value::Object(_)) {
            return Err(Odd("a listing with something that is no row"));
        }
        let Some(id) = given(row, "id") else { continue };
        let name = match (given(row, "name"), id) {
            (Some(name), _) => name.clone(),
            (None, Value::Str(id)) => string(py::first(id, 8)),
            _ => return Err(Odd("a session without a name whose id is no text")),
        };
        let field = |name: &'static str| (name, row.get(name).cloned().unwrap_or_else(|| string("")));
        let mut agent = object([("name", name), ("id", id.clone()), ("remote", Value::Bool(false)), field("working"), field("dir"), field("lastSid"),
                                field("state"), field("backend")]);
        if let (Some(_), Value::Object(fields)) = (given(row, "thread"), &mut agent) {
            fields.push(("thread".into(), Value::Bool(true)));
            fields.push(("parent".into(), given(row, "parent").cloned().unwrap_or_else(|| string(""))));
        }
        out.push(agent);
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::http::tests::said;

    #[test]
    fn an_answer_without_a_body_is_none() {
        let listing = |answer| {
            let k = Kernel { port: said(answer), token: String::new(), seam: None, refusing_since: Mutex::new(Some(1)), misses: Mutex::default() };
            (k.sessions(true, LISTING_WAIT, 2), k.refusing_since.lock().unwrap().is_some())
        };
        assert_eq!(listing(b"HTTP/1.0 200 OK\r\nContent-Length: 0\r\n\r\n"), (Listing::Silent, true), "and no end of a refusal");
        assert_eq!(listing(b"HTTP/1.0 200 OK\r\n\r\nno"), (Listing::Silent, true));
        for rows in [&b"HTTP/1.0 200 OK\r\n\r\n[]"[..], b"HTTP/1.0 200 OK\r\n\r\n{}"] {
            assert_eq!(listing(rows), (Listing::Rows(Vec::new()), false));
        }
    }
}

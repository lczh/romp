//! Who is calling, and whether that session's mail is on.
//!
//! CLAUDE_CODE_SESSION_ID names a transcript, and a /clear or a resume moves a session off it, while every store is keyed by the
//! session's stable id: so the id is looked up at the kernel, and only without one is it taken as it is. A Codex session's shell has
//! only CODEX_THREAD_ID, which the kernel's Codex registry maps.
use crate::halves::{carried, of_path};
use crate::json::{Look, Value, given, read};
use crate::kernel::{Kernel, LISTING_WAIT, Listing, agents, now};
use crate::log::say;
use crate::mbox::is_safe_id;
use crate::py::{self, Fault, fill};
use crate::{Odd, texts};
use std::env;
use std::path::{Path, PathBuf};

#[derive(Debug, PartialEq)]
pub enum Own {
    Id(String),
    /// Neither variable is set: no session's shell.
    Nobody,
    /// A Codex session's shell whose thread names no session, and why. Never to be treated as nobody's.
    Broken(String),
}

/// The id the environment gives.
pub fn own_id(root: &Path) -> Result<Own, Odd> {
    let text = |name| match env::var(name) {
        Ok(v) => Ok(Some(carried(&v))),
        Err(env::VarError::NotPresent) => Ok(None),
        Err(_) => Err(Odd("a session id that is not UTF-8")),
    };
    if let Some(id) = text("CLAUDE_CODE_SESSION_ID")?.as_deref().map(py::strip).filter(|v| !v.is_empty()) {
        return Ok(Own::Id(id.into()));
    }
    Ok(match text("CODEX_THREAD_ID")?.as_deref().map(py::strip) {
        None => Own::Nobody,
        Some("") => Own::Broken(texts::CODEX_BLANK.into()),
        Some(thread) => {
            let registry = root.join("codex/registry.json");
            codex_session(&registry, read_told(&registry)?, thread).map_or_else(Own::Broken, Own::Id)
        }
    })
}

/// `read`, where the fault goes into a text: one that Python's versions word differently is Python's to tell.
pub fn read_told(path: &Path) -> Result<Result<Value, Fault>, Odd> {
    match read(path) {
        Err(f) if f.by_version => Err(Odd("a fault whose words depend on Python's version")),
        read => Ok(read),
    }
}

/// The one live session of a Codex thread, or the sentence that says why there is not exactly one.
fn codex_session(path: &Path, rows: Result<Value, Fault>, thread: &str) -> Result<String, String> {
    let shown = of_path(path);
    let rows = rows.map_err(|f| match f.kind {
        _ if f.missing => fill(texts::CODEX_NO_REGISTRY, &[&shown]),
        "JSONDecodeError" | "UnicodeDecodeError" => fill(texts::CODEX_REGISTRY_NOT_JSON, &[&shown, &f.text]),
        _ => fill(texts::CODEX_REGISTRY_UNREAD, &[&shown, &f.text]),
    })?;
    let Value::Object(rows) = &rows else { return Err(fill(texts::CODEX_REGISTRY_NOT_OBJECT, &[&shown])) };
    let claims: Vec<_> = rows.iter().filter(|(_, r)| r.get("tid").is_some_and(|t| matches!(t, Value::Str(t) if t == thread))).collect();
    if claims.iter().any(|(sid, _)| !is_safe_id(sid)) {
        return Err(fill(texts::CODEX_MALFORMED_ROW, &[&shown]));
    }
    let live: Vec<&String> = claims.iter().filter(|(_, r)| given(r, "dead").is_none()).map(|(sid, _)| sid).collect();
    match live[..] {
        [sid] => Ok(sid.clone()),
        [] if claims.is_empty() => Err(fill(texts::CODEX_UNKNOWN, &[&shown])),
        [] => Err(fill(texts::CODEX_ENDED, &[&shown])),
        _ => Err(fill(texts::CODEX_CLAIMED_TWICE, &[&live.len().to_string(), &shown])),
    }
}

/// The calling session. No id: not one, and `broken` says when that is a fault.
#[derive(Default)]
pub struct Me {
    pub id: Option<String>,
    pub name: Option<String>,
    pub broken: Option<String>,
}

/// Its stable id and its name, from one listing of the kernel's: the row with this id, else the one whose current transcript it is, else
/// the kernel's word on who owned that transcript. Without a row, the id as given, or the session's own when its registry row says that
/// this is its transcript now, and the name in STATE/names.
pub fn me(root: &Path, kernel: &Kernel) -> Result<Me, Odd> {
    let id = match own_id(root)? {
        Own::Id(id) => id,
        Own::Nobody => return Ok(Me::default()),
        Own::Broken(why) => return Ok(Me { broken: Some(why), ..Me::default() }),
    };
    let rows = match kernel.sessions(true, LISTING_WAIT, now()) {
        Listing::Rows(rows) => agents(&rows)?,
        _ => Vec::new(),
    };
    let mut row = rows.iter().find(|a| a.text("id") == id).or_else(|| rows.iter().find(|a| a.text("lastSid") == id)).cloned();
    if row.is_none() && !rows.is_empty() {
        row = kernel.session_by_fsid(&id)?;
    }
    if let Some(row) = row {
        let Some(Value::Str(name)) = row.get("name") else { return Err(Odd("a session name that is no text")) };
        return Ok(Me { id: Some(row.text("id").into()), name: Some(name.clone()), broken: None });
    }
    let id = hook_box(root, &id)?;
    let name = kept_name(root, &id).ok().filter(|n| !n.is_empty());
    Ok(Me { id: Some(id), name, broken: None })
}

/// The name in STATE/names, where a session's stays when the kernel no longer lists it.
pub fn kept_name(root: &Path, sid: &str) -> Result<String, Fault> {
    py::read_text(&root.join("names").join(sid)).map(|text| carried(py::strip(text.split('\t').next().unwrap_or(""))))
}

/// The mailbox a Claude hook's payload id names: the session's own (ROMP_SID) when its registry row says that this is its transcript now,
/// as after a /clear, and else the id as given, so that a `claude -p` the session runs never drains the session's mail.
pub fn hook_box(root: &Path, given_id: &str) -> Result<String, Odd> {
    let own = match env::var("ROMP_SID") {
        Ok(v) => py::strip(&v).to_string(),
        Err(env::VarError::NotPresent) => String::new(),
        Err(_) => return Err(Odd("a session id that is not UTF-8")),
    };
    if given_id.is_empty() || own.is_empty() || given_id == own || !is_safe_id(&own) {
        return Ok(given_id.into());
    }
    let path = root.join("sdk").join(format!("{own}.json"));
    match read_told(&path)? {
        Ok(row) if row.text("lastSid") == given_id => return Ok(own),
        Err(f) if !f.missing => say(&fill(texts::REGISTRY_UNREAD, &[&of_path(&path), &f.text, given_id])),
        _ => {}
    }
    Ok(given_id.into())
}

/// The kernel's flags of each session, under the state root.
pub const FLAGS: &str = "session-flags.json";

/// Whose mail is off: the kernel's session flags and its session records, read again at each question.
pub struct Doors {
    root: PathBuf,
    last: Option<Value>,
    said: bool,
}

impl Doors {
    pub fn new(root: &Path) -> Doors {
        Doors { root: root.into(), last: None, said: false }
    }

    /// Why `sid` can neither send nor receive, "" when it can: `thread` (a comment thread, until it is broken out or its flags carry
    /// threadMail), `unreadable` (its record cannot be read: closed), `flags` (the flags cannot, and none are known: closed for all),
    /// `isolation` (the user turned its mailbox off).
    pub fn why_off(&mut self, sid: &str) -> &'static str {
        if sid.is_empty() {
            return "";
        }
        let known = self.read_flags();
        let own = self.last.as_ref().and_then(|f| f.get(sid)).filter(|f| matches!(f, Value::Object(_)));
        let on = |name| own.and_then(|f| given(f, name)).is_some();
        match thread_of(&self.root, sid).as_str() {
            texts::THREAD_REG_UNREADABLE => "unreadable",
            t if !t.is_empty() && own.and_then(|f| f.get("threadMail")) != Some(&Value::Bool(true)) => "thread",
            _ if !known => "flags",
            _ if on("postalServiceOff") || on("postalOff") => "isolation",
            _ => "",
        }
    }

    /// Whether the flags are known: read now, or the last that were. A missing file is none set, unless the kernel moved a torn one aside.
    fn read_flags(&mut self) -> bool {
        let fault = match read(&self.root.join(FLAGS)) {
            Ok(flags @ Value::Object(_)) => {
                self.last = Some(flags);
                None
            }
            Ok(_) => Some(fill(texts::FLAGS_UNREAD, &["ValueError", "not an object"])),
            Err(f) if f.missing => {
                let aside = format!("{FLAGS}.corrupt-");
                // a root that cannot be listed shows none: Python means to take it for one that holds one, but its glob swallows the error
                let torn = std::fs::read_dir(&self.root).is_ok_and(|d| d.flatten().any(|e| e.file_name().to_string_lossy().starts_with(&aside)));
                if !torn {
                    self.last = Some(Value::Object(Vec::new()));
                }
                torn.then(|| texts::FLAGS_QUARANTINED.into())
            }
            Err(f) => Some(fill(texts::FLAGS_UNREAD, &[f.kind, py::first(&f.text, 80)])),
        };
        if let Some(what) = &fault && !self.said {
            say(&fill(texts::FLAGS_FAULT, &[what, if self.last.is_some() { texts::FLAGS_LAST_STAND } else { texts::FLAGS_NONE_KNOWN }]));
        }
        self.said = fault.is_some();
        self.last.is_some()
    }
}

/// The session a comment thread belongs to, "" for an ordinary session, THREAD_REG_UNREADABLE for a record that cannot be read.
fn thread_of(root: &Path, sid: &str) -> String {
    if !is_safe_id(sid) {
        return String::new();
    }
    let path = root.join("sdk").join(format!("{sid}.json"));
    if let Err(e) = std::fs::metadata(&path) {
        // no such record, or a path that cannot hold one; any other fault is a record that is there
        return if is_missing(&e) { "" } else { texts::THREAD_REG_UNREADABLE }.into();
    }
    match read(&path) {
        Ok(row @ Value::Object(_)) => given(&row, "threadOf").map(Look::str).unwrap_or_default(),
        _ => texts::THREAD_REG_UNREADABLE.into(),
    }
}

/// ENOENT, ENOTDIR, EBADF, ELOOP: the kernel's own reader has the same four (REG_MISSING_ERRNOS).
pub fn is_missing(e: &std::io::Error) -> bool {
    const ELOOP: i32 = if cfg!(target_os = "macos") { 62 } else { 40 };
    matches!(e.raw_os_error(), Some(2 | 20 | 9 | ELOOP))
}

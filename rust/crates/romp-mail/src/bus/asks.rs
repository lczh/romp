//! What the bus asks of the kernel (crate::kernel), each with its own wait, and whom the answers name.
use super::clock::Limit;
use super::{Bus, Stop, say};
use crate::ident::kept_name;
use crate::json::{Look, Value, given, object, string};
use crate::kernel::{Listing, Posted, agents};
use crate::mbox::is_safe_id;
use crate::py::{self, fill};
use crate::texts;

/// `str(row["name"])`, for a text.
pub fn name_of(row: &Value) -> String {
    row.get("name").map(Look::str).unwrap_or_default()
}

pub fn is(row: &Value, field: &str, text: &str) -> bool {
    matches!(row.get(field), Some(Value::Str(s)) if s == text)
}

impl Bus {
    /// The live sessions as the kernel lists them; `threads` adds the comment threads.
    pub fn listing(&self, threads: bool) -> Listing {
        self.kernel.sessions(threads, self.clock.limit(Limit::Listing), self.clock.seconds())
    }

    /// The live sessions as the mail service's own rows, and how the listing went.
    pub fn local_checked(&self, threads: bool) -> Result<(Vec<Value>, Listing), Stop> {
        let listing = self.listing(threads);
        let rows = match &listing {
            Listing::Rows(rows) => agents(rows).map_err(|odd| Stop::Fault(odd.0.into()))?,
            _ => Vec::new(),
        };
        Ok((rows, listing))
    }

    /// The live sessions and their comment threads.
    pub fn local(&self) -> Result<Vec<Value>, Stop> {
        self.local_checked(true).map(|(rows, _)| rows)
    }

    /// The answer's object as Python's _kernel_post gives it, a refusal and a silence made into one; None when nobody was reached. An
    /// answer that is no object says nothing, so mail it was about goes back unread (Python stops there, and leaves the mail claimed).
    pub fn post(&self, path: &str, body: &Value, limit: Limit) -> Option<Value> {
        let no = |name, v| Some(object([("ok", Value::Bool(false)), (name, v)]));
        match self.kernel.post(path, body, self.clock.limit(limit)) {
            Posted::Answer(v @ Value::Object(_)) => Some(v),
            Posted::Answer(_) => Some(Value::Object(Vec::new())),
            Posted::Refused { status } => no("status", Value::Int(status.into())),
            Posted::Unanswered => no("unanswered", Value::Bool(true)),
            Posted::Unreached => None,
        }
    }

    /// The kernel's tunnels and the hosts it knows, None when it does not say.
    pub fn tunnels(&self) -> Option<Value> {
        self.kernel.get("/tunnels", self.clock.limit(Limit::Tunnels)).ok().filter(|a| a.is_ok())?.json().ok()
    }

    /// Who is known by `sid`: its live row's name, else the one in STATE/names, else the id's start.
    pub fn name_for(&self, sid: &str, rows: Option<&[Value]>) -> Result<String, Stop> {
        if sid.is_empty() {
            return Ok("?".into());
        }
        let asked = if rows.is_none() { self.local()? } else { Vec::new() };
        if let Some(row) = rows.unwrap_or(&asked).iter().find(|a| is(a, "id", sid)) {
            return Ok(name_of(row));
        }
        Ok(kept_name(&self.st.root, sid).ok().filter(|n| !n.is_empty()).unwrap_or_else(|| py::first(sid, 8).into()))
    }

    /// Say something on the dashboard too, that has no reader otherwise.
    pub fn notice(&self, text: &str) {
        say(text);
        let r = self.post("/postal-notice", &object([("text", string(text))]), Limit::Post);
        if r.as_ref().is_some_and(|r| given(r, "ok").is_some()) {
            if std::mem::take(&mut self.memory().dashboard_missed) {
                say(texts::DASHBOARD_HEARS);
            }
        } else if !std::mem::replace(&mut self.memory().dashboard_missed, true) {
            let refused = r.is_some_and(|r| r.truthy() && given(&r, "unanswered").is_none());
            say(&fill(texts::DASHBOARD_MISSED, &[if refused { texts::NOTICE_REFUSED } else { texts::NOTICE_UNANSWERED }]));
        }
    }

    /// The heartbeat sessions still in time, after the kernel's own rows.
    pub fn with_far(&self, mut rows: Vec<Value>) -> Vec<Value> {
        let now = self.clock.now();
        let own: Vec<Value> = rows.iter().filter_map(|a| a.get("id").cloned()).collect();
        for (sid, name, at) in &self.memory().heartbeats {
            if now - at < self.set.heartbeat_ttl as f64 && !own.contains(&string(sid)) {
                rows.push(object([("name", name.clone()), ("id", string(sid)), ("remote", Value::Bool(true))]));
            }
        }
        rows
    }

    /// The session a name means here, or a mailbox by its own id.
    pub fn recipient_for(&self, to: &str, rows: &[Value]) -> Result<Option<String>, Stop> {
        if let Some(a) = self.with_far(rows.to_vec()).iter().find(|a| is(a, "name", to)) {
            return Ok(Some(a.text("id").into()));
        }
        Ok((is_safe_id(to) && super::boxes::is_dir(&self.postal.join("mail").join(to))?).then(|| to.into()))
    }
}

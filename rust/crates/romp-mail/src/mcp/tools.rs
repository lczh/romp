//! The six tools, as the session whose child this is: postal_service.py's _mcp_call. What it asks of the bus and the kernel it asks in
//! that order, and what Python raises on the way, a wrong type mostly, is worded as there: the reader sees those words.
use super::Server;
use crate::client::{Bus, BusError, working_unconfirmed};
use crate::ident::Me;
use crate::json::{Look, Value, clip, given, object, string};
use crate::log::say;
use crate::py::{fill, quote, strip};
use crate::{Odd, format, texts};
use std::sync::atomic::Ordering;

/// What a tool answers, and whether that is an error.
pub type Said = (String, bool);

/// The words of the exception a tool ended with.
#[derive(Debug, PartialEq)]
pub struct Raised(pub String);

impl From<BusError> for Raised {
    fn from(e: BusError) -> Raised {
        Raised(e.text)
    }
}

impl From<Odd> for Raised {
    fn from(odd: Odd) -> Raised {
        Raised(odd.0.into())
    }
}

fn well(text: impl Into<String>) -> Result<Said, Raised> {
    Ok((text.into(), false))
}

fn refused(text: impl Into<String>) -> Result<Said, Raised> {
    Ok((text.into(), true))
}

fn kind(v: &Value) -> &'static str {
    match v {
        Value::Null => "NoneType",
        Value::Bool(_) => "bool",
        Value::Int(_) | Value::BigInt(_) => "int",
        Value::Float(_) => "float",
        Value::Str(_) => "str",
        Value::Array(_) => "list",
        Value::Object(_) => "dict",
    }
}

fn no_attribute(v: &Value, name: &str) -> Raised {
    Raised(format!("'{}' object has no attribute '{name}'", kind(v)))
}

/// `v.get(name)`.
pub fn member<'a>(v: &'a Value, name: &str) -> Result<Option<&'a Value>, Raised> {
    if matches!(v, Value::Object(_)) { Ok(v.get(name)) } else { Err(no_attribute(v, "get")) }
}

impl Server {
    /// Run one tool: an identity and, until this session is known as local to its bus, a sign of life with every call.
    pub fn call(&self, name: &Value, args: &Value) -> Result<Said, Raised> {
        let me = self.me()?;
        if !self.is_local.load(Ordering::Relaxed) {
            self.announce(&me);
        }
        let Value::Str(tool) = name else { return refused(fill(texts::MCP_UNKNOWN_TOOL, &[&name.str()])) };
        match tool.as_str() {
            "send_message" => self.send(&me, args),
            "check_inbox" => self.check_inbox(&me),
            "list_agents" => {
                match self.bus().ask("GET", &format!("/agents?me={}", quote(me.name.as_deref().unwrap_or(""), "/")), None) {
                    Ok(v) => well(format::agents(self.rows(&v, "agents")?, me.name.as_deref(), me.id.as_deref())),
                    Err(e) => refused(e.text),
                }
            }
            "set_working" => self.set_working(&me, args),
            "check_sent" => {
                let Some(id) = &me.id else { return refused(no_identity(&me)) };
                let v = self.bus().ask("GET", &format!("/sent?id={}", quote(id, "/")), None)?;
                well(format::receipts(self.rows(&v, "sent")?))
            }
            "recall_message" => self.recall(&me, args),
            _ => refused(fill(texts::MCP_UNKNOWN_TOOL, &[tool])),
        }
    }

    /// Never Client::act: after a whole request this process may still become another program.
    fn bus(&self) -> Bus<'_> {
        Bus(&self.st)
    }

    /// The list under `name` in the bus's answer. One that is no list is a fault, never "there is nothing".
    fn rows<'v>(&self, answer: &'v Value, name: &str) -> Result<&'v [Value], Raised> {
        member(answer, name)?; // Python's own words for an answer that is no object
        Ok(self.bus().list(answer, name)?)
    }

    /// Tell the bus that this session lives: whether it said that the session is one of its own machine's.
    pub fn announce(&self, me: &Me) -> bool {
        let Some(id) = &me.id else { return false };
        let beat = object([("id", string(id)), ("name", string(me.name.as_deref().unwrap_or("?")))]);
        self.bus().ask("POST", "/heartbeat", Some(&beat)).is_ok_and(|v| v.get("local") == Some(&Value::Bool(true)))
    }

    fn send(&self, me: &Me, args: &Value) -> Result<Said, Raised> {
        let (to, body) = (member(args, "to")?, member(args, "body")?);
        let kind = member(args, "kind")?.map(Look::str).unwrap_or_default();
        let kind = strip(&kind).to_lowercase();
        let (Some(to), Some(body)) = (to.filter(|v| v.truthy()), body.filter(|v| v.truthy())) else { return refused(texts::MCP_SEND_NEEDS) };
        if !matches!(kind.as_str(), "delegate" | "coordinate" | "question") {
            return refused(texts::MCP_KIND_NEEDED);
        }
        let Some(id) = &me.id else { return refused(fill(texts::MCP_SEND_NO_IDENTITY, &[me.broken.as_deref().unwrap_or(texts::MCP_NO_ID)])) };
        let tracked = match args.get("tracked") {
            None | Some(Value::Null) => false,
            Some(Value::Bool(b)) => *b,
            Some(v) => return refused(fill(texts::MCP_TRACKED_BAD, &[&fill(texts::NOT_A_BOOL, &["tracked", &clip(v)])])),
        };
        let tracked = tracked && kind == "delegate";
        let mut mail = object([("to", to.clone()), ("from", string(me.name.as_deref().unwrap_or("unknown"))), ("from_id", string(id)), ("body", body.clone()),
                               ("kind", string(&kind))]);
        if let (true, Value::Object(fields)) = (tracked, &mut mail) {
            fields.push(("tracked".into(), Value::Bool(true)));
        }
        let v = match self.bus().ask("POST", "/send", Some(&mail)) {
            Ok(v) => v,
            Err(e) => return refused(e.text),
        };
        let to = to.str();
        // what became of it, in the bus's words: relayed and parked mail is not delivered yet
        if let Some(note) = if v.truthy() { member(&v, "note")?.filter(|n| n.truthy()) } else { None } {
            return well(fill(texts::MCP_NOTE, &[&to, &note.str()]));
        }
        let text = match kind.as_str() {
            "question" => texts::MCP_QUESTION,
            "delegate" if tracked => texts::MCP_TRACKED,
            "delegate" => texts::MCP_DELEGATE,
            _ => texts::MCP_DELIVERED,
        };
        well(fill(text, &[&to]))
    }

    fn check_inbox(&self, me: &Me) -> Result<Said, Raised> {
        let Some(id) = &me.id else { return refused(no_identity(me)) };
        match self.bus().ask("GET", &format!("/inbox?id={}", quote(id, "/")), None) {
            Ok(v) => {
                let mail = self.rows(&v, "messages")?;
                well(if mail.is_empty() { texts::MCP_NO_MAIL.into() } else { format::inbox(mail, id) })
            }
            Err(e) if e.is_inbox_fault() => refused(texts::MCP_INBOX_FAULT),
            Err(e) => {
                say(&fill(texts::MCP_INBOX_NO_ANSWER, &[id, &e.text]));
                refused(texts::MCP_INBOX_UNREACHED)
            }
        }
    }

    fn set_working(&self, me: &Me, args: &Value) -> Result<Said, Raised> {
        let Some(id) = &me.id else { return refused(no_identity(me)) };
        let is_there = match args {
            Value::Object(_) => args.get("text").is_some(),
            Value::Array(items) => items.contains(&string("text")),
            Value::Str(s) => s.contains("text"),
            other => return Err(Raised(format!("argument of type '{}' is not iterable", kind(other)))),
        };
        let text = if is_there { member(args, "text")?.filter(|t| **t != Value::Null) } else { None };
        let Some(text) = text else { return refused(texts::MCP_WORKING_NEEDS) };
        let landed = match self.kernel.publish_working(id, text) {
            Some(v) => member(&v, "ok")? != Some(&Value::Bool(false)),
            None => false,
        };
        let Value::Str(text) = text else { return Err(no_attribute(text, "strip")) };
        if !landed {
            return refused(working_unconfirmed(text));
        }
        well(if strip(text).is_empty() { texts::MCP_WORKING_CLEARED.into() } else { fill(texts::MCP_WORKING, &[text]) })
    }

    fn recall(&self, me: &Me, args: &Value) -> Result<Said, Raised> {
        let given_or_empty = |name| Ok::<_, Raised>(member(args, name)?.cloned().unwrap_or_else(|| string("")));
        let (to, id) = (given_or_empty("to")?, given_or_empty("id")?);
        if !to.truthy() && !id.truthy() {
            return refused(texts::MCP_RECALL_NEEDS);
        }
        let Some(own) = &me.id else { return refused(no_identity(me)) };
        let v = self.bus().ask("POST", "/recall", Some(&object([("from_id", string(own)), ("to", to), ("id", id)])))?;
        let (removed, kept) = (self.rows(&v, "removed")?, self.rows(&v, "kept")?);
        if removed.is_empty() && kept.is_empty() {
            return well(texts::MCP_RECALL_NOTHING);
        }
        let word = |k: &Value, name, none: &str| k.get(name).map_or_else(|| none.to_string(), Look::str);
        let mut lines = Vec::new();
        if !removed.is_empty() {
            lines.push(fill(texts::MCP_RECALLED, &[&removed.len().to_string()]));
            lines.extend(removed.iter().map(|r| fill(texts::MCP_RECALLED_ROW, &[&word(r, "to", ""), &word(r, "body", "")])));
        }
        for k in kept {
            let why = given(k, "why").map_or_else(|| fill(texts::WHY_CARRIED, &[&word(k, "host", "?")]), Look::str);
            let tail = if given(k, "carried").is_some() { texts::RECALL_READ } else { "" };
            lines.push(fill(texts::MCP_KEPT_ROW, &[&word(k, "to", "?"), &word(k, "id", "?"), &why, tail, &word(k, "body", "")]));
        }
        well(lines.join("\n"))
    }
}

fn no_identity(me: &Me) -> String {
    me.broken.as_ref().map_or_else(|| texts::MCP_NOT_A_SESSION.into(), |why| fill(texts::MCP_IDENTITY_BROKEN, &[why]))
}

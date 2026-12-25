//! The mailbox files, STATE/postal/mail/<session>/{tmp,new,cur}/<message>: a header block, a blank line, the body. A message is unread in
//! new/, read in cur/, and is moved between them only by rename, under one name for its whole life (bus/boxes.rs).
use crate::halves::carried;
use crate::json::{Value, object, string};
use crate::log::say;
use crate::py::{self, fill};
use crate::{ident, texts};
use std::fs;
use std::io;
use std::path::{Path, PathBuf};

/// Whether an id or a name from outside may be one part of a path.
pub fn is_safe_id(s: &str) -> bool {
    s.len() <= 128 && s.starts_with(|c: char| c.is_ascii_alphanumeric()) && s.bytes().all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
}

/// A value as one header line may carry it: every character some reader takes for a line's end is shown replaced, never dropped.
pub fn header_value(v: &str) -> String {
    v.chars().map(|c| if matches!(c, '\0'..='\x1f' | '\x7f'..='\u{9f}' | '\u{2028}' | '\u{2029}') { '\u{fffd}' } else { c }).collect()
}

/// A relay's marker in the kernel's own alphabet.
pub fn marker_value(v: &str) -> String {
    v.chars().filter(|c| c.is_ascii_alphanumeric() || ":_.-".contains(*c)).take(64).collect()
}

/// A message to be written.
#[derive(Default)]
pub struct Letter<'a> {
    pub from: &'a str,
    pub from_id: &'a str,
    pub date: &'a str,
    pub park: bool,
    pub kind: &'a str,
    pub from_host: &'a str,
    /// The sender's own id for relayed mail, and the peer it came through; one goes in only with the other.
    pub relay_mid: &'a str,
    pub relay_via: &'a str,
    pub relayed: bool,
    pub relay_marker: &'a str,
    pub body: &'a str,
}

impl Letter<'_> {
    pub fn text(&self) -> String {
        let mut out = format!("From: {}\nFrom-Id: {}\nDate: {}\n", header_value(self.from), header_value(self.from_id), self.date);
        let mut line = |name: &str, value: &str| out.push_str(&format!("{name}: {}\n", header_value(value)));
        if self.park {
            line("X-Park", "1");
        }
        if !self.kind.is_empty() {
            line("X-Kind", self.kind);
        }
        if !self.from_host.is_empty() {
            line("X-From-Host", self.from_host);
        }
        if !self.relay_mid.is_empty() && !self.relay_via.is_empty() {
            line("X-Peer-Mid", self.relay_mid);
            line("X-Peer-Via", self.relay_via);
        }
        if self.relayed {
            line("X-Relayed", "romp");
        }
        if !self.relay_marker.is_empty() {
            line("X-Relay-Marker", self.relay_marker);
        }
        out + "\n" + self.body + "\n"
    }
}

/// A message as read back.
pub struct Mail {
    /// The headers in their order, the names in lower case.
    pub head: Vec<(String, String)>,
    pub body: String,
}

impl Mail {
    pub fn parse(text: &str) -> Mail {
        let (head, body) = text.split_once("\n\n").unwrap_or((text, ""));
        let split = |l: &str| l.split_once(": ").map_or((l.to_lowercase(), String::new()), |(k, v)| (k.to_lowercase(), v.to_string()));
        Mail { head: py::lines(head).into_iter().map(split).collect(), body: body.into() }
    }

    pub fn read(path: &Path) -> io::Result<Mail> {
        py::read_text_anyhow(path).map(|text| Mail::parse(&carried(&text)))
    }

    /// The last header of that name: a later one stands for an earlier.
    pub fn get(&self, name: &str) -> Option<&str> {
        self.head.iter().rev().find(|(n, _)| n == name).map(|(_, v)| v.as_str())
    }

    /// The message as `/inbox` and `/drain` answer it.
    pub fn entry(&self, id: &str) -> Value {
        let text = |name, none| string(self.get(name).unwrap_or(none));
        let is = |name| Value::Bool(self.get(name).is_some_and(|v| !v.is_empty()));
        object([("from", text("from", "?")), ("from_id", text("from-id", "")), ("date", text("date", "")), ("body", string(self.body.trim_end_matches('\n'))),
                ("id", string(id)), ("park", is("x-park")), ("kind", text("x-kind", "")), ("relayed", is("x-relayed")), ("from_host", text("x-from-host", ""))])
    }
}

pub fn mailbox(postal: &Path, sid: &str) -> PathBuf {
    postal.join("mail").join(sid)
}

/// Whether a directory holds nothing (one that is not there holds nothing). None when it cannot be read, which is never "empty".
pub fn is_empty(dir: &Path) -> Option<bool> {
    match fs::read_dir(dir).map(|mut d| d.next()) {
        Ok(None) => Some(true),
        Ok(Some(Ok(_))) => Some(false),
        Err(e) if ident::is_missing(&e) => Some(true),
        _ => None,
    }
}

/// Make mail-pending/<sid> say whether that session has unread mail; to be called after any change to its new/.
pub fn mark_pending(postal: &Path, sid: &str) {
    let (dir, new) = (postal.join("mail-pending"), mailbox(postal, sid).join("new"));
    let marker = dir.join(sid);
    let touch = || {
        if let Ok(f) = fs::OpenOptions::new().append(true).create(true).open(&marker) {
            let _ = f.set_modified(std::time::SystemTime::now());
        }
    };
    match is_empty(&new) {
        _ if sid.is_empty() => {}
        None => say(&fill(texts::MARKER_LEFT, &[sid])),
        Some(true) => {
            // a send that came in since the look above had its own marker removed just now
            if fs::remove_file(&marker).is_ok() && is_empty(&new) != Some(true) {
                touch();
            }
        }
        Some(false) => {
            let _ = fs::create_dir_all(&dir);
            touch();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::json::dumps;

    // The expected texts are what postal_service.py's deliver() and _mail_entry() gave for the same values.
    #[test]
    fn a_letter_is_written_and_read_as_python_does() {
        let l = Letter { from: "a\nFrom-Id: x", from_id: "1", date: "D", park: true, kind: "question", from_host: "h", relay_mid: "m", relay_via: "v", relayed: true,
                         relay_marker: "k:1", body: "one\n\ntwo\n" };
        let text = l.text();
        assert_eq!(text, "From: a\u{fffd}From-Id: x\nFrom-Id: 1\nDate: D\nX-Park: 1\nX-Kind: question\nX-From-Host: h\nX-Peer-Mid: m\nX-Peer-Via: v\n\
                          X-Relayed: romp\nX-Relay-Marker: k:1\n\none\n\ntwo\n\n");
        assert_eq!(dumps(&Mail::parse(&text).entry("i")), "{\"from\": \"a\\ufffdFrom-Id: x\", \"from_id\": \"1\", \"date\": \"D\", \"body\": \"one\\n\\ntwo\", \
                    \"id\": \"i\", \"park\": true, \"kind\": \"question\", \"relayed\": true, \"from_host\": \"h\"}");
        assert!(!Letter { relay_mid: "m", ..Default::default() }.text().contains("X-Peer"));
        assert_eq!(dumps(&Mail::parse("no head").entry("i")), "{\"from\": \"?\", \"from_id\": \"\", \"date\": \"\", \"body\": \"\", \"id\": \"i\", \"park\": false, \
                    \"kind\": \"\", \"relayed\": false, \"from_host\": \"\"}");
    }

    #[test]
    fn ids_and_values_keep_to_their_alphabets() {
        assert!(is_safe_id("a-1._") && is_safe_id(&"a".repeat(128)));
        for bad in ["", ".a", "a/b", "a\\b", "a\n", "é", "-a", &"a".repeat(129)] {
            assert!(!is_safe_id(bad), "{bad:?}");
        }
        assert_eq!(header_value("é\u{85}b\t"), "é\u{fffd}b\u{fffd}");
        assert_eq!(marker_value("a b:c\n/é"), "ab:c");
    }
}

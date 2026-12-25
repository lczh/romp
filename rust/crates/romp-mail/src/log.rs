//! What the mail service says of itself, on stderr: the bus's is STATE/postal/server.log.
use crate::halves::shown;
use std::io::{self, Write};
use std::sync::Mutex;

static HELD: Mutex<Option<String>> = Mutex::new(None);

fn held() -> std::sync::MutexGuard<'static, Option<String>> {
    HELD.lock().unwrap_or_else(|e| e.into_inner())
}

/// Text for stderr. A command that may still leave its work to Python holds it, or Python would say it a second time.
pub fn err(text: &str) {
    match held().as_mut() {
        Some(kept) => kept.push_str(text),
        None => drop(io::stderr().write_all(shown(text).as_bytes())),
    }
}

pub fn say(line: &str) {
    err(&format!("[postal] {line}\n"));
}

pub fn hold() {
    held().get_or_insert_default();
}

/// Write what is held, and hold nothing more.
pub fn release() {
    let kept = held().take();
    err(&kept.unwrap_or_default());
}

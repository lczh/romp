//! Who has a message in hand. STATE/postal/mail-in-doubt/<session> names it from before it leaves new/ until it is handed over (the kernel
//! took it, or a client read its answer to the end) or is back in new/. A bus that is stopped in between leaves no mail nobody knows of:
//! the next one asks the kernel about what the record names, and the kernel knows what it took. What this process is at work on itself is
//! in `Memory::hands` too, and nobody asks about that.
use super::boxes::{Place, kind, names, replace};
use super::{Bus, Drains, say};
use crate::json::Value;
use crate::mbox::{Mail, is_safe_id, mailbox};
use crate::py::{self, fill};
use crate::texts;
use std::collections::HashSet;
use std::fs;
use std::io::ErrorKind;
use std::path::PathBuf;

/// Mail of one session in the hands of whoever holds this, until it is settled. What is not when this is dropped stays on record, in
/// doubt, and the next retry pass asks about it.
pub struct Hand<'a> {
    bus: &'a Bus,
    pub sid: String,
    /// A message that went back to new/ and was taken again is its last taker's, and only that one settles it.
    number: u64,
    ids: Vec<String>,
}

impl Drop for Hand<'_> {
    fn drop(&mut self) {
        self.let_go(None);
    }
}

impl<'a> Hand<'a> {
    pub fn empty(bus: &'a Bus, sid: &str) -> Hand<'a> {
        Hand { bus, sid: sid.into(), number: 0, ids: Vec::new() }
    }

    pub fn ids(&self) -> &[String] {
        &self.ids
    }

    /// Take these out of the bus's memory, or all: those that were still this hand's.
    fn let_go(&mut self, only: Option<&HashSet<&str>>) -> Vec<String> {
        let gone: Vec<String> = self.ids.extract_if(.., |id| only.is_none_or(|ids| ids.contains(id.as_str()))).collect();
        if gone.is_empty() {
            return gone;
        }
        let mut mem = self.bus.memory();
        let (sid, number) = (&self.sid, self.number);
        gone.into_iter().filter(|id| mem.hands.remove_if_own(sid, id, number)).collect()
    }

    /// These are handed over, or back in new/: they leave the hand and the record.
    pub fn settle_under(&mut self, held: &Drains, ids: &[String]) {
        let mine = self.let_go(Some(&ids.iter().map(String::as_str).collect()));
        self.bus.doubt_forget(held, &self.sid, &mine);
    }

    pub fn settle(&mut self, ids: &[String]) {
        if !ids.is_empty() {
            let held = self.bus.lock();
            self.settle_under(&held, ids);
        }
    }

    /// None of it was handed over: unread again, all of it. What cannot be stays in doubt.
    pub fn give_back(mut self, mail: &[Value]) {
        let held = self.bus.lock();
        let stuck = self.bus.give_back(&held, &self.sid, mail);
        self.settle_under_but(&held, &stuck);
    }

    pub fn settle_under_but(&mut self, held: &Drains, doubt: &[String]) {
        let done: Vec<String> = self.ids.iter().filter(|id| !doubt.contains(id)).cloned().collect();
        self.settle_under(held, &done);
    }

    /// All of it, but for what is to stay in doubt.
    pub fn settle_but(mut self, doubt: &[String]) {
        if !self.ids.is_empty() {
            let held = self.bus.lock();
            self.settle_under_but(&held, doubt);
        }
    }

    /// One of its messages as a reader gets it. Missing: it is in new/, still or again, or is gone, or another took it from there since.
    pub fn read(&self, id: &str) -> (Place, Option<Value>) {
        let _held = self.bus.lock();
        if !self.bus.memory().hands.is_own(&self.sid, id, self.number) {
            return (Place::Missing, None);
        }
        match Mail::read(&mailbox(&self.bus.postal, &self.sid).join("cur").join(id)) {
            Ok(mail) => (Place::Present, Some(mail.entry(id))),
            Err(e) if e.kind() == ErrorKind::NotFound => (Place::Missing, None),
            Err(_) => (Place::Unreadable, None),
        }
    }
}

/// Which hand each message is in: (session, message) -> the hand's number.
#[derive(Default)]
pub struct Hands {
    of: std::collections::HashMap<(String, String), u64>,
    last: u64,
}

impl Hands {
    fn is_own(&self, sid: &str, id: &str, number: u64) -> bool {
        self.of.get(&(sid.into(), id.into())) == Some(&number)
    }

    fn remove_if_own(&mut self, sid: &str, id: &str, number: u64) -> bool {
        self.is_own(sid, id, number) && self.of.remove(&(sid.into(), id.into())).is_some()
    }

    fn holds(&self, sid: &str, id: &str) -> bool {
        self.of.contains_key(&(sid.into(), id.into()))
    }

    #[cfg(test)]
    pub fn count(&self) -> usize {
        self.of.len()
    }
}

/// The record is read and changed under the lock only: whoever has it shows it with `_held`.
impl Bus {
    pub fn doubt_file(&self, sid: &str) -> PathBuf {
        self.postal.join("mail-in-doubt").join(sid)
    }

    fn hand(&self, sid: &str, ids: Vec<String>) -> Hand<'_> {
        let mut mem = self.memory();
        mem.hands.last += 1;
        let number = mem.hands.last;
        for id in &ids {
            mem.hands.of.insert((sid.into(), id.clone()), number);
        }
        Hand { bus: self, sid: sid.into(), number, ids }
    }

    /// These are about to leave new/: written down first. A record that cannot be written stops no mail, and a name that is no id, which
    /// nothing here writes, goes without it.
    pub fn take(&self, held: &Drains, sid: &str, ids: &[String]) -> Hand<'_> {
        let ids: Vec<String> = ids.iter().filter(|id| is_safe_id(id)).cloned().collect();
        let hand = self.hand(sid, ids);
        self.doubt_add(held, sid, &hand.ids);
        hand
    }

    /// The mail in doubt that is in no hand.
    pub fn doubt_open(&self, _held: &Drains, sid: &str) -> Vec<String> {
        let mut ids = self.doubt_read(sid).unwrap_or_default();
        let mem = self.memory();
        ids.retain(|id| !mem.hands.holds(sid, id));
        ids
    }

    pub fn take_doubt(&self, held: &Drains, sid: &str) -> Hand<'_> {
        self.hand(sid, self.doubt_open(held, sid))
    }

    /// The ids on a session's record, oldest first. None when it cannot be read: then nothing new is recorded and nothing asked about,
    /// and mail goes back as it did before there was a record.
    fn doubt_read(&self, sid: &str) -> Option<Vec<String>> {
        if let Some(ids) = self.memory().doubt_unsaved.get(sid) {
            return Some(ids.clone());
        }
        let text = match py::read_text_anyhow(&self.doubt_file(sid)) {
            Ok(text) => text,
            Err(e) if e.kind() == ErrorKind::NotFound => {
                self.memory().doubt_unread.remove(sid);
                return Some(Vec::new());
            }
            Err(e) => {
                if self.memory().doubt_unread.insert(sid.into()) {
                    say(&fill(texts::DOUBT_UNREAD, &[sid, kind(&e)]));
                }
                return None;
            }
        };
        self.memory().doubt_unread.remove(sid);
        let (ids, bad): (Vec<&str>, Vec<&str>) = text.split(py::is_space).filter(|m| !m.is_empty()).partition(|m| is_safe_id(m));
        self.say_fault(&format!("doubt record {sid}"), (!bad.is_empty()).then(|| fill(texts::DOUBT_DAMAGED, &[sid, &bad.len().to_string()])));
        let mut seen = HashSet::new();
        Some(ids.into_iter().filter(|id| seen.insert(*id)).map(String::from).collect())
    }

    /// While the file cannot be written this process remembers what it should say, and goes by that; every retry pass tries again, and so
    /// does a hand-over (save_doubts).
    fn doubt_write(&self, sid: &str, ids: &[String]) -> bool {
        let path = self.doubt_file(sid);
        let dir = self.postal.join("mail-in-doubt");
        let done = if ids.is_empty() {
            fs::remove_file(path).or_else(|e| if e.kind() == ErrorKind::NotFound { Ok(()) } else { Err(e) })
        } else {
            let text: String = ids.iter().map(|m| format!("{m}\n")).collect();
            fs::create_dir_all(&dir).and_then(|()| replace(&dir.join(format!(".{sid}.tmp")), &path, &text))
        };
        let mut mem = self.memory();
        match &done {
            Ok(()) => {
                mem.doubt_unsaved.remove(sid);
                if !ids.is_empty() && mem.doubt_unsaved.is_empty() {
                    mem.doubt_unwritten = false;
                }
            }
            Err(e) => {
                mem.doubt_unsaved.insert(sid.into(), ids.to_vec());
                if !std::mem::replace(&mut mem.doubt_unwritten, true) {
                    say(&fill(texts::DOUBT_UNWRITTEN, &[sid, kind(e)]));
                }
            }
        }
        done.is_ok()
    }

    /// Write down what only this process knows of the records, where that works now: a stop would lose it. False: some mail is still named
    /// nowhere else.
    pub fn save_doubts(&self) -> bool {
        let sids: Vec<String> = self.memory().doubt_unsaved.keys().cloned().collect();
        for sid in sids {
            let _held = self.lock();
            let ids = self.memory().doubt_unsaved.get(&sid).cloned(); // by itself: an `if let` would hold the memory into doubt_write
            if let Some(ids) = ids {
                self.doubt_write(&sid, &ids);
            }
        }
        self.memory().doubt_unsaved.values().all(Vec::is_empty)
    }

    /// Whether the record now names them all.
    pub fn doubt_add(&self, _held: &Drains, sid: &str, ids: &[String]) -> bool {
        if ids.is_empty() || !ids.iter().all(|m| is_safe_id(m)) {
            return false;
        }
        let Some(mut have) = self.doubt_read(sid) else { return false };
        let known: HashSet<String> = have.iter().cloned().collect();
        have.extend(ids.iter().filter(|id| !known.contains(*id)).cloned());
        have.len() == known.len() && self.is_saved(sid) || self.doubt_write(sid, &have)
    }

    /// Whether the file of a session's record says what the record is.
    fn is_saved(&self, sid: &str) -> bool {
        !self.memory().doubt_unsaved.contains_key(sid)
    }

    /// Whether the file names this one, in nobody's hands: the retry pass sees to it. None when it is not in doubt, or in a hand.
    pub fn is_open_and_saved(&self, held: &Drains, sid: &str, id: &str) -> Option<bool> {
        self.doubt_open(held, sid).iter().any(|m| m == id).then(|| self.is_saved(sid))
    }

    /// These are settled. One that somebody has in hand was taken again since, and is his to settle.
    pub fn doubt_forget(&self, _held: &Drains, sid: &str, ids: &[String]) {
        let mut gone: HashSet<&String> = ids.iter().collect();
        {
            let mem = self.memory();
            gone.retain(|id| !mem.hands.holds(sid, id));
        }
        if gone.is_empty() {
            return;
        }
        let Some(have) = self.doubt_read(sid) else { return };
        let left: Vec<String> = have.iter().filter(|m| !gone.contains(m)).cloned().collect();
        if left.len() < have.len() {
            self.doubt_write(sid, &left);
        }
    }

    /// The sessions with mail in doubt that is in no hand.
    pub fn doubt_sids(&self) -> Vec<String> {
        let dir = self.postal.join("mail-in-doubt");
        let mut sids = names(&dir).unwrap_or_default();
        sids.retain(|sid| is_safe_id(sid) && dir.join(sid).is_file());
        let unsaved: Vec<String> = self.memory().doubt_unsaved.keys().filter(|sid| !sids.contains(sid)).cloned().collect();
        sids.extend(unsaved);
        sids.retain(|sid| !self.doubt_open(&self.lock(), sid).is_empty());
        sids
    }
}

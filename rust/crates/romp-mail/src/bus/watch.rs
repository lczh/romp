//! Every half minute: mail nobody will read goes back to its sender, mail that waits too long is told of, a bus with nobody left ends, and
//! one that is no longer the program to run hands over.
use super::boxes::{Place, Sending, is_dir, is_file, is_there, names, replace};
use super::clock::Limit;
use super::{Bus, Stop, asks, say};
use crate::handoff::{Next, Programs};
use crate::json::{Look, Value, dumps, string};
use crate::mbox::{Mail, is_empty};
use crate::py::{self, fill};
use crate::state::{Part, setting};
use crate::texts;
use std::collections::{HashMap, HashSet};
use std::fs;
use std::io::ErrorKind;
use std::path::{Path, PathBuf};
use std::time::UNIX_EPOCH;

/// What the regular look goes by.
pub struct Watch {
    programs: Programs,
    /// How many looks in a row could not read the stores of other machines' mail.
    unread: usize,
}

impl Watch {
    pub fn new(programs: Programs) -> Watch {
        Watch { programs, unread: 0 }
    }
}

/// When a file was last written, None when it cannot be told.
fn written(path: &Path) -> Option<f64> {
    fs::metadata(path).ok()?.modified().ok()?.duration_since(UNIX_EPOCH).ok().map(|d| d.as_secs_f64())
}

/// The live sessions a message's sender may be: by its id, or for a message without one by its name.
struct Live<'a> {
    by_id: HashMap<&'a str, &'a Value>,
    by_name: HashMap<String, &'a Value>,
}

impl<'a> Live<'a> {
    fn new(rows: &'a [Value]) -> Live<'a> {
        Live { by_id: rows.iter().map(|a| (a.text("id"), a)).collect(), by_name: rows.iter().map(|a| (asks::name_of(a), a)).collect() }
    }

    fn sender(&self, mail: &Mail) -> Option<&'a Value> {
        match mail.get("from-id") {
            Some(id) => self.by_id.get(id),
            None => self.by_name.get(mail.get("from").unwrap_or("")),
        }
        .copied()
    }
}

impl Bus {
    /// Which program this bus should become, if any, and why: the setting no longer names it, or one of the two programs is another now, or
    /// there is work here for the half of the mail service that talks to other machines.
    pub fn reason_to_go(&self, watch: &mut Watch) -> Option<(Next, String)> {
        // a setting that cannot be read is no order to stop
        if setting(&self.st.root, Part::Bus) == Some(false) {
            return Some((Next::Python, "STATE/rust-mail no longer names the bus".into()));
        }
        if let Some(next) = watch.programs.next() {
            return Some((next, fill(texts::SOURCE_CHANGED, &[&std::process::id().to_string()])));
        }
        let work = self.far_work();
        watch.unread = if work.is_none() { watch.unread + 1 } else { 0 };
        if work == Some(true) {
            return Some((Next::Python, "there is mail from or for another machine".into()));
        }
        (watch.unread > 1).then(|| (Next::Python, "a store of other machines' mail cannot be read, now as at the last look".into()))
    }

    /// Whether the cross-host half has a record waiting, None when a directory that may hold one cannot be read. Its files that were moved
    /// aside as unreadable are no work, for it either.
    pub fn far_work(&self) -> Option<bool> {
        let mut is_unread = false;
        let mut list = |dir: &Path| {
            names(dir).unwrap_or_else(|e| {
                is_unread |= !crate::ident::is_missing(&e);
                Vec::new()
            })
        };
        let record = |n: &String| n.ends_with(".json") || n.contains(".json.tmp-");
        let mut found = list(&self.postal.join("quarantine")).iter().any(|n| n.ends_with(".json"));
        for store in ["outbox", "readbox"].map(|s| self.postal.join(s)) {
            for host in list(&store) {
                found = found || list(&store.join(host)).iter().any(record);
            }
        }
        if found { Some(true) } else { (!is_unread).then_some(false) }
    }

    /// One pass: the idle passes so far, and whether this bus should end.
    pub fn monitor_tick(&'static self, idle: u64) -> (u64, bool) {
        let _ = self.sweep_orphans();
        let _ = self.warn_stuck_mail();
        self.write_remote_sids();
        let (count, answered) = match self.local_checked(false) {
            Err(_) => (1, true),
            Ok((rows, listing)) => {
                let answered = listing.unanswered().is_none();
                if answered {
                    self.remember_presence(&rows);
                }
                (self.with_far(rows).len(), answered)
            }
        };
        if count > 0 || self.kernel.is_up(self.clock.limit(Limit::Healthz)) {
            return (0, false);
        }
        if !answered && self.were_sessions_listed() {
            return (idle, false);
        }
        (idle + 1, idle + 1 >= self.set.idle_grace)
    }

    fn presence_file(&self) -> PathBuf {
        self.postal.join("local-presence-good.json")
    }

    fn remember_presence(&self, rows: &[Value]) {
        self.memory().had_sessions = Some(!rows.is_empty());
        let _ = replace(&self.presence_file().with_extension("tmp"), &self.presence_file(), &dumps(&Value::Array(rows.to_vec())));
    }

    /// Whether the last listing that answered, this process's or an earlier one's, had a session in it.
    fn were_sessions_listed(&self) -> bool {
        let mut mem = self.memory();
        if mem.had_sessions.is_none()
            && let Ok(Value::Array(rows)) = crate::json::read(&self.presence_file())
        {
            mem.had_sessions = Some(!rows.is_empty());
        }
        mem.had_sessions == Some(true)
    }

    /// The other machines' sessions this bus knows of, a file for `romp`'s own scripts.
    pub fn write_remote_sids(&self) {
        let now = self.clock.now();
        let is_live = |at: f64| now - at < self.set.heartbeat_ttl as f64;
        let mut ids: Vec<String> = self.memory().heartbeats.iter().filter(|(.., at)| is_live(*at)).map(|(sid, ..)| sid.clone()).collect();
        ids.sort();
        ids.push(String::new());
        let text = if ids.len() > 1 { ids.join("\n") } else { String::new() };
        let _ = replace(&self.postal.join("remote-sids.tmp"), &self.postal.join("remote-sids"), &text);
    }

    /// The messages of a box's new/, None when they cannot be listed.
    fn waiting(&self, sid: &str) -> Result<Option<Vec<String>>, Stop> {
        let new = self.mailroot().join(sid).join("new");
        if !is_dir(&new)? {
            return Ok(None);
        }
        match names(&new) {
            Ok(names) => {
                self.memory().unlisted.remove(sid);
                Ok(Some(names))
            }
            Err(e) => {
                self.say_unlisted(sid, &Bus::unlisted(sid, &e, &new));
                Ok(None)
            }
        }
    }

    /// Mail for a session that has exited, a quarter of an hour after it came: its sender is told, if it lives, and the mail is gone.
    fn sweep_orphans(&'static self) -> Result<(), Stop> {
        if !is_dir(&self.mailroot())? {
            return Ok(());
        }
        let rows = self.local()?;
        if rows.is_empty() {
            return Ok(()); // no session at all is more likely a kernel that is starting
        }
        let live = Live::new(&rows);
        for sid in names(&self.mailroot()).unwrap_or_default() {
            let failed = self.sweep_box(&sid, &live, &rows).err(); // one box's fault is not the others'
            self.say_fault(&format!("sweep {sid}"), failed.map(|e| fill(texts::SWEEP_FAILED, &[&sid, e.bare()])));
        }
        self.sweep_gone_doubts(&live, &rows);
        Ok(())
    }

    /// The same for one mailbox.
    fn sweep_box(&'static self, sid: &str, live: &Live, rows: &[Value]) -> Result<(), Stop> {
        if live.by_id.contains_key(sid) {
            return Ok(());
        }
        let now = self.clock.now();
        let mb = self.mailroot().join(sid);
        if !is_dir(&mb.join("new"))? {
            return Ok(());
        }
        let who = self.name_for(sid, Some(rows))?;
        let Some(files) = self.waiting(sid)? else { return Ok(()) };
        for id in files {
            let path = mb.join("new").join(&id);
            if !is_file(&path)? {
                continue;
            }
            let Some(mail) = self.open_mail(&path, sid)? else {
                self.tell_aside();
                continue;
            };
            if mail.get("x-park").is_some_and(|v| !v.is_empty()) || written(&path).is_none_or(|at| now - at < self.set.orphan_grace as f64) {
                continue;
            }
            let is_done = |part| self.memory().given_up.contains(&(part, id.clone()));
            if let Some(s) = live.sender(&mail).filter(|_| !is_done("note")) {
                let note = fill(texts::UNDELIVERED, &[&who, &Bus::gist(&mail.body, 160)]);
                let told = self.tell(s, &note, texts::ORPHAN_SITE, &fill(texts::ORPHAN_NOTE, &[&id]));
                // no room for the note (a full disk still has some for a row, and an unlink needs none), or the sender's box is shut: the mail
                // waits like that of a refused note, or its sender would never hear of it
                let failed = told.as_ref().err().map(|e| fill(texts::ORPHAN_FAILED, &[&asks::name_of(s), e.bare()]));
                if told != Ok(false) {
                    self.say_fault(&format!("bounce {}", s.text("id")), failed);
                }
                if told != Ok(true) {
                    continue;
                }
                self.memory().given_up.insert(("note", id.clone()));
            }
            let to = if who.is_empty() { "?" } else { &who };
            if !is_done("row") && !self.row("bounced", [("id", string(&id)), ("to", string(to)), ("why", string(texts::ORPHAN_WHY))]) {
                continue;
            }
            self.memory().given_up.insert(("row", id.clone()));
            match fs::remove_file(&path) {
                Err(e) if e.kind() != ErrorKind::NotFound => {
                    self.say_fault(&format!("unlink {id}"), Some(fill(texts::NOT_REMOVED, &[&id, sid, &py::errno(&e)])));
                }
                _ => self.memory().given_up.retain(|(_, m)| *m != id),
            }
        }
        self.mark(sid);
        let is_bare = ["new", "cur", "tmp"].iter().all(|d| is_empty(&mb.join(d)) == Some(true));
        if is_bare && names(&mb).is_ok_and(|n| n.iter().all(|n| matches!(is_file(&mb.join(n)), Ok(false)))) {
            let _ = fs::remove_dir_all(&mb);
        }
        Ok(())
    }

    /// The same for mail in doubt: the retry pass asks the kernel about a session it lists, and nobody asks about one that is gone, or that
    /// runs on another machine. Once no sweep has seen it for a quarter of an hour the sender is told what is known, and the message, which
    /// stays in cur/, is off the record. One that was parked for a session's return waits for it, as in new/.
    fn sweep_gone_doubts(&'static self, live: &Live, rows: &[Value]) {
        let far = self.with_far(rows.to_vec());
        let sids = self.doubt_sids();
        let is_live = |sid: &String| live.by_id.contains_key(sid.as_str());
        self.memory().missed.retain(|sid, _| !is_live(sid) && sids.contains(sid));
        for sid in sids.iter().filter(|sid| !is_live(sid)) {
            let now = self.clock.steady();
            if now - *self.memory().missed.entry(sid.clone()).or_insert(now) < self.set.orphan_grace as f64 {
                continue;
            }
            let failed = self.give_up_doubt(sid, live, &far).err(); // one session's fault is not the others'
            self.say_fault(&format!("gone {sid}"), failed.map(|e| fill(texts::GIVE_UP_FAILED, &[sid, e.bare()])));
        }
    }

    /// The same for one session whose time is up. One message's fault is not the others': the first is returned at the end.
    fn give_up_doubt(&'static self, sid: &str, live: &Live, far: &[Value]) -> Result<(), Stop> {
        let to = self.name_for(sid, Some(far))?;
        let why = if far.iter().any(|a| asks::is(a, "id", sid)) { texts::WHY_CUT_AND_AFAR } else { texts::WHY_CUT_AND_GONE };
        let mut hand = self.take_doubt(&self.lock(), sid);
        let mut over = Vec::new();
        let mut fault = None;
        for id in hand.ids() {
            let told = match hand.read(id) {
                (_, Some(m)) if m.get("park") == Some(&Value::Bool(true)) => Ok(false),
                (_, Some(m)) => self.tell_cut(sid, &m, &to, why, live),
                (at, None) => Ok(at == Place::Missing),
            };
            match told {
                Ok(is_over) => over.extend(is_over.then(|| id.clone())),
                Err(e) => drop(fault.get_or_insert(e)),
            }
        }
        hand.settle(&over);
        fault.map_or(Ok(()), Err)
    }

    /// One message of these: the note to its sender, if that one lives, then its rows. False when that is not on record, and is to be tried
    /// again. The claim's own row said that it was read, and is taken back, as is its receipt where the sender is on another machine.
    fn tell_cut(&'static self, sid: &str, m: &Value, to: &str, why: &str, live: &Live) -> Result<bool, Stop> {
        let id = m.text("id");
        let mail = self.claimed(sid, id)?;
        let told = ("note", id.to_string());
        if let Some(s) = live.by_id.get(m.text("from_id")).filter(|_| !self.memory().given_up.contains(&told)) {
            let note = fill(texts::MAY_NOT_HAVE_ARRIVED, &[to, why, &Bus::gist(m.text("body"), 160)]);
            if !self.tell(s, &note, texts::ORPHAN_SITE, &fill(texts::CUT_NOTE, &[id]))? {
                return Ok(false);
            }
            self.memory().given_up.insert(told.clone());
        }
        self.queue_receipt(&mail, true, "");
        self.row("unexec", [("id", string(id))]);
        let is_over = self.row("bounced", [("id", string(id)), ("to", string(to)), ("why", string(why))]);
        if is_over {
            self.memory().given_up.remove(&told);
        }
        Ok(is_over)
    }

    /// A note from the bus to a live session, and a wake with it: false when it was refused and is to be tried again.
    fn tell(&'static self, to: &Value, note: &str, site: &str, what: &str) -> Result<bool, Stop> {
        match self.deliver(&Sending::new(to.text("id"), texts::BUS_NAME, "", note)) {
            Err(Stop::Refused(why)) => {
                self.say_refused(site, what, &why);
                return Ok(false);
            }
            done => drop(done?),
        }
        self.push_later(to.text("id"), to);
        self.is_over(site);
        Ok(true)
    }

    /// Mail a live and quiet session has not taken for ten minutes: its sender is told, once.
    fn warn_stuck_mail(&'static self) -> Result<(), Stop> {
        if !is_dir(&self.mailroot())? {
            return Ok(());
        }
        let rows = self.local()?;
        if rows.is_empty() {
            return Ok(());
        }
        let live = Live::new(&rows);
        let now = self.clock.now();
        let warned = self.postal.join("warned-undelivered");
        let mut seen = HashSet::new();
        for sid in self.boxes()? {
            let Some(files) = self.waiting(&sid)? else { continue };
            let settled = live.by_id.get(sid.as_str()).filter(|a| ["idle", "waiting"].contains(&a.text("state")));
            for id in files {
                let path = self.mailroot().join(&sid).join("new").join(&id);
                if !is_file(&path)? {
                    continue;
                }
                let marker = warned.join(&id);
                seen.insert(id.clone());
                let Some(recipient) = settled else { continue };
                if written(&path).is_none_or(|at| now - at < self.set.stuck_grace as f64) || is_there(&marker)? {
                    continue;
                }
                let Ok(mail) = Mail::read(&path) else { continue };
                if mail.get("x-park").is_some_and(|v| !v.is_empty()) {
                    continue;
                }
                if let Some(s) = live.sender(&mail).filter(|s| s.text("id") != sid) {
                    let note = self.stuck_note(recipient, &sid, &mail.body);
                    match self.tell(s, &note, texts::STUCK_SITE, &fill(texts::STUCK_NOTE, &[&id])) {
                        Ok(true) => {}
                        Ok(false) => continue,
                        Err(e) => {
                            say(&fill(texts::STUCK_FAILED, &[&asks::name_of(s), e.text()]));
                            self.is_over(texts::STUCK_SITE);
                        }
                    }
                }
                let _ = fs::create_dir_all(&warned).and_then(|()| fs::OpenOptions::new().append(true).create(true).open(&marker));
            }
        }
        for id in names(&warned).unwrap_or_default().iter().filter(|id| !seen.contains(*id)) {
            if fs::remove_file(warned.join(id)).is_err_and(|e| e.kind() != ErrorKind::NotFound) {
                break;
            }
        }
        Ok(())
    }

    fn stuck_note(&self, recipient: &Value, sid: &str, body: &str) -> String {
        let name = Some(asks::name_of(recipient)).filter(|n| !n.is_empty()).unwrap_or_else(|| py::first(sid, 8).into());
        let original = Bus::gist(body, 160);
        match self.why_off(sid) {
            "unreadable" => fill(texts::HELD_UNREADABLE, &[&name, &original]),
            "thread" => fill(texts::HELD_THREAD, &[&name, &original]),
            _ => fill(texts::STILL_UNDELIVERED, &[&name, &(self.set.stuck_grace / 60).max(1).to_string(), &original]),
        }
    }

    /// The record of the port this bus has, which the kernel dials.
    pub fn write_port_record(&self) {
        if let Err(why) = self.put_whole(&self.postal.join("postal-port"), &self.st.port_record()) {
            say(&fill(texts::PORT_UNRECORDED, &[&why]));
        }
    }

    /// At an end of its own choosing a bus takes its two records with it.
    pub fn remove_records(&self) {
        let pid = self.postal.join("server.pid");
        if py::read_text(&pid).is_ok_and(|t| py::strip(&t) == std::process::id().to_string()) {
            let _ = fs::remove_file(pid);
        }
        let port = self.postal.join("postal-port");
        if crate::json::read(&port).is_ok_and(|r| crate::state::is_own_record(&r)) {
            let _ = fs::remove_file(port);
        }
    }

    pub fn write_pid(&self) {
        let _ = fs::write(self.postal.join("server.pid"), std::process::id().to_string());
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mail_from_another_machine_that_is_given_up_no_longer_reads_read_there() {
        let b: &'static Bus = Box::leak(Box::new(super::super::tests::bus("afar")));
        fs::create_dir_all(b.postal.join("mail/s1/new")).unwrap();
        fs::write(b.postal.join("mail/s1/new/m1"), "From: far\nFrom-Id: x\nX-From-Host: box2\nX-Peer-Mid: px-1\nX-Peer-Via: box2\n\nhello\n").unwrap();
        drop(b.claim_for("s1", &|| true).unwrap()); // cut before it was handed over
        let receipt = || crate::json::read(&b.postal.join("readbox/box2/px-1.json")).unwrap();
        assert_eq!((receipt().text("dmid"), receipt().get("unread")), ("m1", None));
        b.give_up_doubt("s1", &Live::new(&[]), &[]).unwrap();
        assert_eq!((receipt().text("mid"), receipt().get("unread")), ("px-1", Some(&Value::Bool(true))));
        assert!(b.doubt_sids().is_empty());
        fs::remove_dir_all(&b.st.root).unwrap();
    }
}

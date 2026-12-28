//! The mailboxes: a message put in, read, claimed, given back or held. Every change is one rename or one link, and the row that records it
//! follows in the order postal_service.py has, so that a stop between any two of them leaves what a start mends.
use super::hands::Hand;
use super::{Bus, Drains, Stop, There, say};
use crate::halves::{of_path, plain};
use crate::ident::is_missing;
use crate::json::{Look, Value, dumps, object, string};
use crate::mbox::{Letter, Mail, header_value, is_empty, is_safe_id, mailbox, mark_pending, marker_value};
use crate::py::{self, fill, first, repr};
use crate::{sys, texts};
use std::cell::RefCell;
use std::collections::HashSet;
use std::fs;
use std::io::{self, ErrorKind, Read, Seek, SeekFrom, Write};
use std::path::{Path, PathBuf};
use std::sync::{Mutex, PoisonError};

pub const LOG: &str = "messages.jsonl";
/// One append at a time: on Linux a look at the end can find another row half written, and take it for a cut one.
static ONE_ROW: Mutex<()> = Mutex::new(());

thread_local! {
    /// What this thread moved aside and has not told of yet: the session, and what became of its message.
    static ASIDE: RefCell<Vec<(String, String)>> = const { RefCell::new(Vec::new()) };
}

/// `str(e)` of an OSError about a file.
pub fn why(e: &io::Error, path: &Path) -> String {
    py::Fault::os(e, Some(path)).text
}

fn why_two(e: &io::Error, from: &Path, to: &Path) -> String {
    format!("{} -> {}", why(e, from), repr(&of_path(to)))
}

fn fault(path: &Path) -> impl Fn(io::Error) -> Stop + '_ {
    move |e| Stop::Fault(why(&e, path))
}

pub fn kind(e: &io::Error) -> &'static str {
    py::Fault::os(e, None).kind
}

pub fn errno(e: &io::Error) -> String {
    e.raw_os_error().map_or_else(|| "None".into(), |n| n.to_string())
}

/// `e.strerror`.
fn said(e: &io::Error) -> String {
    let text = py::errno(e);
    text.split_once("] ").map_or(text.clone(), |(_, s)| s.into())
}

/// What stands at a path, None for nothing there; a path that cannot be asked about ends the work, as in pathlib.
fn look(path: &Path) -> Result<Option<fs::Metadata>, Stop> {
    match fs::metadata(path) {
        Ok(m) => Ok(Some(m)),
        Err(e) if is_missing(&e) || e.raw_os_error().is_none() => Ok(None),
        Err(e) => Err(fault(path)(e)),
    }
}

pub fn is_there(path: &Path) -> Result<bool, Stop> {
    Ok(look(path)?.is_some())
}

pub fn is_dir(path: &Path) -> Result<bool, Stop> {
    Ok(look(path)?.is_some_and(|m| m.is_dir()))
}

pub fn is_file(path: &Path) -> Result<bool, Stop> {
    Ok(look(path)?.is_some_and(|m| m.is_file()))
}

/// The names in a directory as they come. One that is not UTF-8 is not the mail service's, and stays where it is.
pub fn names(dir: &Path) -> io::Result<Vec<String>> {
    let mut out = Vec::new();
    for entry in fs::read_dir(dir)? {
        out.extend(entry?.file_name().into_string());
    }
    Ok(out)
}

/// `path.mkdir(parents=True, exist_ok=True)`.
pub fn mkdir(path: &Path) -> Result<(), Stop> {
    match fs::create_dir(path) {
        Err(e) if e.kind() == ErrorKind::NotFound => {
            path.parent().map_or(Ok(()), mkdir)?;
            fs::create_dir(path).or_else(|e| if path.is_dir() { Ok(()) } else { Err(fault(path)(e)) })
        }
        Err(e) if !path.is_dir() => Err(fault(path)(e)),
        _ => Ok(()),
    }
}

/// Write `text` beside `path` and move it there whole.
pub fn replace(tmp: &Path, path: &Path, text: &str) -> io::Result<()> {
    fs::write(tmp, text)?;
    fs::rename(tmp, path)
}

/// Where a file that must survive lies.
#[derive(PartialEq, Clone, Copy)]
pub enum Place {
    Present,
    Missing,
    Unreadable,
}

/// Only "there is no such file" is Missing: a record behind a door that cannot be opened is not gone.
pub fn place(path: &Path) -> Place {
    match fs::metadata(path) {
        Ok(_) => Place::Present,
        Err(e) if e.kind() == ErrorKind::NotFound => Place::Missing,
        Err(_) => Place::Unreadable,
    }
}

#[derive(PartialEq, Clone, Copy)]
pub enum Restored {
    Back,
    Missing,
    /// cur/ cannot be read: neither put back nor sent again.
    Unknown,
}

/// One message to deliver here. `from` and `body` are as the request had them.
#[derive(Clone)]
pub struct Sending<'a> {
    pub to: &'a str,
    pub from: Value,
    pub from_id: &'a str,
    pub body: Value,
    pub kind: &'a str,
    pub from_host: &'a str,
    pub park: bool,
    pub tracked: bool,
    pub relayed: bool,
    pub marker: &'a str,
}

impl<'a> Sending<'a> {
    pub fn new(to: &'a str, from: &str, from_id: &'a str, body: &str) -> Sending<'a> {
        Sending { to, from: string(from), from_id, body: string(body), kind: "", from_host: "", park: false, tracked: false, relayed: false, marker: "" }
    }

    /// A claimed message sent again, for the want of the file.
    pub fn again(to: &'a str, m: &'a Value) -> Sending<'a> {
        let is = |name| m.get(name) == Some(&Value::Bool(true));
        let plain = Sending::new(to, m.text("from"), m.text("from_id"), m.text("body"));
        Sending { park: is("park"), relayed: is("relayed"), kind: m.text("kind"), from_host: m.text("from_host"), ..plain }
    }
}

impl Bus {
    pub fn mailroot(&self) -> PathBuf {
        self.postal.join("mail")
    }

    /// The mailboxes there are.
    pub fn boxes(&self) -> Result<Vec<String>, Stop> {
        let root = self.mailroot();
        if !is_dir(&root)? {
            return Ok(Vec::new());
        }
        let mut out = names(&root).map_err(fault(&root))?;
        let mut odd = None;
        out.retain(|n| is_dir(&root.join(n)).unwrap_or_else(|e| {
            odd.get_or_insert(e);
            false
        }));
        odd.map_or(Ok(out), Err)
    }

    /// Append a row to the message log: whether it landed, a fault said once until one does again. After a row that a full disk cut short it
    /// begins a line of its own, or it would be lost with that one. Told where the end is, the system also keeps a write that is not the
    /// file's first to the limit a file may grow to.
    pub fn append<'a>(&self, members: impl IntoIterator<Item = (&'a str, Value)>) -> bool {
        let row = object(members);
        let path = self.st.root.join("timeline").join(LOG);
        let one = ONE_ROW.lock().unwrap_or_else(PoisonError::into_inner);
        let landed = path.parent().map_or(Ok(()), mkdir).map_err(|e| e.text().to_string()).and_then(|()| {
            let mut f = fs::OpenOptions::new().read(true).append(true).create(true).open(&path).map_err(|e| why(&e, &path))?;
            let mut write = || {
                let mut last = [b'\n'];
                if f.seek(SeekFrom::End(0))? > 0 {
                    f.seek(SeekFrom::End(-1))?;
                    f.read_exact(&mut last)?;
                }
                let start = if last == [b'\n'] { "" } else { "\n" };
                f.write_all(format!("{start}{}\n", dumps(&row)).as_bytes())
            };
            write().map_err(|e| py::errno(&e))
        });
        drop(one);
        let was_failing = std::mem::replace(&mut self.memory().log_fails, landed.is_err());
        match &landed {
            Ok(()) if was_failing => say(&fill(texts::LOG_BACK, &[LOG])),
            Err(why) if !was_failing => say(&fill(texts::LOG_FAILED, &[LOG, why])),
            _ => {}
        }
        landed.is_ok()
    }

    /// The row of something that happens now.
    pub fn row<const N: usize>(&self, event: &str, members: [(&str, Value); N]) -> bool {
        self.append([("t", Value::Int(self.clock.seconds())), ("ev", string(event))].into_iter().chain(members))
    }

    pub fn mark(&self, sid: &str) {
        mark_pending(&self.postal, sid);
    }

    /// Say once that `what` was refused at `site`, until it goes through there again.
    pub fn say_refused(&self, site: &str, what: &str, why: &str) {
        if self.memory().refused.insert(site.into()) {
            say(&fill(texts::REFUSED_KEPT, &[site, what, why]));
        }
    }

    pub fn is_over(&self, site: &str) {
        self.memory().refused.remove(site);
    }

    /// Say what is wrong at a place that is passed every few seconds: once, until it is something else there, or nothing.
    pub fn say_fault(&self, place: &str, wrong: Option<String>) {
        let mut mem = self.memory();
        match wrong {
            None => drop(mem.faults.remove(place)),
            Some(text) if mem.faults.get(place) == Some(&text) => {}
            Some(text) => {
                say(&text);
                mem.faults.insert(place.into(), text);
            }
        }
    }

    fn new_id(&self) -> Result<String, Stop> {
        let random = sys::random::<16>().map_err(fault(Path::new("/dev/urandom")))?;
        let now = self.clock.now();
        let micros = (now.fract() * 1e6) as u32; // a box is read in the order of its names, and one second holds several letters
        Ok(format!("{}.{}_{micros:05x}{}.{}", now as i64, std::process::id(), sys::hex(&random), self.host()))
    }

    /// This moment as the Date header has it.
    fn date(&self) -> String {
        let Some(t) = sys::local(self.clock.seconds()) else { return String::new() };
        let (sign, off) = (if t.offset < 0 { '-' } else { '+' }, t.offset.abs());
        let seconds = if off % 60 != 0 { format!("{:02}", off % 60) } else { String::new() };
        format!("{:04}-{:02}-{:02}T{:02}:{:02}:{:02}{sign}{:02}{:02}{seconds}", t.year, t.month, t.day, t.hour, t.minute, t.second, off / 3600, off / 60 % 60)
    }

    /// Write a message into a box, unread, under a new id, which is returned; its row follows. Refused: nothing was delivered and nothing
    /// is recorded, and the sender may try again.
    pub fn deliver(&self, s: &Sending) -> Result<String, Stop> {
        let relayed = s.relayed && s.kind == "question";
        let marker = if relayed { marker_value(s.marker) } else { String::new() };
        let mb = mailbox(&self.postal, s.to);
        if !is_safe_id(s.to) {
            return Err(Stop::Fault("unsafe session id".into()));
        }
        for d in ["tmp", "new", "cur"] {
            mkdir(&mb.join(d))?;
        }
        let id = self.new_id()?;
        let from = if s.from == Value::Null { String::new() } else { s.from.str() };
        let given = if s.from.truthy() { from.as_str() } else { "" };
        let headers = [("from", from.as_str(), given), ("from_host", s.from_host, s.from_host), ("from_id", s.from_id, s.from_id), ("kind", s.kind, s.kind)];
        let broke: Vec<&str> = headers.into_iter().filter(|(_, v, given)| header_value(v) != *given).map(|(n, ..)| n).collect();
        if !broke.is_empty() {
            say(&fill(texts::HEADER_BREAKS, &[s.to, &broke.join(", ")]));
        }
        let Value::Str(body) = &s.body else { return Err(Stop::Fault("can only concatenate str (not another type) to str".into())) };
        let date = self.date();
        let letter = Letter { from: &from, from_id: s.from_id, date: &date, park: s.park, kind: s.kind, from_host: s.from_host, relayed, relay_marker: &marker, body,
                              ..Letter::default() };
        let (text, tmp, dst) = (letter.text(), mb.join("tmp").join(&id), mb.join("new").join(&id));
        let mut file = fs::File::create(&tmp).map_err(fault(&tmp))?;
        let text = plain(&text)
            .map_err(|(at, half)| Stop::Fault(format!("'utf-8' codec can't encode character '\\u{half:04x}' in position {at}: surrogates not allowed")))?;
        file.write_all(text.as_bytes()).map_err(|e| {
            let _ = fs::remove_file(&tmp); // a sweep on a full disk tries again and again, and would leave one each time
            Stop::Fault(py::errno(&e))
        })?;
        drop(file);
        let mut row = vec![("t", Value::Int(self.clock.seconds())), ("ev", string("sent")), ("id", string(&id)), ("from", s.from.clone()), ("from_id", string(s.from_id)),
                           ("to_id", string(s.to)), ("body", s.body.clone())];
        row.extend(s.park.then_some(("park", Value::Bool(true))));
        row.extend((!s.kind.is_empty()).then(|| ("kind", string(s.kind))));
        row.extend(relayed.then_some(("relayed", Value::Bool(true))));
        row.extend((!marker.is_empty()).then(|| ("relayMarker", string(&marker))));
        row.extend(s.tracked.then_some(("tracked", Value::Bool(true))));
        row.push(("from_host", string(s.from_host)));
        let site = format!("deliver:{}", s.to);
        if let Err(why) = self.publish(&tmp, &dst) {
            let _ = fs::remove_file(&tmp);
            let text = fill(texts::NOT_PUBLISHED, &[s.to, &id, &why]);
            if self.memory().refused.insert(site) {
                self.notice(&(text + texts::SENDER_HOLDS));
            } else {
                say(&text);
            }
            return Err(Stop::Refused(fill(texts::NOT_PLACED, &[&why])));
        }
        self.is_over(&site);
        if !self.append(row) {
            // the message without its row: taken back, unless somebody has it already
            let taken = fs::remove_file(&dst);
            let stands = match &taken {
                Ok(()) => None,
                Err(e) if e.kind() == ErrorKind::NotFound => Some(fill(texts::READ_BEFORE_ROW, &[s.to, &id])),
                Err(e) => Some(fill(texts::STANDS_ROWLESS, &[s.to, &id, &why(e, &dst)])),
            };
            if let Some(text) = &stands {
                self.notice(text);
            }
            self.mark(s.to);
            return if stands.is_some() { Ok(id) } else { Err(Stop::Refused(texts::NOT_RECORDED_TEXT.into())) };
        }
        self.mark(s.to);
        Ok(id)
    }

    /// Give a finished file its name in new/, never over a message that stands there: by a hard link, or where there are none by a look
    /// and a rename. Otherwise why not.
    fn publish(&self, tmp: &Path, to: &Path) -> Result<(), String> {
        let stands = || Err(texts::ALREADY_STANDS.to_string());
        match fs::hard_link(tmp, to) {
            Ok(()) => {
                if let Err(e) = fs::remove_file(tmp) {
                    say(&fill(texts::TEMP_STAYS, &[&to.file_name().unwrap_or_default().to_string_lossy(), &why(&e, tmp)]));
                }
                Ok(())
            }
            Err(e) if e.kind() == ErrorKind::AlreadyExists => stands(),
            Err(e) => {
                if !std::mem::replace(&mut self.memory().no_links, true) {
                    say(&fill(texts::NO_HARD_LINKS, &[&why_two(&e, tmp, to)]));
                }
                match look(to) {
                    Ok(None) => fs::rename(tmp, to).map_err(|e| why_two(&e, tmp, to)),
                    Ok(Some(_)) => stands(),
                    Err(e) => Err(e.text().into()),
                }
            }
        }
    }

    /// Move a message nobody can read out of the inbox, into the box beside it, and tell its sender. The dashboard is told by `tell_aside`.
    fn set_aside(&self, path: &Path, sid: &str, e: &io::Error) -> Result<(), Stop> {
        let name = path.file_name().unwrap_or_default().to_string_lossy().into_owned();
        let mb = mailbox(&self.postal, sid);
        let (days, second) = (self.clock.seconds().div_euclid(86400), self.clock.seconds().rem_euclid(86400));
        let (y, m, d) = super::wire::civil(days);
        let stem = format!("{name}.corrupt-{y:04}{m:02}{d:02}T{:02}{:02}{:02}Z", second / 3600, second / 60 % 60, second % 60);
        let (mut aside, mut n) = (stem.clone(), 0);
        while look(&mb.join(&aside))?.is_some() {
            n += 1;
            aside = format!("{stem}-{n}");
        }
        match fs::rename(path, mb.join(&aside)) {
            Err(gone) if gone.kind() == ErrorKind::NotFound => return Ok(()),
            Err(_) => {
                if self.memory().unreadable.insert((path.into(), e.raw_os_error())) {
                    say(&fill(texts::FILE_UNREADABLE, &[&fill(texts::INBOX_OF, &[sid]), &name, &errno(e), &said(e)]));
                }
                return Ok(());
            }
            Ok(()) => {}
        }
        ASIDE.with_borrow_mut(|told| told.push((sid.into(), fill(texts::MAIL_ASIDE, &[&name, &errno(e), &said(e), &aside]))));
        let why = fill(texts::WITH_ERRNO, &[texts::WHY_INBOX_UNREADABLE, &errno(e)]);
        self.row("bounced", [("id", string(&name)), ("to_id", string(sid)), ("why", string(&why))]);
        self.mark(sid);
        Ok(())
    }

    /// Tell the dashboard what this thread has moved aside. The name and the notice are two questions to the kernel, which may take seconds
    /// over each: so not while it holds the lock, for which every other claim would wait.
    pub fn tell_aside(&self) {
        for (sid, what) in ASIDE.take() {
            match self.name_for(&sid, None) {
                Ok(name) => self.notice(&fill(texts::MAIL_FOR, &[if name.is_empty() { first(&sid, 8) } else { &name }, &what])),
                Err(e) => say(&fill(texts::NOTICE_FAILED, &[&sid, e.text()])),
            }
        }
    }

    /// A message of new/ read: None when it is gone, or was unreadable and is set aside.
    pub fn open_mail(&self, path: &Path, sid: &str) -> Result<Option<Mail>, Stop> {
        match Mail::read(path) {
            Ok(m) => Ok(Some(m)),
            Err(e) if e.kind() == ErrorKind::NotFound => Ok(None),
            Err(e) => self.set_aside(path, sid, &e).map(|()| None),
        }
    }

    pub fn unlisted(sid: &str, e: &io::Error, dir: &Path) -> String {
        fill(texts::INBOX_UNLISTED, &[sid, kind(e), first(&why(e, dir), 120)])
    }

    /// Not for an inbox in which nothing can be claimed, which has its line already (claim_each).
    pub fn say_unlisted(&self, sid: &str, why: &str) {
        if why.contains("cannot be listed") && self.memory().unlisted.insert(sid.into()) {
            say(&fill(texts::INBOX_SKIPPED, &[why]));
        }
    }

    /// Whether a session has an inbox and its mail is on: mail that is off waits in new/.
    fn is_open(&self, sid: &str) -> Result<bool, Stop> {
        Ok(is_safe_id(sid) && self.why_off(sid).is_empty() && is_dir(&mailbox(&self.postal, sid).join("new"))?)
    }

    /// What is in new/, oldest first.
    fn entries(&self, sid: &str) -> Result<Vec<String>, Stop> {
        let new = mailbox(&self.postal, sid).join("new");
        let mut ids = names(&new).map_err(|e| Stop::Unlisted(Bus::unlisted(sid, &e, &new)))?;
        ids.sort();
        self.memory().unlisted.remove(sid);
        Ok(ids)
    }

    fn open_entry(&self, sid: &str, id: &str) -> Result<Option<Mail>, Stop> {
        let path = mailbox(&self.postal, sid).join("new").join(id);
        if is_file(&path)? { self.open_mail(&path, sid) } else { Ok(None) }
    }

    /// The unread mail of a session, oldest first, which stays unread.
    pub fn unread(&self, sid: &str) -> Result<Vec<Value>, Stop> {
        let mut out = Vec::new();
        if self.is_open(sid)? {
            for id in self.entries(sid)? {
                out.extend(self.open_entry(sid, &id)?.map(|mail| mail.entry(&id)));
            }
        }
        Ok(out)
    }

    /// The same mail claimed, for one who was there a moment ago: on record first, then each message as it is read, while he still is.
    /// Once he is not, or when a claim fails, what was claimed for him goes back. All of it under one hold of the lock, to the last row.
    pub fn claim(&self, held: &Drains, sid: &str, there: There) -> Result<(Vec<Value>, Hand<'_>), Stop> {
        let mut out = Vec::new();
        if !self.is_open(sid)? {
            return Ok((out, Hand::empty(self, sid)));
        }
        mkdir(&mailbox(&self.postal, sid).join("cur"))?;
        let waiting = self.entries(sid)?;
        let mut hand = self.take(held, sid, &waiting);
        match self.claim_each(sid, &waiting, there, &mut out) {
            Ok(()) => {
                let got: HashSet<&str> = out.iter().map(|m| m.text("id")).collect();
                let rest: Vec<String> = waiting.iter().filter(|id| !got.contains(id.as_str())).cloned().collect();
                hand.settle_under(held, &rest); // recalled before its claim, moved aside, or not to be claimed
                Ok((out, hand))
            }
            Err(e) => {
                let stuck = self.give_back(held, sid, &out);
                hand.settle_under_but(held, &stuck);
                Err(e)
            }
        }
    }

    fn claim_each(&self, sid: &str, waiting: &[String], there: There, out: &mut Vec<Value>) -> Result<(), Stop> {
        let mb = mailbox(&self.postal, sid);
        let mut refused = None; // the first that could not be claimed, and why
        for id in waiting {
            let Some(mail) = self.open_entry(sid, id)? else { continue };
            if !out.is_empty() && !there() {
                return Err(Stop::Gone);
            }
            let (from, to) = (mb.join("new").join(id), mb.join("cur").join(id));
            match fs::rename(&from, &to) {
                Ok(()) => {}
                Err(e) if e.kind() == ErrorKind::NotFound => continue, // gone since it was read: not this one's to hand over
                Err(e) => {
                    refused.get_or_insert_with(|| (id, format!("errno {}: {}", errno(&e), said(&e)))); // it stays unread and holds up no other
                    continue;
                }
            }
            self.row("exec", [("id", string(id))]);
            self.queue_receipt(&mail, false, id);
            out.push(mail.entry(id));
        }
        self.mark(sid);
        self.say_fault(&format!("claim {sid}"), refused.as_ref().map(|(id, why)| fill(texts::MAIL_UNCLAIMED, &[sid, id, why])));
        // never as if there were no mail
        refused.filter(|_| out.is_empty()).map_or(Ok(()), |(_, why)| Err(Stop::Unlisted(fill(texts::INBOX_UNCLAIMED, &[sid, &why]))))
    }

    /// A session's mail for one who asks for it himself (`/inbox`), if he is still there once it is his turn.
    pub fn claim_for(&self, sid: &str, there: There) -> Result<(Vec<Value>, Hand<'_>), Stop> {
        let held = self.lock();
        if there() { self.claim(&held, sid, there) } else { Err(Stop::Gone) }
    }

    /// Claimed mail that nobody was shown: unread again. What is no longer in cur/ is somebody else's by now. The ids of what could be
    /// neither put back nor noted, for the caller to leave in doubt.
    pub fn give_back(&self, held: &Drains, sid: &str, mail: &[Value]) -> Vec<String> {
        let ids = mail.iter().map(|m| m.text("id"));
        ids.filter(|id| self.restore(Some(held), sid, id) == Restored::Unknown && !self.hold_claim(held, sid, id)).map(String::from).collect()
    }

    /// Put a claimed message back in new/ under its own id: the file and its row under one hold of the lock, the caller's if he has it. A
    /// reader in between would write its exec row first, and the mail it has read would be pending for good.
    pub fn restore(&self, held: Option<&Drains>, sid: &str, id: &str) -> Restored {
        if !is_safe_id(sid) || !is_safe_id(id) {
            return Restored::Missing;
        }
        let mb = mailbox(&self.postal, sid);
        let (from, to) = (mb.join("cur").join(id), mb.join("new").join(id));
        match place(&from) {
            Place::Present => {}
            Place::Missing => return Restored::Missing,
            Place::Unreadable => {
                say(&fill(texts::RESTORE_UNREADABLE, &[id, sid]));
                return Restored::Unknown;
            }
        }
        let mail = Mail::read(&from).unwrap_or_else(|_| Mail::parse(""));
        let own = held.is_none().then(|| self.lock());
        match fs::create_dir_all(mb.join("new")).and_then(|()| fs::rename(&from, &to)) {
            Err(e) if e.kind() == ErrorKind::NotFound => return Restored::Missing,
            Err(e) => {
                say(&fill(texts::RESTORE_FAILED, &[id, sid, kind(&e)]));
                return Restored::Unknown;
            }
            Ok(()) => {}
        }
        self.row("unexec", [("id", string(id))]);
        drop(own);
        self.queue_receipt(&mail, true, "");
        self.mark(sid);
        Restored::Back
    }

    /// A claimed message's file as if written now, where it can be: the sweep of an ended session's mailbox counts from that (`sweep_box`).
    pub fn freshen(&self, sid: &str, id: &str) {
        if is_safe_id(sid) && is_safe_id(id) {
            let _ = fs::File::open(mailbox(&self.postal, sid).join("cur").join(id)).and_then(|f| f.set_modified(std::time::SystemTime::now()));
        }
    }

    /// A message in cur/ with all of its head.
    pub fn claimed(&self, sid: &str, id: &str) -> Result<Mail, Stop> {
        let path = mailbox(&self.postal, sid).join("cur").join(id);
        Mail::read(&path).map_err(fault(&path))
    }

    /// Mail that came from another machine's bus is owed a read receipt, which that bus is told by the cross-host half: the receipt is
    /// written where that half looks for it, and a readbox with something in it makes this bus hand over (Bus::reason_to_go).
    pub fn queue_receipt(&self, mail: &Mail, unread: bool, delivered_as: &str) {
        let field = |name| mail.get(name).unwrap_or("");
        let (id, via, origin) = (field("x-peer-mid"), field("x-peer-via"), field("x-from-host"));
        if id.is_empty() || via.is_empty() {
            return;
        }
        let mut receipt = vec![("mid".to_string(), string(id)), ("t".into(), Value::Int(self.clock.seconds()))];
        if !delivered_as.is_empty() {
            receipt.push(("dmid".into(), string(delivered_as)));
        }
        if unread {
            receipt.push(("unread".into(), Value::Bool(true)));
        }
        if !origin.is_empty() && origin != via {
            receipt.push(("origin".into(), string(origin)));
        }
        if !is_safe_id(via) || !is_safe_id(id) {
            return say(&fill(texts::RECEIPT_UNSAFE, &[&repr(via), &repr(id)]));
        }
        let path = self.postal.join("readbox").join(via).join(format!("{id}.json"));
        if let Err(why) = self.put_whole(&path, &Value::Object(receipt)) {
            say(&fill(texts::RECEIPT_UNWRITTEN, &[via, id, &why]));
        }
    }

    /// A record written beside its place, to the disk, and then moved there (_atomic_json_put). Otherwise why not.
    pub fn put_whole(&self, path: &Path, v: &Value) -> Result<(), String> {
        let dir = path.parent().unwrap_or(Path::new("/"));
        mkdir(dir).map_err(|e| e.text().to_string())?;
        let name = path.file_name().unwrap_or_default().to_string_lossy();
        let tmp = dir.join(format!("{name}.tmp-{}-{}", std::process::id(), sys::hex(&sys::random::<4>().unwrap_or_default())));
        let written = fs::File::create(&tmp).map_err(|e| why(&e, &tmp)).and_then(|mut f| {
            f.write_all(dumps(v).as_bytes()).and_then(|()| f.sync_all()).map_err(|e| py::errno(&e))?;
            fs::rename(&tmp, path).map_err(|e| why_two(&e, &tmp, path))
        });
        if written.is_err() {
            let _ = fs::remove_file(&tmp);
        } else {
            let _ = fs::File::open(dir).and_then(|d| d.sync_all());
        }
        written
    }

    // ---- claims that cannot be put back yet

    /// Note that a claimed message is to go back to new/ once cur/ can be read: whether a file names it now, so that it can be settled. On
    /// a full disk none may, and it stays in doubt. One that is in doubt already, and in no hand, is not noted here as well: the retry
    /// pass asks about it, and by both roads it would go out twice.
    pub fn hold_claim(&self, held: &Drains, sid: &str, id: &str) -> bool {
        if !is_safe_id(sid) || !is_safe_id(id) {
            return false;
        }
        if let Some(is_saved) = self.is_open_and_saved(held, sid, id) {
            return is_saved;
        }
        let dir = self.postal.join("mail-held");
        let note = dir.join(sid);
        let noted = mkdir(&dir).and_then(|()| look(&note)).and_then(|there| {
            let have = if there.is_some() { py::read_text_anyhow(&note).map_err(fault(&note))? } else { String::new() };
            if !have.split_whitespace().any(|m| m == id) {
                let mut f = fs::OpenOptions::new().append(true).create(true).open(&note).map_err(fault(&note))?;
                f.write_all(format!("{id}\n").as_bytes()).map_err(|e| Stop::Fault(py::errno(&e)))?;
            }
            Ok(())
        });
        if let Err(e) = noted {
            say(&fill(texts::CLAIM_UNRECORDED, &[id, sid, e.text()]));
            return false;
        }
        self.row("unexec", [("id", string(id))]);
        true
    }

    pub fn retry_held(&self) {
        let dir = self.postal.join("mail-held");
        let Ok(notes) = names(&dir) else { return };
        for sid in notes.into_iter().filter(|n| dir.join(n).is_file()) {
            let held = self.lock(); // from the read to the rewrite: a claim noted in between would be wiped
            let note = dir.join(&sid);
            let Ok(text) = py::read_text_anyhow(&note) else { continue };
            let ids: Vec<&str> = text.split_whitespace().filter(|m| is_safe_id(m)).collect();
            let mut keep = Vec::new();
            for id in &ids {
                match self.restore(Some(&held), &sid, id) {
                    Restored::Unknown => keep.push(*id),
                    Restored::Back => say(&fill(texts::CLAIM_BACK, &[id, &sid])),
                    Restored::Missing => {}
                }
            }
            if !keep.is_empty() && keep == ids {
                continue; // as it was: not touched
            }
            // whole or not at all; a temporary file that a stop leaves names no session, and goes with the next pass
            let (text, tmp): (String, _) = (keep.iter().map(|id| format!("{id}\n")).collect(), dir.join(format!(".{sid}.tmp")));
            let done = if keep.is_empty() {
                fs::remove_file(&note).map_err(|e| why(&e, &note))
            } else {
                fs::write(&tmp, text).map_err(|e| why(&e, &tmp)).and_then(|()| fs::rename(&tmp, &note).map_err(|e| why_two(&e, &tmp, &note)))
            };
            if let Err(why) = done {
                say(&fill(texts::CLAIMS_UNWRITTEN, &[&sid, &why]));
            }
            self.mark(&sid);
        }
    }

    /// Claimed mail that did not land goes back to new/: how many could not be answered for and are held, and the ids of those that could
    /// not be noted for that either, which the caller leaves in doubt.
    pub fn put_back(&self, sid: &str, mail: &[Value]) -> Result<(usize, Vec<String>), Stop> {
        let (mut unknown, mut stuck) = (0, Vec::new());
        for m in mail {
            let id = m.text("id");
            match self.restore(None, sid, id) {
                Restored::Back => {}
                Restored::Missing => drop(self.deliver(&Sending::again(sid, m))?),
                Restored::Unknown => {
                    unknown += 1;
                    stuck.extend((!self.hold_claim(&self.lock(), sid, id)).then(|| id.to_string()));
                }
            }
        }
        Ok((unknown, stuck))
    }

    pub fn is_box_empty(&self, sid: &str) -> Option<bool> {
        is_empty(&mailbox(&self.postal, sid).join("new"))
    }
}

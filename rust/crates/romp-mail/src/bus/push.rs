//! Mail handed to a session: the drain and its loop guard, the wake through the kernel, and what becomes of mail the kernel did not take,
//! did not answer for, or cannot take at all.
use super::boxes::{Place, Restored, Sending, names, place};
use super::clock::Limit;
use super::hands::Hand;
use super::{Bus, Stop, There, say};
use crate::json::{Look, Value, dumps, given, object, string};
use crate::mbox::is_safe_id;
use crate::py::{self, fill, first};
use crate::{format, state, sys, texts};
use std::path::Path;

/// More than this many drains, each within WINDOW seconds of the last, and the session gets no more until it has been quiet.
const MAX: usize = 6;
const WINDOW: f64 = 30.0;
/// What one /deliver may carry: under what the kernel reads of a body.
const PUSH_MAX: usize = 900 * 1024;
/// For how long the kernel may refuse to say what became of mail in doubt before it is unread again: a duplicate beats mail nobody gets.
const PATIENCE: f64 = 60.0;

pub struct Drained<'a> {
    pub messages: Vec<Value>,
    pub hand: Hand<'a>,
    pub paused: bool,
    /// Why the inbox could not be listed.
    pub unreadable: Option<String>,
}

fn clock_of(iso: &str, now: i64) -> String {
    let chars: Vec<char> = iso.chars().collect();
    if chars.len() >= 16 && chars[10] == 'T' {
        return chars[11..16].iter().collect();
    }
    sys::local(now).map(|t| format!("{:02}:{:02}", t.hour, t.minute)).unwrap_or_default()
}

/// The banner a session's next turn begins with. `reply_tool`: a Codex session answers with a tool, not in its shell.
fn banner(mail: &[Value], reply_tool: bool, now: i64) -> String {
    let bar = texts::PUSH_SENTINEL;
    let mut out: Vec<String> = Vec::new();
    for m in mail {
        let parked = if given(m, "park").is_some() { texts::PUSH_PARKED } else { "" };
        out.extend([bar.into(), fill(texts::PUSH_HEAD, &[&format::sender(m), &clock_of(m.text("date"), now), parked]), bar.into(), m.text("body").into()]);
        out.extend(given(m, "id").map(|v| fill(texts::PUSH_ID, &[&v.str()])));
        out.extend(given(m, "kind").map(|v| fill(texts::PUSH_KIND, &[&v.str()])));
        out.push(bar.into());
    }
    out.push(fill(if reply_tool { texts::PUSH_REPLY_TOOL } else { texts::PUSH_REPLY }, &[mail[0].text("from")]));
    out.join("\n")
}

fn ids(mail: &[Value]) -> Vec<String> {
    mail.iter().map(|m| m.text("id").to_string()).collect()
}

impl Bus {
    /// Claim a session's mail, all of it or, past the loop guard, none, for one who is there to have it.
    pub fn drain(&self, sid: &str, there: There) -> Result<Drained<'_>, Stop> {
        let mut held = self.lock();
        let none = |paused, unreadable| Drained { messages: Vec::new(), hand: Hand::empty(self, sid), paused, unreadable };
        let mut take = || {
            if self.unread(sid)?.is_empty() {
                return Ok(none(false, None));
            }
            if !there() {
                return Err(Stop::Gone); // and it was no drain, for the guard
            }
            let now = self.clock.now();
            let (count, last) = held.streaks.get(sid).copied().unwrap_or((0, 0.0));
            let count = if now - last <= WINDOW { count + 1 } else { 1 };
            if count > MAX {
                return Ok(none(true, None));
            }
            let (messages, hand) = self.claim(&held, sid, there)?;
            held.streaks.insert(sid.into(), (count, now)); // after the claim: one that fails is no turn, or it would pause the mail that can be claimed
            Ok(Drained { messages, hand, paused: false, unreadable: None })
        };
        match take() {
            Err(Stop::Unlisted(why)) if why.contains("cannot be listed") => Ok(none(false, Some(why))),
            // nothing in it can be claimed (a full disk): a turn's end goes on without its mail, as by the loop guard. The Stop hook makes one
            // more turn of a fault's words, so of these at every turn's end; the retry pass brings the mail when it can
            Err(Stop::Unlisted(_)) => Ok(none(true, None)),
            done => done,
        }
    }

    /// Whether the user turned the wakes off by a file. Files that cannot be asked about: as last known, and off when nothing is.
    pub fn is_push_off(&self) -> bool {
        let home = state::var("HOME").unwrap_or_default();
        let there = ["romp-postal-off", "romp-postal-nopush"].map(|n| place(&Path::new(&home).join(".claude").join(n)));
        let mut mem = self.memory();
        let off = if there.contains(&Place::Present) {
            true
        } else if there.contains(&Place::Unreadable) {
            if !std::mem::replace(&mut mem.push_unread, true) {
                let stands = mem.push_off.map(|off| fill(texts::SENTINELS_LAST, &[if off { "off" } else { "on" }]));
                say(&fill(texts::SENTINELS_UNREAD, &[stands.as_deref().unwrap_or(texts::SENTINELS_NONE)]));
            }
            return mem.push_off.unwrap_or(true);
        } else {
            false
        };
        (mem.push_off, mem.push_unread) = (Some(off), false);
        off
    }

    fn deliver_body(&self, sid: &str, mail: &[Value], reply_tool: bool) -> Value {
        object([("id", string(sid)), ("text", Value::Str(banner(mail, reply_tool, self.clock.seconds())))])
    }

    fn deliver_size(&self, sid: &str, mail: &[Value], reply_tool: bool) -> usize {
        dumps(&self.deliver_body(sid, mail, reply_tool)).len()
    }

    /// Mail in as many posts as it takes, oldest first, and what is too large for any.
    fn chunks(&self, sid: &str, mail: Vec<Value>, reply_tool: bool) -> (Vec<Vec<Value>>, Vec<Value>) {
        let (mut chunks, mut now, mut oversize) = (Vec::new(), Vec::new(), Vec::new());
        for m in mail {
            now.push(m);
            if self.deliver_size(sid, &now, reply_tool) <= PUSH_MAX {
                continue;
            }
            let m = now.pop().into_iter();
            if !now.is_empty() {
                chunks.push(std::mem::take(&mut now));
                now.extend(m);
                if self.deliver_size(sid, &now, reply_tool) <= PUSH_MAX {
                    continue;
                }
                oversize.append(&mut now);
            } else {
                oversize.extend(m);
            }
        }
        if !now.is_empty() {
            chunks.push(now);
        }
        (chunks, oversize)
    }

    /// A message no post can carry: its sender is told, or without one here it waits in new/ for a drain. True: it is still claimed, nothing
    /// but the record of mail in doubt can name it, and the caller leaves it there.
    fn bounce_oversize(&self, sid: &str, m: &Value, reply_tool: bool) -> Result<bool, Stop> {
        let mut is_stuck = false;
        let size = self.deliver_size(sid, std::slice::from_ref(m), reply_tool).to_string();
        let (id, from_id, most) = (m.text("id"), m.text("from_id"), PUSH_MAX.to_string());
        if !from_id.is_empty() && m.text("from_host").is_empty() && from_id != sid && is_safe_id(from_id) {
            let to = Some(self.name_for(sid, None)?).filter(|n| !n.is_empty()).unwrap_or_else(|| sid.into());
            let why = fill(texts::OVERSIZE_WHY, &[&size, &most]);
            let note = Sending { kind: "coordinate", ..Sending::new(from_id, texts::OVERSIZE_FROM, "", &fill(texts::OVERSIZE_NOTE, &[&to, &why])) };
            match self.deliver(&note) {
                Err(Stop::Refused(refusal)) => {
                    if self.restore(None, sid, id) == Restored::Unknown {
                        is_stuck = !self.hold_claim(&self.lock(), sid, id);
                        say(&fill(texts::OVERSIZE_NOT_BACK, &[sid, id]));
                    }
                    self.say_refused(texts::OVERSIZE_SITE, &fill(texts::OVERSIZE_NOTE_FOR, &[id]), &refusal);
                    return Ok(is_stuck);
                }
                done => drop(done?),
            }
            self.is_over(texts::OVERSIZE_SITE);
            self.row("unexec", [("id", string(id))]);
            self.row("bounced", [("id", string(id)), ("to", string(&to)), ("host", string("")), ("why", string(&why))]);
            say(&fill(texts::OVERSIZE_BOUNCED, &[sid, id, &size, &most, from_id]));
            return Ok(false);
        }
        match self.restore(None, sid, id) {
            Restored::Back => {}
            Restored::Missing => drop(self.deliver(&Sending::again(sid, m))?),
            Restored::Unknown => {
                is_stuck = !self.hold_claim(&self.lock(), sid, id);
                say(&fill(texts::OVERSIZE_HELD, &[sid, id]));
            }
        }
        if self.memory().oversize_named.insert(id.into()) {
            say(&fill(texts::OVERSIZE_WAITS, &[sid, id, &size, &most]));
        }
        Ok(is_stuck)
    }

    /// Post the mail in doubt again, one message at a time: the kernel knows what it took. How many it had, and whether nothing else is in
    /// doubt any more and nothing went back.
    fn ask_about_doubt(&self, sid: &str, reply_tool: bool) -> Result<(usize, bool), Stop> {
        let mut hand = {
            let mut held = self.lock();
            if held.asking.contains(sid) {
                return Ok((0, false));
            }
            let hand = self.take_doubt(&held, sid);
            if hand.ids().is_empty() {
                self.memory().refusing.remove(sid);
                return Ok((0, true));
            }
            held.asking.insert(sid.into());
            hand
        };
        let asked = self.ask_each(&mut hand, reply_tool);
        let mut held = self.lock();
        drop(hand); // what is left of it stays in doubt
        held.asking.remove(sid);
        asked
    }

    /// A message stays in doubt while the kernel does not answer, is busy, or refuses the question itself with a status, which is no word
    /// about the first post. That it was not injected is one: it goes back. So does one too large to have been posted at all, which a stop
    /// caught in a drain or before its bounce. And so does all of it once the kernel has refused for PATIENCE, by one clock for the
    /// session, which only a word about its mail stops, not a silence between two refusals. One whose file cannot be read is passed over,
    /// stays in doubt, and holds up no other.
    fn ask_each(&self, hand: &mut Hand, reply_tool: bool) -> Result<(usize, bool), Stop> {
        let sid = &hand.sid.clone();
        let (mut landed, mut back, mut settled, mut is_spent) = (0, Vec::new(), true, false);
        for id in hand.ids().to_vec() {
            let m = match hand.read(&id) {
                (Place::Missing, _) => {
                    hand.settle(&[id]);
                    continue;
                }
                (_, Some(m)) => m,
                _ => {
                    self.say_fault(&format!("doubt mail {id}"), Some(fill(texts::DOUBT_PASSED, &[sid, &id])));
                    continue;
                }
            };
            if is_spent || self.deliver_size(sid, std::slice::from_ref(&m), reply_tool) > PUSH_MAX {
                settled = false;
                back.push(m);
                continue;
            }
            let resp = self.post("/deliver", &self.deliver_body(sid, std::slice::from_ref(&m), reply_tool), Limit::Deliver);
            let is = |name| resp.as_ref().is_some_and(|r| given(r, name).is_some());
            if is("injected") {
                landed += 1;
                self.memory().refusing.remove(sid);
                hand.settle(&[id]);
                continue;
            }
            settled = false;
            if resp.is_none() || is("unanswered") {
                break;
            }
            if is("status") {
                let now = self.clock.steady();
                if now - *self.memory().refusing.entry(sid.into()).or_insert(now) < PATIENCE {
                    break;
                }
                is_spent = true;
            }
            self.memory().refusing.remove(sid);
            if is("busy") {
                break;
            }
            back.push(m);
        }
        if settled {
            self.memory().refusing.remove(sid); // nothing was refused: what cannot be read keeps no old clock running
        }
        let (unknown, stuck) = self.put_back(sid, &back)?; // first, then settled: a stop in between asks again, and strands nothing
        hand.settle(&ids(&back).into_iter().filter(|id| !stuck.contains(id)).collect::<Vec<_>>());
        if landed > 0 || !back.is_empty() {
            let held = if unknown > 0 { fill(texts::DOUBT_HELD, &[&unknown.to_string()]) } else { String::new() };
            let back = if back.is_empty() { String::new() } else { fill(texts::DOUBT_NOT_TAKEN, &[&(back.len() - unknown).to_string(), &held]) };
            say(&fill(texts::DOUBT_ANSWERED, &[sid, &landed.to_string(), &back]));
        }
        Ok((landed, settled))
    }

    /// Wake a session with its mail: true when all of it that can ride a wake was taken. `agent` is its row, live now.
    pub fn push(&self, sid: &str, agent: &Value) -> bool {
        if self.is_push_off() || !agent.truthy() || state::var("ROMP_SESSIONS_FILE").is_some() {
            return false;
        }
        // another machine's session: its own kernel knows its state
        if given(agent, "remote").is_none() && !["waiting", "idle", "working"].contains(&agent.text("state")) {
            return false;
        }
        self.push_all(sid, agent).unwrap_or_else(|e| {
            say(&fill(texts::PUSH_ERROR, &[sid, e.text()]));
            false
        })
    }

    fn push_all(&self, sid: &str, agent: &Value) -> Result<bool, Stop> {
        let reply_tool = agent.text("backend") == "codex";
        let (mut landed, settled) = self.ask_about_doubt(sid, reply_tool)?;
        if !settled {
            return Ok(false);
        }
        let got = self.drain(sid, &|| true);
        self.tell_aside();
        let mut got = got?;
        if let Some(why) = &got.unreadable {
            self.say_unlisted(sid, why);
            return Ok(false);
        }
        if got.messages.is_empty() {
            return Ok(landed > 0 && !got.paused);
        }
        // what the last push could not land goes first and alone, so that the kernel sees the same post again
        let redo = self.memory().unlanded.remove(sid).unwrap_or_default();
        let (again, new) = got.messages.into_iter().partition(|m| redo.contains(m.text("id")));
        let (mut chunks, mut oversize) = self.chunks(sid, again, reply_tool);
        let newer = self.chunks(sid, new, reply_tool);
        chunks.extend(newer.0);
        oversize.extend(newer.1);
        let mut stuck = Vec::new();
        for m in &oversize {
            stuck.extend(self.bounce_oversize(sid, m, reply_tool)?.then(|| m.text("id").to_string()));
        }
        let (mut held, mut cause, mut doubt) = (Vec::new(), String::new(), Vec::new());
        let mut chunks = chunks.into_iter();
        while let Some(chunk) = chunks.next() {
            let resp = self.post("/deliver", &self.deliver_body(sid, &chunk, reply_tool), Limit::Deliver);
            let is = |name| resp.as_ref().and_then(|r| given(r, name));
            if is("injected").is_some() {
                landed += chunk.len();
                got.hand.settle(&ids(&chunk));
                continue;
            }
            if resp.is_none() {
                cause = texts::NO_KERNEL.into();
            } else if is("unanswered").is_some() || is("busy").is_some() {
                cause = if is("unanswered").is_some() { texts::NO_ANSWER } else { texts::EARLIER_POST }.into();
                // it may have been taken: it stays claimed until the kernel says. Another machine's kernel is not asked
                if given(agent, "remote").is_none() && self.doubt_add(&self.lock(), sid, &ids(&chunk)) {
                    doubt = ids(&chunk);
                }
            } else if let Some(status) = is("status") {
                cause = fill(texts::ANSWERED_HTTP, &[&status.str()]);
            } else {
                cause = texts::NOT_INJECTED.into();
            }
            if doubt.is_empty() {
                self.memory().unlanded.insert(sid.into(), ids(&chunk).into_iter().filter(|m| !m.is_empty()).collect());
                held = chunk;
            }
            held.extend(chunks.by_ref().flatten());
            break;
        }
        if held.is_empty() && doubt.is_empty() {
            got.hand.settle_but(&stuck);
            return Ok(landed > 0);
        }
        let (unknown, left) = self.put_back(sid, &held)?;
        let some = |text, n: usize| if n > 0 { fill(text, &[&n.to_string()]) } else { String::new() };
        say(&fill(texts::DEFERRED, &[sid, &cause, &(held.len() - unknown).to_string(), &some(texts::AFTER_LANDED, landed), &some(texts::KEPT_CLAIMED, doubt.len()),
                                     &some(texts::NOT_ANSWERED_FOR, unknown)]));
        got.hand.settle_but(&[doubt, stuck, left].concat());
        Ok(false)
    }

    /// Push in a thread of its own. The caller has work of its own under way.
    pub fn push_later(&'static self, sid: &str, agent: &Value) {
        let (sid, agent) = (sid.to_string(), agent.clone());
        self.later(move |bus| {
            bus.push(&sid, &agent);
        });
    }

    /// Wait, for as long as a session takes to come up, for one that can be pushed to.
    pub fn wake_later(&'static self, sid: &str) {
        let sid = sid.to_string();
        self.later(move |bus| {
            if let Err(e) = bus.wake(&sid) {
                say(&fill(texts::WAKE_FAILED, &[&sid, e.text()]));
            }
        });
    }

    fn wake(&self, sid: &str) -> Result<(), Stop> {
        let until = self.clock.now() + self.set.wake_timeout as f64;
        // a bus that is about to become another program leaves the mail to that one's next pass
        while self.clock.now() < until && !self.gate.is_shut() {
            let new = self.mailroot().join(sid).join("new");
            if !super::boxes::is_dir(&new)? || names(&new).map_err(|e| Stop::Fault(super::boxes::why(&e, &new)))?.is_empty() {
                return Ok(());
            }
            let rows = self.local()?;
            let Some(agent) = rows.iter().find(|a| a.get("id") == Some(&string(sid))) else { return Ok(()) };
            if self.push(sid, agent) {
                return Ok(());
            }
            self.clock.snooze();
        }
        Ok(())
    }

    /// Every few seconds: put back the claims that were held, ask about the mail in doubt, push what still waits.
    pub fn retry_pending(&'static self) -> Result<(), Stop> {
        self.save_doubts();
        self.retry_held();
        let mut doubt = self.doubt_sids();
        if !doubt.is_empty() && self.is_push_off() {
            for sid in std::mem::take(&mut doubt) {
                let hand = self.take_doubt(&self.lock(), &sid);
                let (mut back, mut unread) = (Vec::new(), Vec::new());
                for id in hand.ids() {
                    match hand.read(id) {
                        (Place::Unreadable, _) => unread.push(id.clone()),
                        (_, m) => back.extend(m),
                    }
                }
                let done = self.put_back(&sid, &back);
                self.say_fault(&format!("retry {sid}"), done.as_ref().err().map(|e| fill(texts::DOUBT_NOT_BACK, &[&sid, e.bare()])));
                if let Ok((_, stuck)) = done {
                    hand.settle_but(&[stuck, unread].concat());
                }
            }
        }
        let dir = self.postal.join("mail-pending");
        let mut waiting = Vec::new();
        if super::boxes::is_dir(&dir)? {
            for name in names(&dir).map_err(|e| Stop::Fault(super::boxes::why(&e, &dir)))? {
                if super::boxes::is_file(&dir.join(&name))? && !doubt.contains(&name) {
                    waiting.push(name);
                }
            }
        }
        let mut live = None;
        for (sid, in_doubt) in doubt.iter().map(|s| (s, true)).chain(waiting.iter().map(|s| (s, false))) {
            if self.gate.is_shut() {
                break; // each session may take two posts of twelve seconds: the next bus's first pass takes the rest
            }
            if !in_doubt {
                match self.is_box_empty(sid) {
                    None => continue,
                    Some(true) => {
                        self.mark(sid);
                        continue;
                    }
                    Some(false) => {}
                }
            }
            if live.is_none() {
                live = Some(self.local()?);
            }
            // of two rows with one id the last counts
            if let Some(agent) = live.iter().flatten().rev().find(|a| a.get("id") == Some(&string(sid))) {
                self.push(sid, agent);
                self.say_fault(&format!("retry {sid}"), None);
            }
        }
        Ok(())
    }

    /// The first words of a message, for a note about it.
    pub fn gist(body: &str, most: usize) -> String {
        first(&py::squeeze(body), most).into()
    }
}

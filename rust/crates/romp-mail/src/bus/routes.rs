//! What the bus is asked, one function to a path. A field may be of any type: where Python goes on with it so does this, and where it
//! raises, the connection ends without an answer (Stop) at the same place in the work.
use super::boxes::{Restored, Sending, is_dir, is_file, mkdir, names};
use super::hands::Hand;
use super::wire::{Reply, Request};
use super::{Bus, Peer, Stop, There, asks, say};
use crate::halves::{carried, plain};
use crate::ident::kept_name;
use crate::json::{Look, Value, clip, dumps, given, given_text, loads, object, string};
use crate::kernel::Listing;
use crate::mbox::{Mail, is_safe_id, marker_value};
use crate::py::{self, fill, first};
use crate::sys::said_by;
use crate::texts;
use std::fs;
use std::process::Command;
use std::sync::OnceLock;
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::Duration;

type Answer = Result<Reply, Stop>;

/// Said to a request this bus leaves alone; the caller asks again and finds the next one.
const HANDING_OVER: &str = "the mail service is changing over to another program; nothing was done with this request; retry in a moment";
/// The same from a bus that ends.
const ENDING: &str = "the mail service is ending, since no session and no kernel is here; nothing was done with this request; the next command starts it again";
/// Said to nobody, or to a client that has closed only the half it sends by.
const GONE: &str = "the connection was closed on the client's side before there was an answer; nothing was done with this request, and unread mail stays unread";

/// How many gits `/agents` runs at a time.
const GITS: usize = 4;

fn ok(body: Value) -> Answer {
    Ok(Reply::new(200, body))
}

fn no(status: u16, text: &str) -> Answer {
    Ok(Reply::error(status, text))
}

fn refusal(text: &str) -> Reply {
    Reply::new(503, object([("ok", Value::Bool(false)), ("error", string(text))]))
}

pub fn gone() -> Reply {
    refusal(GONE)
}

/// An answer with a session's mail, which was claimed for it if there is any.
fn claimed(hand: Hand<'static>, body: Value) -> Answer {
    let claimed = (!body.list("messages").is_empty()).then_some(hand);
    Ok(Reply { claimed, ..Reply::new(200, body) })
}

/// What Python raises on `what`, so that the request ends there.
fn raised<T>(what: &str) -> Result<T, Stop> {
    Err(Stop::Fault(what.into()))
}

/// `true`, `false` or nothing; else the refusal.
fn as_bool(data: &Value, field: &str) -> Result<bool, Reply> {
    match data.get(field) {
        None | Some(Value::Null) => Ok(false),
        Some(Value::Bool(b)) => Ok(*b),
        Some(v) => Err(Reply::error(400, &fill(texts::NOT_A_BOOL, &[field, &clip(v)]))),
    }
}

/// `text in v`, for a list or an object.
fn holds(v: &Value, text: &str) -> bool {
    match v {
        Value::Array(items) => items.contains(&string(text)),
        Value::Object(members) => members.iter().any(|(n, _)| n == text),
        _ => false,
    }
}

/// Whether `v`, an id from a request, may be one part of a path. What is no text ends the request in Python, a number when its length is
/// asked and a list at its first letter, unless something in it has already answered no.
fn is_safe(v: &Value) -> Result<bool, Stop> {
    let length = match v {
        Value::Str(s) => return Ok(is_safe_id(s)),
        v if !v.truthy() => return Ok(false),
        Value::Array(items) => items.len(),
        Value::Object(members) => members.len(),
        _ => return Err(Stop::Fault("an id that is a number".into())),
    };
    if length > 128 || ["/", "\\", "\0"].iter().any(|s| holds(v, s)) { Ok(false) } else { Err(Stop::Fault("an id that is no text".into())) }
}

/// The start of an id, long enough to stand for it.
fn is_id_form(s: &str) -> bool {
    (8..=36).contains(&s.len()) && s.starts_with(|c: char| c.is_ascii_hexdigit()) && s.bytes().all(|b| b.is_ascii_hexdigit() || b == b'-')
}

fn is_uuid(s: &str) -> bool {
    s.split('-').map(str::len).eq([8, 4, 4, 4, 12]) && s.bytes().all(|b| b.is_ascii_hexdigit() || b == b'-')
}

/// `str(row.get("id") or "")` after its last colon.
fn bare_id(row: &Value) -> String {
    given_text(row, "id").rsplit(':').next().unwrap_or("").to_string()
}

/// The branch checked out in a directory, as git says it within three seconds, "" for none.
fn branch_of(dir: &str) -> String {
    let Some(dir) = plain(dir).ok().filter(|dir| !dir.is_empty()) else { return String::new() };
    let mut git = Command::new("git");
    git.args(["-C", &dir, "rev-parse", "--abbrev-ref", "HEAD"]);
    said_by(git, Duration::from_secs(3)).map(|said| carried(py::strip(&said))).unwrap_or_default()
}

/// The branch of each, a few asked at a time.
fn branches(dirs: &[&str]) -> Vec<String> {
    let (next, found) = (AtomicUsize::new(0), dirs.iter().map(|_| OnceLock::new()).collect::<Vec<_>>());
    let work = || {
        while let Some(i) = Some(next.fetch_add(1, Ordering::Relaxed)).filter(|i| *i < dirs.len()) {
            let _ = found[i].set(branch_of(dirs[i]));
        }
    };
    std::thread::scope(|s| {
        for _ in 1..GITS.min(dirs.len()) {
            let _ = std::thread::Builder::new().spawn_scoped(s, work);
        }
        work(); // and with no thread to be had, all of it
    });
    found.into_iter().map(|b| b.into_inner().unwrap_or_default()).collect()
}

/// What a name or an address in /send means.
enum Recipient {
    Here(Value),
    Refused(Reply),
}

impl Bus {
    /// The answer to a request that comes when no more work is taken. A turn's end is told to go on without its mail, as by the loop guard:
    /// a refusal would cost the session a turn, and the mail that waits is pushed to it by the bus that is about to start.
    pub fn not_now(&self, r: &Request) -> Reply {
        if self.ending.load(Ordering::Relaxed) {
            refusal(ENDING)
        } else if r.method == "GET" && r.path == "/drain" {
            Reply::new(200, object([("messages", Value::Array(Vec::new())), ("paused", Value::Bool(true))]))
        } else {
            refusal(HANDING_OVER)
        }
    }

    pub fn get_route(&'static self, r: &Request, there: There) -> Answer {
        let (id, is_peek) = (r.query("id").unwrap_or_default(), r.query("peek").as_deref() == Some("1"));
        match r.path.as_str() {
            "/ping" => ok(object([("ok", Value::Bool(true))])),
            "/peers" => ok(self.peers()),
            "/agents" => self.agents(&r.query("me").unwrap_or_default()),
            "/sent" | "/inbox" | "/drain" if !is_safe_id(&id) => no(400, texts::BAD_ID),
            "/sent" | "/quarantine" if self.far_work() == Some(true) => Ok(self.leave()),
            "/sent" => ok(object([("sent", Value::Array(self.receipts(&id)?))])),
            "/inbox" => match if is_peek { self.unread(&id).map(|mail| (mail, Hand::empty(self, &id))) } else { self.claim_for(&id, there) } {
                Ok((messages, hand)) => claimed(hand, object([("messages", Value::Array(messages))])),
                Err(Stop::Unlisted(why)) => {
                    self.say_unlisted(&id, &why);
                    Ok(Reply::new(503, object([("error", string(&why)), ("unreadable", string(&why)), ("messages", Value::Array(Vec::new()))])))
                }
                Err(e) => Err(e),
            },
            "/drain" => {
                let got = self.drain(&id, there)?;
                let Value::Object(mut body) = object([("messages", Value::Array(got.messages)), ("paused", Value::Bool(got.paused))]) else { unreachable!() };
                let Some(why) = got.unreadable else { return claimed(got.hand, Value::Object(body)) };
                self.say_unlisted(&id, &why);
                body.extend([("unreadable".into(), string(&why)), ("error".into(), string(&why))]);
                Ok(Reply::new(503, Value::Object(body)))
            }
            "/quarantine" => ok(object([("held", Value::Array(Vec::new()))])),
            _ => no(404, texts::NOT_FOUND),
        }
    }

    /// The client may be long gone by the time it is served: a start that takes long lets them queue. One that has given up has said so to
    /// whoever asked, who asks again, or has put its mail back itself.
    pub fn post_route(&'static self, r: &Request, data: &Value, there: There) -> Answer {
        match r.path.as_str() {
            "/peer" => self.peer(data),
            "/peer-exchange" => Ok(self.leave()),
            "/send" => self.send(data, there),
            "/recall" | "/restore" if !there() => Err(Stop::Gone),
            "/recall" => self.recall(data),
            "/wake" => {
                let id = data.get("id").cloned().unwrap_or(Value::Null);
                if is_safe(&id)? {
                    self.wake_later(&id.str());
                }
                ok(object([("ok", Value::Bool(true))]))
            }
            "/heartbeat" => self.heartbeat(data),
            "/quarantine/act" => self.quarantine_act(data),
            "/restore" => self.restore_stranded(data),
            _ => no(404, texts::NOT_FOUND),
        }
    }

    /// The token, in the query or in the header.
    pub fn is_authorized(&self, r: &Request) -> bool {
        let is_ours = |t: &str| {
            let (a, b) = (t.as_bytes(), self.st.token.as_bytes());
            // every byte is looked at, so the time says nothing about how much was right
            a.len() == b.len() && a.iter().zip(b).fold(0, |n, (a, b)| n | (a ^ b)) == 0
        };
        r.query("token").is_some_and(|t| is_ours(&t)) || r.header("x-romp-token").is_some_and(is_ours)
    }

    /// The answer to what only the Python program does, which this bus becomes as soon as it has nothing in its hands.
    fn leave(&'static self) -> Reply {
        self.hand_over_soon("a request for another machine's mail, which is the Python program's");
        refusal(HANDING_OVER)
    }

    // ---- who there is

    fn agents(&self, me: &str) -> Answer {
        let (rows, listing) = self.local_checked(true)?;
        if let Some(why) = listing.unanswered() {
            return no(503, &fill(texts::CANNOT_LIST, &[&why])); // a kernel that is starting is no word that nobody lives
        }
        let mut out = self.with_far(rows);
        out.retain(|a| self.why_off(a.text("id")).is_empty());
        let found = branches(&out.iter().map(|a| a.text("dir")).collect::<Vec<_>>());
        for (a, branch) in out.iter_mut().zip(found) {
            if let Value::Object(row) = a {
                row.push(("branch".into(), Value::Str(branch)));
            }
        }
        ok(object([("agents", Value::Array(out)), ("me", string(me))]))
    }

    fn heartbeat(&self, data: &Value) -> Answer {
        let id = data.get("id").cloned().unwrap_or(Value::Null);
        let mut is_local = false;
        if is_safe(&id)? {
            let (rows, listing) = self.local_checked(true)?;
            is_local = listing.unanswered().is_none() && rows.iter().any(|a| a.get("id") == Some(&id));
            if !is_local {
                let name = given(data, "name").cloned().unwrap_or_else(|| string("?"));
                let (id, now) = (id.str(), self.clock.now());
                let mut mem = self.memory();
                let beats = &mut mem.heartbeats;
                match beats.iter_mut().find(|(sid, ..)| *sid == id) {
                    Some(beat) => (beat.1, beat.2) = (name, now),
                    None => beats.push((id, name, now)),
                }
            }
        }
        self.write_remote_sids();
        ok(object([("ok", Value::Bool(true)), ("local", Value::Bool(is_local))]))
    }

    /// What the kernel says of another machine's bus. One that is up is the Python program's to talk to; the others are only remembered.
    fn peer(&'static self, data: &Value) -> Answer {
        let host = given_text(data, "host");
        let host = py::strip(&host);
        let trust = given_text(data, "trust");
        let before = self.memory().peers.iter().find(|(h, _)| h == host).map(|(_, p)| p.clone());
        let port = |p: &Option<Peer>| p.as_ref().map_or(Value::Null, |p| p.port.clone());
        let now = self.clock.seconds();
        if given(data, "originOnly").is_some() {
            let trust = py::strip(&trust).to_string();
            if host.is_empty() || !["trusted", "directed", "isolated"].contains(&trust.as_str()) {
                return no(400, texts::PEER_NEEDS_TRUST);
            }
            let port = port(&before);
            self.know(host, Peer { is_origin_only: port == Value::Null, port, at: now, token: before.map(|p| p.token).unwrap_or_default(), trust });
            return ok(object([("ok", Value::Bool(true)), ("originOnly", Value::Bool(true))]));
        }
        let Some(port @ Value::Int(1..=65535)) = data.get("port") else { return no(400, texts::PEER_NEEDS_PORT) };
        if host.is_empty() {
            return no(400, texts::PEER_NEEDS_PORT);
        }
        match as_bool(data, "up") {
            Err(refused) => return Ok(refused),
            Ok(true) => return Ok(self.leave()),
            Ok(false) => {}
        }
        let first_of = |words: [String; 2], none: &str| words.into_iter().find(|w| !w.is_empty()).unwrap_or_else(|| none.into());
        let (kept_token, kept_trust) = before.map(|p| (p.token, p.trust)).unwrap_or_default();
        let token = first_of([given_text(data, "token"), kept_token], "");
        let trust = first_of([trust, kept_trust], "directed");
        self.know(host, Peer { port: port.clone(), at: now, token, trust, is_origin_only: false });
        ok(object([("ok", Value::Bool(true)), ("up", Value::Int(0))]))
    }

    pub fn know(&self, host: &str, peer: Peer) {
        let mut mem = self.memory();
        let peers = &mut mem.peers;
        match peers.iter_mut().find(|(h, _)| h == host) {
            Some(p) => p.1 = peer,
            None => peers.push((host.into(), peer)),
        }
    }

    fn peers(&self) -> Value {
        let row = |p: &Peer| {
            let mut row = vec![("port", p.port.clone()), ("up", Value::Bool(false)), ("at", Value::Int(p.at)), ("token", string(&p.token)), ("trust", string(&p.trust))];
            row.extend(p.is_origin_only.then_some(("originOnly", Value::Bool(true))));
            object(row)
        };
        let none = || Value::Array(Vec::new());
        let peers = self.memory().peers.iter().map(|(h, p)| (h.clone(), row(p))).collect();
        object([("peers", Value::Object(peers)), ("viaReach", none()), ("remoteHolds", none()), ("busId", string(&self.born.id)), ("epoch", Value::Int(self.born.at))])
    }

    /// Nothing is held here, or another program would be running.
    fn quarantine_act(&'static self, data: &Value) -> Answer {
        if self.far_work() == Some(true) {
            return Ok(self.leave());
        }
        let mut error = fill(texts::NOT_HELD, &[&given_text(data, "mid")]);
        if let Some(sid) = given(data, "sid").map(Look::str) {
            let (rows, listing) = self.local_checked(true)?;
            if listing.unanswered().is_none() && !rows.iter().any(|a| given_text(a, "id") == sid) {
                error = fill(texts::HOLDS_NOTHING_FOR, &[first(&sid, 8)]);
            }
        }
        Ok(Reply::new(400, object([("ok", Value::Bool(false)), ("error", string(&error))])))
    }

    // ---- /send

    fn send(&'static self, data: &Value, there: There) -> Answer {
        let field = |name, none: &str| data.get(name).cloned().unwrap_or_else(|| string(none));
        let (to, from, from_id, body) = (field("to", ""), field("from", "unknown"), field("from_id", ""), field("body", ""));
        if !from_id.truthy() {
            return no(400, texts::NO_SENDER);
        }
        let kind = py::strip(&field("kind", "").str()).to_lowercase();
        let kind = ["delegate", "coordinate", "question"].into_iter().find(|k| *k == kind).unwrap_or("");
        let (tracked, relayed) = match (as_bool(data, "tracked"), as_bool(data, "relayed")) {
            (Err(refused), _) | (_, Err(refused)) => return Ok(refused),
            (Ok(tracked), Ok(relayed)) => (tracked && kind == "delegate", relayed && kind == "question"),
        };
        let marker = if relayed { marker_value(&given_text(data, "relayMarker")) } else { String::new() };
        if !marker.is_empty()
            && let Some(row) = self.sent_with(&from_id, &marker)?
        {
            let id = row.get("id").cloned().unwrap_or(Value::Null);
            let (yes, before) = (Value::Bool(true), given_text(&row, "to_id"));
            return ok(match before.strip_prefix("peer:") {
                Some(host) => {
                    let note = fill(texts::ALREADY_RELAYED, &[host]);
                    object([("ok", yes.clone()), ("id", id), ("duplicate", yes), ("host", string(host)), ("note", string(&note))])
                }
                None => object([("ok", yes.clone()), ("to", to), ("id", id), ("duplicate", yes)]),
            });
        }
        let Value::Str(from_id) = &from_id else {
            self.why_off("-"); // the flags are read, and a fault in them is said, before the id is looked at
            return raised("a sender's id that is no text");
        };
        match self.why_off(from_id) {
            "" => {}
            "thread" => return no(403, texts::THREAD_MAIL_OFF_SENDER),
            "unreadable" => return no(403, texts::UNREADABLE_REG_SENDER),
            _ => return no(403, texts::ISOLATION_SENDER),
        }
        let Value::Str(name) = &to else { return raised("a recipient that is no text") };
        let agent = match self.resolve(name, from_id)? {
            Recipient::Here(agent) => agent,
            Recipient::Refused(refused) => return Ok(refused),
        };
        let id = agent.text("id").to_string();
        let sending = Sending { to: &id, from, from_id, body, kind, from_host: "", park: false, tracked, relayed, marker: &marker };
        if !there() {
            return Err(Stop::Gone);
        }
        match self.deliver(&sending) {
            Ok(_) => {}
            Err(Stop::Refused(why)) => return Ok(refusal(&why)),
            Err(e) => return Err(e),
        }
        self.push_later(&id, &agent);
        ok(object([("ok", Value::Bool(true)), ("to", to)]))
    }

    /// The row of a relayed question that was already sent under this marker, unless it never left.
    fn sent_with(&self, from_id: &Value, marker: &str) -> Result<Option<Value>, Stop> {
        let mut rows = Vec::new();
        let read = self.log_lines(|line| {
            let Ok(row) = loads(line) else { return Ok(()) };
            let is_it = || row.get("from_id") == Some(from_id) && given(&row, "relayed").is_some() && given_text(&row, "relayMarker") == marker;
            let counts = match row.text("ev") {
                "bounced" => given(&row, "notParked").is_some(),
                "sent" => is_it(),
                _ => !matches!(row, Value::Object(_)),
            };
            rows.extend(counts.then_some(row));
            Ok(())
        });
        if read.is_err() {
            return Ok(None);
        }
        let mut unsent = Vec::new();
        for row in rows.into_iter().rev() {
            let id = given_text(&row, "id");
            match row.text("ev") {
                "bounced" => unsent.push(id),
                "sent" if !unsent.contains(&id) => return Ok(Some(row)),
                "sent" => {}
                _ => return raised("a row of the message log that is no object"),
            }
        }
        Ok(None)
    }

    /// The one live session an address means, or why it means none, or more than one. Mail is never guessed at.
    fn resolve(&self, to: &str, from_id: &str) -> Result<Recipient, Stop> {
        let refused = |status, text: String| Ok(Recipient::Refused(Reply::error(status, &text)));
        let (host, bare) = to.split_once(':').unwrap_or(("", to));
        let here = self.host();
        let by_id = is_uuid(bare);
        let pool = self.with_far(self.local()?);
        let is_elsewhere = !host.is_empty() && host != here;
        let mut meant: Vec<&Value> = pool.iter().filter(|a| !is_elsewhere && asks::is(a, if by_id { "id" } else { "name" }, bare)).collect();
        if meant.is_empty() && !by_id && host.is_empty() && is_id_form(bare) {
            meant = pool.iter().filter(|a| bare_id(a).starts_with(bare)).collect();
        }
        if meant.iter().any(|a| asks::is(a, "id", from_id)) {
            return refused(409, fill(texts::TO_YOURSELF, &[bare]));
        }
        let open: Vec<&Value> = meant.iter().copied().filter(|a| self.why_off(a.text("id")).is_empty()).collect();
        match open[..] {
            [] => {}
            [one] => return Ok(Recipient::Here(one.clone())),
            _ => {
                let mut labels: Vec<String> = open.iter().map(|a| format!("{here}:{} [{}]", asks::name_of(a), first(a.text("id"), 8))).collect();
                labels.sort();
                return refused(409, fill(texts::AMBIGUOUS, &[bare, &open.len().to_string(), &labels.join(", "), texts::HINT_TWO_HERE]));
            }
        }
        if !meant.is_empty() {
            let whys: Vec<&str> = meant.iter().map(|a| self.why_off(a.text("id"))).collect();
            let text = match () {
                _ if whys.contains(&"unreadable") => texts::TO_UNREADABLE,
                _ if whys.contains(&"thread") => texts::TO_THREAD,
                _ => texts::TO_ISOLATED,
            };
            return refused(403, fill(text, &[to]));
        }
        if is_elsewhere {
            return refused(404, fill(texts::NO_SESSION, &[to]));
        }
        // nobody: but a kernel that cannot say, or that has not listed a session yet, is no reason to call one dead
        let listing = self.listing(true);
        if let Some(why) = listing.unanswered()
            && pool.iter().all(|a| given(a, "remote").is_some())
        {
            return refused(503, fill(texts::CANNOT_TELL, &[bare, &why, bare]));
        }
        let rows = if let Listing::Rows(rows) = listing { rows } else { Vec::new() };
        let rows = rows.iter().filter(|r| matches!(r, Value::Object(_)));
        let known: Vec<String> = rows.flat_map(|r| [given_text(r, "id"), given_text(r, "name")]).collect();
        let one_starts_so = || {
            let mut hits: Vec<&String> = known.iter().filter(|k| k.starts_with(bare)).collect();
            hits.sort();
            hits.dedup();
            !by_id && is_id_form(bare) && hits.len() == 1
        };
        if known.iter().any(|k| k == bare) || self.is_durable(bare, by_id)? || one_starts_so() {
            return refused(503, fill(texts::LOOKS_LIVE, &[bare, bare]));
        }
        refused(404, fill(texts::NO_SESSION, &[to]))
    }

    /// Whether the kernel's own files have a session of that id or name that has not ended.
    fn is_durable(&self, bare: &str, by_id: bool) -> Result<bool, Stop> {
        let (root, sdk) = (&self.st.root, self.st.root.join("sdk"));
        let mut sids = Vec::new();
        if by_id {
            sids.push(bare.to_string());
        } else if is_id_form(bare) {
            sids = names(&sdk).unwrap_or_default().iter().filter_map(|n| n.strip_suffix(".json")).filter(|n| n.starts_with(bare)).map(String::from).collect();
            if sids.len() != 1 {
                sids.clear();
            }
        }
        if !by_id && sids.is_empty() {
            let dir = root.join("names");
            for sid in names(&dir).unwrap_or_default() {
                match kept_name(root, &sid) {
                    Ok(name) if name == bare => sids.push(sid),
                    Err(f) if f.kind == "UnicodeDecodeError" => return raised(&f.text),
                    _ => {}
                }
            }
        }
        Ok(sids.iter().any(|sid| crate::json::read(&sdk.join(format!("{sid}.json"))).is_ok_and(|r| given(&r, "alive").is_some())))
    }

    // ---- /recall, /restore, /sent

    fn recall(&'static self, data: &Value) -> Answer {
        let from_id = data.get("from_id").filter(|v| v.truthy());
        let Some(from_id) = from_id else { return no(400, texts::NO_FROM_ID) };
        if self.far_work() == Some(true) {
            return Ok(self.leave());
        }
        let mid = given(data, "id");
        let mut listed = None;
        let mut rows = || -> Result<Vec<Value>, Stop> {
            if listed.is_none() {
                listed = Some(self.local()?);
            }
            Ok(listed.clone().unwrap_or_default())
        };
        let boxes = match given(data, "to") {
            None => self.boxes()?,
            Some(Value::Str(to)) => {
                let (host, bare) = to.split_once(':').unwrap_or(("", to));
                self.box_for(host, bare, &mut rows)?
            }
            Some(to) => {
                // a list gets as far as being looked for among the sessions
                if matches!(to, Value::Array(_) | Value::Object(_)) && !holds(to, ":") {
                    rows()?;
                }
                return raised("a recipient that is no text");
            }
        };
        let mut removed = Vec::new();
        for sid in boxes {
            let new = self.mailroot().join(&sid).join("new");
            if !is_dir(&new)? {
                continue;
            }
            for id in names(&new).map_err(|e| Stop::Fault(super::boxes::why(&e, &new)))? {
                let path = new.join(&id);
                if !is_file(&path)? || mid.is_some_and(|m| *m != string(&id)) {
                    continue;
                }
                let Ok(mail) = Mail::read(&path) else { continue };
                if string(mail.get("from-id").unwrap_or("")) != *from_id {
                    continue;
                }
                let gone = self.mailroot().join(&sid).join("tmp").join(id.clone() + texts::RECALLED);
                let taken = mkdir(gone.parent().unwrap_or(&new)).is_ok_and(|()| {
                    // no reader claims meanwhile: macOS lets an unlink and a rename of one file both succeed, and then the recipient has
                    // what its sender is told is gone
                    let _held = self.lock();
                    fs::rename(&path, &gone).is_ok()
                });
                if !taken {
                    continue;
                }
                let to = self.name_for(&sid, Some(&rows()?))?;
                removed.push(object([("to", string(&to)), ("id", string(&id)), ("body", string(&Bus::gist(&mail.body, 120)))]));
                if self.row("recall", [("id", string(&id)), ("box", string("new"))]) {
                    let _ = fs::remove_file(&gone); // stopped before this, the next start writes the row (sweep_unfinished_writes)
                }
            }
            self.mark(&sid);
        }
        ok(object([("ok", Value::Bool(true)), ("removed", Value::Array(removed)), ("kept", Value::Array(Vec::new()))]))
    }

    /// The mailbox an address in /recall means: a live session's, a box by its id or its start, or the one box of an ended session's name.
    fn box_for(&self, host: &str, bare: &str, rows: &mut impl FnMut() -> Result<Vec<Value>, Stop>) -> Result<Vec<String>, Stop> {
        if !host.is_empty() && host != self.host() {
            return Ok(Vec::new());
        }
        let live = rows()?;
        if let Some(sid) = self.recipient_for(bare, &live)?.filter(|s| !s.is_empty()) {
            return Ok(vec![sid]);
        }
        if is_id_form(bare) {
            let agents = self.with_far(live.clone()).iter().map(|a| given_text(a, "id")).collect::<Vec<_>>();
            for ids in [agents, self.boxes()?] {
                let mut hits: Vec<String> = ids.into_iter().filter(|i| i.starts_with(bare)).collect();
                hits.sort();
                hits.dedup();
                match hits.len() {
                    0 => {}
                    1 => return Ok(hits),
                    _ => break,
                }
            }
        }
        let mut hits = Vec::new();
        for sid in self.boxes()? {
            if self.name_for(&sid, Some(&live))? == bare {
                hits.push(sid);
            }
        }
        hits.truncate(if hits.len() == 1 { 1 } else { 0 });
        Ok(hits)
    }

    /// Banners the kernel took and lost with a connection, or with the end of their session: the messages go back to new/, their files as
    /// if written now (a session that has ended has the whole grace from here to come back for them), and the session is woken for them. 503 when one can
    /// be neither put back nor noted: the kernel then keeps its copy of the whole banner and feeds it again itself, so what this same call
    /// did put back can come twice, and nothing is lost.
    fn restore_stranded(&'static self, data: &Value) -> Answer {
        let sid = given_text(data, "id");
        let mids = data.list("mids");
        if !is_safe_id(&sid) || mids.is_empty() || !mids.iter().all(|m| matches!(m, Value::Str(s) if !s.is_empty())) {
            return Ok(Reply::new(400, object([("ok", Value::Bool(false)), ("error", string(texts::RESTORE_NEEDS))])));
        }
        let (mut restored, mut missing, mut unknown, mut unnamed) = (Vec::new(), Vec::new(), Vec::new(), Vec::new());
        for mid in mids.iter().map(Look::str) {
            self.freshen(&sid, &mid);
            match self.restore(None, &sid, &mid) {
                Restored::Back => restored.push(mid),
                Restored::Missing => missing.push(mid),
                Restored::Unknown if self.hold_claim(&self.lock(), &sid, &mid) => unknown.push(mid),
                Restored::Unknown => unnamed.push(mid),
            }
        }
        if !restored.is_empty() {
            self.doubt_forget(&self.lock(), &sid, &restored);
            say(&fill(texts::RESTORED_STRANDED, &[&sid, &restored.len().to_string(), &restored.join(", ")]));
            self.wake_later(&sid);
        }
        if !unknown.is_empty() {
            say(&fill(texts::RESTORE_HELD, &[&sid, &unknown.len().to_string(), &unknown.join(", ")]));
        }
        let list = |mids: Vec<String>| Value::Array(mids.into_iter().map(Value::Str).collect());
        if !unnamed.is_empty() {
            let error = fill(texts::RESTORE_UNNAMED, &[&unnamed.len().to_string()]);
            unknown.append(&mut unnamed);
            return Ok(Reply::new(503, object([("ok", Value::Bool(false)), ("error", string(&error)), ("restored", list(restored)), ("missing", list(missing)),
                                              ("unknown", list(unknown))])));
        }
        ok(object([("ok", Value::Bool(true)), ("restored", list(restored)), ("missing", list(missing)), ("unknown", list(unknown))]))
    }

    /// What became of each message a session sent.
    fn receipts(&self, from_id: &str) -> Result<Vec<Value>, Stop> {
        #[derive(Default)]
        struct Fate {
            sent: Option<(usize, Value)>,
            exec: Option<Value>,
            recalled: Option<Value>,
            relayed: Option<Value>,
            bounced: Option<(Value, String)>,
        }
        let mut fates: std::collections::HashMap<String, Fate> = Default::default();
        let mut count = 0;
        self.log_lines(|line| {
            let Ok(row) = loads(line) else { return Ok(()) };
            if !matches!(row, Value::Object(_)) {
                return raised("a row of the message log that is no object");
            }
            let ev = row.text("ev");
            if !matches!(ev, "exec" | "unexec" | "recall" | "relayed" | "bounced") && !(ev == "sent" && row.get("from_id") == Some(&string(from_id))) {
                return Ok(());
            }
            let Some(id) = row.get("id") else { return raised("a row of the message log without an id") };
            let fate = fates.entry(if let Value::Str(id) = id { id.clone() } else { dumps(id) }).or_default();
            let t = || row.get("t").cloned().ok_or(Stop::Fault("a row of the message log without a time".into()));
            match ev {
                "sent" => {
                    let at = fate.sent.as_ref().map_or(count, |(at, _)| *at);
                    count += 1;
                    let kept = ["id", "t", "to_id", "toName", "relayed"].iter().filter_map(|n| Some((n.to_string(), row.get(n)?.clone())));
                    fate.sent = Some((at, Value::Object(kept.collect())));
                }
                "exec" => fate.exec = Some(t()?),
                "unexec" => fate.exec = None,
                "recall" => fate.recalled = Some(t()?),
                "relayed" => fate.relayed = Some(t()?),
                _ => fate.bounced = Some((t()?, given_text(&row, "why"))),
            }
            Ok(())
        })?;
        let mut mine: Vec<(usize, Value, Fate)> = fates.into_values().filter_map(|mut f| f.sent.take().map(|(at, row)| (at, row, f))).collect();
        mine.sort_by_key(|(at, ..)| *at);
        let mut listed: Option<Vec<Value>> = None;
        let mut out = Vec::new();
        for (_, sent, fate) in mine {
            if !matches!(sent.get("to_id"), None | Some(Value::Str(_))) {
                return raised("a row of the message log to nobody");
            }
            let to = match given(&sent, "toName") {
                Some(name) => name.clone(),
                None => {
                    if listed.is_none() {
                        listed = Some(self.local()?);
                    }
                    string(&self.name_for(&given_text(&sent, "to_id"), listed.as_deref())?)
                }
            };
            let Some(t) = sent.get("t") else { return raised("a row of the message log without a time") };
            let or_null = |v: Option<Value>| v.unwrap_or(Value::Null);
            let (bounced, why) = fate.bounced.map_or((Value::Null, String::new()), |(t, why)| (t, why));
            let mut row = vec![("to", to), ("id", or_null(sent.get("id").cloned())), ("sent", t.clone()), ("exec", or_null(fate.exec)),
                               ("recalled", or_null(fate.recalled)), ("relayed", or_null(fate.relayed)), ("bounced", bounced.clone()), ("parked", Value::Null)];
            row.extend(given(&sent, "relayed").map(|_| ("onBehalf", Value::Bool(true))));
            row.extend(bounced.truthy().then(|| ("bouncedWhy", string(&why))));
            let when = match t {
                Value::Int(n) => *n as f64,
                Value::Float(f) => *f,
                _ => return raised("a row of the message log with an odd time"),
            };
            out.push((when, object(row)));
        }
        out.sort_by(|a, b| a.0.total_cmp(&b.0));
        Ok(out.into_iter().map(|(_, row)| row).collect())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_id_and_the_start_of_one() {
        assert!(is_uuid("0a1b2c3d-0000-4000-8000-0123456789aB") && !is_uuid("0a1b2c3d-0000-4000-8000-0123456789ag") && !is_uuid("0a1b2c3d"));
        assert!(is_id_form("0a1b2c3d") && is_id_form("abcdef0-") && !is_id_form("0a1b2c3") && !is_id_form("-a1b2c3d") && !is_id_form(&"a".repeat(37)));
    }

    #[test]
    fn an_id_of_another_type_ends_the_request_where_python_does() {
        assert!(!is_safe(&Value::Null).unwrap() && !is_safe(&string("../x")).unwrap() && is_safe(&string("a")).unwrap());
        assert!(!is_safe(&loads("[\"/\"]").unwrap()).unwrap() && !is_safe(&loads("[]").unwrap()).unwrap());
        assert!(is_safe(&Value::Int(5)).is_err() && is_safe(&loads("[\"a\"]").unwrap()).is_err() && is_safe(&loads("{\"a\": 1}").unwrap()).is_err());
    }
}

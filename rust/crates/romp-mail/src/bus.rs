//! `serve`: the bus, the one long-lived process of the mail service. It holds the port, takes mail in, hands it out, and keeps asking for
//! what has not arrived. postal/postal_service.py has the design; everything the two programs know is in files, and each can start over
//! what the other left at any moment, a kill included.
//!
//! The half that talks to other machines' buses is not here. Where it is needed, at the start or by a request, this process becomes the
//! Python program, as it does when STATE/rust-mail no longer names the bus or postal_service.py is no longer the file this program was made
//! from. A new build of this program that was made from the file that is there takes its place in the same way: between two pieces of work,
//! with the port let go by the exec itself (`Bus::hand_over`).
//!
//! ```text
//! clock    the time, the waits, the naps of the loops, or a test's
//! gate     what is in hand, so that the bus stops between two pieces of work
//! wire     a request read and an answer written as Python's http.server does
//! asks     what is asked of the kernel
//! boxes    the mailboxes: every change to a file
//! hands    who has a message in hand, and the record of it
//! push     mail handed to a session
//! routes   what the bus is asked
//! watch    the half-minute pass
//! start    the sweep of what a stop left
//! ```
mod asks;
mod boxes;
mod clock;
mod gate;
mod hands;
mod push;
mod routes;
mod start;
mod watch;
mod wire;

use crate::handoff::{self, Next, Programs};
use crate::ident::Doors;
use crate::json::{Look, Value, given, given_text};
use crate::kernel::Kernel;
use crate::log::{err, say};
use crate::mbox::is_safe_id;
use crate::py::{self, fill, repr};
use crate::state::{self, Part, State};
use crate::{Odd, sys, texts};
use clock::{Clock, Loop};
use gate::Gate;
use hands::{Hand, Hands};
use std::collections::{HashMap, HashSet};
use std::ffi::OsString;
use std::fs;
use std::io::Write;
use std::net::{Ipv4Addr, TcpListener, TcpStream};
use std::os::unix::fs::OpenOptionsExt;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Mutex, MutexGuard};
use std::time::Duration;
use watch::Watch;

/// What ends a piece of work before its end.
#[derive(Debug, PartialEq)]
pub enum Stop {
    /// Nothing was delivered and nothing recorded: the sender may try again.
    Refused(String),
    /// An inbox cannot be listed, or nothing in it claimed; its mail waits.
    Unlisted(String),
    /// What Python raises here, by its text. A request ends without an answer, a pass of a loop until the next.
    Fault(String),
    /// Whoever asked has gone, and nothing was done for him.
    Gone,
}

/// Whether whoever asked still waits for the answer. Asked before each step that only an answer makes good.
pub type There<'a> = &'a dyn Fn() -> bool;

impl Stop {
    pub fn text(&self) -> &str {
        match self {
            Stop::Refused(s) | Stop::Unlisted(s) | Stop::Fault(s) => s,
            Stop::Gone => "the client has gone",
        }
    }

    /// The error without its paths, for say_fault: a path names a new file at every try, and the same fault must read the same.
    pub fn bare(&self) -> &str {
        let text = self.text();
        let end = [": '", ": \""].iter().filter_map(|s| text.find(s)).min().filter(|_| text.starts_with("[Errno "));
        &text[..end.unwrap_or(text.len())]
    }

    /// `type(e).__name__`, for an error of the system's by the number its text begins with.
    pub fn kind(&self) -> &'static str {
        let number = self.text().strip_prefix("[Errno ").and_then(|t| t.split_once(']')).and_then(|(n, _)| n.parse().ok());
        number.map_or("Exception", |n| boxes::kind(&std::io::Error::from_raw_os_error(n)))
    }
}

/// The environment's numbers; State::read has checked them.
struct Settings {
    poll: u64,
    idle_grace: u64,
    heartbeat_ttl: u64,
    retry: u64,
    orphan_grace: u64,
    stuck_grace: u64,
    wake_timeout: u64,
}

impl Settings {
    fn read() -> Settings {
        let of = |name: &str, none| std::env::var(name).ok().and_then(|v| v.parse().ok()).unwrap_or(none);
        Settings {
            poll: of("ROMP_POSTAL_POLL", 30),
            idle_grace: of("ROMP_POSTAL_IDLE_GRACE", 2),
            heartbeat_ttl: of("ROMP_POSTAL_HEARTBEAT_TTL", 90),
            retry: of("ROMP_POSTAL_RETRY", 5),
            orphan_grace: of("ROMP_POSTAL_ORPHAN_GRACE", 900),
            stuck_grace: of("ROMP_POSTAL_STUCK_GRACE", 600),
            wake_timeout: of("ROMP_POSTAL_WAKE_TIMEOUT", 45),
        }
    }
}

/// What the kernel said of another machine.
#[derive(Clone)]
pub struct Peer {
    port: Value,
    at: i64,
    token: String,
    trust: String,
    is_origin_only: bool,
}

/// Python's one lock (the other two there guard the cross-host half): held for the whole of a claim, from its record to its last row, for
/// each change of a record, and for a recall's rename. Nobody asks the kernel anything under it.
#[derive(Default)]
pub struct Drains {
    /// A session's drains in a row, and when the last was.
    streaks: HashMap<String, (usize, f64)>,
    /// The sessions whose mail in doubt is being asked about.
    asking: HashSet<String>,
}

/// What this process alone knows, and what it has already said. Locked for a moment at a time, never across a call.
#[derive(Default)]
struct Memory {
    /// The sessions other machines told of: id, name, when.
    heartbeats: Vec<(String, Value, f64)>,
    peers: Vec<(String, Peer)>,
    /// Whether the last listing that answered had a session in it.
    had_sessions: Option<bool>,
    /// The ids of each session's last post that did not land.
    unlanded: HashMap<String, HashSet<String>>,
    /// The mail this process is handing over.
    hands: Hands,
    /// The sessions about whose mail the kernel has refused every question with a status, and since when by the steady clock.
    refusing: HashMap<String, f64>,
    /// The sessions with mail in doubt that no answered listing has had, and since which sweep, by the same clock. A session that is only
    /// missed for a moment keeps its mail, however old its record is.
    missed: HashMap<String, f64>,
    /// The parts of a bounce that are done while a later one fails, "note" or "row", so that no sweep does them again.
    given_up: HashSet<(&'static str, String)>,
    push_off: Option<bool>,
    push_unread: bool,
    refused: HashSet<String>,
    unreadable: HashSet<(PathBuf, Option<i32>)>,
    unlisted: HashSet<String>,
    doubt_unread: HashSet<String>,
    doubt_unwritten: bool,
    /// A session's record as it should be, while its file cannot be made to say it.
    doubt_unsaved: HashMap<String, Vec<String>>,
    /// What is wrong at a place that is passed every few seconds, as it was said there last.
    faults: HashMap<String, String>,
    oversize_named: HashSet<String>,
    dashboard_missed: bool,
    no_links: bool,
    log_fails: bool,
    own_name: Option<String>,
    odd_names: HashSet<String>,
    /// Why this bus was to hand over and what came of it, when it is still here.
    stayed: Option<(String, String)>,
}

struct Born {
    id: String,
    at: i64,
}

pub struct Bus {
    st: State,
    postal: PathBuf,
    set: Settings,
    clock: Clock,
    kernel: Kernel,
    doors: Mutex<Doors>,
    gate: Gate,
    drains: Mutex<Drains>,
    memory: Mutex<Memory>,
    born: Born,
    /// A hand-over is under way.
    leaving: AtomicBool,
    /// Nobody is left, and this process ends.
    ending: AtomicBool,
}

/// `serve`, or `<checkout>/bin/romp-postal-service serve`, by whose last two words the kernel knows a bus among the processes.
pub fn is_asked(args: &[OsString]) -> bool {
    let is_service = |a: &OsString| a.to_str().is_some_and(|a| a.ends_with("/bin/romp-postal-service"));
    matches!(args, [verb] if verb == "serve") || matches!(args, [service, verb] if verb == "serve" && is_service(service))
}

/// Run the bus: its exit code. Whatever this program leaves to Python before it has the port, it becomes Python for.
pub fn run(args: &[OsString]) -> i32 {
    start(args).unwrap_or_else(|Odd(odd)| {
        if test_program().is_none() {
            say(&format!("the Rust bus leaves this start to postal_service.py: {odd}"));
        }
        err(&format!("romp-mail: {}\n", become_python()));
        1
    })
}

/// Python's stand-in under a test that drives this bus, and compares the two programs' logs too.
fn test_program() -> Option<String> {
    clock::test_program(&state::root().ok()?)
}

/// Returns only when it cannot: why.
fn become_python() -> String {
    match test_program().map_or_else(handoff::program, |program| Ok(Command::new(program))) {
        Ok(mut program) => {
            program.arg("serve");
            sys::exec(program)
        }
        Err(why) => why,
    }
}

/// Become `me`, this program or a new build of it, as a bus: under the name a bus has among the processes. Returns only when it cannot: why.
fn become_rust(me: &Path) -> String {
    let Some(service) = handoff::service() else { return "cannot tell which checkout this is".into() };
    let mut program = Command::new(me);
    program.arg(service).arg("serve");
    sys::exec(program)
}

/// Python's word for it is BUS_UP: server.log tells which program serves.
const RUST_BUS_UP: &str = "rust bus listening on %s (pid %d)";

fn start(args: &[OsString]) -> Result<i32, Odd> {
    let root = state::enter(Part::Bus)?;
    let me = std::env::current_exe().map_err(|_| Odd("a program that does not know its own file"))?;
    if args.len() == 1 {
        become_rust(&me); // if not, then under this name
    }
    let watch = Watch::new(Programs::here()?);
    let st = State::read()?;
    if let Some(why) = state::bind_refusal(&root, st.port) {
        err(&format!("{}{why}\n", texts::SERVICE));
        return Ok(2);
    }
    if !state::var("ROMP_SERVE_TOKEN").is_some_and(|t| !py::strip(&t).is_empty()) {
        // the lock Python reads the token under: not needed to read a file that is only replaced whole, but part of what a start leaves
        let _ = fs::OpenOptions::new().write(true).create(true).truncate(false).mode(0o600).open(root.join("serve-token.lock"));
    }
    let clock = Clock::open(&st).map_err(|_| Odd("a test that does not answer"))?;
    let bus: &'static Bus = Box::leak(Box::new(Bus::new(st, clock)));
    boxes::mkdir(&bus.mailroot()).map_err(|_| Odd("no place for the mail"))?;
    let known = bus.far_hosts()?;
    // The port comes first, and only its holder touches a file. Python sweeps and then binds: a second bus started beside a live one takes
    // away the temporary file the first is about to publish, and that send is refused.
    let listener = match TcpListener::bind((Ipv4Addr::LOCALHOST, bus.st.port)) {
        Ok(listener) => listener,
        Err(e) => {
            say(&fill(texts::ALREADY_RUNNING, &[&bus.st.port.to_string(), &py::errno(&e)]));
            return Ok(0);
        }
    };
    bus.reconcile_markers();
    if let Err(e) = bus.sweep_unfinished_writes() {
        say(&format!("the sweep at start ended early: {}", e.text()));
    }
    if let Err(e) = bus.undo_cut_claims() {
        say(&fill(texts::NOT_SORTED, &[e.kind(), e.text()]));
    }
    for (host, trust) in known {
        bus.know(&host, Peer { port: Value::Null, at: bus.clock.seconds(), token: String::new(), trust, is_origin_only: true });
    }
    bus.write_pid();
    bus.write_port_record();
    say(&fill(if test_program().is_some() { texts::BUS_UP } else { RUST_BUS_UP }, &[&bus.st.base(), &std::process::id().to_string()]));
    std::thread::spawn(move || bus.monitor(watch));
    std::thread::spawn(move || bus.retry());
    bus.clock.up(&bus.gate);
    for stream in listener.incoming() {
        let Ok(stream) = stream else {
            std::thread::sleep(Duration::from_millis(20)); // no descriptors left, say: not a loop at full speed
            continue;
        };
        let open = bus.gate.connection();
        let _ = std::thread::Builder::new().spawn(move || {
            let _open = open;
            bus.converse(stream);
        });
    }
    Ok(0)
}

impl Bus {
    fn new(st: State, clock: Clock) -> Bus {
        let id = sys::hex(&sys::random::<16>().unwrap_or_default());
        Bus {
            postal: st.postal(),
            set: Settings::read(),
            kernel: Kernel::new(&st),
            doors: Mutex::new(Doors::new(&st.root)),
            gate: Gate::default(),
            drains: Mutex::default(),
            memory: Mutex::default(),
            born: Born { id, at: clock.seconds() },
            leaving: AtomicBool::new(false),
            ending: AtomicBool::new(false),
            clock,
            st,
        }
    }

    fn lock(&self) -> MutexGuard<'_, Drains> {
        self.drains.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn memory(&self) -> MutexGuard<'_, Memory> {
        self.memory.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// Why a session's mail is off, "" when it is on.
    fn why_off(&self, sid: &str) -> &'static str {
        self.doors.lock().unwrap_or_else(|e| e.into_inner()).why_off(sid)
    }

    /// Work in a thread of its own, for a caller that has work under way.
    fn later(&'static self, work: impl FnOnce(&'static Bus) + Send + 'static) {
        let pass = self.gate.also();
        let _ = std::thread::Builder::new().spawn(move || {
            let _pass = pass;
            work(self);
        });
    }

    /// The hosts the kernel knows and has no tunnel to, with the trust each has. A tunnel to another machine's bus, or a record waiting
    /// for one, is the Python program's work, and then this is not the program to run.
    fn far_hosts(&self) -> Result<Vec<(String, String)>, Odd> {
        match self.far_work() {
            Some(false) => {}
            Some(true) => return Err(Odd("mail from or for another machine")),
            None => return Err(Odd("a store of other machines' mail that cannot be read")),
        }
        let Some(said) = state::peers_on().then(|| self.tunnels()).flatten() else { return Ok(Vec::new()) };
        let tunnels = said.list("tunnels");
        if tunnels.iter().any(|t| given(t, "host").is_some() && matches!(t.get("busPort"), Some(Value::Int(p)) if *p != 0)) {
            return Err(Odd("a tunnel to another machine's bus"));
        }
        let trust = |k: &Value| given(k, "trust").map_or_else(|| "directed".into(), Look::str);
        let known = said.list("known").iter().filter(|k| given(k, "host").is_some() && !tunnels.iter().any(|t| t.get("host") == k.get("host")));
        let hosts = known.map(|k| (py::strip(&given_text(k, "host")).to_string(), py::strip(&trust(k)).to_string()));
        Ok(hosts.filter(|(h, t)| !h.is_empty() && ["trusted", "directed", "isolated"].contains(&t.as_str())).collect())
    }

    /// One connection: one request, one answer.
    fn converse(&'static self, stream: TcpStream) {
        let from = stream.peer_addr().map_or(0, |a| a.port());
        let mut wire = wire::Wire::new(stream, &self.clock);
        let Ok(Some(request)) = wire.read() else { return };
        let is_get = request.method == "GET";
        // whoever asks this holds no token, and a bus that is about to go is still one that answers
        let is_ping = is_get && request.path == "/ping";
        let mut data = Ok(Value::Null);
        if !is_ping && !self.is_authorized(&request) {
            data = Err(wire::Reply::error(403, texts::TOKEN_REQUIRED));
        } else if !is_get {
            data = wire.body(&request);
        }
        // in hand from here until the answer is out: what this may consume is lost if the process ends in between
        let work = self.gate.enter();
        let there = || wire.is_there();
        let reply = match &data {
            Err(refused) => {
                let _ = wire.answer(refused);
                return;
            }
            Ok(_) if is_ping => self.get_route(&request, &there),
            Ok(_) if work.is_none() => Ok(self.not_now(&request)),
            Ok(_) if is_get => self.get_route(&request, &there),
            Ok(data) => self.post_route(&request, data, &there),
        };
        match reply {
            Ok(mut reply) => match reply.claimed.take() {
                Some(hand) => self.hand_out(&mut wire, hand, &reply),
                None => drop(wire.answer(&reply)), // nothing hangs on it
            },
            Err(Stop::Gone) => {
                say(&format!("{}: the client had gone before it was answered; nothing was done for it, and unread mail stays unread", request.path));
                let _ = wire.answer(&routes::gone()); // for one that has closed only its sending half
            }
            Err(stop) => {
                let bar = "-".repeat(40);
                err(&format!("{bar}\nException occurred during processing of request from ('127.0.0.1', {from})\n{}\n{bar}\n", stop.text()));
            }
        }
        self.tell_aside();
    }

    /// Answer with mail that is claimed. No client uses a part of an answer: what was not read to its end goes back unread, all of it. Only
    /// then, or when it was read, is it settled.
    fn hand_out(&self, wire: &mut wire::Wire, hand: Hand, reply: &wire::Reply) {
        if wire.is_there() {
            if wire.answer(reply).is_ok() && wire.was_read(wire::CLIENT_WAIT) {
                return hand.settle_but(&[]);
            }
        } else {
            let _ = wire.answer(&routes::gone());
        }
        let (sid, mail) = (hand.sid.clone(), reply.body.list("messages"));
        hand.give_back(mail);
        say(&format!("the client of {sid} went before it had its mail: {} message(s) are unread again", mail.len()));
    }

    fn retry(&'static self) {
        loop {
            self.clock.nap(Loop::Retry, self.set.retry);
            let Some(_work) = self.gate.enter() else { continue };
            let wrong = match catch_unwind(AssertUnwindSafe(|| self.retry_pending())) {
                Ok(done) => done.err().map(|e| fill(texts::RETRY_FAILED, &[e.kind(), e.text()])),
                Err(_) => Some(fill(texts::RETRY_FAILED, &["panic", "see above"])),
            };
            self.say_fault("retry pass", wrong);
        }
    }

    fn monitor(&'static self, mut watch: Watch) {
        let mut idle = 0;
        loop {
            self.clock.nap(Loop::Monitor, self.set.poll);
            match self.reason_to_go(&mut watch) {
                Some((next, why)) => self.hand_over(&next, &why),
                None => self.memory().stayed = None,
            }
            let Some(work) = self.gate.enter() else { continue };
            let stop;
            (idle, stop) = catch_unwind(AssertUnwindSafe(|| self.monitor_tick(idle))).unwrap_or((0, false));
            drop(work);
            if stop {
                say(texts::NOBODY_LEFT);
                self.clock.ended(Loop::Monitor);
                self.ending.store(true, Ordering::Relaxed);
                self.gate.close(Duration::from_secs(15));
                self.remove_records();
                std::process::exit(0);
            }
        }
    }

    /// For a request that found work for the other half: hand over once its answer, and whatever else is in hand, is done.
    fn hand_over_soon(&'static self, why: &'static str) {
        if !self.leaving.load(Ordering::Relaxed) {
            std::thread::spawn(move || self.hand_over(&Next::Python, why));
        }
    }

    /// Become the next bus, with nothing in hand and every file at rest: the port, which it binds next, is let go by the exec, and a request
    /// that was still being read is cut before anything was done with it. Returns only when that did not work, and then this bus goes on.
    fn hand_over(&'static self, next: &Next, why: &str) {
        if self.leaving.swap(true, Ordering::Relaxed) {
            return; // another thread is at it
        }
        let to = if let Next::Rust(_) = next { "the new build of romp-mail" } else { "postal_service.py" };
        let cause = format!("{to} (pid {}): {why}", std::process::id());
        // one that comes to nothing is tried again at every look, and each of its lines is said once
        let before = self.memory().stayed.take().filter(|(of, _)| *of == cause);
        if before.is_none() {
            say(&format!("handing over to {cause}"));
        }
        let mut failed = "there was work in hand all the time".to_string();
        if self.gate.close(Duration::from_secs(60)) {
            failed = match next {
                _ if !self.save_doubts() => "mail in doubt cannot be written down, and would be lost".into(),
                Next::Rust(me) => become_rust(me),
                Next::Python => become_python(),
            };
            self.gate.open();
        }
        if before.is_none_or(|(_, then)| then != failed) {
            say(&format!("not handed over ({failed}); this bus goes on, and tries again when it is asked to or at its next look"));
        }
        self.memory().stayed = Some((cause, failed));
        self.leaving.store(false, Ordering::Relaxed);
    }

    /// What this machine calls itself to others, and in every id.
    fn host(&self) -> String {
        let given = std::env::var("ROMP_POSTAL_HOST").unwrap_or_default();
        if is_safe_id(&given) {
            return given;
        }
        let whole = sys::hostname();
        let name = whole.split('.').next().unwrap_or("");
        let chosen = if is_safe_id(name) { name.to_string() } else { self.stand_in_name(name) };
        if !given.is_empty() && self.memory().odd_names.insert(given.clone()) {
            let shown = if given.chars().count() <= 60 { given } else { format!("{}...", py::first(&given, 57)) };
            say(&fill(texts::HOST_ENV_UNSAFE, &[&repr(&shown), &repr(&chosen)]));
        }
        chosen
    }

    /// For a machine whose name cannot be part of a path: one of its other names made to fit, else one that is made up once and kept.
    fn stand_in_name(&self, name: &str) -> String {
        if let Some(own) = self.memory().own_name.clone() {
            return own;
        }
        let other = |key: &str| {
            let said = Command::new("scutil").args(["--get", key]).stdin(std::process::Stdio::null()).output().ok().filter(|o| o.status.success())?;
            let said = String::from_utf8(said.stdout).ok()?;
            let (mut out, mut was_fit) = (String::new(), true);
            for c in py::strip(&said).split('.').next()?.chars() {
                let is_fit = c.is_ascii_alphanumeric() || "._-".contains(c);
                if is_fit || was_fit {
                    out.push(if is_fit { c } else { '-' });
                }
                was_fit = is_fit;
            }
            let fit = out.trim_matches(|c| "-._".contains(c)).to_string();
            (fit.len() >= 2 && is_safe_id(&fit)).then_some(fit)
        };
        let own = if cfg!(target_os = "macos") { ["LocalHostName", "ComputerName"].into_iter().find_map(other) } else { None };
        let own = own.unwrap_or_else(|| self.made_up_name());
        self.memory().own_name = Some(own.clone());
        say(&fill(texts::HOST_UNSAFE, &[&repr(name), &repr(&own)]));
        own
    }

    fn made_up_name(&self) -> String {
        let path = self.st.root.join("self-host");
        let kept = || py::read_text(&path).ok().map(|t| py::strip(&t).to_string()).filter(|n| is_safe_id(n));
        kept().unwrap_or_else(|| {
            let name = format!("host-{}", sys::hex(&sys::random::<4>().unwrap_or_default()));
            match fs::OpenOptions::new().write(true).create_new(true).open(&path) {
                Ok(mut f) => drop(f.write_all(format!("{name}\n").as_bytes())),
                Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => return kept().unwrap_or(name),
                Err(_) => {}
            }
            name
        })
    }
}

#[cfg(test)]
mod tests {
    use super::boxes::{Restored, Sending};
    use super::*;
    use crate::halves::{carried, plain};
    use crate::json::{dumps, loads};

    /// A bus on a directory of its own, without a port, whose kernel is not there.
    pub(super) fn bus(name: &str) -> Bus {
        let root = std::env::temp_dir().join(format!("romp-tests-bus-{name}-{}", std::process::id()));
        let _ = fs::remove_dir_all(&root);
        fs::create_dir_all(root.join("postal/mail")).unwrap();
        let nobody = TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap().port();
        let st = State { root, port: 1, kernel_port: nobody, token: "t".into() };
        let clock = Clock::open(&st).unwrap();
        Bus::new(st, clock)
    }

    fn rows(b: &Bus) -> Vec<String> {
        let mut out = Vec::new();
        b.log_lines(|line| {
            let row = loads(line).unwrap();
            out.push(format!("{} {}", row.text("ev"), row.text("id")));
            Ok(())
        })
        .unwrap();
        out
    }

    #[test]
    fn a_message_is_sent_read_and_given_back_with_a_row_for_each() {
        let b = bus("round");
        let id = b.deliver(&Sending::new("s1", "web", "s2", "hello\n")).unwrap();
        assert!(b.postal.join("mail-pending/s1").exists());
        let got = b.drain("s1", &|| true).unwrap();
        assert_eq!((got.messages[0].text("body"), got.messages[0].text("id"), got.paused), ("hello", id.as_str(), false));
        assert!(!b.postal.join("mail-pending/s1").exists() && b.drain("s1", &|| true).unwrap().messages.is_empty());
        assert!(b.restore(None, "s1", &id) == Restored::Back && b.restore(None, "s1", &id) == Restored::Missing && b.restore(None, "s1", "../x") == Restored::Missing);
        assert_eq!(rows(&b), [format!("sent {id}"), format!("exec {id}"), format!("unexec {id}")]);
        fs::remove_dir_all(&b.st.root).unwrap();
    }

    #[test]
    fn a_message_without_its_row_is_not_delivered() {
        let b = bus("rowless");
        fs::write(b.st.root.join("timeline"), "in the way").unwrap();
        assert_eq!(b.deliver(&Sending::new("s1", "web", "s2", "x")), Err(Stop::Refused(texts::NOT_RECORDED_TEXT.into())));
        assert!(boxes::names(&b.postal.join("mail/s1/new")).unwrap().is_empty() && boxes::names(&b.postal.join("mail/s1/tmp")).unwrap().is_empty());
        fs::remove_dir_all(&b.st.root).unwrap();
    }

    #[test]
    fn mail_from_another_machine_is_work_for_the_other_program() {
        let b = bus("far");
        assert_eq!(b.far_work(), Some(false));
        fs::create_dir_all(b.postal.join("mail/s1/new")).unwrap();
        fs::create_dir_all(b.postal.join("readbox/box2")).unwrap();
        fs::write(b.postal.join("readbox/box2/px-0.json.corrupt-1"), "{").unwrap();
        fs::write(b.postal.join("mail/s1/new/m1"), "From: far\nFrom-Id: x\nX-From-Host: box3\nX-Peer-Mid: px-1\nX-Peer-Via: box2\n\nhello\n").unwrap();
        assert_eq!(b.far_work(), Some(false));
        assert_eq!(b.claim_for("s1", &|| true).unwrap().0.len(), 1);
        let receipt = crate::json::read(&b.postal.join("readbox/box2/px-1.json")).unwrap();
        assert_eq!((receipt.text("mid"), receipt.text("dmid"), receipt.text("origin")), ("px-1", "m1", "box3"));
        assert_eq!(b.far_work(), Some(true));
        fs::remove_dir_all(&b.st.root).unwrap();
    }

    #[test]
    fn a_client_that_goes_leaves_its_mail_unread() {
        let b = bus("gone");
        let ids: Vec<String> = (0..3).map(|i| b.deliver(&Sending::new("s1", "web", "s2", &format!("{i}"))).unwrap()).collect();
        for stays in 0..3 {
            let asked = std::cell::Cell::new(0);
            let there = || asked.replace(asked.get() + 1) < stays;
            assert!(b.claim_for("s1", &there).is_err_and(|e| e == Stop::Gone), "gone after {stays}");
            assert!(b.memory().hands.count() == 0 && !b.doubt_file("s1").exists());
            assert_eq!((boxes::names(&b.postal.join("mail/s1/new")).unwrap().len(), boxes::names(&b.postal.join("mail/s1/cur")).unwrap().len()), (3, 0));
        }
        assert!(rows(&b).iter().filter(|r| r.starts_with("exec")).count() == 3 && b.postal.join("mail-pending/s1").exists());
        assert!(b.drain("s1", &|| false).is_err_and(|e| e == Stop::Gone) && b.lock().streaks.is_empty());
        let got = b.drain("s1", &|| true).unwrap().messages;
        assert_eq!(got.len(), ids.len());
        fs::remove_dir_all(&b.st.root).unwrap();
    }

    #[test]
    fn mail_is_on_record_until_the_one_who_has_it_in_hand_settles_it() {
        let b = bus("hands");
        let ids: Vec<String> = (0..3).map(|i| b.deliver(&Sending::new("s1", "web", "s2", &format!("{i}"))).unwrap()).collect();
        let mut sorted = ids.clone();
        sorted.sort();
        let record = || fs::read_to_string(b.doubt_file("s1")).unwrap_or_default().lines().map(String::from).collect::<Vec<_>>();
        let (mail, mut first) = b.claim_for("s1", &|| true).unwrap();
        assert!(mail.len() == 3 && record() == sorted && b.doubt_sids().is_empty(), "named, and nobody's to ask about");
        // one goes back and another reader takes it: the first is done with it, and drops only what is still his
        assert!(b.restore(None, "s1", &ids[0]) == Restored::Back);
        let (again, second) = b.claim_for("s1", &|| true).unwrap();
        assert_eq!((again.len(), first.read(&ids[0]).0 == boxes::Place::Missing, second.read(&ids[0]).1.is_some()), (1, true, true));
        first.settle(&ids[..2]);
        assert!(record().contains(&ids[0]) && !record().contains(&ids[1]), "{:?}", record());
        b.doubt_forget(&b.lock(), "s1", &ids);
        assert_eq!(record().len(), 2, "what is in a hand is not forgotten by others");
        // a hand that is let go without a word leaves what it had in doubt
        drop(first);
        assert_eq!((b.doubt_sids(), b.doubt_open(&b.lock(), "s1")), (vec!["s1".to_string()], vec![ids[2].clone()]));
        second.settle_but(&[]);
        let last = b.take_doubt(&b.lock(), "s1");
        last.settle_but(&[]);
        assert!(!b.doubt_file("s1").exists() && b.memory().hands.count() == 0);
        fs::remove_dir_all(&b.st.root).unwrap();
    }

    #[test]
    fn mail_that_can_be_neither_put_back_nor_noted_stays_in_doubt() {
        use std::os::unix::fs::PermissionsExt;
        let b = bus("full");
        let ids: Vec<String> = (0..2).map(|i| b.deliver(&Sending::new("s1", "web", "s2", &format!("{i}"))).unwrap()).collect();
        let (new, held, doubt) = (b.postal.join("mail/s1/new"), b.postal.join("mail-held"), b.postal.join("mail-in-doubt"));
        let close = |dir: &Path, to: bool| fs::set_permissions(dir, fs::Permissions::from_mode(if to { 0o500 } else { 0o700 })).unwrap();
        fs::create_dir_all(&held).unwrap();
        fs::create_dir_all(&doubt).unwrap();
        for has_record in [true, false] {
            close(&doubt, !has_record);
            if !has_record && fs::write(doubt.join("x"), "").is_ok() {
                return; // root
            }
            let (mail, hand) = b.claim_for("s1", &|| true).unwrap();
            assert_eq!(mail.len(), 2);
            close(&new, true);
            close(&held, true);
            hand.give_back(&mail);
            assert_eq!((b.doubt_sids().len(), b.doubt_open(&b.lock(), "s1").len(), b.doubt_file("s1").exists()), (1, 2, has_record));
            assert_eq!(b.is_open_and_saved(&b.lock(), "s1", &ids[0]), Some(has_record));
            close(&new, false);
            let again = b.take_doubt(&b.lock(), "s1");
            again.give_back(&mail);
            assert!(b.doubt_sids().is_empty() && boxes::names(&new).unwrap().len() == 2 && boxes::names(&held).unwrap().is_empty());
        }
        close(&doubt, false);
        fs::remove_dir_all(&b.st.root).unwrap();
    }

    #[test]
    fn a_message_goes_back_and_gets_its_row_while_no_reader_can_claim() {
        let b = bus("order");
        let id = b.deliver(&Sending::new("s1", "web", "s2", "x")).unwrap();
        b.claim_for("s1", &|| true).unwrap().1.settle_but(&[]);
        std::thread::scope(|s| {
            let reader = b.lock();
            let back = s.spawn(|| b.restore(None, "s1", &id) == Restored::Back);
            std::thread::sleep(Duration::from_millis(100));
            assert!(b.postal.join("mail/s1/cur").join(&id).exists() && rows(&b).len() == 2, "it waits for one who claims");
            drop(reader);
            assert!(back.join().unwrap());
        });
        assert_eq!(rows(&b)[2], format!("unexec {id}"));
        fs::remove_dir_all(&b.st.root).unwrap();
    }

    #[test]
    fn a_bus_that_takes_no_more_work_says_what_it_is_about() {
        let b = bus("shut");
        let said = |b: &Bus, method: &str, path: &str| {
            let reply = b.not_now(&wire::Request::bare(method, path));
            (reply.status, dumps(&reply.body))
        };
        assert_eq!(said(&b, "GET", "/drain"), (200, r#"{"messages": [], "paused": true}"#.into()), "a refusal would cost the session a turn");
        assert!(said(&b, "GET", "/inbox").1.contains("changing over") && said(&b, "POST", "/drain").0 == 503);
        b.ending.store(true, Ordering::Relaxed);
        for (method, path) in [("GET", "/drain"), ("POST", "/send")] {
            let (status, text) = said(&b, method, path);
            assert!(status == 503 && text.contains("the mail service is ending") && !text.contains("changing over"), "{text}");
        }
        fs::remove_dir_all(&b.st.root).unwrap();
    }

    #[test]
    fn a_store_that_cannot_be_read_once_is_no_reason_to_go() {
        use std::os::unix::fs::PermissionsExt;
        let b = bus("closed");
        fs::write(b.st.root.join("rust-mail"), "bus").unwrap();
        let outbox = b.postal.join("outbox");
        fs::create_dir(&outbox).unwrap();
        let close = |to: bool| fs::set_permissions(&outbox, fs::Permissions::from_mode(if to { 0 } else { 0o700 })).unwrap();
        let mut watch = Watch::new(Programs::new(b.st.root.join("no such program"), b.st.root.join("nor this one")));
        close(true);
        if fs::read_dir(&outbox).is_ok() {
            return; // root
        }
        assert!(b.far_hosts().is_err(), "a start takes it for work");
        assert_eq!((b.far_work(), b.reason_to_go(&mut watch)), (None, None));
        close(false);
        assert_eq!(b.reason_to_go(&mut watch), None);
        close(true);
        assert_eq!(b.reason_to_go(&mut watch), None);
        assert!(b.reason_to_go(&mut watch).is_some_and(|(next, why)| next == Next::Python && why.contains("cannot be read")));
        close(false);
        fs::create_dir(outbox.join("box2")).unwrap();
        fs::write(outbox.join("box2/m1.json"), "{}").unwrap();
        assert!(b.reason_to_go(&mut watch).is_some_and(|(_, why)| why.contains("another machine")));
        fs::remove_file(b.st.root.join("rust-mail")).unwrap();
        assert!(b.reason_to_go(&mut watch).is_some_and(|(_, why)| why.contains("no longer names")));
        fs::remove_dir_all(&b.st.root).unwrap();
    }

    #[test]
    fn a_state_root_that_cannot_be_listed_turns_nobodys_mail_off() {
        use std::os::unix::fs::PermissionsExt;
        let b = bus("unlisted");
        let set = |mode| fs::set_permissions(&b.st.root, fs::Permissions::from_mode(mode)).unwrap();
        set(0o300);
        let why = b.why_off("s1");
        set(0o700);
        assert_eq!(why, "", "as Python, whose glob finds nothing there");
        fs::write(b.st.root.join("session-flags.json.corrupt-1"), "{").unwrap();
        let torn = Bus::new(State { root: b.st.root.clone(), port: 1, kernel_port: 1, token: "t".into() }, Clock::open(&b.st).unwrap());
        assert_eq!((torn.why_off("s1"), b.why_off("s1")), ("flags", ""), "flags that were read before still stand");
        fs::remove_dir_all(&b.st.root).unwrap();
    }

    #[test]
    fn a_character_of_the_last_block_is_mail_like_any_other() {
        let b = bus("plane");
        let text = "a \u{10FFFD}\u{10F800} b";
        b.deliver(&Sending::new("s1", "web", "s2", &carried(text))).unwrap();
        let mail = b.claim_for("s1", &|| true).unwrap().0;
        assert_eq!(plain(mail[0].text("body")), Ok(text.into()));
        assert_eq!(dumps(&mail[0]).matches("\\udbff\\udffd\\udbfe\\udc00").count(), 1);
        assert!(matches!(b.deliver(&Sending::new("s1", "web", "s2", "half \u{10F83D}")), Err(Stop::Fault(why)) if why.contains("'\\ud83d'")));
        fs::remove_dir_all(&b.st.root).unwrap();
    }

    #[test]
    fn a_retry_pass_ends_between_two_sessions_when_the_bus_is_to_go() {
        use std::io::{BufRead, BufReader, Read, Write};
        // three sessions with mail, and a kernel that takes its time over each /deliver and then does not take it
        let mut b = bus("retry");
        let kernel = TcpListener::bind("127.0.0.1:0").unwrap();
        b.kernel = Kernel::new(&State { root: b.st.root.clone(), port: 1, kernel_port: kernel.local_addr().unwrap().port(), token: "t".into() });
        let b: &'static Bus = Box::leak(Box::new(b));
        let sids = ["s1", "s2", "s3"];
        for sid in sids {
            b.deliver(&Sending::new(sid, "web", "s9", "x")).unwrap();
        }
        let (began, begins) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            for stream in kernel.incoming() {
                let mut from = BufReader::new(stream.unwrap());
                let head: Vec<String> = from.by_ref().lines().map(Result::unwrap).take_while(|l| !l.is_empty()).collect();
                let length = head.iter().find_map(|l| l.strip_prefix("Content-Length: ")).map_or(0, |n| n.parse().unwrap());
                from.read_exact(&mut vec![0; length]).unwrap();
                let rows = sids.map(|sid| format!("{{\"id\": \"{sid}\", \"name\": \"{sid}\", \"state\": \"idle\"}}")).join(", ");
                let is_post = head[0].starts_with("POST /deliver ");
                if is_post {
                    began.send(()).unwrap();
                    while !b.gate.is_shut() {
                        std::thread::sleep(Duration::from_millis(5));
                    }
                }
                let body = if is_post { "{\"injected\": false}".into() } else { format!("[{rows}]") };
                let _ = from.get_mut().write_all(format!("HTTP/1.0 200 OK\r\n\r\n{body}").as_bytes());
            }
        });
        let work = b.gate.enter().unwrap();
        let closing = std::thread::spawn(|| b.gate.close(Duration::from_secs(8))); // which shuts it after a quarter of that
        b.retry_pending().unwrap();
        drop(work);
        assert!(closing.join().unwrap() && b.gate.is_shut());
        assert!(begins.try_iter().count() == 1 || b.is_push_off(), "one session's posts, and then no more");
        assert!(sids.iter().all(|sid| boxes::names(&b.postal.join(format!("mail/{sid}/new"))).unwrap().len() == 1));
        fs::remove_dir_all(&b.st.root).unwrap();
    }

    #[test]
    fn only_a_path_makes_serve_the_second_word() {
        let asked = |words: &[&str]| is_asked(&words.iter().map(OsString::from).collect::<Vec<_>>());
        assert!(asked(&["serve"]) && asked(&["/x y/bin/romp-postal-service", "serve"]));
        for words in [&["working", "serve"][..], &["recall", "serve"], &["romp-postal-service", "serve"], &["serve", "serve"], &["send", "serve", "x"], &[]] {
            assert!(!asked(words), "{words:?}");
        }
    }
}

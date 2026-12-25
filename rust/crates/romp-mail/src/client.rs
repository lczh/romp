//! The commands: what the hooks run at a turn's end and a session's start, and `romp mail …`. Each is the function of its name in
//! postal_service.py. A command leaves its work to Python (Odd) only before the request that consumes or sends.
use crate::halves::{carried, lossy, of_path};
use crate::http::{Fault, ask};
use crate::ident::{self, Doors, Me};
use crate::json::{Look, Value, clip, dumps, given, object, string};
use crate::kernel::Kernel;
use crate::log::{self, err, say};
use crate::py::{self, fill, strip};
use crate::state::{self, Part, State};
use crate::{Odd, format, handoff, texts};
use std::ffi::OsString;
use std::fs::File;
use std::io::{self, ErrorKind, Write};
use std::os::fd::AsFd;
use std::time::Duration;

/// A client's wait for the bus, longer than the two listings a refusal costs it (kernel.rs).
pub const WAIT: Duration = Duration::from_secs(15);

/// The bus, as this machine's clients ask it: the commands here, and each session's server (mcp.rs).
pub struct Bus<'a>(pub &'a State);

/// The bus refused, or gave no answer. Its status when it answered: then it has said the fault in its own log.
#[derive(Debug)]
pub struct BusError {
    pub status: Option<u16>,
    pub text: String,
}

impl BusError {
    /// The bus's 503 for an inbox that cannot be listed, or in which nothing can be claimed.
    pub fn is_inbox_fault(&self) -> bool {
        self.status == Some(503) && ["cannot be listed", "cannot be claimed"].iter().any(|s| self.text.contains(s))
    }
}

impl Bus<'_> {
    pub fn ask(&self, method: &str, target: &str, body: Option<&Value>) -> Result<Value, BusError> {
        let failed = |f: Fault| {
            let text = if let Fault::Unsent(why) = &f { fill(texts::BUS_UNREACHED, &[&self.0.base(), why]) } else { f.text().into() };
            BusError { status: None, text }
        };
        let a = ask(self.0.port, method, target, &self.0.token, body.map(dumps).as_deref(), WAIT).map_err(failed)?;
        if a.is_ok() {
            return a.json().map_err(failed);
        }
        let said = a.json().ok().filter(|v| matches!(v, Value::Object(_))).and_then(|v| v.get("error").map(Look::str));
        Err(BusError { status: Some(a.status), text: said.unwrap_or_else(|| format!("HTTP Error {}: {}", a.status, a.reason)) })
    }

    pub fn is_up(&self) -> bool {
        self.ask("GET", "/ping", None).is_ok()
    }

    /// The list under `name` in an answer, empty for none. An answer of another shape is no bus's, and to read it as "there is nothing"
    /// would say what nobody knows: Python ends in a traceback there.
    pub fn list<'v>(&self, answer: &'v Value, name: &str) -> Result<&'v [Value], BusError> {
        match (answer, answer.get(name)) {
            (Value::Object(_), Some(Value::Array(rows))) => Ok(rows),
            (Value::Object(_), rows) if !rows.is_some_and(Look::truthy) => Ok(&[]),
            _ => Err(self.stranger(answer)),
        }
    }

    fn stranger(&self, answer: &Value) -> BusError {
        BusError { status: None, text: format!("what answers at {} is not the Romp Postal Service: {}", self.0.base(), clip(answer)) }
    }
}

/// `print(text)`: the exit code.
fn print(text: &str) -> i32 {
    print_or(text, "")
}

/// `print(text)`, for a text that says what was done.
fn print_done(text: &str) -> i32 {
    print_or(text, text)
}

/// `print(text)`, where what was asked is done and cannot be asked again: `lost` is what the caller must hear if the text cannot be written.
fn print_or(text: &str, lost: &str) -> i32 {
    const BUFFER: usize = 8192;
    log::release(); // what stderr has to say came first
    let Err(e) = write_out((lossy(text) + "\n").as_bytes()) else { return 0 };
    err(&format!("[romp mail] the answer could not be written ({}){}{lost}\n", py::errno(&e), if lost.is_empty() { "" } else { ": " }));
    // Python's codes: a text over its buffer fails in print, a shorter one when the program ends
    if text.len() > BUFFER { 1 } else { 120 }
}

/// Not through `io::stdout()`, which cannot tell how much of a failed write went out. A pipe that takes no more just now is waited for,
/// where Python gives up: the mail in here is nowhere else to be seen.
fn write_out(mut rest: &[u8]) -> io::Result<()> {
    let mut out = File::from(io::stdout().as_fd().try_clone_to_owned()?);
    while !rest.is_empty() {
        match out.write(rest) {
            Ok(0) => return Err(ErrorKind::WriteZero.into()),
            Ok(n) => rest = &rest[n..],
            Err(e) if e.kind() == ErrorKind::WouldBlock => std::thread::sleep(Duration::from_millis(5)),
            Err(e) if e.kind() == ErrorKind::Interrupted => {}
            Err(e) => return Err(e),
        }
    }
    Ok(())
}

fn mail_error(text: &str) -> i32 {
    err(&format!("[romp mail] {text}\n"));
    1
}

struct Client<'a> {
    st: &'a State,
    bus: Bus<'a>,
    kernel: Kernel,
}

/// Run one command line: its exit code.
pub fn run(args: &[OsString]) -> Result<i32, Odd> {
    let args: Vec<String> = args.iter().map(|a| a.to_str().map(carried)).collect::<Option<_>>().ok_or(Odd("an argument that is not UTF-8"))?;
    let (verb, rest) = args.split_first().map_or(("help", &[][..]), |(v, r)| (v.as_str(), r));
    if !matches!(verb, "help" | "-h" | "--help" | "ensure" | "drain" | "wake" | "send" | "inbox" | "recv" | "peek" | "agents" | "ls" | "working" | "sent" | "recall") {
        return Err(Odd("a command that is not here"));
    }
    state::enter(Part::Clients)?;
    if !state::peers_on() {
        return Err(Odd("the one-bus scheme from before peer mode"));
    }
    let st = State::read()?;
    log::hold();
    let c = Client { st: &st, bus: Bus(&st), kernel: Kernel::new(&st) };
    let code = match verb {
        "ensure" => c.ensure().map(|()| 0),
        "drain" => c.drain(rest),
        "wake" => c.wake(rest),
        "send" => c.send(rest),
        "inbox" | "recv" => c.inbox(false),
        "peek" => c.inbox(true),
        "agents" | "ls" => c.agents(),
        "working" => c.working(rest),
        "sent" => c.sent(),
        "recall" => c.recall(rest),
        _ => Ok(print(texts::USAGE)),
    }?;
    log::release();
    Ok(code)
}

impl Client<'_> {
    /// The bus answers. Starting one is Python's.
    fn ensure(&self) -> Result<(), Odd> {
        if self.bus.is_up() { Ok(()) } else { Err(Odd("no bus answers")) }
    }

    /// A request that consumes or sends. This process has one command to run, and no way back to Python after this.
    fn act(&self, method: &str, target: &str, body: Option<&Value>) -> Result<Value, BusError> {
        handoff::point_of_no_return();
        log::release();
        self.bus.ask(method, target, body)
    }

    fn me(&self) -> Result<Me, Odd> {
        ident::me(&self.st.root, &self.kernel)
    }

    /// The session a hook speaks for: `--id`, which is a transcript's, else the caller.
    fn hooked(&self, args: &[String]) -> Result<Option<String>, Odd> {
        let id = args.iter().position(|a| a == "--id").and_then(|i| args.get(i + 1)).filter(|id| !id.is_empty());
        match id {
            Some(id) => ident::hook_box(&self.st.root, id).map(Some),
            None => self.me().map(|me| me.id),
        }
    }

    /// The Stop hook's: its stdout becomes the session's next turn, its stderr and exit code are dropped, so a fault is said on stdout.
    fn drain(&self, args: &[String]) -> Result<i32, Odd> {
        let Some(id) = self.hooked(args)? else { return Ok(0) };
        self.ensure()?;
        Ok(match self.act("GET", &format!("/drain?id={}", py::quote(&id, "/")), None) {
            Ok(v) => self.show_mail(&v, &id, true).unwrap_or_else(|e| mail_error(&e.text)),
            Err(e) if e.is_inbox_fault() => print(texts::DRAIN_INBOX_FAULT),
            Err(e) => {
                say(&fill(texts::DRAIN_NO_ANSWER, &[&id, &e.text]));
                print(texts::DRAIN_UNREACHED)
            }
        })
    }

    /// The SessionStart hook's: the bus delivers what waits once the session is live.
    fn wake(&self, args: &[String]) -> Result<i32, Odd> {
        let Some(id) = self.hooked(args)? else { return Ok(0) };
        self.ensure()?;
        let _ = self.act("POST", "/wake", Some(&object([("id", string(&id))])));
        Ok(0)
    }

    fn inbox(&self, peek: bool) -> Result<i32, Odd> {
        self.ensure()?;
        let me = self.me()?;
        let Some(id) = &me.id else { return Ok(no_identity(&me, texts::WHICH_SESSION)) };
        let target = format!("/inbox?id={}&peek={}", py::quote(id, "/"), peek as u8);
        let answer = if peek { self.bus.ask("GET", &target, None) } else { self.act("GET", &target, None) };
        Ok(answer.and_then(|v| self.show_mail(&v, id, !peek)).unwrap_or_else(|e| mail_error(&e.text)))
    }

    /// `taken`: the bus has marked this mail as read, and gives it to nobody again.
    fn show_mail(&self, answer: &Value, me: &str, taken: bool) -> Result<i32, BusError> {
        let mail = self.bus.list(answer, "messages")?;
        if mail.is_empty() {
            return Ok(0);
        }
        let ids = || mail.iter().map(|m| m.text("id")).collect::<Vec<_>>().join(", ");
        let kept = || self.st.postal().join("mail").join(me).join("cur");
        let lost = if taken { format!("this mail counts as read now and is not shown again; it is in {}: {}", of_path(&kept()), ids()) } else { String::new() };
        Ok(print_or(&format::inbox(mail, me), &lost))
    }

    fn agents(&self) -> Result<i32, Odd> {
        self.ensure()?;
        let me = self.me()?;
        let answer = self.bus.ask("GET", &format!("/agents?me={}", py::quote(me.name.as_deref().unwrap_or(""), "/")), None);
        let shown = answer.and_then(|v| Ok(print(&format::agents(self.bus.list(&v, "agents")?, me.name.as_deref(), me.id.as_deref()))));
        Ok(shown.unwrap_or_else(|e| mail_error(&e.text)))
    }

    /// The one command that needs no bus: the kernel keeps the notes.
    fn working(&self, words: &[String]) -> Result<i32, Odd> {
        let me = self.me()?;
        let Some(id) = &me.id else { return Ok(no_identity(&me, texts::NOT_A_SESSION)) };
        let text = words.join(" ");
        if !self.kernel.publish_working(id, &string(&text)).is_some_and(|v| matches!(v, Value::Object(_)) && v.get("ok") != Some(&Value::Bool(false))) {
            return Ok(mail_error(&working_unconfirmed(&text)));
        }
        Ok(print_done(&fill(texts::WORKING, &[if text.is_empty() { texts::CLEARED } else { &text }])))
    }

    fn sent(&self) -> Result<i32, Odd> {
        self.ensure()?;
        let me = self.me()?;
        let Some(id) = &me.id else { return Ok(no_identity(&me, texts::NOT_A_SESSION)) };
        let answer = self.bus.ask("GET", &format!("/sent?id={}", py::quote(id, "/")), None);
        Ok(answer.and_then(|v| Ok(print(&format::receipts(self.bus.list(&v, "sent")?)))).unwrap_or_else(|e| mail_error(&e.text)))
    }

    fn recall(&self, args: &[String]) -> Result<i32, Odd> {
        let Some(to) = args.first() else {
            err(texts::RECALL_USAGE);
            return Ok(2);
        };
        self.ensure()?;
        let me = self.me()?;
        let Some(id) = &me.id else { return Ok(no_identity(&me, texts::NOT_A_SESSION)) };
        let ask = object([("from_id", string(id)), ("to", string(to)), ("id", string(args.get(1).map_or("", |a| a)))]);
        let answer = self.act("POST", "/recall", Some(&ask));
        Ok(answer.and_then(|v| Ok(print_done(&recalled(to, self.bus.list(&v, "removed")?, self.bus.list(&v, "kept")?)))).unwrap_or_else(|e| mail_error(&e.text)))
    }

    fn send(&self, mut args: &[String]) -> Result<i32, Odd> {
        let usage = |text: &str| {
            err(text);
            Ok(2)
        };
        let (mut kind, mut label, mut tracked) = (String::new(), None, false);
        while let Some(flag @ ("--kind" | "--from" | "--tracked")) = args.first().map(String::as_str) {
            if flag == "--tracked" {
                tracked = true;
                args = &args[1..];
                continue;
            }
            let word = args.get(1).map_or("", |a| strip(a));
            args = args.get(2..).unwrap_or(&[]);
            if flag == "--kind" {
                kind = word.to_lowercase();
                if !matches!(kind.as_str(), "delegate" | "coordinate" | "question") {
                    return usage(texts::KIND_WORDS);
                }
            } else {
                // a script's or a bare shell's own name, for a caller that is no session
                if word.len() > 32 || !word.starts_with(|c: char| c.is_ascii_alphanumeric()) || !word.bytes().all(|b| b.is_ascii_alphanumeric() || b"_-".contains(&b)) {
                    return usage(texts::FROM_WORD);
                }
                label = Some(word);
            }
        }
        if tracked && kind != "delegate" {
            return usage(texts::TRACKED_ONLY);
        }
        let [to, words @ ..] = args else { return usage(texts::SEND_USAGE) };
        if words.is_empty() {
            return usage(texts::SEND_USAGE);
        }
        let body = words.join(" ");
        if strip(&body).is_empty() {
            return usage(texts::SEND_EMPTY);
        }
        self.ensure()?;
        let me = self.me()?;
        // the caller's own closed door and broken identity come before any label, which is no way around them
        if let Some(id) = &me.id {
            let _ = ident::read_told(&self.st.root.join(ident::FLAGS))?;
            match Doors::new(&self.st.root).why_off(id) {
                "" => {}
                "thread" => return Ok(mail_error(texts::THREAD_MAIL_OFF_SENDER)),
                "unreadable" => return Ok(mail_error(texts::UNREADABLE_REG_SENDER)),
                _ => return Ok(mail_error(texts::ISOLATION_SENDER)),
            }
        }
        if let Some(why) = &me.broken {
            err(&fill(texts::SEND_IDENTITY_BROKEN, &[why]));
            return Ok(1);
        }
        let (id, name) = match (label, me.id) {
            (Some(label), _) => (format!("ext:{label}"), label.to_string()),
            (None, Some(id)) => (id, me.name.unwrap_or_else(|| "unknown".into())),
            (None, None) => {
                err(texts::SEND_NO_IDENTITY);
                return Ok(1);
            }
        };
        let mut mail = object([("to", string(to)), ("from", Value::Str(name)), ("from_id", Value::Str(id)), ("body", Value::Str(body)), ("kind", Value::Str(kind))]);
        if let (true, Value::Object(fields)) = (tracked, &mut mail) {
            fields.push(("tracked".into(), Value::Bool(true)));
        }
        Ok(match self.act("POST", "/send", Some(&mail)) {
            Ok(v) if v.truthy() && !matches!(v, Value::Object(_)) => mail_error(&self.bus.stranger(&v).text),
            Ok(v) => {
                // what became of it, in the bus's words: relayed and parked mail is not delivered yet
                let note = given(&v, "note").map_or_else(|| fill(texts::SENT_TO, &[to]), Look::str);
                print_done(&format!("[romp mail] {note}"))
            }
            Err(e) => mail_error(&e.text),
        })
    }
}

/// What became of a recall: the messages that were kept, and why, then how many were withdrawn.
fn recalled(to: &str, removed: &[Value], kept: &[Value]) -> String {
    let mut out = Vec::new();
    for k in kept {
        let text = |name| k.get(name).map_or("?".into(), Look::str);
        let why = given(k, "why").map_or_else(|| fill(texts::WHY_CARRIED, &[&text("host")]), Look::str);
        out.push(fill(texts::RECALL_KEPT, &[&text("to"), &text("id"), &why, if given(k, "carried").is_some() { texts::RECALL_READ } else { "" }]));
    }
    if !removed.is_empty() {
        out.push(fill(texts::RECALL_DONE, &[&removed.len().to_string(), to]));
    } else if kept.is_empty() {
        out.push(fill(texts::RECALL_NOTHING, &[to]));
    }
    out.join("\n")
}

/// The refusal of a command that needs the caller's identity: a broken one is a bug to be told, none is `short`.
fn no_identity(me: &Me, short: &str) -> i32 {
    match &me.broken {
        Some(why) => {
            err(&fill(texts::IDENTITY_BROKEN, &[why]));
            1
        }
        None => mail_error(short),
    }
}

/// What is said of a working note that the kernel did not confirm; it may have landed.
pub fn working_unconfirmed(text: &str) -> String {
    if strip(text).is_empty() { texts::WORKING_NOT_CLEARED.into() } else { fill(texts::WORKING_NOT_PUBLISHED, &[text]) }
}

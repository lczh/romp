//! `mcp`: the server Claude Code starts beside each session and talks to over its standard input and output, a line of JSON a message. It
//! gives the session the six mail tools (tools.rs), and tells the bus that the session lives until the bus says that it knows.
//!
//! After a quiet minute Python's becomes `romp-host --rest` and gives its memory back, and at the next request it starts anew. This one
//! stays, waiting on its input and on no clock; but what a start would find anew, the token and a bus that is gone, it then looks for too.
//!
//! Before it reads a request with nothing else in hand, it makes sure that it is still the program to answer it: STATE/rust-mail may
//! have changed, or one of the two programs. If not, it becomes the one that is, which finds the request unread, the pipes and the pid the
//! same, and in its environment what a resting Python hands to the next: that this session is known to its bus.
mod pages;
mod tools;

use crate::handoff::{self, Next, Programs};
use crate::ident::{self, Me, Own};
use crate::json::{Look, Value, dumps, given, loads, object, string};
use crate::kernel::Kernel;
use crate::log::{err, say};
use crate::py::{self, fill, strip};
use crate::state::{self, Part, State};
use crate::{Odd, client, sys, texts};
use std::ffi::OsString;
use std::fs::File;
use std::io::{self, Read, Write};
use std::os::fd::AsFd;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::process::{Command, Stdio};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};
use tools::{Raised, member};

/// Python's MCP_REST_AFTER_S and _LOCAL_ENV.
const REST_AFTER: Duration = Duration::from_secs(60);
const LOCAL: &str = "ROMP_POSTAL_LOCAL";
/// Python's _RUST_ENV: it gave this session to this program, and does so once.
const ASKED: &str = "ROMP_POSTAL_MCP_ASKED";

/// One conversation's state, made anew after a quiet minute.
pub struct Server {
    st: State,
    kernel: Kernel,
    /// The bus has said that this session is one of its own machine's: it needs no more signs of life.
    is_local: AtomicBool,
}

pub fn is_asked(args: &[OsString]) -> bool {
    args.first().is_some_and(|verb| verb == "mcp")
}

/// Serve standard input to its end: the exit code.
pub fn run() -> Result<i32, Odd> {
    let root = state::enter(Part::Mcp)?;
    let programs = Programs::here()?;
    if !state::peers_on() {
        return Err(Odd("the one-bus scheme from before peer mode"));
    }
    ident::own_id(&root)?; // one that is not UTF-8 would be so at every call
    let is_local = std::env::var_os(LOCAL).is_some_and(|v| v == "1");
    let input = io::stdin().as_fd().try_clone_to_owned().map_err(|_| Odd("no standard input"))?;
    let server = Server::open(is_local)?;
    server.start();
    let rest_after = state::test_sign(&root).and(state::var("ROMP_POSTAL_TEST_REST_AFTER_MS")).and_then(|ms| ms.parse().ok()).map_or(REST_AFTER, Duration::from_millis);
    Ok(Session { server, programs, input: File::from(input), rest_after, is_cut: false }.serve())
}

impl Server {
    fn open(is_local: bool) -> Result<Arc<Server>, Odd> {
        let st = State::read()?;
        Ok(Arc::new(Server { kernel: Kernel::new(&st), st, is_local: AtomicBool::new(is_local) }))
    }

    fn start(self: &Arc<Self>) {
        if !client::Bus(&self.st).is_up() {
            self.start_bus();
        }
        if !self.is_local.load(Ordering::Relaxed) {
            let server = self.clone();
            let _ = std::thread::Builder::new().spawn(move || server.beat());
        }
    }

    /// Python's work, in a child: this process holds the session's pipes, and the child's output must not reach them.
    fn start_bus(&self) {
        if let Some(mut python) = python() {
            let _ = python.arg("ensure").env_remove(LOCAL).stdin(Stdio::null()).stdout(Stdio::null()).status();
        }
    }

    fn me(&self) -> Result<Me, Odd> {
        ident::me(&self.st.root, &self.kernel)
    }

    /// Tell the bus of this session, again and again, until it answers that the session is one of its own (the kernel lists it then). One
    /// on a machine whose bus is another's is known there by these alone.
    fn beat(&self) {
        let ttl = std::env::var("ROMP_POSTAL_HEARTBEAT_TTL").ok().and_then(|v| v.parse().ok()).unwrap_or(90u64);
        while ident::own_id(&self.st.root) != Ok(Own::Nobody) {
            if self.me().is_ok_and(|me| self.announce(&me)) {
                self.is_local.store(true, Ordering::Relaxed);
                return;
            }
            std::thread::sleep(Duration::from_secs((ttl / 3).max(15)));
        }
    }

    fn reply(&self, method: &Value, message: &Value) -> Result<Reply, Raised> {
        let none = Value::Object(Vec::new());
        let params = given(message, "params").unwrap_or(&none);
        let Value::Str(name) = method else { return Ok(Reply::NoSuchMethod) };
        Ok(Reply::Result(match name.as_str() {
            "initialize" => {
                let version = member(params, "protocolVersion")?.cloned().unwrap_or_else(|| string(PROTOCOL));
                let server = object([("name", string(NAME)), ("version", string(VERSION))]);
                let can = object([("tools", none.clone())]);
                dumps(&object([("protocolVersion", version), ("capabilities", can), ("instructions", string(texts::MCP_INSTRUCTIONS)), ("serverInfo", server)]))
            }
            "notifications/initialized" => return Ok(Reply::Nothing),
            "ping" => "{}".into(),
            "tools/list" => format!("{{\"tools\": {}}}", texts::MCP_TOOLS),
            "tools/call" => {
                let name = member(params, "name")?.cloned().unwrap_or_else(|| string(""));
                let said = catch_unwind(AssertUnwindSafe(|| self.call(&name, given(params, "arguments").unwrap_or(&none))));
                let (text, is_error) = said.unwrap_or_else(|_| Err(Raised("a fault of romp-mail's own".into())))?;
                content(&text, is_error)
            }
            _ => return Ok(Reply::NoSuchMethod),
        }))
    }
}

/// What becomes of a message.
enum Reply {
    /// A request's result, as JSON.
    Result(String),
    NoSuchMethod,
    Nothing,
}

/// What postal_service.py's mcp() says inline.
const PROTOCOL: &str = "2025-06-18";
const NAME: &str = "romp-postal-service";
const VERSION: &str = "1.0";

fn content(text: &str, is_error: bool) -> String {
    dumps(&object([("content", Value::Array(vec![object([("type", string("text")), ("text", string(text))])])), ("isError", Value::Bool(is_error))]))
}

/// A line's message. None for what json.loads refuses, an integer of more than 4300 digits among it.
fn message(line: &[u8]) -> Option<Value> {
    fn is_long(v: &Value) -> bool {
        match v {
            Value::BigInt(digits) => digits.trim_start_matches('-').len() > 4300,
            Value::Array(items) => items.iter().any(is_long),
            Value::Object(members) => members.iter().any(|(_, v)| is_long(v)),
            _ => false,
        }
    }
    let line = String::from_utf8_lossy(line);
    loads(strip(&line)).ok().filter(|v| line.len() <= 4300 || !is_long(v))
}

struct Session {
    server: Arc<Server>,
    programs: Programs,
    input: File,
    /// How long a quiet makes Python's rest; a test's own.
    rest_after: Duration,
    /// An answer could not be written: nobody listens any more.
    is_cut: bool,
}

impl Session {
    fn serve(mut self) -> i32 {
        const CHUNK: usize = 1 << 16;
        let (mut held, mut seen): (Vec<u8>, usize) = (Vec::new(), 0); // what is read and not answered, and how much of it holds no line's end
        loop {
            if held.is_empty() {
                held = Vec::new();
                self.wait();
            }
            held.resize(seen + CHUNK, 0);
            let got = loop {
                match self.input.read(&mut held[seen..]) {
                    Err(e) if e.kind() == io::ErrorKind::Interrupted => {}
                    got => break got.unwrap_or(0),
                }
            };
            held.truncate(seen + got);
            let mut done = 0;
            while let Some(n) = held[seen.max(done)..].iter().position(|b| *b == b'\n') {
                let end = seen.max(done) + n;
                if let Err(code) = self.answer(&held[done..end]) {
                    return code;
                }
                done = end + 1;
            }
            held.drain(..done);
            seen = held.len();
            if got == 0 {
                let last = if held.is_empty() { Ok(()) } else { self.answer(&held) };
                return last.err().unwrap_or(if self.is_cut { CUT } else { 0 });
            }
        }
    }

    /// Until there is something to read, with nothing in hand; and whatever may have changed meanwhile is looked at before it is read.
    fn wait(&mut self) {
        let since = Instant::now();
        if !sys::has_input(0) {
            return; // the session has ended: nothing is worth a start any more, of a bus least of all
        }
        let is_local = self.server.is_local.load(Ordering::Relaxed);
        // a setting that cannot be read says nothing new
        let is_off = state::setting(&self.server.st.root, Part::Mcp) == Some(false);
        let next = if is_off { Some(Next::Python) } else { self.programs.next() };
        if let Some(program) = next.and_then(|next| if let Next::Rust(me) = next { Some(Command::new(me)) } else { python() }) {
            become_program(program, is_local);
        }
        if is_local && since.elapsed() >= self.rest_after {
            match Server::open(true) {
                Ok(server) => {
                    server.start();
                    self.server = server;
                }
                Err(_) => python().into_iter().for_each(|p| become_program(p, true)),
            }
        }
    }

    /// Answer one line, if it asks for something. Err: this server ends, with that exit code.
    fn answer(&mut self, line: &[u8]) -> Result<(), i32> {
        let Some(message) = message(line) else { return Ok(()) };
        // a batch, or a message that is no object, ends Python's server: it looks for the id outside of its care for exceptions
        let id = member(&message, "id").map_err(|Raised(why)| {
            err(&format!("AttributeError: {why}\n"));
            1
        })?;
        let (id, method) = (id.unwrap_or(&Value::Null), message.get("method").unwrap_or(&Value::Null));
        let written = match self.server.reply(method, &message) {
            Ok(Reply::Result(result)) => self.write(id, "result", &result),
            Ok(Reply::NoSuchMethod) if *id != Value::Null => {
                let error = object([("code", Value::Int(-32601)), ("message", string(&fill(texts::MCP_NO_METHOD, &[&method.str()])))]);
                self.write(id, "error", &dumps(&error))
            }
            Ok(_) => Ok(()),
            Err(raised) => Err(raised),
        };
        let Err(Raised(why)) = written else { return Ok(()) };
        say(&fill(texts::MCP_ERROR, &[&method.str(), &why]));
        if *id == Value::Null {
            return Ok(());
        }
        self.write(id, "result", &content(&fill(texts::MCP_INTERNAL, &[&why]), true)).map_err(|_| CUT)
    }

    fn write(&mut self, id: &Value, field: &str, what: &str) -> Result<(), Raised> {
        let mut out = io::stdout().lock();
        let line = format!("{{\"jsonrpc\": \"2.0\", \"id\": {}, \"{field}\": {what}}}\n", dumps(id));
        out.write_all(line.as_bytes()).and_then(|()| out.flush()).map_err(|e| {
            self.is_cut = true;
            Raised(py::errno(&e))
        })
    }
}

/// Python's exit code when its last words found no reader.
const CUT: i32 = 120;

/// The Python program as it can be started. Else this one goes on, and tries again at the next request.
fn python() -> Option<Command> {
    handoff::program().map_err(|why| err(&format!("romp-mail: {why}\n"))).ok()
}

/// Become `program`, as this session's mail server. Returns only when that did not work.
fn become_program(mut program: Command, is_local: bool) {
    program.arg("mcp").env_remove(LOCAL).env_remove(ASKED); // it was served, not refused: Python may give it back at its next quiet
    if is_local {
        program.env(LOCAL, "1");
    }
    err(&format!("romp-mail: {}\n", sys::exec(program)));
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_line_is_a_message_when_json_loads_takes_it() {
        let is = |line: &[u8]| message(line).is_some();
        assert!(is(b"\x1c {\"id\": 1}\r") && is(b"5") && is(b"{\"a\": \"\xff\"}") && !is(b"") && !is(b"\xef\xbb\xbf{}") && !is(b"{\"id\": 1") && !is(b"\xff"));
        let digits = |n: usize| "[-".to_string() + &"1".repeat(n) + "]";
        assert!(is(digits(4300).as_bytes()) && !is(digits(4301).as_bytes()));
    }

    #[test]
    fn what_is_said_here_is_said_there() {
        let file = std::fs::read_to_string(concat!(env!("CARGO_MANIFEST_DIR"), "/../../../postal/postal_service.py")).unwrap();
        for word in [format!("\"protocolVersion\", \"{PROTOCOL}\""), format!("{{\"name\": \"{NAME}\", \"version\": \"{VERSION}\"}}"), format!("_LOCAL_ENV = \"{LOCAL}\""),
                     format!("_RUST_ENV = \"{ASKED}\""),
                     format!("MCP_REST_AFTER_S = {}.0", REST_AFTER.as_secs())] {
            assert!(file.contains(&word), "{word}");
        }
    }
}

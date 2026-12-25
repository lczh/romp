//! romp-mail: the mail service in Rust. postal/postal_service.py has the design, the formats and the reasons, and this is that program
//! over again, one entry point at a time. bin/romp-mail starts it with the command line of bin/romp-postal-service. A part that is off
//! (STATE/rust-mail), a command that is not here, or something met on the way that Python does otherwise: it becomes that program
//! (handoff.rs). What a session, a hook, the kernel or a file gets from it is what Python writes, byte for byte: the tests/test_romp_mail_*.py
//! run both on the same worlds.
//!
//! ```text
//! state     the state root, the setting, the ports, the token, and which ports a test may bind
//! texts     the words, copied out of the Python file by scripts/mail_texts.py
//! py, json  what the formats take from Python: its str, its errors' words, json.loads and json.dumps
//! halves    how a text here holds half of a surrogate pair, as Python's str can
//! http      a small request on the loopback
//! kernel    what is asked of the kernel, and what its silence means
//! ident     who is calling, and whether that session's mail is on
//! mbox, log the mailbox files; what the service says of itself
//! format    what a reader is shown
//! handoff   the way back to Python, and when to take it
//! client    the commands
//! mcp       the server beside each session, and the program's allocator
//! bus       serve, the process that holds the mail
//! ```
mod bus;
mod client;
mod format;
mod halves;
mod handoff;
mod http;
mod ident;
mod json;
mod kernel;
mod log;
mod mbox;
mod mcp;
mod py;
mod state;
mod sys;
mod texts;

/// Something this program leaves to Python, and why. Only what has not yet sent a request that consumes or sends may return it.
#[derive(Debug, PartialEq)]
pub struct Odd(pub &'static str);

fn main() {
    sys::outlive_failed_writes();
    let args: Vec<_> = std::env::args_os().skip(1).collect();
    if matches!(&args[..], [only] if only == "--fingerprint") {
        println!("{}", texts::FINGERPRINT); // which postal_service.py this was made from: asked of a new build before it is trusted
        return;
    }
    if bus::is_asked(&args) {
        std::process::exit(bus::run(&args));
    }
    let done = if mcp::is_asked(&args) { mcp::run() } else { client::run(&args) };
    let code = match done {
        Ok(code) => code,
        Err(_) => handoff::python(&args),
    };
    std::process::exit(code);
}

//! romp-host: the process that holds one session's Claude Code CLI while kernels come and go. kernel/session_host.py has the
//! design and the protocol, and this is that program over again, with one difference: it never starts a CLI. The Python host
//! does, through the SDK, and then re-executes itself as this (the `--reexec` handover, one pid, the CLI's pipes held across);
//! asked by a kernel it hands over the same way, to another build of itself or back to Python.
//!
//! One thread, one poll over the CLI's pipes, the socket and its connections. A record is passed on as the bytes the CLI wrote.
//! What the handover file, the journal, the lease, host.log and the frames hold is what the Python host writes in them:
//! tests/test_session_host.py runs its process tests on both.
//!
//!     romp-host <launcher> <spawn.json> --reexec <reexec.json>
//!     romp-host --probe      its name and the protocol it speaks: the kernel asks once before it trusts it with a session
mod host;
mod journal;
mod json;
mod parked;
mod sys;

fn main() {
    let argv: Vec<String> = std::env::args().skip(1).collect();
    let code = match argv.as_slice() {
        [_, spec, flag, handoff] | [spec, flag, handoff] if flag == "--reexec" => host::run(spec.as_ref(), handoff.as_ref()),
        [flag] if flag == "--probe" => {
            println!("romp-host {}", host::PROTOCOL);
            0
        }
        _ => {
            eprintln!("usage: romp-host [<launcher>] <spawn.json> --reexec <reexec.json> | --probe");
            2
        }
    };
    std::process::exit(code);
}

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
//!     romp-host --rest <program> <args…>
//!                            stand in for an idle program that serves its standard input: wait until there is something to read,
//!                            read none of it, and become the program (postal/postal_service.py, _mcp_rest). No program: exit 0
mod host;
mod journal;
mod json;
mod parked;
mod sys;

/// Its input unread, so whatever arrives is the program's to read whole; its input closed, it ends as the program would.
fn at_rest(program: &str, args: &[String]) -> i32 {
    use std::os::unix::process::CommandExt;
    loop {
        let mut stdin = [sys::PollFd { fd: 0, events: sys::IN, revents: 0 }];
        sys::wait(&mut stdin, -1);
        if stdin[0].revents & sys::IN != 0 {
            let e = std::process::Command::new(program).args(args).exec();
            eprintln!("romp-host: {program} did not start again: {e}");
            return 1;
        }
        if stdin[0].revents != 0 {
            return 0;
        }
    }
}

fn main() {
    let argv: Vec<String> = std::env::args().skip(1).collect();
    let code = match argv.as_slice() {
        [_, spec, flag, handoff] | [spec, flag, handoff] if flag == "--reexec" => host::run(spec.as_ref(), handoff.as_ref()),
        [flag, rest @ ..] if flag == "--rest" => match rest {
            [program, args @ ..] => at_rest(program, args),
            [] => 0,
        },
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

//! The few calls the standard library has no name for.
use std::ffi::{c_int, c_short};
use std::io;
use std::os::fd::RawFd;

#[repr(C)]
#[derive(Clone, Copy)]
pub struct PollFd {
    pub fd: c_int,
    pub events: c_short,
    pub revents: c_short,
}
pub const IN: c_short = 1;
pub const OUT: c_short = 4;

#[cfg(target_os = "macos")]
type Count = std::ffi::c_uint;
#[cfg(not(target_os = "macos"))]
type Count = std::ffi::c_ulong;
#[cfg(target_os = "macos")]
const NONBLOCK: c_int = 0x4;
#[cfg(not(target_os = "macos"))]
const NONBLOCK: c_int = 0o4000;
const F_SETFD: c_int = 2;
const F_GETFL: c_int = 3;
const F_SETFL: c_int = 4;
const WNOHANG: c_int = 1;
pub const ECHILD: i32 = 10;
pub const ESRCH: i32 = 3;

unsafe extern "C" {
    fn poll(fds: *mut PollFd, n: Count, ms: c_int) -> c_int;
    fn fcntl(fd: c_int, cmd: c_int, ...) -> c_int;
    fn waitpid(pid: c_int, status: *mut c_int, options: c_int) -> c_int;
    fn kill(pid: c_int, sig: c_int) -> c_int;
    #[link_name = "signal"]
    fn handle(sig: c_int, handler: usize) -> usize;
}

fn checked(r: c_int) -> io::Result<c_int> {
    if r < 0 { Err(io::Error::last_os_error()) } else { Ok(r) }
}

/// Wait until one of `fds` is ready or `ms` have passed; a signal ends the wait early.
pub fn wait(fds: &mut [PollFd], ms: c_int) {
    // SAFETY: the pointer and the count are the slice's own.
    if unsafe { poll(fds.as_mut_ptr(), fds.len() as Count, ms) } <= 0 {
        fds.iter_mut().for_each(|f| f.revents = 0);
    }
}

/// A write to a closed pipe is an error here, never this process's end. Rust starts a program that way, and an exec that fails has
/// undone it.
pub fn ignore_broken_pipes() {
    const SIGPIPE: c_int = 13;
    const IGNORE: usize = 1;
    // SAFETY: SIG_IGN installs no code of ours.
    unsafe { handle(SIGPIPE, IGNORE) };
}

pub fn nonblocking(fd: RawFd) -> io::Result<()> {
    // SAFETY: fcntl on a descriptor number touches no memory of ours.
    unsafe {
        let flags = checked(fcntl(fd, F_GETFL))?;
        checked(fcntl(fd, F_SETFL, flags | NONBLOCK)).map(drop)
    }
}

/// Whether `fd` closes at an exec.
pub fn close_on_exec(fd: RawFd, yes: bool) -> io::Result<()> {
    // SAFETY: as above.
    unsafe { checked(fcntl(fd, F_SETFD, yes as c_int)).map(drop) }
}

pub enum Reaped {
    Running,
    /// The exit code, or minus the signal that ended it.
    Exit(i32),
    /// Gone, its exit learned by someone else.
    Unknown,
}

pub fn reap(pid: i32) -> Reaped {
    let mut st: c_int = 0;
    // SAFETY: `st` outlives the call.
    match unsafe { waitpid(pid, &mut st, WNOHANG) } {
        0 => Reaped::Running,
        n if n == pid => Reaped::Exit(if st & 0x7f == 0 { st >> 8 & 0xff } else { -(st & 0x7f) }),
        _ if io::Error::last_os_error().raw_os_error() == Some(ECHILD) => Reaped::Unknown,
        _ => Reaped::Running,
    }
}

pub fn signal(pid: i32, sig: i32) -> io::Result<()> {
    // SAFETY: no memory of ours is involved.
    unsafe { checked(kill(pid, sig)).map(drop) }
}

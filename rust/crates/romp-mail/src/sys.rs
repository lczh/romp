//! The few calls the standard library has no name for, a command run for what it says, and a program this one becomes.
use crate::halves::{carried, of_path};
#[cfg(not(target_os = "macos"))]
use std::ffi::c_ulong;
use std::ffi::{CStr, CString, c_char, c_int, c_long, c_short};
use std::fs;
use std::io::{self, ErrorKind, Read};
use std::net::TcpStream;
use std::os::fd::{AsRawFd, OwnedFd};
use std::os::unix::ffi::OsStrExt;
use std::os::unix::net::UnixStream;
use std::os::unix::process::CommandExt;
use std::path::Path;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

#[repr(C)]
struct Tm {
    sec: c_int,
    min: c_int,
    hour: c_int,
    mday: c_int,
    mon: c_int,
    year: c_int,
    wday: c_int,
    yday: c_int,
    isdst: c_int,
    gmtoff: c_long,
    zone: *const c_char,
}

#[repr(C)]
struct PollFd {
    fd: c_int,
    events: c_short,
    revents: c_short,
}

#[cfg(target_os = "macos")]
type Count = std::ffi::c_uint;
#[cfg(not(target_os = "macos"))]
type Count = c_ulong;

unsafe extern "C" {
    // time_t is a long on every system romp runs on
    fn localtime_r(t: *const c_long, out: *mut Tm) -> *mut Tm;
    fn access(path: *const c_char, mode: c_int) -> c_int;
    fn signal(sig: c_int, handler: usize) -> usize;
    fn poll(fds: *mut PollFd, n: Count, ms: c_int) -> c_int;
    fn gethostname(name: *mut c_char, len: usize) -> c_int;
    #[cfg(target_os = "macos")]
    fn getsockopt(fd: c_int, level: c_int, name: c_int, value: *mut c_int, length: *mut u32) -> c_int;
    #[cfg(not(target_os = "macos"))]
    fn ioctl(fd: c_int, request: c_ulong, ...) -> c_int;
}

/// A write to a closed pipe, or past the limit on a file's size, fails as any other write can, and does not end the process: Python starts
/// with this too, and Rust with the first.
pub fn outlive_failed_writes() {
    const SIGPIPE: c_int = 13;
    const SIGXFSZ: c_int = 25;
    const SIG_IGN: usize = 1;
    // SAFETY: no code of ours becomes a handler.
    unsafe { (signal(SIGPIPE, SIG_IGN), signal(SIGXFSZ, SIG_IGN)) };
}

/// Become another program. Returns only when that did not work: why.
pub fn exec(mut program: Command) -> String {
    let e = program.exec();
    outlive_failed_writes(); // which the attempt has undone
    format!("{} did not start: {e}", of_path(program.get_program().as_ref()))
}

/// Wait until a read of `fd` would not wait: whether there is input and may be more, and not the other end closed or a fault.
pub fn has_input(fd: c_int) -> bool {
    const IN: c_short = 1;
    let mut one = PollFd { fd, events: IN, revents: 0 };
    // SAFETY: one live PollFd, and its count.
    while unsafe { poll(&mut one, 1, -1) } < 0 && io::Error::last_os_error().kind() == ErrorKind::Interrupted {}
    one.revents == IN
}

/// `socket.gethostname()`.
pub fn hostname() -> String {
    let mut name = [0u8; 1025];
    // SAFETY: the buffer is one byte longer than the length given, so its text ends inside it.
    let done = unsafe { gethostname(name.as_mut_ptr().cast(), name.len() - 1) };
    if done == 0 { CStr::from_bytes_until_nul(&name).map(|n| carried(&n.to_string_lossy())).unwrap_or_default() } else { String::new() }
}

/// Whether the other end's system has yet to acknowledge some of what was written to a TCP socket. No, when this one cannot tell.
pub fn has_unacknowledged(stream: &TcpStream) -> bool {
    let (fd, mut bytes) = (stream.as_raw_fd(), 0);
    #[cfg(target_os = "macos")]
    {
        const SOL_SOCKET: c_int = 0xffff;
        const SO_NWRITE: c_int = 0x1024;
        // SAFETY: the value is an int, and its size is the one given.
        unsafe { getsockopt(fd, SOL_SOCKET, SO_NWRITE, &mut bytes, &mut (size_of::<c_int>() as u32)) == 0 && bytes > 0 }
    }
    #[cfg(not(target_os = "macos"))]
    {
        const SIOCOUTQ: c_ulong = 0x5411;
        // SAFETY: the request writes one int. Linux counts the end of what was written as a byte of it.
        unsafe { ioctl(fd, SIOCOUTQ, &mut bytes as *mut c_int) == 0 && bytes > 1 }
    }
}

/// N random bytes.
pub fn random<const N: usize>() -> io::Result<[u8; N]> {
    let mut out = [0; N];
    fs::File::open("/dev/urandom")?.read_exact(&mut out)?;
    Ok(out)
}

pub fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

/// Whether this process may execute the file at `path`.
pub fn can_run(path: &Path) -> bool {
    const X_OK: c_int = 1;
    let Ok(name) = CString::new(path.as_os_str().as_bytes()) else { return false };
    // SAFETY: the name is a live C string.
    path.is_file() && unsafe { access(name.as_ptr(), X_OK) } == 0
}

/// What a command prints until it ends, if it ends well and within `wait`. One that does not is killed, and nobody waits for its end.
pub fn said_by(mut command: Command, wait: Duration) -> Option<String> {
    // a socket and not a pipe, for a socket's reader can say how long it waits
    let (ours, theirs) = UnixStream::pair().ok()?;
    let until = Instant::now() + wait;
    let mut child = command.stdin(Stdio::null()).stdout(OwnedFd::from(theirs)).stderr(Stdio::null()).spawn().ok()?;
    drop(command); // and with it this side's hold on the end the child writes to
    let Some(said) = heard(ours, until) else {
        let _ = child.kill();
        std::thread::spawn(move || child.wait()); // it may hang in a call to a disk that is gone, where no signal ends it
        return None;
    };
    child.wait().ok()?.success().then(|| String::from_utf8(said).ok())?
}

/// Everything until the other end is closed. None when that takes too long.
fn heard(mut from: UnixStream, until: Instant) -> Option<Vec<u8>> {
    let (mut said, mut piece) = (Vec::new(), [0; 4096]);
    loop {
        let left = until.saturating_duration_since(Instant::now());
        if left.is_zero() {
            return None;
        }
        // macOS refuses this once the other end is closed, with what it wrote still to be read; and then a read does not wait
        let _ = from.set_read_timeout(Some(left));
        match from.read(&mut piece) {
            Ok(0) => return Some(said),
            Ok(n) => said.extend(&piece[..n]),
            Err(e) if e.kind() == ErrorKind::Interrupted => {}
            Err(_) => return None,
        }
    }
}

/// A moment on this machine's clock and calendar.
pub struct Local {
    pub year: i64,
    pub month: u32,
    pub day: u32,
    pub hour: u32,
    pub minute: u32,
    pub second: u32,
    /// Seconds east of UTC.
    pub offset: i64,
}

/// None for a moment outside the years 1 to 9999, where Python's datetime ends.
pub fn local(epoch: i64) -> Option<Local> {
    let mut tm = Tm { sec: 0, min: 0, hour: 0, mday: 0, mon: 0, year: 0, wday: 0, yday: 0, isdst: 0, gmtoff: 0, zone: std::ptr::null() };
    let t = c_long::try_from(epoch).ok()?;
    // SAFETY: both pointers are to live locals; the zone's name is never read.
    if unsafe { localtime_r(&t, &mut tm) }.is_null() {
        return None;
    }
    let year = tm.year as i64 + 1900;
    (1..=9999).contains(&year).then_some(Local { year, month: tm.mon as u32 + 1, day: tm.mday as u32, hour: tm.hour as u32, minute: tm.min as u32,
                                                 second: tm.sec as u32, offset: tm.gmtoff as i64 })
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Write;

    #[test]
    fn a_command_is_heard_to_its_end_or_not_at_all() {
        let sh = |text: &str| {
            let mut c = Command::new("/bin/sh");
            c.args(["-c", text]);
            c
        };
        let long = Duration::from_secs(20);
        assert_eq!(said_by(sh("printf a; sleep 0.1; printf b"), long), Some("ab".into()));
        let (ours, mut theirs) = UnixStream::pair().unwrap();
        theirs.write_all(b"a").unwrap();
        drop(theirs); // a command that has ended by the time it is heard
        assert_eq!(heard(ours, Instant::now() + long), Some(b"a".to_vec()));
        assert_eq!((said_by(sh("echo a; exit 3"), long), said_by(sh("printf '\\377'"), long), said_by(Command::new("/no/such"), long)), (None, None, None));
        let (start, short) = (Instant::now(), Duration::from_millis(200));
        assert_eq!((said_by(sh("printf a; exec sleep 9"), short), said_by(sh("exec sleep 9"), short)), (None, None));
        assert!(start.elapsed() < Duration::from_secs(5));
    }
}

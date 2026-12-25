//! The way back to Python: become postal/postal_service.py, with the same arguments, pid, pipes and environment. And whether that file is
//! still the one this program was made from, at the start and, for the two parts that live long, from then on.
use crate::log::say;
use crate::{Odd, state, sys, texts};
use std::env;
use std::ffi::OsString;
use std::fs;
use std::io;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

static OUT: AtomicBool = AtomicBool::new(false);

/// A request that consumes or sends is about to go out. From here on this process finishes alone: a second program would ask again.
pub fn point_of_no_return() {
    OUT.store(true, Ordering::Relaxed);
}

/// The checkout this program was built in: it is <checkout>/rust/target/ext/romp-mail. With no `..` and no link in its path, for a bus is
/// known among the processes by its command line.
fn checkout() -> Option<PathBuf> {
    let me = env::current_exe().ok()?;
    let checkout = me.ancestors().nth(4)?;
    Some(fs::canonicalize(checkout).unwrap_or_else(|_| checkout.into()))
}

/// The Python program as commands start it.
pub fn service() -> Option<PathBuf> {
    Some(checkout()?.join("bin/romp-postal-service"))
}

/// The file it is.
pub fn source() -> Option<PathBuf> {
    Some(checkout()?.join("postal/postal_service.py"))
}

/// The length of a file's bytes and their FNV-1a hash of 64 bits, as scripts/mail_texts.py has it.
pub fn fingerprint(bytes: &[u8]) -> String {
    let hash = bytes.iter().fold(0xCBF2_9CE4_8422_2325_u64, |h, b| (h ^ u64::from(*b)).wrapping_mul(0x100_0000_01B3));
    format!("{} {hash:016x}", bytes.len())
}

/// Whether the Python program beside this one is the one it was made from. Beside any other it does nothing itself; where there is none
/// at all it is out of step with nothing.
pub fn is_in_step() -> bool {
    match source().map(fs::read) {
        Some(Ok(bytes)) => fingerprint(&bytes) == texts::FINGERPRINT,
        Some(Err(e)) => e.kind() == io::ErrorKind::NotFound,
        None => false,
    }
}

/// A program's file, by the fingerprint of what it says.
struct Stamp {
    path: PathBuf,
    first: Option<String>,
    now: Option<String>,
    /// The file `now` was read from.
    seen: Option<(u64, i64, i64, u64)>,
}

impl Stamp {
    /// `first`: what the file is to say, None for what it says now.
    fn new(path: PathBuf, first: Option<&str>) -> Stamp {
        let mut stamp = Stamp { path, first: first.map(String::from), now: None, seen: None };
        stamp.look();
        if first.is_none() {
            stamp.first = stamp.now.clone();
        }
        stamp
    }

    /// Read the file if it is not the one that was read.
    fn look(&mut self) {
        let seen = fs::metadata(&self.path).ok().map(|m| (m.ino(), m.mtime(), m.mtime_nsec(), m.len()));
        if seen.is_some()
            && seen != self.seen
            && let Ok(bytes) = fs::read(&self.path)
        {
            (self.now, self.seen) = (Some(fingerprint(&bytes)), seen);
        }
    }

    /// Whether the file says something else now. One that cannot be read says nothing, then or now.
    fn has_changed(&mut self) -> bool {
        self.look();
        self.first.is_some() && self.now.is_some() && self.now != self.first
    }
}

/// The program that goes on in this one's place.
#[derive(PartialEq, Debug)]
pub enum Next {
    Python,
    /// The new build at this path.
    Rust(PathBuf),
}

/// The two programs' files, from this one's start on.
pub struct Programs {
    me: Stamp,
    python: Stamp,
    /// The build that was tried and not taken.
    refused: Option<String>,
}

impl Programs {
    /// The ones of this checkout. To be asked for before anything that takes time, or a build that lands during the start is not seen.
    pub fn here() -> Result<Programs, Odd> {
        let files = env::current_exe().ok().zip(source()).ok_or(Odd("no telling which checkout this is"))?;
        Ok(Programs::new(files.0, files.1))
    }

    pub fn new(me: PathBuf, python: PathBuf) -> Programs {
        Programs { me: Stamp::new(me, None), python: Stamp::new(python, Some(texts::FINGERPRINT)), refused: None }
    }

    /// None while this program is the one to run. So it is beside a new build that does not run, or was made from another
    /// postal_service.py: that one is tried again at the next look.
    pub fn next(&mut self) -> Option<Next> {
        let is_new = self.me.has_changed();
        // a file written just now may be half of one, and Python would end with it; so read first, and then ask how old it is
        let is_other = self.python.has_changed() && !is_fresh(&self.python.path);
        if is_new && self.is_fit() {
            return Some(Next::Rust(self.me.path.clone()));
        }
        if is_other {
            return Some(Next::Python);
        }
        if is_new && self.refused != self.me.now {
            self.refused = self.me.now.clone();
            say("the new build of romp-mail does not run, or was made from another postal_service.py: this one goes on, and looks again");
        }
        None
    }

    /// Whether the new build runs, and was made from the postal_service.py that is there now.
    fn is_fit(&self) -> bool {
        let mut command = Command::new(&self.me.path);
        command.arg("--fingerprint");
        let there = fs::read(&self.python.path).map(|bytes| fingerprint(&bytes));
        sys::said_by(command, Duration::from_secs(5)).is_some_and(|said| there.is_ok_and(|there| there == said.trim()))
    }
}

/// Whether a file was written within the last two seconds.
fn is_fresh(path: &Path) -> bool {
    let age = fs::metadata(path).and_then(|m| m.modified()).ok().and_then(|at| at.elapsed().ok());
    age.is_some_and(|age| age < Duration::from_secs(2))
}

/// The Python program as it can be started: by the interpreter `ensure` named (ROMP_MAIL_PYTHON), else by its own first line, which looks
/// for `python3`. Otherwise why not, for one that has something to lose by becoming a program that does not run.
pub fn program() -> Result<Command, String> {
    let service = service().ok_or("cannot tell which checkout this is")?;
    let not = |e: io::Error| format!("{} cannot be started: {e}", service.display());
    fs::File::open(&service).map_err(not)?;
    if let Some(python) = state::var("ROMP_MAIL_PYTHON").map(PathBuf::from).filter(|p| sys::can_run(p)) {
        let mut command = Command::new(python);
        command.arg(service);
        return Ok(command);
    }
    if !sys::can_run(&service) {
        return Err(not(io::ErrorKind::PermissionDenied.into()));
    }
    let path = env::var_os("PATH").unwrap_or_else(|| "/usr/bin:/bin".into());
    if !env::split_paths(&path).any(|dir| sys::can_run(&dir.join("python3"))) {
        return Err(format!("{} cannot be started: there is no python3 on PATH", service.display()));
    }
    Ok(Command::new(service))
}

/// Become the Python program. Returns, with an exit code, only when it cannot.
pub fn python(args: &[OsString]) -> i32 {
    if OUT.load(Ordering::Relaxed) {
        eprintln!("romp-mail: a request had already gone out, so it was not asked again");
        return 1;
    }
    let Some(service) = service() else {
        eprintln!("romp-mail: cannot tell which checkout this is");
        return 1;
    };
    // a command has nothing to lose by trying, whatever `program` says
    let mut program = program().unwrap_or_else(|_| Command::new(&service));
    program.args(args);
    eprintln!("romp-mail: {}", sys::exec(program));
    1
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_fingerprint_is_the_length_and_fnv_1a() {
        assert_eq!([&b""[..], b"a", b"foobar"].map(fingerprint), ["0 cbf29ce484222325", "1 af63dc4c8601ec8c", "6 85944171f73967e8"]);
    }

    #[test]
    fn a_program_has_changed_when_its_file_says_something_else() {
        let path = std::env::temp_dir().join(format!("romp-tests-stamp-{}", std::process::id()));
        fs::write(&path, "one").unwrap();
        let mut s = Stamp::new(path.clone(), None);
        assert!(!s.has_changed());
        fs::remove_file(&path).unwrap();
        assert!(!s.has_changed());
        fs::write(&path, "one").unwrap();
        assert!(!s.has_changed());
        assert!(Stamp::new(path.clone(), Some("another")).has_changed() && !Stamp::new(path.clone(), Some(&fingerprint(b"one"))).has_changed());
        fs::write(&path, "two!").unwrap();
        assert!(s.has_changed() && s.has_changed(), "and it still has at the next look, if this one came to nothing");
        fs::write(&path, "one").unwrap();
        assert!(!s.has_changed());
        fs::remove_file(&path).unwrap();
        assert!(!Stamp::new(path.clone(), None).has_changed());
    }
}

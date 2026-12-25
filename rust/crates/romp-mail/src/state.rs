//! Where the mail service lives: the state root and its files, the setting, the ports, the token. It reads the environment as the Python
//! program does when it is loaded, and leaves to that program (Odd) a value it would refuse, mint, mend or read some other way.
use crate::json::{Look, Value};
use crate::{Odd, handoff, py, sys, texts};
use std::env;
use std::fs;
use std::io::ErrorKind;
use std::os::unix::fs::MetadataExt;
use std::path::{Path, PathBuf};

pub const DEFAULT_PORT: u16 = 25302;
/// Numbers Python reads at load whatever the command is, so a bad one ends every command there.
const NUMBERS: [&str; 8] = ["ROMP_POSTAL_POLL", "ROMP_POSTAL_IDLE_GRACE", "ROMP_POSTAL_HEARTBEAT_TTL", "ROMP_POSTAL_RETRY", "ROMP_POSTAL_ORPHAN_GRACE",
                            "ROMP_POSTAL_STUCK_GRACE", "ROMP_POSTAL_WAKE_TIMEOUT", "ROMP_POSTAL_EXCHANGE_WAIT"];

/// A variable that is set and not empty.
pub fn var(name: &str) -> Option<String> {
    env::var(name).ok().filter(|v| !v.is_empty())
}

/// STATE/, where every part of romp keeps its files.
pub fn root() -> Result<PathBuf, Odd> {
    if ["ROMP_STATE_DIR", "XDG_STATE_HOME", "HOME"].iter().any(|n| env::var_os(n).is_some_and(|v| v.to_str().is_none())) {
        return Err(Odd("a state path that is not UTF-8"));
    }
    let home = var("HOME").ok_or(Odd("no HOME"))?;
    let given = var("ROMP_STATE_DIR").unwrap_or_else(|| var("XDG_STATE_HOME").unwrap_or(home + "/.local/state") + "/romp");
    Ok(PathBuf::from(py::path(&given)))
}

#[derive(Clone, Copy, PartialEq, Debug)]
pub enum Part {
    Clients,
    Mcp,
    Bus,
}

/// Whether STATE/rust-mail names `part`. No file, or no such word in it: that part runs the Python program. None for a file that is there
/// and cannot be read: a start takes that for no, and what runs already goes on.
pub fn setting(root: &Path, part: Part) -> Option<bool> {
    let word = match part {
        Part::Clients => "clients",
        Part::Mcp => "mcp",
        Part::Bus => "bus",
    };
    match fs::read(root.join("rust-mail")) {
        Ok(words) => Some(String::from_utf8(words).is_ok_and(|s| s.split_whitespace().any(|w| w == word))),
        Err(e) => (e.kind() == ErrorKind::NotFound).then_some(false),
    }
}

pub fn is_on(root: &Path, part: Part) -> bool {
    setting(root, part) == Some(true)
}

/// The door every start of every part goes through: the state root, when the setting names the part and postal_service.py is the one this
/// program was made from. Else the work is that file's.
pub fn enter(part: Part) -> Result<PathBuf, Odd> {
    let root = root()?;
    if !is_on(&root, part) {
        return Err(Odd("off"));
    }
    if !handoff::is_in_step() {
        return Err(Odd("postal_service.py is not the one this program was made from"));
    }
    Ok(root)
}

pub struct State {
    pub root: PathBuf,
    /// The bus's port on the loopback.
    pub port: u16,
    pub kernel_port: u16,
    pub token: String,
}

impl State {
    pub fn read() -> Result<State, Odd> {
        if NUMBERS.iter().any(|n| env::var_os(n).is_some_and(|v| v.to_str().and_then(number).is_none())) {
            return Err(Odd("a setting that is not a plain number"));
        }
        if env::vars_os().any(|(n, v)| n.to_string_lossy().eq_ignore_ascii_case("http_proxy") && !v.is_empty()) {
            return Err(Odd("a proxy, which Python asks even for the loopback"));
        }
        let root = root()?;
        let port = |v: Option<&str>| v.and_then(number).and_then(|n| u16::try_from(n).ok()).filter(|p| *p > 0).ok_or(Odd("a port that is not a plain number"));
        let bus = env::var_os("ROMP_POSTAL_PORT").map_or(Ok(DEFAULT_PORT), |v| port(v.to_str()))?;
        let kernel = ["ROMP_KERNEL_PORT", "ROMP_SERVE_PORT"].iter().find_map(|n| env::var_os(n).filter(|v| !v.is_empty())).map_or(Ok(29855), |v| port(v.to_str()))?;
        Ok(State { port: bus, kernel_port: kernel, token: token(&root)?, root })
    }

    pub fn postal(&self) -> PathBuf {
        self.root.join("postal")
    }

    pub fn base(&self) -> String {
        format!("http://{}:{}", texts::HOST, self.port)
    }

    /// The record of the port this bus bound, which the kernel dials: `{"port", "pid", "tok"}`.
    pub fn port_record(&self) -> Value {
        crate::json::object([("port", Value::Int(self.port.into())), ("pid", Value::Int(std::process::id().into())),
                             ("tok", Value::Str(sys::hex(&sha256(self.token.as_bytes())[..8])))])
    }
}

/// Decimal digits and nothing else: Python's int() also takes signs, spaces, underscores and other scripts' digits.
fn number(s: &str) -> Option<u64> {
    s.bytes().all(|b| b.is_ascii_digit()).then(|| s.parse().ok()).flatten()
}

/// The machine's serve token, from the environment or from a file that is plain, private and holds one. Python makes, tightens or
/// refuses anything else, under a lock; the file is only ever replaced whole, so reading it needs none.
fn token(root: &Path) -> Result<String, Odd> {
    let printable = |t: &str| t.bytes().all(|b| (0x21..0x7f).contains(&b)).then(|| t.to_string()).ok_or(Odd("a token no header can carry"));
    match env::var("ROMP_SERVE_TOKEN") {
        Ok(t) if !py::strip(&t).is_empty() => return printable(py::strip(&t)),
        Err(env::VarError::NotUnicode(_)) => return Err(Odd("a token that is not UTF-8")),
        _ => {}
    }
    let path = root.join("serve-token");
    let meta = fs::symlink_metadata(&path).map_err(|_| Odd("no token file to read"))?;
    if !meta.is_file() || meta.mode() & 0o7777 & !0o600 != 0 {
        return Err(Odd("a token file that is not plain and private"));
    }
    let text = fs::read_to_string(&path).map_err(|_| Odd("a token file that cannot be read"))?;
    let t = py::strip(&text);
    if t.is_empty() { Err(Odd("an empty token file")) } else { printable(t) }
}

/// Peer mode, the default: every machine runs its own bus (plans/postal-peer-buses.md).
pub fn peers_on() -> bool {
    env::var_os("ROMP_POSTAL_PEERS").is_none_or(|v| !matches!(py::strip(&v.to_string_lossy()).to_lowercase().as_str(), "0" | "off" | "false" | ""))
}

/// tempfile.gettempdir(), but for its trial of writing there.
fn temp_dir() -> String {
    let named = ["TMPDIR", "TEMP", "TMP"].iter().filter_map(|n| var(n)).chain(["/tmp", "/var/tmp", "/usr/tmp"].map(String::from));
    named.map(|d| normal(&d)).find(|d| Path::new(d).is_dir()).unwrap_or_else(|| "/tmp".into())
}

/// os.path.normpath.
fn normal(path: &str) -> String {
    let path = py::path(path);
    let rooted = path.starts_with('/');
    let mut out: Vec<&str> = Vec::new();
    for part in path.split('/').filter(|p| !p.is_empty()) {
        match (part, out.last()) {
            ("..", None) if rooted => {}
            ("..", Some(last)) if *last != ".." => drop(out.pop()),
            _ => out.push(part),
        }
    }
    let root = if path.starts_with("//") { "//" } else if rooted { "/" } else { "" };
    if out.is_empty() && !rooted { ".".into() } else { format!("{root}{}", out.join("/")) }
}

/// Which sign says that this process belongs to a test, or to a lab under a temporary directory, rather than to the machine.
pub fn test_sign(root: &Path) -> Option<String> {
    let root = normal(&root.to_string_lossy());
    if var("PYTEST_CURRENT_TEST").is_some() {
        return Some(texts::TEST_BY_PYTEST.into());
    }
    if root.contains(texts::TESTS_ROOT_MARK) {
        return Some(py::fill(texts::TEST_BY_RUNNER, &[&root]));
    }
    let under = format!("{root}/").starts_with(&format!("{}/", temp_dir().trim_end_matches('/'))) || root.starts_with("/tmp/");
    under.then(|| py::fill(texts::TEST_BY_TMP, &[&root]))
}

/// Why this process must not bind `port`, if it must not: under a test's sign only a port the run named as its own may be bound, and never
/// the machine's fixed one (postal_service.py's _fixed_port_refusal has the reasons). To be asked before every bind.
pub fn bind_refusal(root: &Path, port: u16) -> Option<String> {
    let named = env::var("ROMP_POSTAL_PORT").map(|v| py::strip(&v).to_string()).unwrap_or_default();
    refusal(&test_sign(root)?, &named, var(texts::OWN_PORT_MARK).is_some(), port)
}

fn refusal(sign: &str, named: &str, own: bool, port: u16) -> Option<String> {
    let word = port.to_string();
    if named == word && own && port != DEFAULT_PORT {
        return None;
    }
    let how = if named == DEFAULT_PORT.to_string() {
        texts::PORT_IS_DEFAULT.into()
    } else if named == word {
        py::fill(texts::PORT_NOT_OWN, &[named, texts::OWN_PORT_MARK])
    } else if !named.is_empty() {
        py::fill(texts::PORT_CHANGED, &[named, &word])
    } else {
        texts::PORT_UNNAMED.into()
    };
    Some(py::fill(texts::PORT_REFUSED, &[sign, &how, &word, texts::OWN_PORT_MARK]))
}

/// Whether the port record names this process, whose it is to remove at a clean end.
pub fn is_own_record(record: &Value) -> bool {
    record.get("pid") == Some(&Value::Int(std::process::id().into()))
}

pub fn sha256(data: &[u8]) -> [u8; 32] {
    // the fractional parts of the square and cube roots of the first primes, as FIPS 180-4 defines the constants
    let primes: Vec<u128> = (2u128..).filter(|n| (2..*n).take_while(|d| d * d <= *n).all(|d| n % d != 0)).take(64).collect();
    let root = |n: u128, power: u32| {
        let (mut lo, mut hi) = (0u128, 1u128 << 40);
        while hi - lo > 1 {
            let mid = (lo + hi) / 2;
            if mid.checked_pow(power).is_some_and(|p| p <= n) { lo = mid } else { hi = mid }
        }
        lo as u32
    };
    let k: Vec<u32> = primes.iter().map(|p| root(p << 96, 3)).collect();
    let mut h: Vec<u32> = primes[..8].iter().map(|p| root(p << 64, 2)).collect();
    let mut message = data.to_vec();
    message.push(0x80);
    while message.len() % 64 != 56 {
        message.push(0);
    }
    message.extend((data.len() as u64 * 8).to_be_bytes());
    for block in message.chunks(64) {
        let mut w: Vec<u32> = block.chunks(4).map(|b| u32::from_be_bytes([b[0], b[1], b[2], b[3]])).collect();
        for i in 16..64 {
            let (a, b) = (w[i - 15], w[i - 2]);
            let s0 = a.rotate_right(7) ^ a.rotate_right(18) ^ (a >> 3);
            let s1 = b.rotate_right(17) ^ b.rotate_right(19) ^ (b >> 10);
            w.push(w[i - 16].wrapping_add(s0).wrapping_add(w[i - 7]).wrapping_add(s1));
        }
        let mut v = h.clone();
        for i in 0..64 {
            let s1 = v[4].rotate_right(6) ^ v[4].rotate_right(11) ^ v[4].rotate_right(25);
            let choice = (v[4] & v[5]) ^ (!v[4] & v[6]);
            let t1 = v[7].wrapping_add(s1).wrapping_add(choice).wrapping_add(k[i]).wrapping_add(w[i]);
            let s0 = v[0].rotate_right(2) ^ v[0].rotate_right(13) ^ v[0].rotate_right(22);
            let majority = (v[0] & v[1]) ^ (v[0] & v[2]) ^ (v[1] & v[2]);
            v.rotate_right(1);
            v[4] = v[4].wrapping_add(t1);
            v[0] = t1.wrapping_add(s0).wrapping_add(majority);
        }
        h.iter_mut().zip(v).for_each(|(h, v)| *h = h.wrapping_add(v));
    }
    let mut out = [0; 32];
    out.chunks_mut(4).zip(h).for_each(|(o, h)| o.copy_from_slice(&h.to_be_bytes()));
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sha256_is_sha256() {
        let hex = |d: &[u8]| sys::hex(&sha256(d));
        assert_eq!(hex(b""), "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");
        assert_eq!(hex(b"abc"), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad");
        for (n, want) in [(55, "9f4390f8"), (56, "b35439a4"), (64, "ffe054fe"), (119, "31eba51c")] {
            assert!(hex(&vec![b'a'; n]).starts_with(want), "{n}");
        }
    }

    #[test]
    fn a_setting_that_cannot_be_read_is_not_one_that_is_off() {
        let root = env::temp_dir().join(format!("romp-tests-setting-{}", std::process::id()));
        fs::create_dir_all(&root).unwrap();
        let file = root.join("rust-mail");
        assert_eq!(setting(&root, Part::Bus), Some(false));
        for (words, want) in [(&b"clients\n bus"[..], true), (b"clients busy", false), (b"", false), (b"bus \xff", false)] {
            fs::write(&file, words).unwrap();
            assert_eq!(setting(&root, Part::Bus), Some(want), "{words:?}");
        }
        fs::remove_file(&file).unwrap();
        fs::create_dir(&file).unwrap(); // there, and no file to read
        assert_eq!(setting(&root, Part::Bus), None);
        fs::remove_dir_all(&root).unwrap();
    }

    #[test]
    fn a_test_binds_only_a_port_it_named_as_its_own() {
        assert!(test_sign(Path::new("/x/romp-tests-1/romp")).is_some() && test_sign(Path::new("/tmp/a/../b")).is_some());
        assert_eq!(refusal("S", "27201", true, 27201), None);
        for (named, own, port) in [("25302", true, 25302), ("27201", false, 27201), ("27202", true, 27201), ("", true, 27201), ("", true, 25302)] {
            assert!(refusal("S", named, own, port).is_some_and(|w| w.starts_with("S and") && w.contains(&format!("fixed bus port {port}."))), "{named} {own} {port}");
        }
    }

    #[test]
    fn paths_are_normal_as_pythons() {
        for (given, want) in [("/a/../b/./c", "/b/c"), ("/..", "/"), ("a/../..", ".."), ("a/..", "."), ("//a/", "//a")] {
            assert_eq!(normal(given), want);
        }
    }
}

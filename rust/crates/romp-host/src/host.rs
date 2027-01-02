use crate::journal::{GAP_TYPE, Journal, SEGMENT_BYTES};
use crate::json::{Raw, quote, word};
use crate::parked::{Parked, SELF_ANSWERED_KEPT};
use crate::sys::{self, PollFd, Reaped};
use std::collections::{BTreeSet, VecDeque};
use std::fs::File;
use std::io::{self, ErrorKind, Read, Write};
use std::os::fd::{AsRawFd, FromRawFd, RawFd};
use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
use std::os::unix::net::{UnixListener, UnixStream};
use std::os::unix::process::CommandExt;
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::path::{Path, PathBuf};
use std::rc::Rc;
use std::time::{SystemTime, UNIX_EPOCH};

pub const PROTOCOL: u32 = 1; // session_host.PROTOCOL_VERSION
const HEARTBEAT_S: f64 = 3.0;
const HOOK_SELF_ANSWER_S: f64 = 480.0;
/// A message written to the CLI counts as held by it for so long without a word of it.
const UNSPOKEN_S: f64 = 10.0;
const END_GRACE_S: f64 = 120.0;
const UNATTACHED_GRACE_S: f64 = 900.0;
const READER_BEHIND: u64 = 5000;
const EXIT_FLUSH_S: f64 = 2.0;
const REEXEC_DRAIN_S: f64 = 5.0;
const REEXEC_FLUSH_S: f64 = 30.0;
const REPLAY_HIGH: usize = 1 << 20; // a replay fills a connection's queue to here and waits for the kernel to read
const INPUT_CLOSED: &str = "the CLI is ending; its stdin is closed";
const REFUSED_ENDING: &str = "the CLI is ending"; // session_host.REEXEC_REFUSED_ENDING, which the kernel matches
const TERM: i32 = 15;
const KILL: i32 = 9;
const INT: i32 = 2;

fn now() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map_or(0.0, |d| d.as_secs_f64())
}

/// An error by the name Python gives it: never its text.
fn name(e: &io::Error) -> &'static str {
    match e.kind() {
        ErrorKind::BrokenPipe => "BrokenPipeError",
        ErrorKind::ConnectionReset => "ConnectionResetError",
        ErrorKind::NotFound => "FileNotFoundError",
        ErrorKind::PermissionDenied => "PermissionError",
        ErrorKind::TimedOut => "TimeoutError",
        _ => "OSError",
    }
}

fn num(v: f64) -> String {
    if v.fract() == 0.0 && v.abs() < 1e15 { format!("{v:.1}") } else { v.to_string() }
}

/// Bytes on their way out, oldest first.
#[derive(Default)]
struct Queue {
    parts: VecDeque<Vec<u8>>,
    at: usize,
    len: usize,
}

impl Queue {
    fn push(&mut self, b: Vec<u8>) {
        self.len += b.len();
        self.parts.push_back(b);
    }

    /// Write what the descriptor takes now. Ok(true): something went.
    fn write(&mut self, w: &mut impl Write) -> io::Result<bool> {
        let mut moved = false;
        while let Some(p) = self.parts.front() {
            match w.write(&p[self.at..]) {
                Ok(0) => return Err(ErrorKind::WriteZero.into()),
                Ok(n) => {
                    moved = true;
                    self.at += n;
                    self.len -= n;
                    if self.at == p.len() {
                        self.parts.pop_front();
                        self.at = 0;
                    }
                }
                Err(e) if e.kind() == ErrorKind::Interrupted => {}
                Err(e) if e.kind() == ErrorKind::WouldBlock => break,
                Err(e) => return Err(e),
            }
        }
        Ok(moved)
    }
}

/// Lines out of a stream's chunks. The bytes searched once are not searched again, however long the line grows.
#[derive(Default)]
struct Lines {
    buf: Vec<u8>,
    seen: usize,
}

impl Lines {
    /// Read what is there, at most `most` bytes; Ok(true) at the end of the stream.
    fn fill(&mut self, r: &mut impl Read, most: usize) -> io::Result<bool> {
        let mut chunk = [0u8; 65536];
        let mut got = 0;
        while got < most {
            match r.read(&mut chunk) {
                Ok(0) => return Ok(true),
                Ok(n) => {
                    self.buf.extend_from_slice(&chunk[..n]);
                    got += n;
                    if n < chunk.len() {
                        break;
                    }
                }
                Err(e) if e.kind() == ErrorKind::Interrupted => {}
                Err(e) if e.kind() == ErrorKind::WouldBlock => break,
                Err(e) => return Err(e),
            }
        }
        Ok(false)
    }

    /// The whole lines held, without their newlines.
    fn take(&mut self) -> Vec<Vec<u8>> {
        let mut out = Vec::new();
        let mut from = 0;
        while let Some(at) = self.buf[self.seen..].iter().position(|c| *c == b'\n') {
            out.push(self.buf[from..self.seen + at].to_vec());
            self.seen += at + 1;
            from = self.seen;
        }
        self.buf.drain(..from);
        self.seen = self.buf.len();
        if self.buf.is_empty() && self.buf.capacity() > 1 << 20 {
            self.buf = Vec::new(); // one large record does not keep its room for the session's life
        }
        out
    }
}

struct Client {
    id: u64,
    s: UnixStream,
    lines: Lines,
    out: Queue,
    broken: bool,
    closing: bool,
}

/// A replay under way on the attached connection.
struct Replay {
    next: u64,
    end: u64,
    ack: i64,
    live: Vec<(u64, Rc<str>)>, // what the CLI wrote meanwhile
}

enum In {
    Line(Vec<u8>),
    End,
}

enum Handover {
    /// The queues for the CLI and the disk empty first, until then.
    Flush(f64),
    /// Then the kernel's.
    Drain(f64),
}

struct Exit {
    code: Option<i32>,
    cause: String,
}

struct Host {
    // the spec
    spec_path: PathBuf,
    dir: PathBuf,
    sid: String,
    name: String,
    version: String,
    state: PathBuf,
    sock: PathBuf,
    login: String,
    launch: String,
    self_answer_s: f64,
    grace_s: f64,
    behind: u64,
    test_delay: f64,
    test_fault_at: Option<u64>,
    test_gap_fault: bool,
    test_small_buffers: bool,
    // the CLI
    pid: i32,
    start: String,
    spawned_at: String,
    fsid: String,
    stdin: Option<File>,
    stdout: Option<File>,
    stderr: Option<File>,
    outl: Lines,
    errl: Lines,
    to_cli: VecDeque<In>,
    to_cli_at: usize,
    reaped: Option<Option<i32>>,
    exit: Option<Exit>,
    // the records
    journal: Journal,
    waiting: VecDeque<(u64, Rc<str>, bool)>, // read, not yet on disk
    write_at: f64,
    read: u64,
    lost: BTreeSet<u64>,
    behind_said: bool,
    parked: Parked,
    // the turns
    inflight: i64,
    main_turns: i64,
    idle_since: f64,
    ending: Option<(f64, String)>,
    // the kernels
    me_start: String,
    listener: Option<UnixListener>,
    clients: Vec<Client>,
    made: u64,
    attached: Option<u64>,
    kernel: String,
    kernel_pid: Option<String>,
    replay: Option<Replay>,
    // the handover
    asked: Option<(String, String)>, // at the turn's end
    /// Messages the CLI has and has not begun: when each was written to it, or none once the CLI says it holds it (`command_lifecycle`).
    /// The next turn starts with one.
    queued: Vec<(String, Option<f64>)>,
    lifecycle: bool, // whether this CLI says so at all
    handover: Option<((String, String), Handover)>,
    beat_at: f64,
}

type Field<'a> = (&'a str, String);

fn text(k: &str, v: impl AsRef<str>) -> Field<'_> {
    (k, quote(v.as_ref()))
}

/// This process's start time as the host before it wrote it (identity.json: an exec keeps the pid and the time), or as the kernel
/// reads it where that is missing.
fn start_of(pid: u32, state: &Path) -> String {
    if let Ok(stat) = std::fs::read_to_string(format!("/proc/{pid}/stat")) {
        return stat.rsplit(')').next().and_then(|t| t.split_whitespace().nth(19)).unwrap_or("").to_string();
    }
    let mut c = std::process::Command::new("ps");
    c.args(["-o", "lstart=", "-p", &pid.to_string()]);
    if let Ok(zone) = std::fs::read_to_string(state.join("start-zone")) {
        c.env("TZ", zone.trim());
    }
    c.output().map(|o| String::from_utf8_lossy(&o.stdout).trim().to_string()).unwrap_or_default()
}

/// On Linux, whether the descriptors are the CLI's own pipes, by inode; elsewhere there is no table to read.
fn pipes_match(pid: i32, fds: [RawFd; 3]) -> bool {
    if !cfg!(target_os = "linux") {
        return true;
    }
    use std::os::unix::fs::MetadataExt;
    let ino = |p: String| std::fs::metadata(p).map(|m| m.ino()).ok();
    fds.iter().enumerate().all(|(n, fd)| {
        let (theirs, ours) = (ino(format!("/proc/{pid}/fd/{n}")), ino(format!("/proc/self/fd/{fd}")));
        theirs.is_some() && theirs == ours
    })
}

fn log_to(path: &Path, kind: &str, fields: &[Field]) {
    let mut row = format!("{{\"t\":{:.3},\"kind\":{}", now(), quote(kind));
    for (k, v) in fields {
        row.push_str(&format!(",\"{k}\":{v}"));
    }
    row.push_str("}\n");
    if let Ok(mut f) = std::fs::OpenOptions::new().create(true).append(true).open(path) {
        let _ = f.write_all(row.as_bytes());
    }
}

pub fn run(spec: &Path, handoff: &Path) -> i32 {
    let log = spec.parent().unwrap_or(Path::new(".")).join("host.log");
    log_to(&log, "host-started", &[("hostPid", std::process::id().to_string()), text("impl", "rust")]);
    let mut h = match Host::adopt(spec, handoff) {
        Ok(h) => h,
        Err(e) => {
            log_to(&log, "cli-adopt-failed", &[text("error", name(&e)), text("at", "romp-host")]);
            return 1;
        }
    };
    if let Err(e) = h.serve() {
        h.log("host-crashed", &[text("error", name(&e))]);
        return 1;
    }
    // a fault in one step is said and the host goes on: the CLI behind it is worth more than the step
    std::panic::set_hook(Box::new(|_| {}));
    let mut faults = 0;
    loop {
        match catch_unwind(AssertUnwindSafe(|| h.step())) {
            Ok(true) => faults = 0,
            Ok(false) => break,
            Err(_) => {
                faults += 1;
                h.log("host-fault", &[("n", faults.to_string())]);
                if faults > 100 {
                    h.log("host-crashed", &[text("error", "panic")]);
                    return 1;
                }
                std::thread::sleep(std::time::Duration::from_millis(20));
            }
        }
    }
    h.leave();
    0
}

impl Host {
    fn adopt(spec_path: &Path, handoff: &Path) -> io::Result<Host> {
        let bad = |what: &str| io::Error::new(ErrorKind::InvalidData, what.to_string());
        let spec_text = std::fs::read(spec_path)?;
        let spec = Raw::parse(&spec_text).filter(|r| r.is_object()).ok_or_else(|| bad("spec"))?;
        let h_text = std::fs::read(handoff)?;
        let h = Raw::parse(&h_text).filter(|r| r.is_object()).ok_or_else(|| bad("handoff"))?;
        let float = |r: Raw, k: &str| r.get(k).filter(|v| v.truthy()).and_then(Raw::number);
        let int = |r: Raw, k: &str| r.get(k).and_then(Raw::number).map(|v| v as i64);
        let dir = spec_path.parent().unwrap_or(Path::new(".")).to_path_buf();
        let sid = word(spec, "sid");
        let state = PathBuf::from(word(spec, "state_dir"));
        let pid = int(h, "cli_pid").filter(|p| *p > 0).ok_or_else(|| bad("pid"))? as i32;
        let fds = h.get("fds").ok_or_else(|| bad("fds"))?;
        let fd = |k: &str| int(fds, k).filter(|n| *n > 2).map(|n| n as RawFd).ok_or_else(|| bad("fds"));
        let fds = [fd("stdin")?, fd("stdout")?, fd("stderr")?];
        if !pipes_match(pid, fds) {
            return Err(bad("the handoff's descriptors are not the CLI's pipes"));
        }
        for f in fds {
            sys::nonblocking(f)?;
            sys::close_on_exec(f, true)?;
        }
        // SAFETY: the handover names three descriptors this process inherited and nothing else here owns (each was just checked open).
        let [stdin, stdout, stderr] = fds.map(|f| unsafe { File::from_raw_fd(f) });
        let mut journal = Journal::reopen(&dir, SEGMENT_BYTES)?;
        journal.acked = int(h, "acked").unwrap_or(-1);
        let me = std::process::id();
        let id_text = std::fs::read(dir.join("identity.json")).unwrap_or_default();
        let me_start = Raw::parse(&id_text).filter(|i| int(*i, "pid") == Some(me as i64)).map(|i| word(i, "start")).unwrap_or_default();
        let start = word(h, "cli_start");
        let fsid = [word(h, "fsid"), word(spec, "resume"), word(spec, "session_id")].into_iter().find(|s| !s.is_empty()).unwrap_or_default();
        let inflight = int(h, "inflight").unwrap_or(0);
        let t = now();
        let mut parked = Parked::default();
        parked.answered.extend(h.get("answered").map(Raw::items).unwrap_or_default().into_iter().map(Raw::word));
        for p in h.get("parked").map(Raw::items).unwrap_or_default() {
            if let (Some(r), Some(off)) = (p.get("record"), int(p, "offset")) {
                parked.park(&Rc::from(r.text()), off as u64, float(p, "t").unwrap_or(t), false);
            }
        }
        for a in h.get("self_answered").map(Raw::items).unwrap_or_default() {
            parked.self_answered.push((word(a, "rid"), word(a, "event"), float(a, "t").unwrap_or(t)));
        }
        let read = int(h, "read_count").filter(|n| *n > 0).map_or(journal.next, |n| n as u64);
        // the count and the files agree, or the disk lost a record's place that no file tells: the count goes on from the later of
        // the two, for a CLI that runs is worth more than the number of one record
        while journal.next < read {
            journal.note_gap(journal.next);
        }
        let read = journal.next;
        let named = word(spec, "name");
        let host = Host {
            spec_path: spec_path.to_path_buf(),
            name: if named.is_empty() { sid.chars().take(8).collect() } else { named },
            version: word(spec, "version"),
            sock: state.join("hosts").join(sid.chars().take(8).collect::<String>() + ".sock"),
            login: word(spec, "login"),
            launch: spec.get("launch").filter(|l| l.is_object()).map_or("null", Raw::text).to_string(),
            self_answer_s: float(spec, "hook_self_answer_s").unwrap_or(HOOK_SELF_ANSWER_S),
            grace_s: float(spec, "unattached_grace_s").unwrap_or(UNATTACHED_GRACE_S),
            behind: float(spec, "reader_behind_records").map_or(READER_BEHIND, |n| n as u64),
            test_delay: float(spec, "_test_journal_delay_s").unwrap_or(0.0),
            test_fault_at: int(spec, "_test_journal_fault_at").map(|n| n as u64),
            test_gap_fault: spec.get("_test_journal_gap_fault").is_some_and(Raw::truthy),
            test_small_buffers: spec.get("_test_socket_small_buffers").is_some_and(Raw::truthy),
            pid,
            start: if start.is_empty() { start_of(pid as u32, &state) } else { start },
            spawned_at: h.get("cli_spawned_at").map_or("null", Raw::text).to_string(),
            fsid,
            stdin: Some(stdin),
            stdout: Some(stdout),
            stderr: Some(stderr),
            outl: Lines::default(),
            errl: Lines::default(),
            to_cli: VecDeque::new(),
            to_cli_at: 0,
            reaped: None,
            exit: None,
            journal,
            waiting: VecDeque::new(),
            write_at: 0.0,
            read,
            lost: BTreeSet::new(),
            behind_said: false,
            parked,
            inflight,
            main_turns: int(h, "main_turns").unwrap_or(inflight),
            idle_since: t,
            ending: None,
            me_start: if me_start.is_empty() { start_of(me, &state) } else { me_start },
            listener: None,
            clients: Vec::new(),
            made: 0,
            attached: None,
            kernel: "null".into(),
            kernel_pid: None,
            replay: None,
            asked: None,
            queued: Vec::new(),
            lifecycle: false,
            handover: None,
            beat_at: t + HEARTBEAT_S,
            dir,
            sid,
            state,
        };
        let _ = std::fs::remove_file(handoff);
        Ok(host)
    }

    fn log(&self, kind: &str, fields: &[Field]) {
        log_to(&self.dir.join("host.log"), kind, fields);
    }

    /// The socket, then the lease: whoever reads the lease finds a listener.
    fn serve(&mut self) -> io::Result<()> {
        let _ = std::fs::write(self.dir.join("identity.json"), format!("{{\"pid\": {}, \"start\": {}}}", std::process::id(), quote(&self.me_start)));
        self.listen()?;
        self.log("socket-ready", &[text("sock", self.sock.file_name().unwrap_or_default().to_string_lossy())]);
        self.write_lease();
        self.log("reexeced", &[("cliPid", self.pid.to_string()), text("version", &self.version), ("journalNext", self.journal.next.to_string()),
                               ("readCount", self.read.to_string()), text("impl", "rust")]);
        Ok(())
    }

    fn listen(&mut self) -> io::Result<()> {
        if let Some(d) = self.sock.parent() {
            std::fs::create_dir_all(d)?;
        }
        let _ = std::fs::remove_file(&self.sock);
        let l = UnixListener::bind(&self.sock)?;
        l.set_nonblocking(true)?;
        std::fs::set_permissions(&self.sock, std::fs::Permissions::from_mode(0o600))?;
        self.listener = Some(l);
        Ok(())
    }

    fn write_lease(&mut self) {
        let fsid = if self.fsid.is_empty() { &self.sid } else { &self.fsid };
        let lease = format!(
            "{{\"fsid\": {}, \"holder\": {{\"impl\": \"rust\", \"kind\": \"host\", \"pid\": {}, \"start\": {}}}, \"name\": {}, \"pid\": {}, \"sid\": {}, \
             \"spawnedAt\": {}, \"start\": {}, \"t\": {}, \"version\": {}}}",
            quote(fsid), std::process::id(), quote(&self.me_start), quote(&self.name), self.pid, quote(&self.sid), self.spawned_at,
            quote(&self.start), now(), quote(&self.version));
        let dir = self.state.join("leases");
        let tmp = dir.join(format!("{}.json.{}.host.tmp", self.sid, std::process::id()));
        let done = std::fs::create_dir_all(&dir).and_then(|()| std::fs::write(&tmp, lease))
            .and_then(|()| std::fs::rename(&tmp, dir.join(format!("{}.json", self.sid))));
        if let Err(e) = done {
            let _ = std::fs::remove_file(&tmp);
            self.log("lease-write-failed", &[text("error", name(&e))]);
        }
    }

    // ── one turn of the loop ──

    fn step(&mut self) -> bool {
        let t = now();
        // what is due by the clock
        if t >= self.beat_at || self.beat_at - t > HEARTBEAT_S {
            self.beat_at = t + HEARTBEAT_S;
            self.write_lease();
        }
        let mut wake = self.beat_at;
        if self.attached.is_none() {
            for rid in self.parked.due(t, self.self_answer_s) {
                self.self_answer(&rid, t);
            }
            if let Some(d) = self.parked.next_due(self.self_answer_s) {
                wake = wake.min(d);
            }
        }
        match &self.ending {
            Some((d, _)) if t >= *d => {
                self.ending = Some((f64::INFINITY, "end-forced".into()));
                self.log("end-forced", &[("cliPid", self.pid.to_string())]);
                self.signal(KILL);
            }
            Some((d, _)) => wake = wake.min(*d),
            None if self.attached.is_none() && self.inflight == 0 => {
                if t - self.idle_since >= self.grace_s {
                    self.log("unattached-grace-expired", &[("idleS", format!("{:.1}", t - self.idle_since))]);
                    self.end(END_GRACE_S, "eof-grace");
                } else {
                    wake = wake.min(self.idle_since + self.grace_s);
                }
            }
            None => {}
        }
        if let Some(d) = self.write_journal(t) {
            wake = wake.min(d);
        }
        self.fill_replay();
        if let Some(d) = self.hand_over() {
            wake = wake.min(d);
        }
        if self.stdout.is_none() {
            // the stream ended: the CLI's exit follows, at once or nearly
            match sys::reap(self.pid) {
                Reaped::Running => wake = wake.min(t + 0.02),
                Reaped::Exit(c) => self.reaped = Some(Some(c)),
                Reaped::Unknown => self.reaped = Some(None),
            }
            if let Some(code) = self.reaped {
                self.exited(code);
                return false;
            }
        }

        // what is ready
        let ms = ((wake - t).max(0.0) * 1000.0).ceil().min(60_000.0) as i32;
        let held = self.handover.is_some();
        let mut fds = Vec::with_capacity(4 + self.clients.len());
        let mut want = |fd: RawFd, events| fds.push(PollFd { fd, events, revents: 0 });
        want(self.listener.as_ref().map_or(-1, AsRawFd::as_raw_fd), sys::IN);
        want(self.stdout.as_ref().filter(|_| !held).map_or(-1, AsRawFd::as_raw_fd), sys::IN);
        want(self.stderr.as_ref().map_or(-1, AsRawFd::as_raw_fd), sys::IN);
        want(self.stdin.as_ref().filter(|_| !self.to_cli.is_empty()).map_or(-1, AsRawFd::as_raw_fd), sys::OUT);
        for c in &self.clients {
            want(c.s.as_raw_fd(), if c.out.len > 0 && !c.broken { sys::IN | sys::OUT } else { sys::IN });
        }
        sys::wait(&mut fds, ms);

        if fds[1].revents != 0 {
            self.read_cli();
        }
        if fds[2].revents != 0 {
            self.read_stderr();
        }
        let ready: Vec<u64> = self.clients.iter().zip(&fds[4..]).filter(|(_, f)| f.revents & !sys::OUT != 0).map(|(c, _)| c.id).collect();
        for id in ready {
            self.read_client(id);
        }
        if fds[0].revents != 0 {
            self.accept();
        }
        self.feed_cli();
        self.send_out();
        true
    }

    fn send_out(&mut self) -> bool {
        let mut moved = false;
        for c in &mut self.clients {
            if c.out.len > 0 && !c.broken {
                match c.out.write(&mut c.s) {
                    Ok(m) => moved |= m,
                    Err(_) => c.broken = true, // its end of file follows
                }
            }
        }
        self.clients.retain(|c| !(c.closing && (c.broken || c.out.len == 0)));
        moved
    }

    fn accept(&mut self) {
        while let Some(Ok((s, _))) = self.listener.as_ref().map(UnixListener::accept) {
            if s.set_nonblocking(true).is_ok() {
                self.made += 1;
                self.clients.push(Client { id: self.made, s, lines: Lines::default(), out: Queue::default(), broken: false, closing: false });
            }
        }
    }

    // ── the CLI's output ──

    fn read_cli(&mut self) {
        let Some(f) = self.stdout.as_mut() else { return };
        match self.outl.fill(f, 1 << 20) {
            Ok(false) => {}
            Ok(true) => self.stdout = None,
            Err(e) => {
                self.log("cli-stream-ended", &[text("error", name(&e))]);
                self.stdout = None;
            }
        }
        let mut lines = self.outl.take();
        if self.stdout.is_none() && !self.outl.buf.is_empty() {
            lines.push(std::mem::take(&mut self.outl.buf));
        }
        for l in lines {
            self.record(&l);
        }
    }

    fn record(&mut self, line: &[u8]) {
        let Some(r) = Raw::parse(line).filter(|r| r.is_object()) else { return };
        let off = self.read;
        self.read += 1;
        let kind = r.get("type").and_then(Raw::string).unwrap_or_default();
        let rec: Rc<str> = Rc::from(r.text());
        self.waiting.push_back((off, rec.clone(), kind == "result"));
        self.track(r, &kind, &rec, off);
        if self.read - self.journal.next > self.behind && !self.behind_said {
            self.behind_said = true;
            self.log("reader-behind", &[("read", self.read.to_string()), ("journaled", self.journal.next.to_string())]);
            self.fault("reader-behind", "the journal lags the CLI's output");
        }
        match &mut self.replay {
            Some(p) => p.live.push((off, rec)),
            None => self.tell(out_frame(off, &rec)),
        }
    }

    fn track(&mut self, r: Raw, kind: &str, rec: &Rc<str>, off: u64) {
        let main = !r.get("parent_tool_use_id").is_some_and(Raw::truthy);
        match kind {
            "system" if word(r, "subtype") == "init" => {
                let sid = word(r, "session_id");
                if sid.is_empty() {
                    return;
                }
                if sid != self.fsid {
                    self.fsid = sid;
                    self.write_lease();
                }
                if self.main_turns == 0 && main {
                    self.main_turns = 1;
                }
            }
            // one result closes everything fed: the CLI folds what was queued into the running turn
            "result" => {
                self.inflight = 0;
                self.main_turns = 0;
                self.idle_since = now();
                if !self.holds_a_message() {
                    if let Some(target) = self.asked.take() {
                        self.begin_handover(target);
                    }
                } else if self.asked.is_some() {
                    // the next message starts now: a kernel that reconnects while its prompt hook is open has the CLI drop it
                    self.log("reexec-deferred", &[text("reason", "message-queued"), ("queued", self.queued.len().to_string())]);
                }
            }
            "command_lifecycle" => {
                let id = word(r, "command_uuid");
                self.lifecycle = true;
                self.queued.retain(|q| q.0 != id);
                if word(r, "state") == "queued" {
                    self.queued.push((id, None));
                }
            }
            "assistant" | "user" if !(kind == "user" && command_echo(r)) => {
                if self.inflight == 0 {
                    self.inflight = 1;
                    self.log("turn-reopened", &[("offset", off.to_string()), ("main", main.to_string())]);
                }
                if main && self.main_turns == 0 {
                    self.main_turns = 1;
                }
            }
            "control_request" => {
                let on = self.attached.is_some();
                self.parked.park(rec, off, now(), on);
                self.log("request-open", &[text("requestId", word(r, "request_id")),
                                           text("subtype", r.get("request").map(|q| word(q, "subtype")).unwrap_or_default()),
                                           ("attached", on.to_string())]);
            }
            "control_cancel_request" => {
                let rid = word(r, "request_id");
                if self.parked.cancel(&rid) {
                    self.log("request-cancelled", &[text("requestId", rid)]);
                }
            }
            _ => {}
        }
    }

    fn read_stderr(&mut self) {
        let Some(f) = self.stderr.as_mut() else { return };
        if self.errl.fill(f, 1 << 18).unwrap_or(true) {
            self.stderr = None;
        }
        let mut lines = self.errl.take();
        if self.stderr.is_none() && !self.errl.buf.is_empty() {
            lines.push(std::mem::take(&mut self.errl.buf));
        }
        if self.attached.is_some() {
            for l in lines {
                self.tell(format!("{{\"t\":\"stderr\",\"line\":{}}}", quote(&String::from_utf8_lossy(&l))));
            }
        }
    }

    /// Write what is waiting for the disk; when more is due only later (a test's slow disk), when.
    fn write_journal(&mut self, t: f64) -> Option<f64> {
        while !self.waiting.is_empty() {
            if self.test_delay > 0.0 {
                if self.write_at == 0.0 {
                    self.write_at = t + self.test_delay;
                }
                if t < self.write_at {
                    return Some(self.write_at);
                }
                self.write_at = 0.0;
            }
            let Some((off, rec, result)) = self.waiting.pop_front() else { break };
            let wrote = if self.test_fault_at == Some(off) { Err(io::Error::other("test seam")) } else { self.journal.append(&rec, result) };
            let e = match wrote {
                Ok(got) => {
                    if got != off {
                        self.log("journal-offset-drift", &[("expected", off.to_string()), ("got", got.to_string())]);
                    }
                    continue;
                }
                Err(e) => name(&e),
            };
            self.log("journal-write-failed", &[("offset", off.to_string()), text("error", e)]);
            self.lost.insert(off);
            self.fault("journal-write-failed", e);
            // a word in its place keeps the numbering; where that fails too the index alone does
            let marker = format!("{{\"type\":\"{GAP_TYPE}\",\"offset\":{off},\"error\":\"{e}\"}}");
            let marked = if self.test_gap_fault { Err(io::Error::other("test seam")) } else { self.journal.append(&marker, false) };
            if let Err(e2) = marked {
                self.log("journal-gap-unrecorded", &[("offset", off.to_string()), text("error", name(&e2))]);
                self.journal.note_gap(off);
            }
        }
        None
    }

    fn exited(&mut self, code: Option<i32>) {
        let cause = self.ending.as_ref().map_or("died".to_string(), |(_, c)| c.clone());
        self.log("cli-exited", &[("code", code.map_or("null".into(), |c| c.to_string())), text("cause", &cause)]);
        self.exit = Some(Exit { code, cause });
        // the disk takes the rest, and the attached kernel gets the tail and the word
        self.test_delay = if self.test_delay > 0.0 && self.waiting.len() as f64 * self.test_delay > EXIT_FLUSH_S { 0.0 } else { self.test_delay };
        while let Some(at) = self.write_journal(now()) {
            std::thread::sleep(std::time::Duration::from_secs_f64((at - now()).clamp(0.0, 1.0)));
        }
        let mut quiet_since = now();
        if self.replay.is_none() {
            self.tell(self.exit_frame());
        }
        while self.attached.is_some() && now() - quiet_since < EXIT_FLUSH_S {
            self.fill_replay(); // which says the exit itself at its end
            if self.send_out() {
                quiet_since = now();
            }
            let Some(c) = self.clients.iter().find(|c| Some(c.id) == self.attached) else { break };
            if c.broken || (c.out.len == 0 && self.replay.is_none()) {
                break;
            }
            sys::wait(&mut [PollFd { fd: c.s.as_raw_fd(), events: sys::OUT, revents: 0 }], 50);
        }
    }

    fn exit_frame(&self) -> String {
        let Some(x) = &self.exit else { return String::new() };
        format!("{{\"t\":\"exit\",\"code\":{},\"signal\":null,\"cause\":{}}}", x.code.map_or("null".into(), |c| c.to_string()), quote(&x.cause))
    }

    fn leave(&mut self) {
        let _ = std::fs::remove_file(self.state.join("leases").join(format!("{}.json", self.sid)));
        self.listener = None;
        let _ = std::fs::remove_file(&self.sock);
        self.log("host-exited", &[]);
    }

    // ── the CLI's input, its signals and its end ──

    fn feed_cli(&mut self) {
        while let Some(front) = self.to_cli.front() {
            let In::Line(b) = front else {
                self.stdin = None;
                self.to_cli.pop_front();
                continue;
            };
            let e: io::Error = match self.stdin.as_mut().map(|f| f.write(&b[self.to_cli_at..])) {
                Some(Ok(n)) if n > 0 => {
                    self.to_cli_at += n;
                    if self.to_cli_at == b.len() {
                        self.to_cli.pop_front();
                        self.to_cli_at = 0;
                    }
                    continue;
                }
                Some(Err(e)) if e.kind() == ErrorKind::WouldBlock => return,
                Some(Err(e)) if e.kind() == ErrorKind::Interrupted => continue,
                Some(Err(e)) => e,
                _ => ErrorKind::BrokenPipe.into(),
            };
            self.to_cli.pop_front();
            self.to_cli_at = 0;
            self.log("write-failed", &[text("error", name(&e))]);
            self.fault("write-failed", name(&e));
        }
    }

    /// Whether the CLI has a message it has not begun: one it says it holds, or one written to it a moment ago that it has said nothing of
    /// yet (a result closes the count of open turns over that one too). Of a line it never speaks of, ten seconds.
    fn holds_a_message(&self) -> bool {
        self.queued.iter().any(|(_, at)| at.is_none_or(|t| now() - t < UNSPOKEN_S))
    }

    fn queue_in(&mut self, data: String) {
        let obj = Raw::parse(data.as_bytes()).filter(|r| r.is_object());
        let kind = obj.map(|o| word(o, "type")).unwrap_or_default();
        if self.ending.is_some() {
            self.log("input-closed", &[text("line", kind)]);
            self.fault("input-closed", INPUT_CLOSED);
            return;
        }
        if let Some(o) = obj {
            if kind == "user" && opens_turn(o) {
                self.inflight += 1;
                self.main_turns += 1;
                let id = word(o, "uuid");
                if self.lifecycle && !id.is_empty() {
                    self.queued.retain(|q| q.0 != id);
                    self.queued.push((id, Some(now())));
                }
            } else if kind == "control_response" {
                let rid = o.get("response").map(|r| word(r, "request_id")).unwrap_or_default();
                if self.parked.answered.contains(&rid) {
                    self.log("late-answer-dropped", &[text("requestId", rid)]);
                    return;
                }
                self.parked.answer(&rid);
            }
        }
        let mut line = data.into_bytes();
        if line.last() != Some(&b'\n') {
            line.push(b'\n');
        }
        self.to_cli.push_back(In::Line(line));
    }

    /// A hook held this long with no kernel: the empty answer, which is what every hook romp registers says when it has nothing to say.
    fn self_answer(&mut self, rid: &str, t: f64) {
        let Some(o) = self.parked.open.iter().find(|o| o.rid == rid) else { return };
        let (event, held, since) = (o.event.clone(), o.t, o.alone_since.unwrap_or(t));
        let row = [text("requestId", rid), text("event", &event), text("callbackId", &o.callback), text("toolUseId", &o.tool_use),
                   ("parkedS", format!("{:.1}", t - since))];
        self.log("hook-self-answered", &row);
        let line = format!("{{\"type\":\"control_response\",\"response\":{{\"subtype\":\"success\",\"request_id\":{},\"response\":{{}}}}}}\n", quote(rid));
        self.to_cli.push_back(In::Line(line.into_bytes()));
        self.parked.answer(rid);
        if event == "Stop" {
            let kept = &mut self.parked.self_answered;
            kept.push((rid.to_string(), event, held));
            kept.drain(..kept.len().saturating_sub(SELF_ANSWERED_KEPT));
        }
    }

    /// Only ever this host's own child, and only until it is reaped (here, once its output ends): its pid is no one else's before.
    fn signal(&self, sig: i32) -> &'static str {
        if self.reaped.is_some() {
            return "gone";
        }
        match sys::signal(self.pid, sig) {
            Ok(()) => "sent",
            Err(e) if e.raw_os_error() == Some(sys::ESRCH) => "gone",
            Err(e) => {
                self.log("signal-failed", &[("sig", sig.to_string()), text("error", name(&e))]);
                "failed"
            }
        }
    }

    /// Close the CLI's input behind what is queued for it, and let it finish. A second end only ever comes sooner.
    fn end(&mut self, grace: f64, cause: &str) {
        let at = now() + grace;
        if let Some((d, _)) = &mut self.ending {
            if at < *d {
                *d = at;
                self.log("end-grace-shortened", &[("graceS", num(grace))]);
            }
            return;
        }
        self.ending = Some((at, cause.to_string()));
        self.log("end-requested", &[text("cause", cause), ("graceS", num(grace))]);
        self.to_cli.push_back(In::End);
    }

    // ── the kernels ──

    fn client(&mut self, id: u64) -> Option<&mut Client> {
        self.clients.iter_mut().find(|c| c.id == id)
    }

    fn send(&mut self, id: u64, frame: String) {
        if let Some(c) = self.client(id).filter(|c| !c.broken) {
            let mut b = frame.into_bytes();
            b.push(b'\n');
            c.out.push(b);
        }
    }

    /// To the attached kernel, if there is one.
    fn tell(&mut self, frame: String) {
        if let Some(id) = self.attached {
            self.send(id, frame);
        }
    }

    fn fault(&mut self, kind: &str, said: &str) {
        self.tell(format!("{{\"t\":\"fault\",\"kind\":{},\"text\":{}}}", quote(kind), quote(said)));
    }

    fn read_client(&mut self, id: u64) {
        let Some(c) = self.client(id) else { return };
        let gone = c.lines.fill(&mut c.s, 1 << 20).unwrap_or(true);
        for l in c.lines.take() {
            if let Some(f) = Raw::parse(&l).filter(|f| f.is_object())
                && !self.frame(id, f)
            {
                self.clients.retain(|c| c.id != id); // it said it leaves
                return;
            }
        }
        if gone {
            if self.attached == Some(id) {
                self.log("kernel-lost", &self.pid_field());
                self.detach();
            }
            self.clients.retain(|c| c.id != id);
        }
    }

    fn pid_field(&self) -> Vec<Field<'static>> {
        self.kernel_pid.iter().map(|p| ("kernelPid", p.clone())).collect()
    }

    /// One frame; false when the kernel detached.
    fn frame(&mut self, id: u64, f: Raw) -> bool {
        let here = self.attached == Some(id);
        match word(f, "t").as_str() {
            "attach" => {
                if self.attached.is_some() && !here {
                    let k = self.kernel.clone();
                    self.send(id, format!("{{\"t\":\"busy\",\"kernel\":{k}}}"));
                } else {
                    self.attach(id, f);
                }
            }
            "ping" => self.send(id, "{\"t\":\"pong\"}".into()),
            "reexec" => self.asked_to_hand_over(id, f),
            _ if !here => self.send(id, "{\"t\":\"fault\",\"kind\":\"not-attached\",\"text\":\"attach first\"}".into()),
            "in" => self.queue_in(word(f, "data")),
            "ack" => {
                if let Some(n) = f.get("offset").and_then(Raw::number) {
                    self.journal.ack(n as i64);
                }
            }
            "signal" => {
                let word = word(f, "sig");
                let sig = match word.to_uppercase().as_str() {
                    "INT" => INT,
                    "KILL" => KILL,
                    "TERM" => TERM,
                    _ => return true,
                };
                match self.signal(sig) {
                    "sent" => self.log("signalled", &[text("sig", word)]),
                    "gone" => self.log("signal-skipped", &[text("sig", word), text("reason", "the CLI has exited")]),
                    _ => {}
                }
            }
            "end" => self.end(f.get("grace").and_then(Raw::number).unwrap_or(END_GRACE_S), "end"),
            "detach" => {
                self.log("detached", &self.pid_field());
                self.detach();
                return false;
            }
            _ => {}
        }
        true
    }

    fn detach(&mut self) {
        self.attached = None;
        self.kernel = "null".into();
        self.kernel_pid = None;
        self.replay = None;
        self.journal.rest();
        let t = now();
        self.parked.detached(t);
        if self.inflight == 0 {
            self.idle_since = t;
        }
    }

    fn attach(&mut self, id: u64, f: Raw) {
        let k = f.get("kernel").filter(|k| k.is_object());
        self.kernel = k.map_or("{}", Raw::text).to_string();
        self.kernel_pid = k.and_then(|k| k.get("pid")).filter(|p| p.text() != "null").map(|p| p.text().to_string());
        let ack = f.get("ack").and_then(Raw::number).map_or(-1, |n| n as i64);
        self.attached = Some(id);
        self.parked.attached();
        let mut row = self.pid_field();
        row.extend([("ack", ack.to_string()), ("next", self.read.to_string())]);
        self.log("attached", &row);
        let ids = self.parked.open.iter().map(|o| quote(&o.rid)).collect::<Vec<_>>().join(",");
        let own = self.parked.self_answered.iter()
            .map(|(r, e, t)| format!("{{\"rid\":{},\"event\":{},\"t\":{}}}", quote(r), quote(e), num(*t))).collect::<Vec<_>>().join(",");
        let hello = format!(
            "{{\"t\":\"hello\",\"protocol\":{PROTOCOL},\"host\":{{\"pid\":{},\"start\":{},\"version\":{},\"impl\":\"rust\"}},\"cli\":{{\"pid\":{},\"start\":{},\
             \"fsid\":{},\"spawnedAt\":{},\"login\":{},\"launch\":{}}},\"journal\":{{\"next\":{}}},\"parked\":[{ids}],\"selfAnswered\":[{own}],\
             \"inflight\":{},\"inflightScope\":\"main\",\"exited\":{},\"ending\":{}}}",
            std::process::id(), quote(&self.me_start), quote(&self.version), self.pid, quote(&self.start), quote(&self.fsid), self.spawned_at,
            quote(&self.login), self.launch, self.read, self.main_turns, self.exit.is_some(), self.ending.is_some());
        self.send(id, hello);
        self.replay = Some(Replay { next: (ack + 1).max(0) as u64, end: self.read, ack, live: Vec::new() });
        self.fill_replay();
    }

    /// The records behind the attach, as fast as the kernel takes them: each from memory while it is not on disk, from the
    /// journal after. Then every request still open that the kernel's count says it has seen, and what came meanwhile.
    fn fill_replay(&mut self) {
        let Some(mut p) = self.replay.take() else { return };
        let Some(id) = self.attached else { return };
        let high = if self.test_small_buffers { 4096 } else { REPLAY_HIGH };
        while p.next < p.end {
            if self.client(id).is_none_or(|c| c.broken || c.out.len >= high) {
                self.replay = Some(p);
                return;
            }
            let off = p.next;
            p.next += 1;
            let held = self.waiting.front().filter(|w| w.0 <= off).and_then(|w| self.waiting.get((off - w.0) as usize)).map(|w| w.1.clone());
            if let Some(rec) = held.or_else(|| self.journal.read(off).map(Rc::from)) {
                self.send(id, out_frame(off, &rec));
            }
        }
        self.journal.rest();
        let again: Vec<String> = self.parked.open.iter().filter(|o| o.offset as i64 <= p.ack || self.lost.contains(&o.offset))
            .filter(|o| o.offset < p.end).map(|o| out_frame(o.offset, &o.record)).collect();
        for f in again.into_iter().chain(p.live.iter().map(|(off, rec)| out_frame(*off, rec))) {
            self.send(id, f);
        }
        if self.exit.is_some() {
            self.send(id, self.exit_frame());
        }
    }

    // ── the handover ──

    fn asked_to_hand_over(&mut self, id: u64, f: Raw) {
        let target = (word(f, "python"), word(f, "launcher"));
        let runs = |p: &str| std::fs::metadata(p).is_ok_and(|m| m.is_file() && m.permissions().mode() & 0o111 != 0);
        let no = if !runs(&target.0) {
            "no such interpreter"
        } else if !Path::new(&target.1).is_file() {
            "no such launcher"
        } else if self.stdout.is_none() {
            "no CLI to hand over"
        } else if self.ending.is_some() {
            REFUSED_ENDING
        } else if self.handover.is_some() {
            "a re-exec is in progress"
        } else if self.stdin.is_none() || self.stderr.is_none() {
            "the CLI's descriptors could not be confirmed"
        } else {
            ""
        };
        if !no.is_empty() {
            self.log("reexec-refused", &[text("reason", no)]);
            self.send(id, format!("{{\"t\":\"reexec\",\"ok\":false,\"reason\":{}}}", quote(no)));
        } else if self.inflight > 0 || self.holds_a_message() || !self.parked.open.is_empty() {
            self.asked = Some(target);
            self.log("reexec-deferred", &[("inflight", self.inflight.to_string())]);
            self.send(id, "{\"t\":\"reexec\",\"ok\":true,\"when\":\"at-turn-end\"}".into());
        } else {
            self.send(id, "{\"t\":\"reexec\",\"ok\":true,\"when\":\"now\"}".into());
            self.begin_handover(target);
        }
    }

    fn begin_handover(&mut self, target: (String, String)) {
        if self.ending.is_some() {
            self.log("reexec-dropped", &[text("reason", REFUSED_ENDING)]);
        } else if self.handover.is_none() {
            self.handover = Some((target, Handover::Flush(now() + REEXEC_FLUSH_S)));
        }
    }

    /// The handover's next step, taken when what it waits for has happened; else when to look again. While one is under way no
    /// record is taken off the CLI, so nothing the CLI writes can fall between this process and the next.
    fn hand_over(&mut self) -> Option<f64> {
        let t = now();
        let (target, stage) = self.handover.take()?;
        if self.ending.is_some() {
            self.log("reexec-dropped", &[text("reason", REFUSED_ENDING)]); // told to end meanwhile: this host sees it through
            return None;
        }
        let stage = match stage {
            Handover::Flush(by) if self.to_cli.is_empty() && self.waiting.is_empty() => Handover::Drain(by.min(t + REEXEC_DRAIN_S)),
            Handover::Flush(by) if t >= by => {
                self.hand_over_failed("TimeoutError", false);
                return None;
            }
            s => s,
        };
        let Handover::Drain(by) = stage else {
            let Handover::Flush(by) = stage else { unreachable!() };
            self.handover = Some((target, stage));
            return Some(by);
        };
        if !self.to_cli.is_empty() || !self.waiting.is_empty() {
            // the kernel sent a line while its own backlog drained: a line half written would be cut at the exec
            self.handover = Some((target, Handover::Flush(t + REEXEC_FLUSH_S)));
            return Some(t + REEXEC_FLUSH_S);
        }
        let owed = self.replay.is_some() || self.clients.iter().any(|c| c.out.len > 0 && !c.broken);
        if owed && t < by {
            self.handover = Some((target, stage));
            return Some(by);
        }
        // what the CLI wrote meanwhile would survive the exec in its pipe, but a turn that opens now is better not cut across:
        // it is read here, and the handover starts over behind it or waits for that turn's end
        let mut more = [PollFd { fd: self.stdout.as_ref().map_or(-1, AsRawFd::as_raw_fd), events: sys::IN, revents: 0 }];
        sys::wait(&mut more, 0);
        if more[0].revents != 0 {
            let read = self.read;
            self.read_cli();
            if self.stdout.is_none() {
                return None; // it is gone: there is nothing to hand over
            }
            if self.inflight == 0 && self.read > read && self.outl.buf.is_empty() {
                self.begin_handover(target);
                return Some(t);
            }
        }
        let pending = self.outl.buf.len();
        let why = if owed { "kernel-behind" } else if self.inflight > 0 || pending > 0 { "output-arriving" } else if !self.parked.open.is_empty() { "request-open" } else if self.holds_a_message() { "message-queued" } else { "" };
        if !why.is_empty() {
            self.log("reexec-deferred", &[text("reason", why), ("inflight", self.inflight.to_string()), ("pendingBytes", pending.to_string())]);
            self.asked = Some(target);
            return None;
        }
        if !self.journal.save_gaps() {
            self.hand_over_failed("OSError", false);
            return None;
        }
        let mut told = false;
        let e = self.exec(&target, &mut told);
        sys::ignore_broken_pipes();
        self.hand_over_failed(name(&e), told);
        None
    }

    /// Become the next host. Returns only when that failed.
    fn exec(&mut self, (program, launcher): &(String, String), told: &mut bool) -> io::Error {
        let (Some(i), Some(o), Some(e)) = (&self.stdin, &self.stdout, &self.stderr) else { return ErrorKind::BrokenPipe.into() };
        let fds = [i.as_raw_fd(), o.as_raw_fd(), e.as_raw_fd()];
        let mut answered: Vec<&String> = self.parked.answered.iter().collect();
        answered.sort();
        let parked = self.parked.open.iter().map(|p| format!("{{\"offset\":{},\"t\":{},\"record\":{}}}", p.offset, num(p.t), p.record)).collect::<Vec<_>>();
        let own = self.parked.self_answered.iter().map(|(r, e, t)| format!("{{\"rid\":{},\"event\":{},\"t\":{}}}", quote(r), quote(e), num(*t)));
        let handoff = format!(
            "{{\"cli_pid\":{},\"cli_start\":{},\"cli_spawned_at\":{},\"fsid\":{},\"fds\":{{\"stdin\":{},\"stdout\":{},\"stderr\":{}}},\"read_count\":{},\
             \"inflight\":{},\"main_turns\":{},\"acked\":{},\"parked\":[{}],\"answered\":[{}],\"self_answered\":[{}],\"version_from\":{},\"t\":{}}}",
            self.pid, quote(&self.start), self.spawned_at, quote(&self.fsid), fds[0], fds[1], fds[2], self.read, self.inflight, self.main_turns,
            self.journal.acked, parked.join(","), answered.into_iter().map(|a| quote(a)).collect::<Vec<_>>().join(","), own.collect::<Vec<_>>().join(","),
            quote(&self.version), now());
        let path = self.dir.join("reexec.json");
        let wrote = std::fs::OpenOptions::new().write(true).create(true).truncate(true).mode(0o600).open(&path)
            .and_then(|mut f| f.write_all(handoff.as_bytes()));
        if let Err(e) = wrote.and_then(|()| fds.iter().try_for_each(|f| sys::close_on_exec(*f, false))) {
            return e;
        }
        *told = self.attached.is_some();
        self.tell("{\"t\":\"reexec-now\"}".into());
        self.send_out();
        self.log("reexec", &[text("python", program), text("launcher", launcher), ("journalNext", self.journal.next.to_string())]);
        // the listener and the connections close with the exec; the CLI's three pipes stay
        std::process::Command::new(program).arg(launcher).arg(&self.spec_path).arg("--reexec").arg(&path).exec()
    }

    /// No handover: this host goes on as it was, and a kernel already told to reconnect gets the end of stream it waits for.
    fn hand_over_failed(&mut self, error: &str, told: bool) {
        self.log("reexec-failed", &[text("error", error)]);
        let _ = std::fs::remove_file(self.dir.join("reexec.json"));
        for f in [&self.stdin, &self.stdout, &self.stderr].into_iter().flatten() {
            let _ = sys::close_on_exec(f.as_raw_fd(), true);
        }
        self.fault("reexec-failed", error);
        if told && let Some(id) = self.attached {
            self.detach();
            if let Some(c) = self.client(id) {
                c.closing = true;
            }
        }
    }
}

fn out_frame(off: u64, rec: &str) -> String {
    format!("{{\"t\":\"out\",\"offset\":{off},\"data\":{rec}}}")
}

/// Whether a user line opens a turn the CLI will answer: one that carries text, not tool results alone.
fn opens_turn(o: Raw) -> bool {
    let Some(c) = o.get("message").and_then(|m| m.get("content")) else { return false };
    match c.string() {
        Some(s) => !s.trim().is_empty(),
        None => c.items().into_iter().any(|b| word(b, "type") == "text" && !word(b, "text").trim().is_empty()),
    }
}

/// Whether a user row is the CLI's own output for a control request (a model switch): no turn.
fn command_echo(o: Raw) -> bool {
    let Some(c) = o.get("message").and_then(|m| m.get("content")) else { return false };
    let t = c.string().unwrap_or_else(|| {
        c.items().into_iter().filter(|b| word(*b, "type") == "text").map(|b| word(b, "text")).collect::<Vec<_>>().join(" ")
    });
    t.trim_start().strip_prefix("<local-command-stdout>").is_some_and(|r| r.contains("</local-command-stdout>"))
}

//! The bus's times: its clock, how long it waits for each answer, the naps of its two loops. They are the system's and postal_service.py's
//! own, or, for a bus that runs under a test's sign on a test's port, what the test says over one connection:
//! tests/romp_mail_bus_harness.py has that protocol.
use super::gate::Gate;
use crate::state::{self, State};
use crate::texts;
use std::cell::Cell;
use std::io::{self, BufRead, BufReader, Write};
use std::net::{Ipv4Addr, TcpStream};
use std::path::Path;
use std::sync::{Condvar, Mutex, MutexGuard};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

#[derive(Clone, Copy, PartialEq)]
pub enum Limit {
    /// Each piece of a request's body.
    Body,
    Deliver,
    Healthz,
    Listing,
    /// Any other post to the kernel.
    Post,
    Tunnels,
}

const LIMITS: [(Limit, &str, f64); 6] = [(Limit::Body, "body", 30.0), (Limit::Deliver, "deliver", 12.0), (Limit::Healthz, "healthz", 2.0),
                                         (Limit::Listing, "listing", 6.0), (Limit::Post, "post", 2.0), (Limit::Tunnels, "tunnels", 3.0)];

#[derive(Clone, Copy)]
pub enum Loop {
    Retry,
    Monitor,
}

const LOOPS: [&str; 2] = ["retry", "monitor"];

/// A variable of a bus that a test drives, never of one that could be the machine's.
fn test_var(root: &Path, name: &str) -> Option<String> {
    let port = state::var("ROMP_POSTAL_PORT").filter(|p| *p != state::DEFAULT_PORT.to_string());
    state::test_sign(root).and(state::var(texts::OWN_PORT_MARK)).and(port).and(state::var(name))
}

/// The program a driven bus becomes in place of the checkout's own.
pub fn test_program(root: &Path) -> Option<String> {
    test_var(root, "ROMP_POSTAL_TEST_PROGRAM")
}

thread_local! {
    /// How far a driven thread's half-second naps have carried it ahead of the clock.
    static AHEAD: Cell<f64> = const { Cell::new(0.0) };
}

pub struct Clock {
    began: Instant,
    told: Option<Told>,
}

struct Told {
    script: Mutex<Script>,
    turned: Condvar,
    lines: Mutex<BufReader<TcpStream>>,
}

struct Script {
    now: f64,
    steady: f64,
    limits: [f64; LIMITS.len()],
    loops: [Turn; LOOPS.len()],
}

#[derive(Default, Clone, Copy)]
struct Turn {
    parked: bool,
    go: bool,
    ended: bool,
    every: f64,
}

impl Clock {
    /// The system's clock, or a test's once it has said `go`.
    pub fn open(st: &State) -> io::Result<Clock> {
        let Some(port) = test_var(&st.root, "ROMP_POSTAL_TEST_CONTROL") else { return Ok(Clock { began: Instant::now(), told: None }) };
        let port: u16 = port.parse().map_err(|_| io::ErrorKind::InvalidInput)?;
        let stream = TcpStream::connect((Ipv4Addr::LOCALHOST, port))?;
        let script = Script { now: system(), steady: system(), limits: LIMITS.map(|l| l.2), loops: Default::default() };
        let told = Told { script: Mutex::new(script), turned: Condvar::new(), lines: Mutex::new(BufReader::new(stream)) };
        told.say(&format!("hello {} rust", std::process::id()));
        while told.take(None) {}
        Ok(Clock { began: Instant::now(), told: Some(told) })
    }

    pub fn now(&self) -> f64 {
        self.told.as_ref().map_or_else(system, |t| t.script().now + AHEAD.get())
    }

    /// The seconds of a clock that nobody sets, for how long something has gone on.
    pub fn steady(&self) -> f64 {
        self.told.as_ref().map_or_else(|| self.began.elapsed().as_secs_f64(), |t| t.script().steady + AHEAD.get())
    }

    pub fn seconds(&self) -> i64 {
        self.now() as i64
    }

    pub fn limit(&self, which: Limit) -> Duration {
        let i = LIMITS.iter().position(|l| l.0 == which).unwrap_or(0);
        Duration::from_secs_f64(self.told.as_ref().map_or(LIMITS[i].2, |t| t.script().limits[i]))
    }

    /// A loop's sleep between two passes.
    pub fn nap(&self, which: Loop, seconds: u64) {
        let Some(t) = &self.told else { return std::thread::sleep(Duration::from_secs(seconds)) };
        let mut s = t.script();
        let i = which as usize;
        s.loops[i] = Turn { parked: true, every: seconds as f64, ..Turn::default() };
        t.turned.notify_all();
        while !s.loops[i].go {
            s = t.turned.wait(s).unwrap_or_else(|e| e.into_inner());
        }
        s.loops[i].go = false;
    }

    /// The half second between two looks of a wake.
    pub fn snooze(&self) {
        match &self.told {
            Some(_) => AHEAD.set(AHEAD.get() + 0.5),
            None => std::thread::sleep(Duration::from_millis(500)),
        }
    }

    /// The port listens: a test may go on, and from here on is answered while the bus works.
    pub fn up(&'static self, gate: &'static Gate) {
        if let Some(t) = &self.told {
            t.say("up");
            std::thread::spawn(move || {
                while t.take(Some(gate)) {}
            });
        }
    }

    /// That loop has made its last pass; returns once a test that waits for it knows.
    pub fn ended(&self, which: Loop) {
        if let Some(t) = &self.told {
            t.script().loops[which as usize].ended = true;
            t.turned.notify_all();
            std::thread::sleep(Duration::from_millis(100));
        }
    }
}

fn system() -> f64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map_or(0.0, |d| d.as_secs_f64())
}

impl Told {
    fn script(&self) -> MutexGuard<'_, Script> {
        self.script.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn say(&self, line: &str) {
        let _ = self.lines.lock().unwrap_or_else(|e| e.into_inner()).get_mut().write_all(format!("{line}\n").as_bytes());
    }

    /// Do one command and answer it: false after `go`. The end of the connection is the end of this process.
    fn take(&self, gate: Option<&Gate>) -> bool {
        let mut line = String::new();
        let read = self.lines.lock().unwrap_or_else(|e| e.into_inner()).read_line(&mut line);
        if !read.is_ok_and(|n| n > 0) {
            std::process::exit(3);
        }
        let words: Vec<&str> = line.split_whitespace().collect();
        let number = |i: usize| words.get(i).and_then(|w| w.parse::<f64>().ok()).unwrap_or(0.0);
        let mut answer = String::from("ok");
        match words[..] {
            ["go", ..] => return false,
            ["clock", ..] => {
                let mut s = self.script();
                (s.now, s.steady) = (number(1), number(if words.len() > 2 { 2 } else { 1 }));
            }
            ["limit", name, ..] => {
                if let Some(i) = LIMITS.iter().position(|l| l.1 == name) {
                    self.script().limits[i] = number(2);
                }
            }
            ["settle", ..] => gate.into_iter().for_each(Gate::settle),
            ["limits", ..] => {
                let loops = self.script().loops;
                LIMITS.iter().map(|l| (l.1, l.2)).chain((0..LOOPS.len()).map(|i| (LOOPS[i], loops[i].every))).for_each(|(n, v)| answer += &format!(" {n}={v}"));
            }
            [name, ..] => {
                if let Some(i) = LOOPS.iter().position(|l| *l == name) {
                    answer = self.turn(i);
                }
            }
            [] => {}
        }
        self.say(&answer);
        true
    }

    /// One pass of a loop, from its nap to its nap.
    fn turn(&self, i: usize) -> String {
        let still = |s| self.turned.wait_while(s, |s: &mut Script| !s.loops[i].parked && !s.loops[i].ended).unwrap_or_else(|e| e.into_inner());
        let mut s = still(self.script());
        if !s.loops[i].ended {
            s.loops[i].parked = false;
            s.loops[i].go = true;
            self.turned.notify_all();
            s = still(s);
        }
        if s.loops[i].ended { "ended".into() } else { format!("ok {}", s.loops[i].every) }
    }
}

//! What the bus has in its hands, so that it stops, or becomes another program, between two pieces of work and never inside one. A
//! request is work from when it is whole to when it is answered, and so is a push or a wake it started, and a pass of a loop.
use std::sync::{Condvar, Mutex, MutexGuard};
use std::time::{Duration, Instant};

#[derive(Default)]
pub struct Gate {
    held: Mutex<Held>,
    changed: Condvar,
}

#[derive(Default)]
struct Held {
    connections: usize,
    work: usize,
    shut: bool,
}

/// One piece of work, or one connection, until it is dropped.
pub struct Pass<'a> {
    gate: &'a Gate,
    is_work: bool,
}

impl Drop for Pass<'_> {
    fn drop(&mut self) {
        let mut h = self.gate.held();
        if self.is_work { h.work -= 1 } else { h.connections -= 1 }
        self.gate.changed.notify_all();
    }
}

impl Gate {
    fn held(&self) -> MutexGuard<'_, Held> {
        self.held.lock().unwrap_or_else(|e| e.into_inner())
    }

    /// New work, None when the bus takes none.
    pub fn enter(&self) -> Option<Pass<'_>> {
        let mut h = self.held();
        (!h.shut).then(|| {
            h.work += 1;
            Pass { gate: self, is_work: true }
        })
    }

    /// Work that goes on in another thread, for one who has a pass and so cannot be refused.
    pub fn also(&self) -> Pass<'_> {
        self.held().work += 1;
        Pass { gate: self, is_work: true }
    }

    pub fn connection(&self) -> Pass<'_> {
        self.held().connections += 1;
        Pass { gate: self, is_work: false }
    }

    pub fn is_shut(&self) -> bool {
        self.held().shut
    }

    /// Take no more work and wait for what there is to end: false, and open again, when it does not in `patience`. For the first quarter
    /// of that it waits for a quiet moment with the gate open, so that nobody is refused if it can be helped.
    pub fn close(&self, patience: Duration) -> bool {
        let start = Instant::now();
        let mut h = self.held();
        loop {
            let spent = start.elapsed();
            h.shut |= h.work == 0 || spent >= patience / 4;
            if h.work == 0 {
                return true;
            }
            if spent >= patience {
                h.shut = false;
                return false;
            }
            h = self.changed.wait_timeout(h, patience / 60).unwrap_or_else(|e| e.into_inner()).0;
        }
    }

    pub fn open(&self) {
        self.held().shut = false;
    }

    /// Wait until no connection is open and no work is under way.
    pub fn settle(&self) {
        drop(self.changed.wait_while(self.held(), |h| h.connections + h.work > 0));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn it_closes_between_two_pieces_of_work() {
        let g: &'static Gate = Box::leak(Box::default());
        let first = g.enter().unwrap();
        assert!(!g.close(Duration::from_millis(100)) && !g.is_shut());
        let waiting = std::thread::spawn(|| g.close(Duration::from_secs(20)));
        std::thread::sleep(Duration::from_millis(50));
        let second = g.also();
        drop(first);
        std::thread::sleep(Duration::from_millis(50));
        assert!(!waiting.is_finished());
        drop(second);
        assert!(waiting.join().unwrap());
        assert!(g.enter().is_none());
        g.open();
        let _c = g.connection();
        assert!(g.enter().is_some());
    }
}

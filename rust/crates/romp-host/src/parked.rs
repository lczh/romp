//! The control requests the CLI sent and nobody has answered (kernel/session_host.py's Parked).
use crate::json::{Raw, word};
use std::collections::HashSet;
use std::rc::Rc;

pub const SELF_ANSWERED_KEPT: usize = 16;

pub struct Open {
    pub rid: String,
    pub hook: bool,
    pub offset: u64,
    pub t: f64,
    pub callback: String,
    pub tool_use: String,
    pub event: String,
    pub record: Rc<str>,
    pub alone_since: Option<f64>,
}

#[derive(Default)]
pub struct Parked {
    pub open: Vec<Open>, // in the order they came, which is their offsets'
    pub answered: HashSet<String>,
    pub self_answered: Vec<(String, String, f64)>, // request, event, when the hold began
}

impl Parked {
    pub fn park(&mut self, record: &Rc<str>, offset: u64, now: f64, attached: bool) {
        let Some(r) = Raw::parse(record.as_bytes()) else { return };
        let rid = word(r, "request_id");
        if rid.is_empty() || self.answered.contains(&rid) {
            return;
        }
        let req = r.get("request");
        let of = |name: &str| req.map(|q| word(q, name)).unwrap_or_default();
        self.open.retain(|o| o.rid != rid);
        self.open.push(Open { hook: of("subtype") == "hook_callback", offset, t: now, callback: of("callback_id"), tool_use: of("tool_use_id"),
                              event: req.and_then(|q| q.get("input")).map(|i| word(i, "hook_event_name")).unwrap_or_default(),
                              record: record.clone(), alone_since: (!attached).then_some(now), rid });
        self.open.sort_by_key(|o| o.offset);
    }

    pub fn attached(&mut self) {
        self.open.iter_mut().for_each(|o| o.alone_since = None);
    }

    pub fn detached(&mut self, now: f64) {
        self.open.iter_mut().for_each(|o| {
            o.alone_since.get_or_insert(now);
        });
    }

    pub fn cancel(&mut self, rid: &str) -> bool {
        let n = self.open.len();
        self.open.retain(|o| o.rid != rid);
        self.open.len() < n
    }

    pub fn answer(&mut self, rid: &str) {
        self.cancel(rid);
        self.answered.insert(rid.to_string());
    }

    /// When the first hook held alone is to be answered here, if any is.
    pub fn next_due(&self, after: f64) -> Option<f64> {
        self.open.iter().filter(|o| o.hook).filter_map(|o| Some(o.alone_since? + after)).min_by(f64::total_cmp)
    }

    pub fn due(&self, now: f64, after: f64) -> Vec<String> {
        let mut d: Vec<(f64, &str)> = self.open.iter().filter(|o| o.hook)
            .filter_map(|o| Some((o.alone_since?, o.rid.as_str()))).filter(|(t, _)| now - t >= after).collect();
        d.sort_by(|a, b| a.0.total_cmp(&b.0).then(a.1.cmp(b.1)));
        d.into_iter().map(|(_, r)| r.to_string()).collect()
    }
}

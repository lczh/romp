//! A bus's start: what a stop in the middle of a write left behind is brought together with the message log.
use super::boxes::{LOG, Place, is_dir, is_file, names, place, why};
use super::wire::days;
use super::{Bus, Stop, say};
use crate::json::{Look, Value, given, loads, string};
use crate::py::{self, fill};
use crate::texts;
use std::collections::{HashMap, HashSet};
use std::fs::{self, File};
use std::io::{BufRead, BufReader, ErrorKind, Write};
use std::time::UNIX_EPOCH;

/// The seconds since 1970 a Date header names: `strptime(v, "%Y-%m-%dT%H:%M:%S%z")`.
fn seconds_of(date: &str) -> Option<i64> {
    let (day, time) = date.split_once('T')?;
    let number = |s: &str, most: usize| if s.len() <= most && s.bytes().all(|b| b.is_ascii_digit()) { s.parse::<i64>().ok() } else { None };
    let mut ymd = day.split('-');
    let (year, month, d) = (ymd.next().filter(|y| y.len() == 4).and_then(|y| number(y, 4))?, number(ymd.next()?, 2)?, number(ymd.next()?, 2)?);
    let sign = time.find(['+', '-', 'Z'])?;
    let (clock, zone) = time.split_at(sign);
    let mut hms = clock.split(':');
    let (h, m, s) = (number(hms.next()?, 2)?, number(hms.next()?, 2)?, number(hms.next()?, 2)?);
    let offset = match zone {
        "Z" => 0,
        _ => {
            let digits = zone[1..].replace(':', "");
            let part = |i: usize| digits.get(i..i + 2).and_then(|p| number(p, 2));
            let (oh, om, os) = (part(0)?, part(2)?, if digits.len() > 4 { part(4)? } else { 0 });
            if !matches!(digits.len(), 4 | 6) || oh > 23 || om > 59 || os > 59 {
                return None;
            }
            (oh * 3600 + om * 60 + os) * if zone.starts_with('-') { -1 } else { 1 }
        }
    };
    let since = days(year, u32::try_from(month).ok().filter(|m| (1..=12).contains(m))?, d as u32);
    let is_day = d >= 1 && super::wire::civil(since) == (year, month as u32, d as u32);
    (year >= 1 && is_day && ymd.next().is_none() && hms.next().is_none() && h < 24 && m < 60 && s < 60).then(|| since * 86400 + h * 3600 + m * 60 + s - offset)
}

/// The messages the log knows: sent, and ended by a bounce or a recall.
#[derive(Default)]
struct Ledger {
    sent: HashSet<String>,
    ended: HashSet<String>,
}

impl Bus {
    /// Each line of the message log, by itself: the log is long and nobody needs all of it at once. A log that is not there has none.
    pub fn log_lines(&self, mut each: impl FnMut(&str) -> Result<(), Stop>) -> Result<(), Stop> {
        let path = self.st.root.join("timeline").join(LOG);
        let file = match File::open(&path) {
            Err(e) if e.kind() == ErrorKind::NotFound => return Ok(()),
            opened => opened.map_err(|e| Stop::Fault(why(&e, &path)))?,
        };
        let (mut from, mut raw) = (BufReader::with_capacity(1 << 16, file), Vec::new());
        while from.read_until(b'\n', &mut raw).map_err(|e| Stop::Fault(py::errno(&e)))? > 0 {
            for line in py::lines(&py::newlines(String::from_utf8_lossy(&raw).into_owned())) {
                each(line)?;
            }
            raw.clear();
        }
        Ok(())
    }

    /// Make each mail-pending marker say what its inbox says.
    pub fn reconcile_markers(&self) {
        let boxes = is_dir(&self.mailroot()).and_then(|_| self.boxes());
        match boxes {
            Ok(boxes) => boxes.iter().for_each(|sid| self.mark(sid)),
            Err(e) => say(&fill(texts::RECONCILE_FAILED, &[e.text()])),
        }
    }

    /// The bus's one moment without a writer. A temporary file whose message was never published goes, and so does one whose message was,
    /// which then stays as it is; a sent row with no message anywhere is closed; a message in new/ without a row gets one; a recall that was
    /// cut before its row, which left the message in tmp/ under a name of its own, gets that.
    pub fn sweep_unfinished_writes(&self) -> Result<(), Stop> {
        let mut known = Ledger::default();
        // a log that cannot be read knows none of them
        let _ = self.log_lines(|line| {
            let Ok(row @ Value::Object(_)) = loads(line) else { return Ok(()) };
            let Some(id) = given(&row, "id").map(Look::str) else { return Ok(()) };
            match row.text("ev") {
                "sent" => drop(known.sent.insert(id)),
                "bounced" | "recall" => drop(known.ended.insert(id)),
                _ => {}
            }
            Ok(())
        });
        let (mut removed, mut closed, mut standing, mut recovered) = (0, 0, 0, 0);
        for sid in self.boxes().unwrap_or_default() {
            let mb = self.mailroot().join(&sid);
            let tmp = mb.join("tmp");
            for id in names(&tmp).unwrap_or_default().into_iter().filter(|n| matches!(is_file(&tmp.join(n)), Ok(true))) {
                if let Some(id) = id.strip_suffix(texts::RECALLED) {
                    if known.ended.contains(id) || self.row("recall", [("id", string(id)), ("box", string("new"))]) {
                        known.ended.insert(id.into());
                        let _ = fs::remove_file(tmp.join(id.to_string() + texts::RECALLED));
                    }
                    continue;
                }
                let there = [place(&mb.join("new").join(&id)), place(&mb.join("cur").join(&id))];
                let is_published = there.contains(&Place::Present);
                if !is_published && there.contains(&Place::Unreadable) {
                    say(&fill(texts::TEMP_UNKNOWN, &[&id, &sid]));
                    continue;
                }
                if let Err(e) = fs::remove_file(tmp.join(&id)) {
                    say(&fill(texts::TEMP_KEPT, &[&id, &sid, &why(&e, &tmp.join(&id))]));
                    continue;
                }
                removed += 1;
                if is_published {
                    standing += 1;
                    say(&fill(texts::TEMP_OF_PUBLISHED, &[&id, &sid]));
                    continue;
                }
                let is_closed = known.sent.contains(&id) && !known.ended.contains(&id) && self.close_row(&id, &sid);
                if is_closed {
                    closed += 1;
                    known.ended.insert(id.clone());
                }
                say(&fill(texts::TEMP_REMOVED, &[&id, &sid, if is_closed { texts::TEMP_CLOSED } else { "" }]));
            }
            recovered += self.rebuild_rows(&sid, &mut known)?;
        }
        let mut parts = Vec::new();
        if removed > 0 {
            parts.push(fill(texts::START_REMOVED, &[&removed.to_string(), &closed.to_string()]));
            if standing > 0 {
                parts.push(fill(texts::START_STANDING, &[&standing.to_string()]));
            }
        }
        if recovered > 0 {
            parts.push(fill(texts::START_RECOVERED, &[&recovered.to_string()]));
        }
        if !parts.is_empty() {
            self.notice(&fill(texts::START_NOTICE, &[&parts.join("; ")]));
        }
        Ok(())
    }

    /// What the last bus had in hand when it was stopped. The retry pass asks the kernel about it, but for what is settled: a claim with no
    /// exec row was cut before anybody was given the mail, and is unread again; a message with a bounced row is over; and one that is not
    /// in cur/ is back in new/, was never claimed, or is gone.
    pub fn undo_cut_claims(&self) -> Result<(), Stop> {
        let left: Vec<(String, Vec<String>)> = self.doubt_sids().into_iter().map(|sid| (sid.clone(), self.doubt_open(&self.lock(), &sid))).collect();
        if left.is_empty() {
            return Ok(());
        }
        let mut last: HashMap<String, &str> = HashMap::new(); // each message's last row of these three
        let read = self.log_lines(|line| {
            let Ok(row @ Value::Object(_)) = loads(line) else { return Ok(()) };
            if let Some(ev) = ["exec", "unexec", "bounced"].into_iter().find(|ev| *ev == row.text("ev")) {
                last.insert(row.get("id").map_or_else(|| "None".into(), Look::str), ev);
            }
            Ok(())
        });
        // without the log nobody knows, and all of it is asked about
        let is_known = read.is_ok() && place(&self.st.root.join("timeline").join(LOG)) == Place::Present;
        for (sid, ids) in left {
            let mb = self.mailroot().join(&sid);
            let mut over = Vec::new();
            for id in ids {
                let cur = mb.join("cur").join(&id);
                let row = if is_known { last.get(&id).copied().unwrap_or("unexec") } else { "" };
                if row == "unexec" && place(&cur) == Place::Present && fs::rename(&cur, mb.join("new").join(&id)).is_ok() {
                    self.mark(&sid);
                }
                if row == "bounced" || place(&cur) == Place::Missing {
                    over.push(id);
                }
            }
            self.doubt_forget(&self.lock(), &sid, &over);
        }
        Ok(())
    }

    /// The row of a message that was never published, whose names Python has in this order.
    fn close_row(&self, id: &str, sid: &str) -> bool {
        self.append([("to_id", string(sid)), ("why", string(texts::WHY_STOPPED_BEFORE_PUBLISH)), ("t", Value::Int(self.clock.seconds())), ("ev", string("bounced")),
                     ("id", string(id))])
    }

    /// A sent row for each message in new/ that has none, from its headers: how many.
    fn rebuild_rows(&self, sid: &str, known: &mut Ledger) -> Result<usize, Stop> {
        let new = self.mailroot().join(sid).join("new");
        let mut files: Vec<String> = names(&new).unwrap_or_default();
        files.retain(|n| matches!(is_file(&new.join(n)), Ok(true)));
        files.sort();
        let mut count = 0;
        for id in files.into_iter().filter(|id| !known.sent.contains(id) && !known.ended.contains(id)).collect::<Vec<_>>() {
            let path = new.join(&id);
            let Some(mail) = self.open_mail(&path, sid)? else {
                self.tell_aside();
                continue;
            };
            let written = || fs::metadata(&path).ok()?.modified().ok()?.duration_since(UNIX_EPOCH).ok().map(|d| d.as_secs() as i64);
            let t = seconds_of(mail.get("date").unwrap_or("")).or_else(written).unwrap_or_else(|| self.clock.seconds());
            let field = |name| mail.get(name).filter(|v| !v.is_empty());
            let body = mail.body.strip_suffix('\n').unwrap_or(&mail.body);
            let mut row = vec![("t", Value::Int(t)), ("ev", string("sent")), ("id", string(&id)), ("from", string(mail.get("from").unwrap_or("?"))),
                               ("from_id", string(mail.get("from-id").unwrap_or(""))), ("to_id", string(sid)), ("body", string(body)), ("recovered", Value::Bool(true))];
            row.extend(field("x-park").map(|_| ("park", Value::Bool(true))));
            row.extend(field("x-kind").map(|v| ("kind", string(v))));
            row.extend(field("x-relayed").map(|_| ("relayed", Value::Bool(true))));
            row.extend(field("x-relay-marker").map(|v| ("relayMarker", string(py::first(v, 64)))));
            row.push(("from_host", string(mail.get("x-from-host").unwrap_or(""))));
            row.extend(field("x-peer-mid").map(|v| ("originMid", string(v))));
            if !self.append(row) {
                say(&fill(texts::ROWLESS_STAYS, &[&id, sid]));
                continue;
            }
            count += 1;
            if let Some(origin) = field("x-peer-mid") {
                self.mark_seen(origin);
            }
            say(&fill(texts::ROWLESS_MENDED, &[&id, sid]));
            known.sent.insert(id);
        }
        Ok(count)
    }

    /// Another machine's message is here: the cross-host half reads this file before it takes one in again.
    fn mark_seen(&self, origin: &str) {
        let path = self.postal.join("peer-seen.jsonl");
        let opened = fs::OpenOptions::new().append(true).create(true).open(&path).map_err(|e| why(&e, &path));
        if let Err(why) = opened.and_then(|mut f| f.write_all(format!("{origin}\n").as_bytes()).map_err(|e| py::errno(&e))) {
            say(&fill(texts::SEEN_UNWRITTEN, &[&why]));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    // What CPython 3.12 answers.
    #[test]
    fn a_date_header_names_a_moment() {
        for (given, want) in [("2026-03-08T01:59:59-0800", Some(1772963999)), ("2026-03-01T10:05:00+0530", Some(1772339700)), ("2024-2-29T1:2:3Z", Some(1709168523)),
                              ("2026-02-29T01:00:00+0000", None), ("2026-03-01T24:00:00+0000", None), ("2026-03-01T10:00:60+0000", None), ("2026-03-01T10:00:00", None),
                              ("soon", None), ("", None), ("2026-03-01T10:00:00+00:00:30", Some(1772359170)), ("26-03-01T10:00:00+0000", None)] {
            assert_eq!(seconds_of(given), want, "{given}");
        }
    }
}

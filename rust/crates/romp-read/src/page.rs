//! The timeline page (kernel.build_timeline) from what only the kernel knows: of every living session its tree by reference, its live
//! row and the facts of its memory; of the ended ones, whose parses the kernel lets go, their lanes as kept. The bars, the marks, the
//! rows, the arrows and the band are made here, by the very questions that make them one at a time (`lane`, `row`, `timeline`).
use crate::{Answer, frame, get, list, text, truthy};
use romp_json::{Value, write_value};
use std::rc::Rc;

/// Why there is no page to hold against the kernel's.
pub enum Not {
    /// A file moved since the kernel read it.
    Raced,
    Refused(String),
}

fn no(why: &str) -> Not {
    Not::Refused(why.to_string())
}

/// What one question to a session is answered with, by `take`; a refusal says whose.
fn part<T>(sid: &str, mut a: Answer, take: impl FnOnce(&mut Answer) -> Option<T>) -> Result<T, Not> {
    match (a.entry, take(&mut a)) {
        _ if a.tree == "diff" => Err(Not::Refused(format!("{sid}: another tree: {}", a.why))),
        ("given", Some(v)) => Ok(v),
        ("raced", _) => Err(Not::Raced),
        _ if a.tree == "raced" => Err(Not::Raced),
        _ => Err(Not::Refused(format!("{sid}: {}", a.why))),
    }
}

fn with(base: &Value, more: Vec<(&str, Value)>) -> Value {
    let mut o = if let Value::Object(o) = base { o.clone() } else { vec![] };
    for (k, v) in more {
        match o.iter_mut().find(|(n, _)| n == k) {
            Some(e) => e.1 = v,
            None => o.push((k.to_string(), v)),
        }
    }
    Value::Object(o)
}

/// `ask`: what `frame::compose` is asked with, but for the lanes' rows, bars, marks and prompts; `sessions`, one each in the page's
/// order: `{"sid", "about", "lane", "row"}` of a living one, the questions `answer` takes with `lastT` and `compactions` left out of the
/// row's, or `{"sid", "kept": {"row", "bars", "marks", "prompts"}}`, for one that has ended or cannot be asked about.
pub fn page(ask: &Value, answer: &mut dyn FnMut(&Value) -> Answer, make: impl FnOnce(&Value, &frame::Page) -> Result<String, String>) -> Result<(String, usize), Not> {
    let (mut rows, mut turns, mut stood) = (Vec::new(), Vec::new(), 0);
    for one in list(get(ask, "sessions")) {
        let sid = text(get(one, "sid")).ok_or(no("a session without its id"))?;
        let kept = get(one, "kept");
        if *kept != Value::Null {
            rows.push(get(kept, "row").clone());
            let lane = frame::Lane::of(get(kept, "bars"), get(kept, "prompts")).and_then(|l| l.chosen(get(kept, "marks"))).map_err(Not::Refused)?;
            turns.push((sid, Rc::new(lane)));
            continue;
        }
        let about = get(one, "about");
        let lane = part(sid, answer(&with(about, vec![("lane", get(one, "lane").clone()), ("paged", Value::Bool(true))])), |a| {
            stood += a.stood;
            a.lane.take()
        })?;
        let fields = with(get(get(one, "row"), "row"), vec![("compactions", lane.compactions.clone())]);
        let row = with(get(one, "row"), vec![("lastT", lane.last_t.clone()), ("row", fields)]);
        rows.push(part(sid, answer(&with(about, vec![("row", row)])), |a| a.row.take())?);
        turns.push((sid, lane.lane.clone()));
    }
    let lanes = rows.iter().map(|r| Some((text(get(r, "id"))?, get(r, "name"), truthy(get(r, "live"))))).collect::<Option<_>>().ok_or(no("a row without its session"))?;
    let mut sessions = String::from("[");
    for (i, row) in rows.iter().enumerate() {
        if i > 0 {
            sessions.push_str(", ");
        }
        write_value(&mut sessions, row);
    }
    let page = frame::Page { lanes, turns, sessions: Some(sessions + "]"), ..frame::Page::default() };
    make(ask, &page).map(|text| (text, stood)).map_err(Not::Refused)
}

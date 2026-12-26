//! The timeline page (kernel.build_timeline) from what only the kernel knows: of every living session its tree by reference, its live
//! row and the facts of its memory; of the ended ones, whose parses the kernel lets go, their lanes as kept. The bars, the marks, the
//! rows, the arrows and the band are made here, by the very questions that make them one at a time (`lane`, `row`, `timeline`).
use crate::{Answer, frame, get, list, num, text, truthy};
use romp_json::Value;
use romp_views::record::Num;

/// kernel.JUDGE_CAP_LIMIT: of the captioner's marks this many of a lane.
const CAPTIONS: usize = 80;

/// Why there is no page to hold against the kernel's.
pub enum Not {
    /// A file moved since the kernel read it.
    Raced,
    Refused(String),
}

fn no(why: &str) -> Not {
    Not::Refused(why.to_string())
}

/// The part one question to a session is answered with; a refusal says whose.
fn part(sid: &str, a: Answer) -> Result<Value, Not> {
    match (a.entry, a.part) {
        _ if a.tree == "diff" => Err(Not::Refused(format!("{sid}: another tree: {}", a.why))),
        ("given", Some(t)) => romp_transcript::decode(t.as_bytes()).map_err(|e| no(e.reason())),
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
pub fn page(ask: &Value, logs: &mut frame::Logs, answer: &mut dyn FnMut(&Value) -> Answer) -> Result<Value, Not> {
    let t0 = num(get(ask, "t0")).ok_or(no("no horizon"))?;
    let since = |t: &Value| num(t).is_some_and(|t: Num| !t.py_lt(t0));
    let (mut rows, mut turns, mut marks, mut prompts) = (Vec::new(), Vec::new(), Vec::new(), Vec::new());
    for one in list(get(ask, "sessions")) {
        let sid = text(get(one, "sid")).ok_or(no("a session without its id"))?;
        let kept = get(one, "kept");
        if *kept != Value::Null {
            rows.push(get(kept, "row").clone());
            turns.push((sid.to_string(), get(kept, "bars").clone()));
            marks.extend(list(get(kept, "marks")).iter().cloned());
            if let Value::Object(p) = get(kept, "prompts") {
                prompts.extend(p.iter().cloned());
            }
            continue;
        }
        let about = get(one, "about");
        let made = part(sid, answer(&with(about, vec![("lane", get(one, "lane").clone())])))?;
        let [bars, _ends, last_t, compactions, captions, others, said] = list(&made) else { return Err(no("a lane of another shape")) };
        let fields = with(get(get(one, "row"), "row"), vec![("compactions", compactions.clone())]);
        let row = with(get(one, "row"), vec![("lastT", last_t.clone()), ("row", fields)]);
        rows.push(part(sid, answer(&with(about, vec![("row", row)])))?);
        turns.push((sid.to_string(), bars.clone()));
        // kernel._judging_assemble
        let captions: Vec<&Value> = list(captions).iter().filter(|m| since(get(m, "t"))).collect();
        marks.extend(captions[captions.len().saturating_sub(CAPTIONS)..].iter().map(|m| (*m).clone()));
        marks.extend(list(others).iter().filter(|p| list(p).first().is_some_and(since)).map(|p| list(p)[1].clone()));
        if let Value::Object(p) = said {
            prompts.extend(p.iter().cloned());
        }
    }
    let lanes = rows.iter().map(|r| Value::Array(vec![get(r, "id").clone(), get(r, "name").clone(), Value::Bool(truthy(get(r, "live")))])).collect();
    let given = with(get(ask, "frame"), vec![("sessions", Value::Array(rows))]);
    let ask = with(ask, vec![("sessions", Value::Null), ("lanes", Value::Array(lanes)), ("turns", Value::Object(turns)), ("marks", Value::Array(marks)),
                             ("prompts", Value::Object(prompts)), ("frame", given)]);
    frame::compose(logs, &ask).map_err(Not::Refused)
}

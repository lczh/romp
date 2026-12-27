//! The timeline's page for the kernel to send: what moved of it since the page it holds. The kernel keeps a page as it sends it, by the
//! entry (kernel._delta_parts: a bar, a judge's call, an arrow, each as text under its key), so it is told the entries. A lane none of
//! whose entries moved is named and no more.
use crate::frame::{self, Lane, Logs, Page};
use crate::{get, list, text};
use romp_json::{Value, dumps, write_str, write_value};
use std::collections::{HashMap, HashSet};
use std::rc::Rc;

/// kernel._DELTA_SEP.
const SEP: char = '\u{1f}';

enum Texts {
    Bars(Rc<Lane>),
    Own(Vec<String>),
}

/// A lane's entries of one collection: their keys, and their texts beside them.
struct Piece {
    lane: String,
    keys: Rc<Vec<String>>,
    texts: Texts,
}

impl Piece {
    fn texts(&self) -> Vec<&str> {
        match &self.texts {
            Texts::Bars(lane) if lane.each().len() == 0 => vec!["[]"], // an empty lane: one entry under its bare name
            Texts::Bars(lane) => lane.each().map(|(_, t)| t).collect(),
            Texts::Own(own) => own.iter().map(String::as_str).collect(),
        }
    }
}

/// The page drawn last, by its number.
pub struct Drawn {
    pub n: i64,
    colls: [Vec<Piece>; 3],
}

/// The collections by the names they have on the page.
const COLLS: [&str; 3] = ["turns", "judging", "messages"];

/// kernel._delta_split's keys: the lane and the id; without one, or where it is taken, the lane and the place, `from` entries being before.
fn keys<'a>(lane: &str, ids: impl Iterator<Item = Option<&'a str>>, from: usize) -> Rc<Vec<String>> {
    let mut taken: HashSet<String> = HashSet::new();
    ids.enumerate().map(|(i, id)| {
        let key = id.map(|id| format!("{lane}{id}")).filter(|k| !taken.contains(k)).unwrap_or_else(|| {
            (from + i..).map(|n| format!("{lane}#{n}")).find(|k| !taken.contains(k)).expect("one is free")
        });
        taken.insert(key.clone());
        key
    }).collect::<Vec<_>>().into()
}

fn named(sid: &str) -> Result<String, String> {
    if sid.contains(SEP) { Err("a lane's name with the separator".into()) } else { Ok(format!("{sid}{SEP}")) }
}

/// The page as `ask` has it, as text: `{"n", "base", "frame", "turns", "judging", "messages"}`. `frame` is the page without the three
/// collections; of each of those its lanes in order, `[name, keys, {key: text}]`, the texts being those the page `base` has not, or
/// `[name]` for one that is as it was there. `held`: the page the kernel says it has; where that is not the one drawn last, `base` is null
/// and everything goes.
pub fn draw(last: &mut Option<Drawn>, held: Option<i64>, logs: &mut Logs, ask: &Value, page: &Page) -> Result<String, String> {
    let made = frame::make(logs, ask, page)?;
    let base = last.take().filter(|d| Some(d.n) == held);
    let known: Vec<HashMap<&str, &Piece>> = (0..3).map(|i| base.as_ref().map_or_else(HashMap::new, |d| d.colls[i].iter().map(|p| (p.lane.as_str(), p)).collect())).collect();
    let (mut n, mut turns) = (0, Vec::with_capacity(page.turns.len()));
    for (sid, lane) in &page.turns {
        let name = named(sid)?;
        let as_was = known[0].get(name.as_str()).filter(|p| !lane.odd && matches!(&p.texts, Texts::Bars(l) if Rc::ptr_eq(l, lane)));
        let bars = lane.each();
        let count = bars.len().max(1);
        let keys = match as_was {
            Some(p) => p.keys.clone(),
            None if bars.len() == 0 => vec![name.clone()].into(),
            None => keys(&name, bars.map(|(id, _)| id), n),
        };
        turns.push(Piece { lane: name, keys, texts: Texts::Bars(lane.clone()) });
        n += count;
    }
    let (mut n, mut judging) = (0, Vec::with_capacity(made.judging.len()));
    for (sid, calls) in &made.judging {
        let name = named(sid)?;
        judging.push(Piece { keys: keys(&name, calls.iter().map(|c| text(get(c, "k"))), n), lane: name, texts: Texts::Own(calls.iter().map(dumps).collect()) });
        n += calls.len();
    }
    let ids = made.messages.iter().map(|m| text(get(m, "id")).filter(|t| !t.is_empty()));
    let messages = vec![Piece { lane: String::new(), keys: keys("", ids, 0), texts: Texts::Own(made.messages.iter().map(dumps).collect()) }];
    let colls = [turns, judging, messages];

    let next = last_number(held, base.as_ref()) + 1;
    let mut out = format!("{{\"n\": {next}, \"base\": {}, \"frame\": {{", base.as_ref().map_or("null".into(), |d| d.n.to_string()));
    for (i, k) in list(get(ask, "keys")).iter().filter_map(text).enumerate() {
        if i > 0 {
            out.push_str(", ");
        }
        write_str(&mut out, k);
        out.push_str(": ");
        match k {
            "now" => write_value(&mut out, get(ask, "now")),
            "turns" | "judging" => out.push_str("{}"),
            "messages" => out.push_str("[]"),
            "cmapGrad" => write_value(&mut out, &made.sweep),
            "sessions" if page.sessions.is_some() => out.push_str(page.sessions.as_deref().unwrap_or("")),
            k => write_value(&mut out, frame::given(ask, k)?),
        }
    }
    out.push('}');
    for (i, coll) in colls.iter().enumerate() {
        out.push_str(", ");
        write_str(&mut out, COLLS[i]);
        out.push_str(": [");
        for (j, p) in coll.iter().enumerate() {
            if j > 0 {
                out.push_str(", ");
            }
            piece(&mut out, p, known[i].get(p.lane.as_str()).copied());
        }
        out.push(']');
    }
    out.push('}');
    drop(known);
    *last = Some(Drawn { n: next, colls });
    Ok(out)
}

/// Past every number the kernel can hold.
fn last_number(held: Option<i64>, base: Option<&Drawn>) -> i64 {
    held.into_iter().chain(base.map(|d| d.n)).max().unwrap_or(0)
}

fn piece(out: &mut String, p: &Piece, was: Option<&Piece>) {
    out.push('[');
    write_str(out, &p.lane);
    let stood = |w: &Piece| Rc::ptr_eq(&w.keys, &p.keys) && matches!((&w.texts, &p.texts), (Texts::Bars(a), Texts::Bars(b)) if Rc::ptr_eq(a, b));
    if was.is_some_and(stood) {
        out.push(']');
        return;
    }
    let texts = p.texts();
    let old: HashMap<&str, &str> = was.map_or_else(HashMap::new, |w| w.keys.iter().map(String::as_str).zip(w.texts()).collect());
    let moved: Vec<usize> = (0..texts.len()).filter(|i| old.get(p.keys[*i].as_str()) != Some(&texts[*i])).collect();
    if moved.is_empty() && was.is_some_and(|w| w.keys == p.keys) {
        out.push(']');
        return;
    }
    out.push_str(", [");
    for (i, k) in p.keys.iter().enumerate() {
        if i > 0 {
            out.push_str(", ");
        }
        write_str(out, k);
    }
    out.push_str("], {");
    for (i, at) in moved.into_iter().enumerate() {
        if i > 0 {
            out.push_str(", ");
        }
        write_str(out, &p.keys[at]);
        out.push_str(": ");
        write_str(out, texts[at]);
    }
    out.push_str("}]");
}

//! What crosses to a browser of a page that is made anew at each change (kernel._send_slot and what it stands on): the frame whole the
//! first time, and after it only the entries that changed, by the keys each collection has. One `Build` is one page as made, shared by
//! all who look at it; a `Pane` is what one browser holds of it.
//!
//! The browser puts a delta together by rules of its own (kernel.py's `_shim`, applyDelta): it keeps its keys' order, drops the
//! deleted, adds the new in the order JavaScript lists a dict's keys. What it then holds is worked out here too, and the order goes
//! along only where it would come out otherwise.
use romp_json::{Value, dumps, write_str, write_value};
use std::cell::OnceCell;
use std::collections::{HashMap, HashSet};
use std::rc::Rc;

/// kernel._DELTA_SEP, _DELTA_MAX_FRACTION and _DEDUP_REPOST_S.
const SEP: char = '\u{1f}';
const MOST: f64 = 0.6;
const REPOST_S: f64 = 60.0;
/// The fields that tick with the clock: they ride along and are no change.
const CLOCK: [&str; 2] = ["now", "buildId"];

#[derive(Clone, Copy, PartialEq)]
enum Kind {
    /// A list, its items keyed by this field.
    List(&'static str),
    /// A dict of lists, the items keyed by the dict's key and this field.
    Lanes(&'static str),
}

/// A page that is sent so: its keyed collections, and those only a browser that asks for them by the piece takes so.
pub struct Slot {
    pub name: &'static str,
    base: &'static [(&'static str, Kind)],
    led: &'static [(&'static str, Kind)],
}

pub const BARS: Slot = Slot { name: "bars", base: &[("turns", Kind::Lanes("id")), ("judging", Kind::Lanes("k")), ("messages", Kind::List("id"))], led: &[] };
pub const FEED: Slot = Slot { name: "feed", base: &[("asks", Kind::List("itemId"))], led: &[("ledgers", Kind::List("sid"))] };

/// A collection's entries as JSON, by key and in order.
#[derive(Default)]
struct Split {
    order: Vec<Rc<str>>,
    texts: Vec<Rc<str>>,
    at: HashMap<Rc<str>, usize>,
}

impl PartialEq for Split {
    fn eq(&self, b: &Split) -> bool {
        self.order == b.order && self.texts == b.texts
    }
}

impl Split {
    /// Under its key, or, without one or where it is taken, under its place.
    fn put(&mut self, key: Option<String>, v: &Value, lane: &str) {
        let key = key.filter(|k| !self.at.contains_key(k.as_str())).unwrap_or_else(|| {
            (self.order.len()..).map(|n| format!("{lane}#{n}")).find(|k| !self.at.contains_key(k.as_str())).expect("one is free")
        });
        let key: Rc<str> = key.into();
        self.at.insert(key.clone(), self.order.len());
        self.order.push(key);
        self.texts.push(dumps(v).into());
    }

    fn get(&self, key: &str) -> Option<&Rc<str>> {
        self.at.get(key).map(|i| &self.texts[*i])
    }
}

/// Why a page is not made here though Python makes it: a key no romp page has.
pub type Refused = String;

/// `str(v)` of a key's value; None for one that is no key.
fn key(item: &Value, field: &str, lane: &str) -> Result<Option<String>, Refused> {
    let Value::Object(o) = item else { return Ok(None) };
    Ok(match o.iter().find(|(k, _)| k == field).map(|(_, v)| v) {
        None | Some(Value::Null) => None,
        Some(Value::Str(s)) if s.is_empty() => None,
        Some(Value::Str(s)) => Some(format!("{lane}{s}")),
        Some(Value::Int(i)) => Some(format!("{lane}{i}")),
        Some(_) => return Err(format!("a {field} that is no text")),
    })
}

/// None: a value of another shape than the collection has, and the page crosses whole.
fn split(kind: Kind, v: &Value) -> Result<Option<Split>, Refused> {
    let mut out = Split::default();
    match (kind, v) {
        (Kind::List(field), Value::Array(items)) => {
            for it in items {
                out.put(key(it, field, "")?, it, "");
            }
        }
        (Kind::Lanes(field), Value::Object(lanes)) => {
            for (name, v) in lanes {
                if name.contains(SEP) {
                    return Ok(None);
                }
                let lane = format!("{name}{SEP}");
                match v {
                    Value::Array(items) if !items.is_empty() => {
                        for it in items {
                            out.put(key(it, field, &lane)?, it, &lane);
                        }
                    }
                    v => out.put(Some(lane.clone()), v, ""), // an empty lane: one entry under its bare name
                }
            }
        }
        _ => return Ok(None),
    }
    Ok(Some(out))
}

/// A page taken apart: its collections and the remainder.
pub struct Parts {
    colls: Vec<(&'static str, Kind, Split)>,
    rest: Vec<(String, Value)>,
    /// The remainder without its clock, keys in order: what says whether it changed.
    rest_sig: String,
}

impl PartialEq for Parts {
    fn eq(&self, b: &Parts) -> bool {
        self.rest_sig == b.rest_sig && self.colls.len() == b.colls.len() && self.colls.iter().zip(&b.colls).all(|(x, y)| x.0 == y.0 && x.2 == y.2)
    }
}

/// The value with the keys of its dicts in order, as `sort_keys` writes them.
fn sorted(v: &Value) -> Value {
    match v {
        Value::Array(a) => Value::Array(a.iter().map(sorted).collect()),
        Value::Object(o) => {
            let mut o: Vec<_> = o.iter().map(|(k, v)| (k.clone(), sorted(v))).collect();
            o.sort_by(|a, b| a.0.cmp(&b.0));
            Value::Object(o)
        }
        v => v.clone(),
    }
}

fn without_clock(o: &[(String, Value)]) -> String {
    dumps(&sorted(&Value::Object(o.iter().filter(|(k, _)| !CLOCK.contains(&k.as_str())).cloned().collect())))
}

fn parts(slot: &Slot, page: &[(String, Value)], led: bool) -> Result<Option<Parts>, Refused> {
    let there = |n: &str| page.iter().find(|(k, _)| k == n).map(|(_, v)| v);
    let more = slot.led.iter().filter(|(n, _)| led && there(n).is_some());
    let mut colls = Vec::new();
    for (name, kind) in slot.base.iter().chain(more) {
        match split(*kind, there(name).unwrap_or(&Value::Null))? {
            Some(s) => colls.push((*name, *kind, s)),
            None => return Ok(None),
        }
    }
    let rest: Vec<_> = page.iter().filter(|(k, _)| !colls.iter().any(|(n, _, _)| n == k)).cloned().collect();
    let rest_sig = without_clock(&rest);
    Ok(Some(Parts { colls, rest, rest_sig }))
}

/// A page as made once, and what its readers share of it.
pub struct Build {
    slot: &'static Slot,
    page: Vec<(String, Value)>,
    /// With the led collections by the piece: what the page's signature is made of. None: it cannot be keyed.
    parts: Option<Rc<Parts>>,
    /// With them in the remainder, for a browser that does not take them so.
    plain: OnceCell<Option<Rc<Parts>>>,
    whole: OnceCell<String>,
    /// Its signature where it has no parts.
    text_sig: Rc<str>,
}

/// What a browser was sent last, to be compared.
#[derive(Clone, PartialEq)]
enum Sig {
    Parts(Rc<Parts>),
    Text(Rc<str>),
    /// A page sent past an undo's floor, by its build: never the same as another.
    Floor(Box<Sig>, i64, Option<i64>),
}

impl Build {
    pub fn new(slot: &'static Slot, page: Value) -> Result<Build, Refused> {
        let Value::Object(page) = page else { return Err("a page that is no dict".into()) };
        let made = parts(slot, &page, true)?.map(Rc::new);
        let b = Build { slot, parts: made, plain: OnceCell::new(), whole: OnceCell::new(), text_sig: "".into(), page };
        if b.parts.is_some() {
            return Ok(b);
        }
        let _ = b.text();
        let sig = if b.page.iter().any(|(k, _)| CLOCK.contains(&k.as_str())) { without_clock(&b.page) } else { b.text().to_string() };
        Ok(Build { text_sig: sig.into(), ..b })
    }

    /// The page whole, written the first time it goes.
    pub fn text(&self) -> &str {
        self.whole.get_or_init(|| {
            let mut out = String::from("{");
            for (i, (k, v)) in self.page.iter().enumerate() {
                if i > 0 {
                    out.push_str(", ");
                }
                write_str(&mut out, k);
                out.push_str(": ");
                write_value(&mut out, v);
            }
            out + "}"
        })
    }

    /// kernel._wire_len: its length once written, before that the entries' and the remainder's.
    fn len(&self) -> usize {
        match (self.whole.get(), &self.parts) {
            (None, Some(p)) => p.colls.iter().flat_map(|(_, _, s)| &s.texts).map(|t| t.len()).sum::<usize>() + p.rest_sig.len(),
            _ => self.text().len(),
        }
    }

    fn sig(&self) -> Sig {
        self.parts.as_ref().map_or_else(|| Sig::Text(self.text_sig.clone()), |p| Sig::Parts(p.clone()))
    }

    fn has(&self, name: &str) -> bool {
        self.page.iter().any(|(k, _)| k == name)
    }

    fn plain(&self) -> Result<Option<Rc<Parts>>, Refused> {
        if self.plain.get().is_none() {
            let p = parts(self.slot, &self.page, false)?.map(Rc::new);
            let _ = self.plain.set(p);
        }
        Ok(self.plain.get().expect("just set").clone())
    }
}

/// A collection as a browser holds it: its entries, and the order it has them in.
struct Coll {
    name: &'static str,
    of: Rc<Parts>,
    order: Vec<Rc<str>>,
}

impl Coll {
    fn split(&self) -> &Split {
        &self.of.colls.iter().find(|c| c.0 == self.name).expect("held from these parts").2
    }
}

struct Held {
    rev: i64,
    rest: Rc<Parts>,
    colls: Vec<Coll>,
    at: f64,
}

/// One browser's view of one page.
#[derive(Default)]
pub struct Pane {
    /// It takes deltas; it takes the led collections by the piece.
    pub delta: bool,
    pub led: bool,
    /// It could not apply the last delta: the next goes whole.
    pub resync: bool,
    /// The build an undo has to be past before this browser is shown the page as settled.
    pub floor: Option<i64>,
    held: Option<Held>,
    sent: Option<(Sig, f64)>,
}

/// What goes to the browser.
#[derive(Debug, PartialEq)]
pub enum Out {
    Nothing,
    Whole,
    Delta(String),
}

/// The order JavaScript lists new keys of a dict in: the array indices among them first, by number.
fn js_order(keys: Vec<Rc<str>>) -> Vec<Rc<str>> {
    let index = |k: &str| {
        let plain = !k.is_empty() && k.len() <= 10 && k.bytes().all(|b| b.is_ascii_digit()) && (k == "0" || !k.starts_with('0'));
        k.parse::<u64>().ok().filter(|n| plain && *n < 4_294_967_295)
    };
    let (mut idx, rest): (Vec<_>, Vec<_>) = keys.into_iter().partition(|k| index(k).is_some());
    idx.sort_by_key(|k| index(k));
    idx.into_iter().chain(rest).collect()
}

/// kernel._client_order: what the browser makes of a delta that says no order.
fn derived(held: &[Rc<str>], now: &Split) -> Vec<Rc<str>> {
    let seen: HashSet<&str> = held.iter().map(|k| &**k).collect();
    let kept = held.iter().filter(|k| now.at.contains_key(*k)).cloned();
    kept.chain(js_order(now.order.iter().filter(|k| !seen.contains(&***k)).cloned().collect())).collect()
}

/// kernel._order_shape, of both: whether two orders put the collection together alike. Of lanes only the lanes' and each lane's own count.
fn alike(kind: Kind, a: &[Rc<str>], b: &[Rc<str>]) -> bool {
    fn lanes(order: &[Rc<str>]) -> Vec<(&str, Vec<&str>)> {
        let (mut out, mut at): (Vec<(&str, Vec<&str>)>, HashMap<&str, usize>) = (Vec::new(), HashMap::new());
        for k in order {
            let lane = k.split(SEP).next().unwrap_or("");
            let i = *at.entry(lane).or_insert_with(|| {
                out.push((lane, Vec::new()));
                out.len() - 1
            });
            out[i].1.push(k);
        }
        out
    }
    a == b || matches!(kind, Kind::Lanes(_)) && lanes(a) == lanes(b)
}

/// `{"a": 1, …}` of keys and texts that are JSON already.
fn dict<'a>(out: &mut String, of: impl Iterator<Item = (&'a str, &'a str)>) {
    out.push('{');
    for (i, (k, v)) in of.enumerate() {
        if i > 0 {
            out.push_str(", ");
        }
        write_str(out, k);
        out.push_str(": ");
        out.push_str(v);
    }
    out.push('}');
}

fn names<'a>(of: impl Iterator<Item = &'a Rc<str>>) -> String {
    dumps(&Value::Array(of.map(|k| Value::Str(k.to_string())).collect()))
}

impl Pane {
    /// kernel._send_client: whole, unless it is what went last and that is under a minute ago.
    fn whole(&mut self, sig: Sig, now: f64) -> Out {
        if self.sent.as_ref().is_some_and(|(s, at)| *s == sig && now - at < REPOST_S) {
            return Out::Nothing;
        }
        self.sent = Some((sig, now));
        Out::Whole
    }

    /// The page to this browser: nothing, all of it (`Build::text`) or what changed. What it holds is then this page.
    pub fn push(&mut self, b: &Build, now: f64) -> Result<Out, Refused> {
        if let Some(floor) = self.floor.filter(|_| b.slot.name == FEED.name) {
            let id = b.page.iter().find(|(k, _)| k == "buildId").and_then(|(_, v)| if let Value::Int(i) = v { Some(*i) } else { None });
            self.held = None;
            let went = self.whole(Sig::Floor(Box::new(b.sig()), floor, id), now);
            if went == Out::Whole && id.is_some_and(|i| i > floor) {
                self.floor = None;
                self.sent = Some((b.sig(), now));
            }
            return Ok(went);
        }
        if !self.delta {
            return Ok(self.whole(b.sig(), now));
        }
        if std::mem::take(&mut self.resync) {
            (self.held, self.sent) = (None, None);
        }
        let led = self.led && !b.slot.led.is_empty();
        let parts = if !led && b.slot.led.iter().any(|(n, _)| b.has(n)) { b.plain()? } else { b.parts.clone() };
        let Some(parts) = parts else {
            self.held = None;
            return Ok(self.whole(b.sig(), now));
        };
        let coll = |p: &'_ Rc<Parts>, n: &str| p.colls.iter().position(|c| c.0 == n);
        // the led collections left, or came empty: "none" and "none yet" are two things to the page, and only a whole frame says which
        let turned = |h: &Held| led && b.slot.led.iter().any(|(n, _)| {
            let i = coll(&parts, n);
            i.is_some() != h.colls.iter().any(|c| c.name == *n) && i.is_none_or(|i| parts.colls[i].2.order.is_empty())
        });
        if self.held.as_ref().is_some_and(turned) {
            self.held = None;
        }
        let Some(held) = &mut self.held else {
            let colls = parts.colls.iter().map(|(n, _, s)| Coll { name: n, of: parts.clone(), order: s.order.clone() }).collect();
            self.held = Some(Held { rev: 0, rest: parts.clone(), colls, at: now });
            self.sent = Some((b.sig(), now));
            return Ok(Out::Whole);
        };
        let mut out = format!("{{\"type\": \"delta\", \"slot\": \"{}\", \"base\": {}, \"rev\": {}, \"coll\": {{", b.slot.name, held.rev, held.rev + 1);
        let (mut changed, mut first, mut orders) = (false, true, Vec::new());
        for (name, kind, now_) in &parts.colls {
            let had = held.colls.iter().find(|c| c.name == *name);
            let none = Split::default();
            let was = had.map_or(&none, |c| c.split());
            let set: Vec<usize> = (0..now_.order.len()).filter(|i| was.get(&now_.order[*i]) != Some(&now_.texts[*i])).collect();
            let gone: Vec<&Rc<str>> = was.order.iter().filter(|k| !now_.at.contains_key(*k)).collect();
            let theirs = derived(had.map_or(&[], |c| &c.order), now_);
            let told = !alike(*kind, &theirs, &now_.order);
            let mut entry: Vec<(&str, String)> = Vec::new();
            if !set.is_empty() {
                let mut t = String::new();
                dict(&mut t, set.iter().map(|i| (&*now_.order[*i], &*now_.texts[*i])));
                entry.push(("set", t));
            }
            if !gone.is_empty() {
                entry.push(("del", names(gone.into_iter())));
            }
            if told {
                entry.push(("order", names(now_.order.iter())));
            }
            orders.push(if told { now_.order.clone() } else { theirs });
            if !entry.is_empty() {
                if !first {
                    out.push_str(", ");
                }
                write_str(&mut out, name);
                out.push_str(": ");
                dict(&mut out, entry.iter().map(|(k, v)| (*k, v.as_str())));
                (changed, first) = (true, false);
            }
        }
        out.push('}');
        if held.rest.rest_sig != parts.rest_sig {
            out.push_str(", \"rest\": ");
            write_value(&mut out, &Value::Object(parts.rest.clone()));
            out.push_str(if led { ", \"restAll\": 2" } else { ", \"restAll\": 1" }); // all of the remainder: what it lacks is gone
            changed = true;
        } else {
            let clock: Vec<_> = CLOCK.iter().filter_map(|k| parts.rest.iter().find(|(n, _)| n == k).cloned()).collect();
            if !clock.is_empty() {
                out.push_str(", \"rest\": ");
                write_value(&mut out, &Value::Object(clock));
            }
        }
        out.push('}');
        if !changed && now - held.at < REPOST_S {
            return Ok(Out::Nothing); // the repost a minute keeps the page's colors fading
        }
        if out.len() as f64 >= MOST * b.len() as f64 {
            (self.held, self.sent) = (None, None);
            return self.push(b, now);
        }
        (held.rev, held.at) = (held.rev + 1, now);
        held.rest = parts.clone();
        for ((name, _, _), order) in parts.colls.iter().zip(orders) {
            let new = Coll { name, of: parts.clone(), order };
            match held.colls.iter_mut().find(|c| c.name == *name) {
                Some(c) => *c = new,
                None => held.colls.push(new),
            }
        }
        self.sent = Some((b.sig(), now));
        Ok(Out::Delta(out))
    }
}

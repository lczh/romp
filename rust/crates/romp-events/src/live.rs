//! M2.4: a session's tree kept up to date as its files grow. `update` answers what a cold parse of the files as they stand would;
//! a cold parse is the first update from nothing.
//!
//! Python's append fold (`_asm_fold`) carries the emit state forward and needs some twenty gates to know when that is sound. Here
//! nothing is carried that could go stale. The records already read are kept as the facts the passes ask of them, and every pass
//! over the whole graph runs again on each update: links repaired from the links as written, verdicts, the pre-pass, the turns.
//! They read no text, so they are cheap. What is dear, decoding a record and building its atom, is kept under a `Key` naming all
//! the atom depends on beside its record, and is done again only when the key changed.
//!
//! It starts over when that is not enough to be sure: a file other than the leaf moved, the leaf was not merely appended to (the
//! store's generation says so), a uuid was written twice, the file set or the session changed, or anything was refused.

use crate::atoms::{AllFacts, Ask, Emit, Facts, Made, Th, cover, kept_order, splice_key};
use crate::author::Postal;
use crate::graph::{Graph, Id, read_order, stem};
use crate::rec::Rec;
use crate::tree::{Atom, Parse, Tree, closure, head_t, idle, name_turns, orphans, parent_dir, resume_links, segment};
use crate::Refused;
use romp_json::Value;
use romp_transcript::{Store, Window};
use romp_views::fxhash::FxMap;
use romp_views::record::Num;
use std::collections::HashMap;
use std::path::Path;
use std::rc::Rc;

/// A deliberate defect, planted by the comparison to show it would catch one.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Plant {
    /// An atom stands whatever its key says.
    KeepAtoms,
    /// The repairs of the last update are not undone before the next.
    KeepRepairs,
    /// A repeated uuid does not start over.
    IgnoreRepeat,
    /// No letter in the postal log is news.
    Deaf,
}

impl Plant {
    pub fn parse(s: &str) -> Option<Plant> {
        Some(match s {
            "keep-atoms" => Plant::KeepAtoms,
            "keep-repairs" => Plant::KeepRepairs,
            "ignore-repeat" => Plant::IgnoreRepeat,
            "deaf" => Plant::Deaf,
            _ => return None,
        })
    }
}

/// Records decoded in an update are kept for their atoms up to this many bytes of the files: past it, in a first read, each is decoded
/// again as its atom is made. A transcript of 100 MB took three times that otherwise, and the allocator kept what it had been given.
const FRESH: usize = 8 << 20;

/// A file as last read: its path, whether it is the leaf, its generation and record count (None: no such file).
type Seen = (String, bool, Option<(u64, usize)>);

#[derive(Default)]
pub struct Live {
    pub plant: Option<Plant>,
    /// Keep of a message only what its readers in Rust read: of a tool call its id and name, of a result whose it is. Most of a
    /// transcript is their inputs and outputs. The tree is then no longer Python's whole (`to_value`).
    lean: bool,
    /// What the atoms are built for: the session's id and whether it is SDK-backed.
    whose: Option<(String, bool)>,
    pub(crate) files: Vec<Seen>,
    links: Vec<(String, String)>,
    cut: Option<String>,
    pub(crate) g: Option<Graph>,
    /// By `Id`: the facts, the (file, record number) and the atom.
    facts: AllFacts,
    pub(crate) source: Vec<(u32, u32)>,
    made: Vec<Option<Made<Rc<Atom>>>>,
    /// By splice: its dedup key, and its atom under the `epoch` it was made at.
    ways: Vec<Option<(i64, Th)>>,
    spliced: Vec<Option<(u64, Rc<Atom>)>>,
    /// The transcript's own atoms, the texts that landed and the skill loads, as of `postal`.
    pub(crate) atoms: Vec<Rc<Atom>>,
    landed: Vec<Rc<str>>,
    skill_loads: Option<Value>,
    postal: u64,
    /// What the texts asked of the postal index: a message's id, and its sender as it was then, "" for none. While all of it stands no
    /// letter in the log says anything of this transcript.
    asked: HashMap<String, String>,
    /// How often it did not: what an atom that names a message is keyed by.
    epoch: u64,
    /// The atoms of the transcript and the size of their records, all together.
    size: (usize, usize),
    /// What `kept` gave last.
    last: Option<Rc<Tree>>,
    pub stats: Stats,
}

/// What the updates did, since the start.
#[derive(Clone, Copy, Debug, Default)]
pub struct Stats {
    pub updates: u64,
    /// From nothing: the first, and each time over.
    pub cold: u64,
    pub atoms_made: u64,
}

/// Note on an atom the mail its message carries and what its tools were called on, before the words these are in are let go.
fn mark(o: &mut Rec) {
    if let Some((_, Value::Object(m))) = o.iter().find(|(k, _)| k == "message")
        && let Some((_, c)) = m.iter().find(|(k, _)| k == "content")
    {
        let (ids, tools) = (crate::text::mids(c), crate::text::tool_labels(c));
        if !tools.is_empty() {
            o.push(("_tools".into(), Value::Array(tools.into_iter().map(|t| t.map_or(Value::Null, Value::Str)).collect())));
        }
        if !ids.is_empty() {
            o.push(("_mids".into(), Value::Array(ids.into_iter().map(Value::Str).collect())));
        }
    }
}

fn lean(o: &mut Rec) {
    fn keep(v: &mut Value, keys: &[&str]) {
        if let Value::Object(o) = v {
            o.retain(|(k, _)| keys.contains(&k.as_str()));
            o.shrink_to_fit();
        }
    }
    mark(o);
    o.retain(|(k, _)| k != "toolUseResult" && k != "skillMd"); // the chat's, which reads its atoms whole (`Live::whole`)
    if let Some((_, m)) = o.iter_mut().find(|(k, _)| k == "message") {
        keep(m, &["role", "content", "model", "stop_reason"]);
        if let Value::Object(m) = m
            && let Some((_, Value::Array(blocks))) = m.iter_mut().find(|(k, _)| k == "content")
        {
            blocks.iter_mut().for_each(|b| keep(b, &["type", "text", "id", "name", "tool_use_id"]));
        }
    }
}

impl Live {
    /// One that keeps of its messages only what is read here.
    pub fn slim() -> Live {
        Live { lean: true, ..Live::default() }
    }

    /// How many atoms it keeps, and the size of their records.
    pub fn size(&self) -> (usize, usize) {
        self.size
    }

    /// The transcript this is of, once it has read one.
    pub fn leaf(&self) -> Option<&str> {
        self.files.iter().find(|f| f.1).map(|f| f.0.as_str())
    }

    fn start_over(&mut self) {
        *self = Live { plant: self.plant, lean: self.lean, stats: self.stats, ..Live::default() };
    }

    /// The tree of the files as they stand. `postal` is the index and `version` a number that changes whenever it does.
    pub fn update(&mut self, store: &mut Store, p: &Parse, postal: &Postal, version: u64) -> Result<Tree, Refused> {
        self.stats.updates += 1;
        let out = self.step(store, p, postal, version).and_then(|(_, files)| self.finish(p, &files));
        if out.is_err() {
            self.start_over();
        }
        out
    }

    /// The same, and the very tree of the last time where no file and no message moved. `asked_same`: the caller vouches that the rest
    /// of `p` (the states, the time now, the name, the color, the directory) is what it was then.
    pub fn kept(&mut self, store: &mut Store, p: &Parse, postal: &Postal, version: u64, asked_same: bool) -> Result<Rc<Tree>, Refused> {
        self.stats.updates += 1;
        let out = self.step(store, p, postal, version).and_then(|(moved, files)| match &self.last {
            Some(t) if asked_same && !moved => Ok(t.clone()),
            _ => self.finish(p, &files).map(Rc::new),
        });
        match &out {
            Ok(t) => self.last = Some(t.clone()),
            Err(_) => self.start_over(),
        }
        out
    }

    /// Bring the atoms up to date: whether any moved, and the files they are of.
    fn step(&mut self, store: &mut Store, p: &Parse, postal: &Postal, version: u64) -> Result<(bool, Vec<String>), Refused> {
        let leaf_stem = stem(p.leaf);
        let rompuuid = p.rompuuid.unwrap_or(&leaf_stem).to_string();
        let links = resume_links(p.states)?;
        let own = [p.leaf.to_string()];
        let files = closure(p.leaf, p.files.unwrap_or(&own), &links)?;
        let mut old = Vec::new(); // the files not indexed just now
        let now: Vec<Seen> = read_order(&files, p.leaf)
            .map(|(f, leaf)| {
                if !store.read(Path::new(f)).reindexed() {
                    old.push(f.to_string());
                }
                (f.to_string(), leaf, store.get(Path::new(f)).map(|e| (e.generation(), e.records())))
            })
            .collect();
        let whose = Some((rompuuid.clone(), p.sdk_human));
        if self.whose != whose || !self.only_grew(&now) {
            self.start_over();
        }
        self.whose = whose;
        // A parse begun anew decodes lines indexed long ago: what is there now must be what was there then. An edit that keeps every
        // line's length passes the store's look at the end of a file that has grown since, as it passes Python's.
        let intact = |store: &mut Store| if old.iter().all(|f| store.intact(Path::new(f))) { Ok(()) } else { Err(Refused("a file changed since its read")) };
        if self.g.is_none() {
            intact(store)?;
        }
        let news = self.postal != version && self.asked.iter().any(|(id, was)| postal.get(id).map_or("", String::as_str) != was);
        let news = news && self.plant != Some(Plant::Deaf);
        self.postal = version;
        if news {
            self.epoch += 1;
            self.asked.clear(); // each atom that names a message is made anew, and asks again
        }
        let mut fresh: FxMap<Id, Rec> = FxMap::default();
        let grew = self.g.is_none() || self.files != now;
        let cut = p.leaf_override.filter(|c| !c.is_empty());
        if grew || self.links != links || self.cut.as_deref() != cut {
            if !self.take(store, &now, &mut fresh)? {
                self.start_over();
                self.whose = Some((rompuuid.clone(), p.sdk_human));
                fresh.clear();
                intact(store)?;
                self.take(store, &now, &mut fresh)?;
            }
            self.files = now;
            self.g.as_mut().expect("taken").settle(&links, cut);
            self.links = links;
            self.cut = cut.map(str::to_string);
            self.build(store, p, postal, &mut fresh)?;
        } else if news {
            self.build(store, p, postal, &mut fresh)?;
        } else {
            return Ok((false, files));
        }
        Ok((true, files))
    }

    /// Whether the files are the ones last read, all but the leaf untouched and the leaf at most appended to.
    fn only_grew(&self, now: &[Seen]) -> bool {
        self.files.len() == now.len()
            && self.files.iter().zip(now).all(|(a, b)| {
                a.0 == b.0
                    && match (a.2, b.2) {
                        (Some((g, n)), Some((h, m))) => g == h && (n == m || (a.1 && n < m)),
                        (a, b) => a == b,
                    }
            })
    }

    /// Take in the records not yet read, leaving them in `fresh`. False: a uuid came a second time, after the first update.
    fn take(&mut self, store: &Store, now: &[Seen], fresh: &mut FxMap<Id, Rec>) -> Result<bool, Refused> {
        let cold = self.g.is_none();
        self.stats.cold += u64::from(cold);
        let g = self.g.get_or_insert_with(|| Graph::empty(None));
        if !cold && self.plant != Some(Plant::KeepRepairs) {
            g.reopen();
        }
        let (facts, source, made) = (&mut self.facts, &mut self.source, &mut self.made);
        let (mut again, mut bad, mut spent) = (false, None, 0);
        for (k, (f, leaf, read)) in now.iter().enumerate() {
            let from = if cold { 0 } else { self.files[k].2.map_or(0, |(_, n)| n) };
            if cold {
                g.open_file(f);
            }
            if from == read.map_or(0, |(_, n)| n) {
                continue;
            }
            g.take(store, f, from, *leaf, &mut |g, u, r, (line, known)| {
                again |= known;
                facts.cover(g.names());
                cover(source, g.names());
                cover(made, g.names());
                match Facts::of(g, u, &r) {
                    Ok(x) => facts.set(u, x),
                    Err(e) => bad = Some(e),
                }
                source[u as usize] = (k as u32, line as u32);
                // a repeated uuid's last record stands
                if spent < FRESH {
                    spent += store.get(Path::new(f)).map_or(0, |e| e.line(line).len() as usize);
                    fresh.insert(u, r);
                } else {
                    fresh.remove(&u);
                }
            })?;
        }
        facts.cover(g.names());
        cover(made, g.names());
        cover(source, g.names());
        match bad {
            Some(e) => Err(e),
            None => Ok(cold || !again || self.plant == Some(Plant::IgnoreRepeat)),
        }
    }

    /// The transcript's own atoms, each made only if its key changed.
    fn build(&mut self, store: &Store, p: &Parse, postal: &Postal, fresh: &mut FxMap<Id, Rec>) -> Result<(), Refused> {
        let g = self.g.as_ref().expect("taken");
        let (order, kept) = kept_order(g);
        let ask = Ask { session: Value::Str(self.whose.as_ref().expect("set").0.clone()), sdk_human: p.sdk_human, postal };
        let mut e = Emit::new(g, &ask, &self.facts, None);
        e.prepass(&order);
        let (files, source) = (&self.files, &self.source);
        // the atoms are made about in the order of their records, those of two files in turn where both were written at a time
        let mut windows: Vec<Window> = files.iter().map(|_| Window::default()).collect();
        let mut reread = |u: Id| -> Result<Rec, Refused> {
            let (f, line) = source[u as usize];
            let e = store.get(Path::new(&files[f as usize].0)).ok_or(Refused("a file left the store"))?;
            match windows[f as usize].record(e, line as usize) {
                Ok(Value::Object(r)) => Ok(r),
                _ => Err(Refused("a record no longer decodes")),
            }
        };
        // the splices first: they read their records, which the atoms below move out of `fresh`
        self.ways.extend(g.splices[self.ways.len()..].iter().map(splice_key));
        self.spliced.resize_with(self.ways.len(), || None);
        let mut spliced = Vec::new();
        for i in e.landed(&self.ways, &kept) {
            let q = &g.splices[i];
            let v = if q.text.contains("romp-msg-") { self.epoch } else { 0 };
            if self.spliced[i].as_ref().is_none_or(|(at, _)| *at != v) {
                let held;
                let r: &Rec = match q.uuid {
                    None => &Vec::new(),
                    Some(u) => match fresh.get(&u) {
                        Some(r) => r,
                        None => {
                            held = reread(u)?;
                            &held
                        }
                    },
                };
                self.spliced[i] = Some((v, Rc::new(Atom::new(e.absorbed(q, r).0)?)));
                self.stats.atoms_made += 1;
            }
            spliced.push(self.spliced[i].as_ref().expect("just made").1.clone());
        }
        self.atoms.clear();
        for &u in &order {
            let key = e.key(u, self.epoch);
            let slot = &mut self.made[u as usize];
            let stands = |m: &Made<_>| m.key == key || self.plant == Some(Plant::KeepAtoms);
            if !slot.as_ref().is_some_and(stands) {
                let mut r = match fresh.remove(&u) {
                    Some(r) => r,
                    None => reread(u)?,
                };
                let (atom, done) = e.emit(u, &mut r)?;
                self.stats.atoms_made += u64::from(atom.is_some());
                let mut atom = atom.map(|v| if self.lean { Atom::cut(v, lean) } else { Atom::new(v) }).transpose()?;
                if let Some(a) = &mut atom {
                    a.from = Some(u);
                }
                *slot = Some(Made { key, atom: atom.map(Rc::new), done });
            }
            self.atoms.extend(slot.as_ref().and_then(|m| m.atom.clone()));
        }
        self.atoms.extend(spliced);
        self.size = (self.atoms.len(), self.atoms.iter().map(|a| a.rec.bytes()).sum());
        self.skill_loads = Some(e.st.skill_loads(g));
        self.landed = g.landed_text().map(|u| g.name_rc(u)).collect();
        self.landed.sort_unstable();
        self.asked.extend(e.asked.into_inner());
        Ok(())
    }

    /// These atoms of the last tree as Python has them, nothing let go: each is made again from its record. The caller gives the same
    /// `store`, `p` and `postal` as for that tree.
    pub fn whole(&self, store: &Store, p: &Parse, postal: &Postal, atoms: &[&Atom]) -> Result<Vec<Value>, Refused> {
        let asis = |a: &Atom| Value::Object(a.rec.members().filter(|(k, _)| !matches!(*k, "_mids" | "_tools" | "_live")).map(|(k, v)| (k.to_string(), v.value())).collect());
        if !self.lean || atoms.iter().all(|a| a.from.is_none()) {
            return Ok(atoms.iter().map(|a| asis(a)).collect());
        }
        let g = self.g.as_ref().ok_or(Refused("no tree yet"))?;
        let ask = Ask { session: Value::Str(self.whose.as_ref().expect("set").0.clone()), sdk_human: p.sdk_human, postal };
        let mut e = Emit::new(g, &ask, &self.facts, None);
        e.prepass(&kept_order(g).0);
        let mut out = Vec::with_capacity(atoms.len());
        for some in atoms.chunks(4096) {
            let mut lines: Vec<Vec<usize>> = vec![vec![]; self.files.len()];
            for u in some.iter().filter_map(|a| a.from) {
                let (f, line) = self.source[u as usize];
                lines[f as usize].push(line as usize);
            }
            let mut read = Vec::with_capacity(lines.len());
            for (f, at) in lines.iter().enumerate() {
                read.push(if at.is_empty() { vec![] } else { store.get(Path::new(&self.files[f].0)).ok_or(Refused("a file left the store"))?.records_of(at) }.into_iter());
            }
            for a in some {
                let Some(u) = a.from else {
                    out.push(asis(a));
                    continue;
                };
                let Some(Value::Object(mut r)) = read[self.source[u as usize].0 as usize].next().flatten() else { return Err(Refused("a record no longer decodes")) };
                let Some(Value::Object(mut made)) = e.emit(u, &mut r)?.0 else { return Err(Refused("a record makes another atom now")) };
                made.retain(|(k, _)| k != "_seq");
                out.push(Value::Object(made));
            }
        }
        Ok(out)
    }

    /// The salvaged replies, the idle spans and the turns, over the transcript's atoms.
    fn finish(&self, p: &Parse, files: &[String]) -> Result<Tree, Refused> {
        let leaf_fsid = stem(p.leaf);
        let rompuuid = p.rompuuid.unwrap_or(&leaf_fsid).to_string();
        let g = self.g.as_ref().expect("taken");
        let sid = Value::Str(rompuuid.clone());
        let mut heads = || -> Result<Option<i64>, Refused> {
            let mut floor: Option<i64> = None;
            for f in files {
                let Some(t) = head_t(f)? else { return Ok(None) };
                floor = Some(floor.map_or(t, |x| x.min(t)));
            }
            Ok(floor)
        };
        let landed = |u: &str| self.landed.binary_search_by(|x| (**x).cmp(u)).is_ok();
        let mut lost = orphans(p, &mut heads, &self.atoms, &landed, &sid)?;
        // a pending cut: no salvaged reply from after the cut record
        if let Some(u) = self.cut.as_deref().and_then(|o| g.lookup(o)).filter(|&u| g.kind(u).is_some()) {
            let cut = g.place(u).0;
            if cut != 0 {
                lost.retain(|a| !Num::Int(cut).py_lt(a.t()));
            }
        }
        let mut atoms = self.atoms.clone();
        atoms.extend(lost);
        let rest = idle(p, &atoms, &sid)?;
        atoms.extend(rest);
        let mut turns = segment(&atoms, p.plant);
        name_turns(&mut turns, &rompuuid)?;
        let dir = p.dir.map_or_else(|| parent_dir(p.leaf), |d| Ok(d.to_string()))?;
        Ok(Tree {
            name: p.name.filter(|n| !n.is_empty()).unwrap_or(&rompuuid).to_string(),
            rompuuid,
            dir,
            color: p.color.to_string(),
            leaf_fsid,
            turns,
            landed: self.landed.clone(),
            skill_loads: self.skill_loads.clone().expect("built"),
        })
    }
}

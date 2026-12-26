//! The parsed tree in the types romp-views reads, kept from one answer to the next: an atom is converted once, when it is new, and
//! holds only the keys those types name. The parser hands out the same atoms as long as they stand (romp-events' live tree), so
//! what stands is known by its address, and a held reference keeps an address from being used again.
use romp_events::tree::{Atom, Tree, Turn};
use romp_json::{Value, dumps};
use romp_views::record::Num;
use romp_views::tree as t;
use std::rc::Rc;

struct Held {
    id: String,
    trigger: Option<Value>,
    times: (Num, Num, bool),
    placed: (Option<Vec<Option<String>>>, bool),
    atoms: Vec<Rc<Atom>>,
}

#[derive(Default)]
pub struct Typed {
    tree: t::Tree,
    held: Vec<Held>,
    /// The tree this is of, while the parser stands by it.
    of: Option<Rc<Tree>>,
}

/// Drop what a record does not type, and the places it had.
macro_rules! lean {
    ($r:expr, $ty:ty) => {
        $r.extra = Vec::new();
        $r.order.retain(|i| (*i as usize) < <$ty>::KEYS.len());
        $r.order.shrink_to_fit();
    };
}

fn atom(a: &Atom) -> Result<t::Atom, String> {
    let rec = &a.rec;
    let mut a: t::Atom = serde_json::from_slice(dumps(&rec.value()).as_bytes()).map_err(|e| e.to_string())?;
    t::validate_atom(&a)?;
    if a.mids.is_none()
        && a.tool_labels.is_none()
        && let Some(c) = rec.get("message").and_then(|m| m.get("content"))
    {
        let c = &c.value();
        // the parser notes the mail of an atom it cuts down; any other (one absorbed into a turn, salvaged, live) still has its words
        a.mids = Some(romp_events::text::mids(c)).filter(|m| !m.is_empty());
        a.tool_labels = Some(romp_events::text::tool_labels(c)).filter(|t| !t.is_empty());
    }
    lean!(a, t::Atom);
    a.order = Vec::new(); // nobody asks an atom for its keys' order here, nor a block
    if let Some(Some(m)) = &mut a.message {
        lean!(m, t::Message);
        if let Some(t::Content::Blocks(blocks)) = &mut m.content {
            for b in blocks.iter_mut() {
                if let t::Block::Obj(o) = b {
                    (o.extra, o.order) = (Vec::new(), Vec::new());
                }
            }
            blocks.shrink_to_fit(); // read one by one, a list has room for four: most have one
        }
    }
    Ok(a)
}

impl Held {
    fn stands(&self, now: &Turn) -> bool {
        self.id == now.id && self.times == (now.t, now.end, now.ended) && self.trigger == now.trigger && self.placed.0 == now.placed && self.placed.1 == now.echo && self.atoms.len() == now.atoms.len()
            && self.atoms.iter().zip(&now.atoms).all(|(a, b)| Rc::ptr_eq(a, b))
    }
}

/// The last turn alone, as a tree of its own.
pub fn last_turn(of: &Tree) -> Result<t::Tree, String> {
    let mut one = Typed::default();
    let turns = of.turns.last().cloned().into_iter().collect();
    one.bring(&Tree { turns, rompuuid: of.rompuuid.clone(), name: of.name.clone(), dir: of.dir.clone(), color: of.color.clone(), leaf_fsid: of.leaf_fsid.clone(),
                      landed: Vec::new(), skill_loads: of.skill_loads.clone() })?;
    Ok(one.tree)
}

impl Typed {
    /// The tree as last brought.
    pub fn now(&self) -> Result<&t::Tree, String> {
        self.tree.turns.is_some().then_some(&self.tree).ok_or_else(|| "no tree".into())
    }

    /// The same, at no cost where it is the very tree of the last time.
    pub fn follow(&mut self, now: &Rc<Tree>) -> Result<&t::Tree, String> {
        if !self.of.as_ref().is_some_and(|t| Rc::ptr_eq(t, now)) {
            self.bring(now)?;
            self.of = Some(now.clone());
        }
        Ok(&self.tree)
    }

    /// The tree as it is now.
    pub fn bring(&mut self, now: &Tree) -> Result<&t::Tree, String> {
        self.of = None;
        let out = self.update(now);
        if out.is_err() {
            *self = Typed::default();
        }
        out?;
        Ok(&self.tree)
    }

    fn update(&mut self, now: &Tree) -> Result<(), String> {
        let turns = self.tree.turns.get_or_insert_default();
        for (i, turn) in now.turns.iter().enumerate() {
            if self.held.get(i).is_some_and(|h| h.stands(turn)) {
                continue;
            }
            let (mut was, mut had) = (Vec::new(), Vec::new());
            if i < self.held.len() {
                was = std::mem::take(&mut self.held[i].atoms);
                had = turns[i].atoms.take().unwrap_or_default();
            }
            let mut had = had.into_iter().map(Some).collect::<Vec<_>>();
            let mut atoms = Vec::with_capacity(turn.atoms.len());
            for (j, a) in turn.atoms.iter().enumerate() {
                let stood = was.get(j).filter(|b| Rc::ptr_eq(a, b)).and_then(|_| had[j].take());
                atoms.push(match stood {
                    Some(t) => t,
                    None => atom(a).map_err(|e| format!("turns[{i}].atoms[{j}]: {e}"))?,
                });
            }
            let trigger = turn.trigger.as_ref().map(|u| t::Trigger { uuid: Some(if let Value::Str(u) = u { Some(u.clone()) } else { None }), ..t::Trigger::default() });
            let made = t::Turn {
                atoms: Some(atoms),
                t: Some(turn.t),
                end: Some(turn.end),
                ended: Some(turn.ended),
                id: Some(turn.id.clone()),
                trigger: Some(trigger),
                placed_echoes: turn.placed.clone().map(Some),
                echo_turn: turn.echo.then_some(serde_json::Value::Bool(true)),
                ..t::Turn::default()
            };
            let held = Held { id: turn.id.clone(), trigger: turn.trigger.clone(), times: (turn.t, turn.end, turn.ended), placed: (turn.placed.clone(), turn.echo), atoms: turn.atoms.clone() };
            if i < self.held.len() {
                (turns[i], self.held[i]) = (made, held);
            } else {
                turns.push(made);
                self.held.push(held);
            }
        }
        turns.truncate(now.turns.len());
        self.held.truncate(now.turns.len());
        let tree = &mut self.tree;
        tree.color = Some(Some(now.color.clone()));
        tree.name = Some(Some(now.name.clone()));
        tree.leaf_fsid = Some(Some(now.leaf_fsid.clone()));
        tree.romp_uuid = Some(Some(now.rompuuid.clone()));
        tree.landed_text_uuids = Some(now.landed.iter().map(|u| u.to_string()).collect());
        tree.skill_loads = Some(serde_json::from_slice(dumps(&now.skill_loads).as_bytes()).map_err(|e| e.to_string())?);
        Ok(())
    }
}

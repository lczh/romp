//! The event model, from transcript files to the session tree (rust/SPIKE.md, step M2): kernel/event_model.py's
//! `parse_session` as a cold parse. Layers, each checked against Python before the next is built:
//! - `graph` (M2.1): `FileAdapter.__init__` and `_ingest`, the three repair passes, `chain_verdicts` with
//!   `_select_eclipsed_chains`, and what `chain_membership` answers from them.
//! - `author`, `text` and `atoms` (M2.2): `author_of`, and `FileAdapter.atoms`.
//! - `tree` (M2.3): `parse_session` by its whole road, the session tree.
//!
//! The contract: an answer is Python's, or there is none. Input whose Python behavior is not ported (an odd JSON type
//! where a string is expected, a record that is not an object, a lone surrogate, a timestamp in a rare spelling) is
//! `Refused` with the reason, and the caller asks Python; a refusal is never a guess and never silent. Where Python would
//! raise, this refuses too, so Python gets to raise.
//!
//! - `live` (M2.4): the tree kept up to date as its files grow, equal to a cold parse after every step.
//! - `rows` (M3.1): the tree as light rows, the shape of Python's assembly document.
//!
//! Not ported: the assembly checkpoint's seed (a restored tail's pre-cut facts), and `_asm_fold` with its gates: `live` answers
//! the same question another way.

pub mod atoms;
pub mod author;
pub mod graph;
pub mod live;
pub mod pack;
pub mod pytime;
pub mod rec;
pub mod rows;
pub mod text;
pub mod tree;

/// Input this port does not answer for: ask Python.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Refused(pub &'static str);

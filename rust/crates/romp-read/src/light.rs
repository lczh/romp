//! M3.1: a session's parsed transcript for the kernel to hold: light rows (romp_events::rows), bodies left in the file. `{"tree": true, "have":
//! version}` is answered with what changed since that version, or with everything where the kernel has another or none:
//!
//!     "light": {"version", "keep": leading turns that stand, "count": turns in all, "turns": the rows of those after `keep`,
//!               "landed": [how many of the uuids it has stand, the new ones], "skillLoads": [[uuid, name]…], "readFailed": why | null,
//!               "cut": {"seq", "turns", "at"} | why there is none, "bytes": the size of the atoms' rows}
//!
//! and then those rows, a line each, in the order of the turns' `uuids`.
use crate::{Session, obj, s};
use romp_events::graph::read_order;
use romp_events::tree::Tree;
use romp_events::{Refused, rows};
use romp_json::Value;
use std::path::Path;
use std::rc::Rc;
use std::sync::atomic::{AtomicI64, Ordering};
use std::time::SystemTime;

/// A tree the kernel was given: its version, how often the parser had started from nothing by then, and the tree.
pub type Given = (i64, u64, Rc<Tree>);

/// No version of another process is one of this one's.
static VERSION: AtomicI64 = AtomicI64::new(0);

fn next() -> i64 {
    let now = SystemTime::now().duration_since(SystemTime::UNIX_EPOCH).map_or(1, |d| d.as_micros() as i64);
    let v = now.max(VERSION.load(Ordering::Relaxed) + 1);
    VERSION.store(v, Ordering::Relaxed);
    v
}

pub fn light(own: &mut Session, tree: &Rc<Tree>, files: &[String], leaf: &str, have: &Value) -> Result<(Value, String), Refused> {
    // a parse begun anew may have the same atoms at other places in the file
    let cold = own.live.stats.cold;
    let was = own.given.take().filter(|(v, c, _)| *have == Value::Int(*v) && *c == cold);
    let keep = was.as_ref().map_or(0, |(_, _, t)| if Rc::ptr_eq(t, tree) { tree.turns.len() } else { t.turns.iter().zip(&tree.turns).take_while(|(a, b)| a.same(b)).count() });
    let mut out = String::new();
    let mut turns = Vec::with_capacity(tree.turns.len() - keep);
    for t in &tree.turns[keep..] {
        turns.push(rows::turn(t)?);
        for a in &t.atoms {
            own.live.row(&own.store, a, &mut out)?;
            out.push('\n');
        }
    }
    // these only grow until a parse is begun anew
    let had: &[Rc<str>] = was.as_ref().map_or(&[], |(_, _, t)| &t.landed);
    let new = tree.landed.iter().filter(|u| had.binary_search(u).is_err()).map(|u| s(u)).collect();
    let loads: &[(String, Value)] = if let Value::Object(l) = &tree.skill_loads { l } else { &[] };
    let failed = read_order(files, leaf).find_map(|(f, _)| own.store.failed.get(Path::new(f)));
    let version = next();
    let light = obj(vec![
        ("version", Value::Int(version)),
        ("keep", Value::Int(keep as i64)),
        ("count", Value::Int(tree.turns.len() as i64)),
        ("turns", Value::Array(turns)),
        ("landed", Value::Array(vec![Value::Int(had.len() as i64), Value::Array(new)])),
        ("skillLoads", Value::Array(loads.iter().map(|(u, n)| Value::Array(vec![s(u), n.clone()])).collect())),
        ("readFailed", failed.map_or(Value::Null, |w| s(w))),
        ("cut", match own.live.cut(&own.store, &tree.turns) {
            Ok(c) => obj(vec![("seq", Value::Int(c.seq as i64)), ("turns", c.turns.map_or(Value::Null, |n| Value::Int(n as i64))), ("at", Value::Int(c.at as i64))]),
            Err(why) => s(why),
        }),
        ("bytes", Value::Int(out.len() as i64)),
    ]);
    own.given = Some((version, cold, tree.clone()));
    Ok((light, out))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{Answer, Files, Mail, Shared, answer};
    use std::collections::HashMap;

    #[test]
    fn a_parse_begun_anew_leaves_no_second_tree() {
        let dir = std::env::temp_dir().join(format!("romp-light-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let leaf = dir.join("s.jsonl");
        let said = |u: &str, p: &str| format!("{{\"type\": \"user\", \"uuid\": \"{u}\", \"parentUuid\": {p}, \"timestamp\": \"2026-01-01T00:00:00Z\", \"message\": {{\"role\": \"user\", \"content\": \"x\"}}}}\n");
        let text = |v: &Path| s(v.to_str().unwrap());
        let none = text(&dir.join("none"));
        let ask = |tree: bool| obj(vec![("sid", s("s")), ("leaf", text(&leaf)), ("files", Value::Array(vec![text(&leaf)])), ("sdk", Value::Bool(false)), ("now", Value::Int(1)),
                                        ("states", none.clone()), ("postal", none.clone()), ("seen", Value::Array(vec![])), ("ask", Value::Bool(true)), ("tree", Value::Bool(tree))]);
        let (mut sessions, mut mail, mut files, mut shared) = (HashMap::new(), Mail::default(), Files::default(), Shared::none(String::new()));
        let mut put = |body: String, tree: bool| -> (Answer, Option<Given>) {
            std::fs::write(&leaf, body).unwrap();
            let a = answer(&ask(tree), &mut sessions, &mut mail, &mut files, &mut shared, 1);
            (a, sessions["s"].given.clone())
        };
        let (first, second) = (said("u1", "null"), said("u2", "\"u1\""));
        let (a, given) = put(first.clone(), true);
        assert!(a.light.is_some(), "{}", a.why);
        let version = given.expect("the tree the kernel has the rows of").0;
        assert_eq!(put(format!("{first}{second}"), false).1.map(|g| g.0), Some(version), "a file that grew: it stands for its rows");
        assert!(put(format!("{first}{second}{}", said("u1", "\"u2\"")), false).1.is_none(), "a uuid written again: every atom is another now");
        std::fs::remove_dir_all(&dir).unwrap();
    }

    /// An edit from outside that keeps a line's length, in a file that has grown since, is not seen at the file's end. A parse begun
    /// anew decodes that line again: it is refused for as long as it is that file (the kernel holds the line as it was, and shows its own).
    #[test]
    fn a_parse_begun_anew_on_an_edited_file_is_refused() {
        let dir = std::env::temp_dir().join(format!("romp-edited-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let leaf = dir.join("s.jsonl");
        let said = |u: &str, p: &str, w: &str| format!("{{\"type\": \"user\", \"uuid\": \"{u}\", \"parentUuid\": {p}, \"timestamp\": \"2026-01-01T00:00:00Z\", \"message\": {{\"role\": \"user\", \"content\": \"{w}\"}}}}\n");
        let text = |v: &Path| s(v.to_str().unwrap());
        let none = text(&dir.join("none"));
        let ask = obj(vec![("sid", s("s")), ("leaf", text(&leaf)), ("files", Value::Array(vec![text(&leaf)])), ("sdk", Value::Bool(false)), ("now", Value::Int(1)),
                           ("states", none.clone()), ("postal", none), ("seen", Value::Array(vec![])), ("ask", Value::Bool(true)), ("tree", Value::Bool(true)), ("have", Value::Null)]);
        let (mut sessions, mut mail, mut files, mut shared) = (HashMap::new(), Mail::default(), Files::default(), Shared::none(String::new()));
        let mut put = |body: String| {
            std::fs::write(&leaf, body).unwrap();
            answer(&ask, &mut sessions, &mut mail, &mut files, &mut shared, 1)
        };
        let (one, edited, two) = (said("u1", "null", "a secret"), said("u1", "null", "a XXXXXX"), said("u2", "\"u1\"", "more"));
        assert_eq!(one.len(), edited.len());
        assert!(put(format!("{one}{two}")).light.is_some());
        let again = format!("{edited}{two}{}", said("u2", "\"u1\"", "again")); // a uuid a second time: the parse begins anew
        let a = put(again.clone());
        assert_eq!((a.tree, a.why.as_str()), ("refused", "a file changed since its read"));
        std::fs::remove_file(&leaf).unwrap();
        assert!(put(again).light.is_some(), "written anew, it is another file");
        std::fs::remove_dir_all(&dir).unwrap();
    }
}

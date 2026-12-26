//! A record in one block of memory. A `Value` of a message is eleven blocks, most of them keys, and its tables have room for what is not
//! there; over the 141,000 records of eleven sessions that was 165 MB in 1.6 million blocks. Packed, a dict is its members one after
//! another, and what is in it is read where it stands: a text is borrowed, a container is stepped over by its length.
use crate::Refused;
use romp_json::Value;
use romp_views::pystr;
use std::borrow::Cow;

/// The keys and short words of transcripts, a byte each. Only added to: what is packed lives no longer than the process.
const WORDS: [&str; 48] = [
    "type", "uuid", "parentUuid", "session_id", "t", "fsid", "author", "message", "role", "content", "model", "stop_reason", "text", "id", "name", "tool_use_id",
    "user", "assistant", "system", "tool_use", "tool_result", "end_turn", "human", "sdk", "romp", "isApiError", "origin", "command", "subtype", "promptSource",
    "rompAuto", "_mids", "_tools", "_live", "_echo_text", "absorbed", "end", "idle", "thinking", "Bash", "Read", "Edit", "Agent", "Write", "stop_sequence", "agent", "kind", "peer",
];

const NULL: u8 = 0;
const TRUE: u8 = 1;
const FALSE: u8 = 2;
const INT: u8 = 3;
const FLOAT: u8 = 4;
const BIG: u8 = 5;
const STR: u8 = 6;
const WORD: u8 = 7;
const LIST: u8 = 8;
const DICT: u8 = 9;

/// A dict's members, packed.
#[derive(Clone, PartialEq, Eq)]
pub struct Packed(Box<[u8]>);

/// One value of a packed record, from its tag to the end of the block.
#[derive(Clone, Copy)]
pub struct P<'a>(&'a [u8]);

fn put_len(out: &mut Vec<u8>, mut n: usize) {
    while n >= 0x80 {
        out.push(n as u8 | 0x80);
        n >>= 7;
    }
    out.push(n as u8);
}

fn len(b: &[u8]) -> (usize, &[u8]) {
    let (mut n, mut i) = (0, 0);
    loop {
        n |= ((b[i] & 0x7f) as usize) << (7 * i);
        i += 1;
        if b[i - 1] < 0x80 {
            return (n, &b[i..]);
        }
    }
}

/// A text under a tag of its own, or, of the words above, the word's number: a key is written so too.
fn put_str(out: &mut Vec<u8>, s: &str) {
    match WORDS.iter().position(|w| *w == s) {
        Some(i) => out.extend([WORD, i as u8]),
        None => {
            out.push(STR);
            put_len(out, s.len());
            out.extend(s.as_bytes());
        }
    }
}

/// A container: its tag, the bytes and then the members in it.
fn put_all<T>(out: &mut Vec<u8>, tag: u8, of: &[T], mut each: impl FnMut(&mut Vec<u8>, &T)) {
    out.push(tag);
    let at = out.len();
    out.extend([0; 4]);
    put_len(out, of.len());
    of.iter().for_each(|x| each(out, x));
    let n = u32::try_from(out.len() - at - 4).expect("a record under 4 GB");
    out[at..at + 4].copy_from_slice(&n.to_le_bytes());
}

fn put(out: &mut Vec<u8>, v: &Value) {
    match v {
        Value::Null => out.push(NULL),
        Value::Bool(b) => out.push(if *b { TRUE } else { FALSE }),
        Value::Int(i) => {
            out.push(INT);
            out.extend(i.to_le_bytes());
        }
        Value::Float(f) => {
            out.push(FLOAT);
            out.extend(f.to_le_bytes());
        }
        Value::BigInt(d) => {
            out.push(BIG);
            put_len(out, d.len());
            out.extend(d.as_bytes());
        }
        Value::Str(s) => put_str(out, s),
        Value::Array(a) => put_all(out, LIST, a, put),
        Value::Object(o) => put_dict(out, o),
    }
}

fn put_dict(out: &mut Vec<u8>, o: &[(String, Value)]) {
    put_all(out, DICT, o, |out, (k, v)| {
        put_str(out, k);
        put(out, v);
    });
}

fn utf8(b: &[u8]) -> &str {
    std::str::from_utf8(b).expect("packed from a text")
}

impl<'a> P<'a> {
    /// The value, and what stands after it.
    fn split(self) -> (&'a [u8], &'a [u8]) {
        let b = self.0;
        let n = match b[0] {
            NULL | TRUE | FALSE => 1,
            INT | FLOAT => 9,
            WORD => 2,
            BIG | STR => {
                let (n, rest) = len(&b[1..]);
                b.len() - rest.len() + n
            }
            _ => 5 + u32::from_le_bytes(b[1..5].try_into().expect("four bytes")) as usize,
        };
        b.split_at(n)
    }

    pub fn str(self) -> Option<&'a str> {
        match self.0[0] {
            WORD => Some(WORDS[self.0[1] as usize]),
            STR => {
                let (n, rest) = len(&self.0[1..]);
                Some(utf8(&rest[..n]))
            }
            _ => None,
        }
    }

    pub fn is(self, s: &str) -> bool {
        self.str() == Some(s)
    }

    pub fn null(self) -> bool {
        self.0[0] == NULL
    }

    pub fn dict(self) -> bool {
        self.0[0] == DICT
    }

    pub fn list(self) -> bool {
        self.0[0] == LIST
    }

    /// How many are in it, and where they begin.
    fn inside(self) -> (usize, &'a [u8]) {
        if self.0[0] == LIST || self.0[0] == DICT { len(&self.0[5..]) } else { (0, &[]) }
    }

    /// `bool(v)`.
    pub fn truthy(self) -> bool {
        match self.0[0] {
            NULL | FALSE => false,
            INT | FLOAT => self.value() != Value::Int(0) && self.value() != Value::Float(0.0),
            STR | WORD => self.str() != Some(""),
            LIST | DICT => self.inside().0 > 0,
            _ => true,
        }
    }

    /// A list's items; of anything else none.
    pub fn items(self) -> impl Iterator<Item = P<'a>> {
        let (n, mut at) = if self.list() { self.inside() } else { (0, &[][..]) };
        (0..n).map(move |_| {
            let v = P(at);
            at = v.split().1;
            v
        })
    }

    /// A dict's members, in order; of anything else none.
    pub fn members(self) -> impl Iterator<Item = (&'a str, P<'a>)> {
        let (n, mut at) = if self.dict() { self.inside() } else { (0, &[][..]) };
        (0..n).map(move |_| {
            let k = P(at);
            let v = P(k.split().1);
            at = v.split().1;
            (k.str().expect("a key"), v)
        })
    }

    pub fn get(self, k: &str) -> Option<P<'a>> {
        self.members().find(|(n, _)| *n == k).map(|(_, v)| v)
    }

    /// The value, unpacked.
    pub fn value(self) -> Value {
        let eight = || <[u8; 8]>::try_from(&self.0[1..9]).expect("eight bytes");
        match self.0[0] {
            NULL => Value::Null,
            TRUE => Value::Bool(true),
            FALSE => Value::Bool(false),
            INT => Value::Int(i64::from_le_bytes(eight())),
            FLOAT => Value::Float(f64::from_le_bytes(eight())),
            BIG => {
                let (n, rest) = len(&self.0[1..]);
                Value::BigInt(utf8(&rest[..n]).to_string())
            }
            LIST => Value::Array(self.items().map(P::value).collect()),
            DICT => Value::Object(self.members().map(|(k, v)| (k.to_string(), v.value())).collect()),
            _ => Value::Str(self.str().expect("a text").to_string()),
        }
    }
}

impl Packed {
    pub fn of(o: &[(String, Value)]) -> Packed {
        let mut out = Vec::new();
        put_dict(&mut out, o);
        Packed(out.into_boxed_slice())
    }

    /// Its size.
    pub fn bytes(&self) -> usize {
        self.0.len()
    }

    pub fn all(&self) -> P<'_> {
        P(&self.0)
    }

    /// `d.get(k)`; a present null is `Some`.
    pub fn get(&self, k: &str) -> Option<P<'_>> {
        self.all().get(k)
    }

    /// Whether the member is there and true.
    pub fn has(&self, k: &str) -> bool {
        self.get(k).is_some_and(P::truthy)
    }

    pub fn members(&self) -> impl Iterator<Item = (&str, P<'_>)> {
        self.all().members()
    }

    /// The dict, unpacked.
    pub fn value(&self) -> Value {
        self.all().value()
    }

    /// The dict blocks of `type` `t` in its message's content.
    pub fn blocks<'a>(&'a self, t: &'static str) -> impl Iterator<Item = P<'a>> + use<'a> {
        let content = self.get("message").and_then(|m| m.get("content"));
        content.into_iter().flat_map(P::items).filter(move |b| b.get("type").is_some_and(|v| v.is(t)))
    }

    /// `rec::Blocks::text` of its message.
    pub fn text(&self) -> Result<Cow<'_, str>, Refused> {
        if let Some(s) = self.get("message").and_then(|m| m.get("content")).and_then(P::str) {
            return Ok(Cow::Borrowed(pystr::strip(s)));
        }
        let mut parts = Vec::new();
        for b in self.blocks("text") {
            match b.get("text").map(P::str) {
                Some(Some(s)) => parts.push(s),
                None => parts.push(""),
                _ => return Err(Refused("a text block's text is not a string")),
            }
        }
        Ok(match parts.as_slice() {
            [] => Cow::Borrowed(""),
            [one] => Cow::Borrowed(pystr::strip(one)),
            _ => Cow::Owned(pystr::strip(&parts.join(" ")).to_string()),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::rec::{Blocks, get, truthy};
    use romp_json::dumps;

    /// A small generator: any value, the shapes of a message among them.
    fn any(r: &mut u64, deep: u32) -> Value {
        let mut n = |m: u64| {
            *r = r.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407);
            (*r >> 33) % m
        };
        let words = ["", "text", "a", "é🎈\u{2028}", "tool_use", " x ", "type", "message", "content"];
        match n(if deep == 0 { 7 } else { 9 }) {
            0 => Value::Null,
            1 => Value::Bool(n(2) == 0),
            2 => Value::Int([0, 1, -1, i64::MAX, i64::MIN, 1 << 40][n(6) as usize]),
            3 => Value::Float([0.0, -0.0, 1.5, f64::INFINITY, 1e300][n(5) as usize]),
            4 => Value::BigInt("123456789012345678901234567890".into()),
            5 => Value::Str("long ".repeat(n(90) as usize)),
            6 => Value::Str(words[n(9) as usize].into()),
            7 => Value::Array((0..n(4)).map(|_| any(r, deep - 1)).collect()),
            _ => dict(r, deep - 1),
        }
    }

    fn dict(r: &mut u64, deep: u32) -> Value {
        *r = r.wrapping_mul(6364136223846793005).wrapping_add(1442695040888963407); // an empty one draws nothing more
        let keys = ["type", "message", "content", "text", "own key", "é", "id", "uuid"];
        let start = (*r >> 40) as usize;
        Value::Object((0..(*r >> 50) as usize % 8).map(|i| (keys[(start + i) % 8].to_string(), any(r, deep))).collect())
    }

    #[test]
    fn a_record_comes_back_as_it_was_and_reads_the_same_in_place() {
        let mut r = 7;
        let mut read = 0;
        for _ in 0..40_000 {
            let Value::Object(mut o) = dict(&mut r, 3) else { unreachable!() };
            if (r >> 35) % 3 == 0 {
                o.retain(|(k, _)| k != "message");
                let mut list: Vec<Value> = (0..(r >> 37) % 4).map(|_| dict(&mut r, 1)).collect();
                list.push(Value::Object(vec![("type".into(), Value::Str("text".into())), ("text".into(), any(&mut r, 0))]));
                let content = if (r >> 39) % 3 > 0 { Value::Array(list) } else { any(&mut r, 0) };
                o.push(("message".into(), Value::Object(vec![("content".into(), content)])));
            }
            let p = Packed::of(&o);
            assert_eq!(dumps(&p.value()), dumps(&Value::Object(o.clone())));
            assert_eq!(p.members().map(|(k, _)| k.to_string()).collect::<Vec<_>>(), o.iter().map(|(k, _)| k.clone()).collect::<Vec<_>>());
            for k in ["type", "message", "own key", "é", "absent"] {
                assert_eq!(p.get(k).map(|v| dumps(&v.value())), get(&o, k).map(dumps));
                assert_eq!(p.has(k), truthy(get(&o, k)), "{k}");
                assert_eq!(p.get(k).and_then(P::str), get(&o, k).and_then(|v| if let Value::Str(s) = v { Some(s.as_str()) } else { None }));
            }
            let was = Blocks::of(get(&o, "message"));
            match (p.text(), was.text()) {
                (Ok(a), Ok(b)) => assert_eq!(a, b),
                (a, b) => assert_eq!(a.is_err(), b.is_err()),
            }
            read += was.typed("text").count();
            assert_eq!(p.blocks("text").map(|b| dumps(&b.value())).collect::<Vec<_>>(), was.typed("text").map(|b| dumps(&Value::Object(b.to_vec()))).collect::<Vec<_>>());
        }
        assert!(read > 5_000, "{read}");
    }
}

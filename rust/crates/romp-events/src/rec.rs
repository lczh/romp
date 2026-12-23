//! Reading a decoded record as Python's helpers do: `dict.get`, truthiness, and event_model's `_content` and `_text_of`.

use crate::Refused;
use romp_json::Value;
use romp_views::pystr;
use std::borrow::Cow;

/// A decoded record's members.
pub type Rec = Vec<(String, Value)>;

/// `d.get(k)` over a dict's members (None for an absent key; a present null is `Some(Null)`).
pub fn get<'a>(o: &'a [(String, Value)], k: &str) -> Option<&'a Value> {
    o.iter().find(|(n, _)| n == k).map(|(_, v)| v)
}

/// `bool(v)`, absent as None.
pub fn truthy(v: Option<&Value>) -> bool {
    match v {
        None | Some(Value::Null) => false,
        Some(Value::Bool(b)) => *b,
        Some(Value::Int(i)) => *i != 0,
        Some(Value::BigInt(_)) => true,
        Some(Value::Float(f)) => *f != 0.0, // NaN is true, as in Python
        Some(Value::Str(s)) => !s.is_empty(),
        Some(Value::Array(a)) => !a.is_empty(),
        Some(Value::Object(o)) => !o.is_empty(),
    }
}

/// `v == "…"`.
pub fn is(v: Option<&Value>, s: &str) -> bool {
    matches!(v, Some(Value::Str(x)) if x == s)
}

/// `v or None` where only a string can be used: a truthy value of another type is refused under `why`.
pub fn str_or_none<'a>(v: Option<&'a Value>, why: &'static str) -> Result<Option<&'a str>, Refused> {
    match v {
        Some(Value::Str(s)) if !s.is_empty() => Ok(Some(s)),
        v if truthy(v) => Err(Refused(why)),
        _ => Ok(None),
    }
}

/// `_content(message)`: a list as it is, a non-blank string as one text block, anything else as no blocks.
pub enum Blocks<'a> {
    List(&'a [Value]),
    Text(&'a str),
}

impl<'a> Blocks<'a> {
    pub fn of(message: Option<&'a Value>) -> Blocks<'a> {
        let Some(Value::Object(m)) = message else { return Blocks::List(&[]) };
        match get(m, "content") {
            Some(Value::Str(s)) if !pystr::strip(s).is_empty() => Blocks::Text(s),
            Some(Value::Array(a)) => Blocks::List(a),
            _ => Blocks::List(&[]),
        }
    }

    pub fn is_empty(&self) -> bool {
        matches!(self, Blocks::List([]))
    }

    /// The dict blocks of `type` `t` in a list (a bare string holds none but its text).
    pub fn typed(&self, t: &'static str) -> impl Iterator<Item = &'a [(String, Value)]> + use<'a> {
        let l: &'a [Value] = match self {
            Blocks::List(l) => l,
            Blocks::Text(_) => &[],
        };
        l.iter().filter_map(move |b| match b {
            Value::Object(o) if is(get(o, "type"), t) => Some(o.as_slice()),
            _ => None,
        })
    }

    /// Whether the first block is a `tool_result` (`_is_tool_result`).
    pub fn opens_with_result(&self) -> bool {
        matches!(self, Blocks::List([Value::Object(o), ..]) if is(get(o, "type"), "tool_result"))
    }

    /// `_text_of(blocks)`: the text blocks joined by a space, stripped. Python's join raises on a text that is not a
    /// string.
    pub fn text(&self) -> Result<Cow<'a, str>, Refused> {
        if let Blocks::Text(s) = self {
            return Ok(Cow::Borrowed(pystr::strip(s)));
        }
        let mut parts = Vec::new();
        for b in self.typed("text") {
            match get(b, "text") {
                Some(Value::Str(s)) => parts.push(s.as_str()),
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

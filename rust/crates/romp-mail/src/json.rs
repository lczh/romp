//! `json.loads` and `json.dumps`, over romp-json's value: what the first takes (NaN, any size of integer, a name twice, half a surrogate
//! pair, for a body any UTF), and the words of its refusals, which some of the mail service's texts carry. serde_json takes less and says
//! other words.
use crate::halves::{self, carry};
use crate::py::{self, Fault};
pub use romp_json::Value;
use std::path::Path;

const DEEPEST: usize = 900; // about where Python's own recursion ends

struct Reader<'a> {
    text: &'a str,
    /// Its characters are carried already (halves.rs).
    is_carried: bool,
    at: usize,
    deep: usize,
    /// It stopped where Python 3.13 says something else than 3.12: at a comma with nothing after it, or at a text that ends with an escape.
    by_version: bool,
}

type Read<T> = Result<T, (&'static str, usize)>;

pub fn loads(text: &str) -> Result<Value, Fault> {
    Reader { text, is_carried: false, at: 0, deep: 0, by_version: false }.read()
}

/// `json.loads` of bytes, in any UTF: None for what it refuses.
pub fn loads_bytes(raw: &[u8]) -> Option<Value> {
    Reader { text: &decode(raw)?, is_carried: true, at: 0, deep: 0, by_version: false }.read().ok()
}

/// `json.loads(path.read_text())`.
pub fn read(path: &Path) -> Result<Value, Fault> {
    loads(&py::read_text(path)?)
}

impl Reader<'_> {
    fn read(mut self) -> Result<Value, Fault> {
        self.whole().map_err(|(what, at)| {
            if what == "RecursionError" {
                return Fault::value("RecursionError", "maximum recursion depth exceeded".into());
            }
            let before = &self.text[..at];
            let line_start = before.rfind('\n').map_or(0, |i| i + 1);
            let text = format!("{what}: line {} column {} (char {})", before.matches('\n').count() + 1, before[line_start..].chars().count() + 1, before.chars().count());
            Fault { by_version: self.by_version, ..Fault::value("JSONDecodeError", text) }
        })
    }

    fn peek(&self) -> Option<u8> {
        self.text.as_bytes().get(self.at).copied()
    }

    fn space(&mut self) {
        while matches!(self.peek(), Some(b' ' | b'\t' | b'\n' | b'\r')) {
            self.at += 1;
        }
    }

    fn take(&mut self, word: &str) -> bool {
        let is = self.text.as_bytes()[self.at..].starts_with(word.as_bytes());
        self.at += if is { word.len() } else { 0 };
        is
    }

    fn whole(&mut self) -> Read<Value> {
        if self.text.starts_with('\u{feff}') {
            return Err(("Unexpected UTF-8 BOM (decode using utf-8-sig)", 0));
        }
        self.space();
        let v = self.value()?;
        self.space();
        if self.at < self.text.len() { Err(("Extra data", self.at)) } else { Ok(v) }
    }

    fn value(&mut self) -> Read<Value> {
        for (word, v) in [("null", Value::Null), ("true", Value::Bool(true)), ("false", Value::Bool(false)), ("NaN", Value::Float(f64::NAN)),
                          ("Infinity", Value::Float(f64::INFINITY)), ("-Infinity", Value::Float(f64::NEG_INFINITY))] {
            if self.take(word) {
                return Ok(v);
            }
        }
        match self.peek() {
            Some(b'"') => self.string().map(Value::Str),
            Some(b'{' | b'[') if self.deep == DEEPEST => Err(("RecursionError", self.at)),
            Some(b'{') => self.object(),
            Some(b'[') => self.array(),
            Some(b'-' | b'0'..=b'9') => self.number(),
            _ => Err(("Expecting value", self.at)),
        }
    }

    fn object(&mut self) -> Read<Value> {
        let mut members: Vec<(String, Value)> = Vec::new();
        self.at += 1;
        self.deep += 1;
        self.space();
        if !self.take("}") {
            loop {
                if self.peek() != Some(b'"') {
                    return Err(("Expecting property name enclosed in double quotes", self.at));
                }
                let name = self.string()?;
                self.space();
                if !self.take(":") {
                    return Err(("Expecting ':' delimiter", self.at));
                }
                self.space();
                let v = self.value()?;
                match members.iter_mut().find(|(n, _)| *n == name) {
                    Some(m) => m.1 = v,
                    None => members.push((name, v)),
                }
                if self.ended("}")? {
                    break;
                }
            }
        }
        self.deep -= 1;
        Ok(Value::Object(members))
    }

    fn array(&mut self) -> Read<Value> {
        let mut items = Vec::new();
        self.at += 1;
        self.deep += 1;
        self.space();
        if !self.take("]") {
            loop {
                items.push(self.value()?);
                if self.ended("]")? {
                    break;
                }
            }
        }
        self.deep -= 1;
        Ok(Value::Array(items))
    }

    /// After a member: whether it was the last.
    fn ended(&mut self, close: &str) -> Read<bool> {
        self.space();
        if self.take(close) {
            return Ok(true);
        }
        if !self.take(",") {
            return Err(("Expecting ',' delimiter", self.at));
        }
        self.space();
        self.by_version = self.text.as_bytes()[self.at..].starts_with(close.as_bytes());
        Ok(false)
    }

    fn number(&mut self) -> Read<Value> {
        let b = self.text.as_bytes();
        let digits = |from: usize| from + b[from..].iter().take_while(|c| c.is_ascii_digit()).count();
        let whole = self.at + (b[self.at] == b'-') as usize;
        let mut end = if b.get(whole) == Some(&b'0') { whole + 1 } else { digits(whole) };
        if end == whole {
            return Err(("Expecting value", self.at));
        }
        let int_end = end;
        if b.get(end) == Some(&b'.') && digits(end + 1) > end + 1 {
            end = digits(end + 1);
        }
        if matches!(b.get(end), Some(b'e' | b'E')) {
            let exp = end + 1 + matches!(b.get(end + 1), Some(b'+' | b'-')) as usize;
            if digits(exp) > exp {
                end = digits(exp);
            }
        }
        let word = &self.text[self.at..end];
        self.at = end;
        if end > int_end {
            return Ok(Value::Float(word.parse().unwrap_or(f64::NAN)));
        }
        Ok(word.parse().map(Value::Int).unwrap_or_else(|_| Value::BigInt(word.into())))
    }

    fn hex(&mut self) -> Option<u32> {
        let four = self.text.as_bytes().get(self.at..self.at + 4).filter(|h| h.iter().all(u8::is_ascii_hexdigit))?;
        if self.at + 4 == self.text.len() {
            self.by_version = true; // 3.12 finds fault with the escape, 3.13 with the string
            return None;
        }
        let unit = four.iter().fold(0, |n, h| n * 16 + (*h as char).to_digit(16).unwrap_or(0));
        self.at += 4;
        Some(unit)
    }

    fn string(&mut self) -> Read<String> {
        let (open, mut out) = (self.at, String::new());
        self.at += 1;
        loop {
            let plain = self.text.as_bytes()[self.at..].iter().take_while(|c| !matches!(c, b'"' | b'\\' | 0..0x20)).count();
            let run = &self.text[self.at..self.at + plain];
            if self.is_carried { out.push_str(run) } else { carry(&mut out, run) }
            self.at += plain;
            let Some(c) = self.peek() else { return Err(("Unterminated string starting at", open)) };
            if c < 0x20 {
                return Err(("Invalid control character at", self.at));
            }
            self.at += 1;
            if c == b'"' {
                return Ok(out);
            }
            let slash = self.at - 1;
            let Some(e) = self.peek() else { return Err(("Unterminated string starting at", open)) };
            self.at += 1;
            out.push(match e {
                b'"' | b'\\' | b'/' => e as char,
                b'b' => '\x08',
                b'f' => '\x0c',
                b'n' => '\n',
                b'r' => '\r',
                b't' => '\t',
                b'u' => {
                    let unit = self.hex().ok_or(("Invalid \\uXXXX escape", slash + 1))?;
                    let after = self.at;
                    let low = if (0xd800..0xdc00).contains(&unit) && self.take("\\u") { self.hex() } else { None };
                    let code = if let Some(low @ 0xdc00..0xe000) = low { 0x10000 + ((unit - 0xd800) << 10) + (low - 0xdc00) } else { unit };
                    if code == unit {
                        self.at = after;
                    }
                    halves::push(&mut out, char::from_u32(code).ok_or(code));
                    continue;
                }
                _ => return Err(("Invalid \\escape", slash)),
            });
        }
    }
}

/// The text, carried, by the marks and the zeros json.detect_encoding goes by.
fn decode(raw: &[u8]) -> Option<String> {
    let b = |i: usize| raw.get(i).copied();
    let (width, big, skip) = match raw {
        [0, 0, 0xFE, 0xFF, ..] => (4, true, 4),
        [0xFF, 0xFE, 0, 0, ..] => (4, false, 4),
        [0xFE, 0xFF, ..] => (2, true, 2),
        [0xFF, 0xFE, ..] => (2, false, 2),
        [0xEF, 0xBB, 0xBF, ..] => (1, true, 3),
        _ if raw.len() >= 4 && b(0) == Some(0) => (if b(1) == Some(0) { 4 } else { 2 }, true, 0),
        _ if raw.len() >= 4 && b(1) == Some(0) => (if b(2) == Some(0) && b(3) == Some(0) { 4 } else { 2 }, false, 0),
        [0, _] => (2, true, 0),
        [_, 0] => (2, false, 0),
        _ => (1, true, 0),
    };
    let raw = &raw[skip..];
    if raw.len() % width != 0 {
        return None;
    }
    let number = |c: &[u8]| if big { c.iter().fold(0, |n, b| n << 8 | *b as u32) } else { c.iter().rev().fold(0, |n, b| n << 8 | *b as u32) };
    let mut out = String::with_capacity(raw.len());
    match width {
        1 => return utf8(raw),
        2 => char::decode_utf16(raw.chunks(2).map(|c| number(c) as u16)).for_each(|c| halves::push(&mut out, c.map_err(|e| e.unpaired_surrogate().into()))),
        _ => {
            for n in raw.chunks(4).map(number) {
                halves::push(&mut out, if (0xD800..0xE000).contains(&n) { Err(n) } else { Ok(char::from_u32(n)?) });
            }
        }
    }
    Some(out)
}

/// UTF-8 that may hold halves, three bytes each.
fn utf8(raw: &[u8]) -> Option<String> {
    let mut out = String::new();
    let mut rest = raw;
    loop {
        match std::str::from_utf8(rest) {
            Ok(s) => {
                carry(&mut out, s);
                return Some(out);
            }
            Err(e) => {
                let (good, bad) = rest.split_at(e.valid_up_to());
                carry(&mut out, std::str::from_utf8(good).ok()?);
                let [0xED, second @ 0xA0..=0xBF, third @ 0x80..=0xBF, ..] = bad else { return None };
                halves::push(&mut out, Err(0xD000 | (*second as u32 & 0x3F) << 6 | (*third as u32 & 0x3F)));
                rest = &bad[3..];
            }
        }
    }
}

/// `json.dumps(v)`.
pub fn dumps(v: &Value) -> String {
    let text = romp_json::dumps(v);
    if !text.contains("\\udbf") {
        return text; // nothing from U+10F400 on
    }
    let mut out = String::with_capacity(text.len());
    write(v, true, &mut out);
    out
}

/// `json.dumps(v)`, or not `is_ascii` `json.dumps(v, ensure_ascii=False)`, and that carried.
fn write(v: &Value, is_ascii: bool, out: &mut String) {
    let quoted = |s: &str, out: &mut String| {
        out.push('"');
        for c in halves::chars(s) {
            match c {
                Ok(c) if is_ascii || c.is_ascii() && c != '\x7f' => {
                    let mut one = String::new();
                    romp_json::write_str(&mut one, c.encode_utf8(&mut [0; 4]));
                    out.push_str(&one[1..one.len() - 1]);
                }
                Err(half) if is_ascii => out.push_str(&format!("\\u{half:04x}")),
                c => halves::push(out, c),
            }
        }
        out.push('"');
    };
    match v {
        Value::Str(s) => quoted(s, out),
        Value::Array(items) => {
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                out.push_str(if i > 0 { ", " } else { "" });
                write(item, is_ascii, out);
            }
            out.push(']');
        }
        Value::Object(members) => {
            out.push('{');
            for (i, (name, item)) in members.iter().enumerate() {
                out.push_str(if i > 0 { ", " } else { "" });
                quoted(name, out);
                out.push_str(": ");
                write(item, is_ascii, out);
            }
            out.push('}');
        }
        plain => romp_json::write_value(out, plain),
    }
}

/// A Python dict's and a Python object's manners.
pub trait Look {
    fn get(&self, name: &str) -> Option<&Value>;
    /// The text under `name`, "" for none or another kind.
    fn text(&self, name: &str) -> &str;
    fn list(&self, name: &str) -> &[Value];
    fn truthy(&self) -> bool;
    /// `str(value)`.
    fn str(&self) -> String;
}

impl Look for Value {
    fn get(&self, name: &str) -> Option<&Value> {
        let Value::Object(members) = self else { return None };
        members.iter().find(|(n, _)| n == name).map(|(_, v)| v)
    }

    fn text(&self, name: &str) -> &str {
        if let Some(Value::Str(s)) = self.get(name) { s } else { "" }
    }

    fn list(&self, name: &str) -> &[Value] {
        if let Some(Value::Array(items)) = self.get(name) { items } else { &[] }
    }

    fn truthy(&self) -> bool {
        match self {
            Value::Null => false,
            Value::Bool(b) => *b,
            Value::Int(n) => *n != 0,
            Value::BigInt(_) => true,
            Value::Float(f) => *f != 0.0,
            Value::Str(s) => !s.is_empty(),
            Value::Array(a) => !a.is_empty(),
            Value::Object(o) => !o.is_empty(),
        }
    }

    fn str(&self) -> String {
        let inner = |v: &Value| if let Value::Str(s) = v { py::repr(s) } else { v.str() };
        match self {
            Value::Null => "None".into(),
            Value::Bool(b) => if *b { "True" } else { "False" }.into(),
            Value::Float(f) if f.is_nan() => "nan".into(),
            Value::Float(f) if f.is_infinite() => if *f > 0.0 { "inf" } else { "-inf" }.into(),
            Value::Str(s) => s.clone(),
            Value::Array(a) => format!("[{}]", a.iter().map(inner).collect::<Vec<_>>().join(", ")),
            Value::Object(o) => format!("{{{}}}", o.iter().map(|(n, v)| format!("{}: {}", py::repr(n), inner(v))).collect::<Vec<_>>().join(", ")),
            number => dumps(number),
        }
    }
}

/// `value` when it is there and true, as `d.get(name) or …` asks.
pub fn given<'a>(v: &'a Value, name: &str) -> Option<&'a Value> {
    v.get(name).filter(|v| v.truthy())
}

/// `str(d.get(name) or "")`.
pub fn given_text(v: &Value, name: &str) -> String {
    given(v, name).map(Look::str).unwrap_or_default()
}

/// An object of these members in their order.
pub fn object<'a>(members: impl IntoIterator<Item = (&'a str, Value)>) -> Value {
    Value::Object(members.into_iter().map(|(n, v)| (n.to_string(), v)).collect())
}

pub fn string(s: &str) -> Value {
    Value::Str(s.into())
}

/// A short, well-formed echo of a request's value for a refusal's text (postal_service.py's _clip_json).
pub fn clip(v: &Value) -> String {
    const N: usize = 60;
    fn short(s: String) -> String {
        if s.chars().count() > N { py::first(&s, N).to_string() + "…" } else { s }
    }
    fn cut(v: &Value, keep: usize, depth: usize) -> Value {
        let mark = || string("…");
        match v {
            Value::Str(s) => Value::Str(short(s.clone())),
            Value::Object(m) if !m.is_empty() => {
                let mut out: Vec<(String, Value)> = Vec::new();
                if depth < 4 {
                    for (name, item) in m.iter().take(keep) {
                        let (name, item) = (short(name.clone()), cut(item, keep, depth + 1));
                        match out.iter_mut().find(|(n, _)| *n == name) {
                            Some(o) => o.1 = item,
                            None => out.push((name, item)),
                        }
                    }
                }
                if (depth >= 4 || m.len() > keep) && !out.iter().any(|(n, _)| n == "…") {
                    out.push(("…".into(), mark()));
                }
                Value::Object(out)
            }
            Value::Array(a) if !a.is_empty() => {
                let mut out: Vec<Value> = if depth < 4 { a.iter().take(keep).map(|i| cut(i, keep, depth + 1)).collect() } else { Vec::new() };
                if depth >= 4 || a.len() > keep {
                    out.push(mark());
                }
                Value::Array(out)
            }
            Value::Int(_) | Value::BigInt(_) | Value::Float(_) if v.str().len() > N => Value::Str(short(v.str())),
            v => v.clone(),
        }
    }
    let echo = |keep| {
        let mut out = String::new();
        write(&cut(v, keep, 0), false, &mut out);
        out
    };
    [8, 4, 2, 1].into_iter().map(echo).find(|s| s.chars().count() <= 4 * N).unwrap_or_else(|| echo(0))
}

#[cfg(test)]
mod tests {
    use super::*;

    // What CPython 3.12 answers.
    #[test]
    fn it_reads_what_python_reads() {
        for (given, want) in [("[1, -0, 1.50, 1e5, 123456789012345678901234567890]", "[1, 0, 1.5, 100000.0, 123456789012345678901234567890]"),
                              (" {\"a\": 1, \"b\": NaN, \"a\": [Infinity, -Infinity]} ", "{\"a\": [Infinity, -Infinity], \"b\": NaN}"),
                              (r#""\ud83d\ude42 \u00e9\/""#, r#""\ud83d\ude42 \u00e9/""#)] {
            assert_eq!(dumps(&loads(given).unwrap()), want);
        }
        assert!(loads(&("[".repeat(5000) + &"]".repeat(5000))).is_err());
    }

    #[test]
    fn it_refuses_in_pythons_words() {
        for (given, want) in [("", "Expecting value: line 1 column 1 (char 0)"), ("{\"é\": 1,\n x}", "Expecting property name enclosed in double quotes: line 2 column 2 (char 10)"),
                              ("[1 2]", "Expecting ',' delimiter: line 1 column 4 (char 3)"), ("{\"a\" 1}", "Expecting ':' delimiter: line 1 column 6 (char 5)"),
                              ("01", "Extra data: line 1 column 2 (char 1)"), ("\"ab", "Unterminated string starting at: line 1 column 1 (char 0)"),
                              ("\"a\nb\"", "Invalid control character at: line 1 column 3 (char 2)"), ("\"\\x\"", "Invalid \\escape: line 1 column 2 (char 1)"),
                              ("\"\\u12g4\"", "Invalid \\uXXXX escape: line 1 column 3 (char 2)"), ("-", "Expecting value: line 1 column 1 (char 0)"),
                              ("\"\\u0041", "Invalid \\uXXXX escape: line 1 column 3 (char 2)"), ("\"\\ud83d\\ude42", "Invalid \\uXXXX escape: line 1 column 9 (char 8)")] {
            assert_eq!(loads(given).unwrap_err().text, want, "{given}");
        }
        // and which of them 3.13 says otherwise
        for (given, is) in [("{\"a\": 1 , }", true), ("[1,]", true), ("[[1,\n]", true), ("{\"a\": [1, 2], 3}", false), ("[1,", false), ("{,}", false), ("[1, }", false), ("{\"a\": ]", false),
                            ("\"\\u0041", true), ("\"\\ud83d\\ude42", true), ("\"\\u004", false), ("\"\\u0041\"x", false)] {
            assert_eq!(loads(given).unwrap_err().by_version, is, "{given}");
        }
    }

    #[test]
    fn an_echo_is_short_and_well_formed() {
        assert_eq!(clip(&loads("[[[[[1]]]], \"é\\n\"]").unwrap()), "[[[[[\"…\"]]]], \"é\\n\"]");
        assert_eq!(clip(&string(&"x".repeat(70))), format!("\"{}…\"", "x".repeat(60)));
        let wide = Value::Object((0..9).map(|i| (i.to_string(), string(&"y".repeat(50)))).collect());
        assert_eq!(clip(&wide), format!("{{\"0\": \"{0}\", \"1\": \"{0}\", \"…\": \"…\"}}", "y".repeat(50)));
    }

    #[test]
    fn values_print_as_pythons() {
        assert_eq!(loads("[1, null, true, \"it's\", {\"a\": 1.0}]").unwrap().str(), "[1, None, True, \"it's\", {'a': 1.0}]");
    }

    #[test]
    fn halves_of_pairs_come_and_go_as_they_are() {
        for (given, want) in [(r#""a\ud800x""#, r#""a\ud800x""#), (r#""\ud83d\ude42\udc00\\ud800""#, r#""\ud83d\ude42\udc00\\ud800""#),
                              (r#"["\uD83D\u0041", "\udbff"]"#, r#"["\ud83dA", "\udbff"]"#), (r#"{"\udfff": "\ud800\ud800\udc00"}"#, r#"{"\udfff": "\ud800\ud800\udc00"}"#)] {
            assert_eq!(dumps(&loads(given).unwrap()), want);
        }
        assert_eq!(loads(r#""ab\ud801""#).unwrap(), string("ab\u{10f801}"));
        assert!(loads(r#""\"#).is_err() && loads(r#""\u12"#).is_err() && loads(r#""\é""#).is_err());
    }

    #[test]
    fn a_character_that_is_one_is_never_a_half() {
        for c in ["\u{10F7FE}", "\u{10F7FF}", "\u{10F800}", "\u{10FBFF}", "\u{10FFFD}", "\u{10FFFF}", "\u{10F7FF}\u{10F800}", "\u{10F800}\u{10F7FF}\u{10F7FF}"] {
            let escaped: String = c.encode_utf16().map(|u| format!("\\u{u:04x}")).collect();
            let want = format!("[\"{escaped}\", \"\\ud800{escaped}\\udfff\"]");
            let wide = |s: &str| s.encode_utf16().flat_map(u16::to_le_bytes).collect::<Vec<u8>>();
            let raw = format!("[\"{c}\", \"\\ud800{c}\\udfff\"]");
            for given in [want.as_bytes().to_vec(), raw.as_bytes().to_vec(), wide(&want), wide(&raw), raw.chars().flat_map(|c| (c as u32).to_be_bytes()).collect()] {
                assert_eq!(dumps(&loads_bytes(&given).unwrap()), want, "{c:?}");
            }
            let v = loads(&want).unwrap();
            assert!(v == loads(&raw).unwrap() && matches!(&v, Value::Array(a) if a[0] == string(&halves::carried(c)) && a[0] != a[1]));
            assert_eq!(dumps(&string(&halves::carried(c))), format!("\"{escaped}\""));
        }
        assert_eq!(dumps(&string("cut\u{10F7FF}…")), r#""cut\u2026""#);
        assert_eq!(dumps(&loads(r#""\\udbfe\\udc00 \\\ud800""#).unwrap()), r#""\\udbfe\\udc00 \\\ud800""#);
    }

    #[test]
    fn a_body_may_be_in_any_utf() {
        let text = "{\"é\": \"\u{1f642}\"}";
        let wide = |s: &str| s.encode_utf16().flat_map(u16::to_le_bytes).collect::<Vec<u8>>();
        let with = |mark: &[u8], b: Vec<u8>| [mark, &b].concat();
        for raw in [text.as_bytes().to_vec(), with(b"\xef\xbb\xbf", text.into()), wide(text), with(b"\xff\xfe", wide(text)),
                    text.encode_utf16().flat_map(u16::to_be_bytes).collect(), text.chars().flat_map(|c| (c as u32).to_be_bytes()).collect(),
                    with(b"\xff\xfe\0\0", text.chars().flat_map(|c| (c as u32).to_le_bytes()).collect())] {
            assert_eq!(dumps(&loads_bytes(&raw).unwrap()), "{\"\\u00e9\": \"\\ud83d\\ude42\"}", "{raw:?}");
        }
        assert_eq!(dumps(&loads_bytes(b"\"\xed\xa0\x80\"").unwrap()), "\"\\ud800\"");
        for raw in [&b"\xff\xfe\xfa"[..], b"\"\xe9\"", b"", b"\xef\xbb\xbf\xef\xbb\xbf1"] {
            assert_eq!(loads_bytes(raw), None);
        }
        assert_eq!(loads_bytes(b"17"), Some(Value::Int(17)));
    }
}

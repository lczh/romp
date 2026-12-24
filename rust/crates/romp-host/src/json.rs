//! JSON read in place. The host carries records it does not own: a record goes from the CLI to the journal and the kernel as
//! the bytes the CLI wrote, and only the few fields the host acts on are looked at. So this reads members out of a text without
//! building it: nesting has no limit, a number is never rewritten, and a lone surrogate (JavaScript writes one for a string
//! cut inside an emoji) is no error. What it accepts is JSON whole: a line that is not is never passed on.

const WS: &[u8] = b" \t\n\r";

fn ws(b: &[u8], mut i: usize) -> usize {
    while i < b.len() && WS.contains(&b[i]) {
        i += 1;
    }
    i
}

/// The end of the string opening at `i`.
fn string(b: &[u8], i: usize) -> Option<usize> {
    if b.get(i) != Some(&b'"') {
        return None;
    }
    let mut i = i + 1;
    loop {
        match *b.get(i)? {
            b'"' => return Some(i + 1),
            b'\\' => match *b.get(i + 1)? {
                b'"' | b'\\' | b'/' | b'b' | b'f' | b'n' | b'r' | b't' => i += 2,
                b'u' => {
                    if !b.get(i + 2..i + 6)?.iter().all(u8::is_ascii_hexdigit) {
                        return None;
                    }
                    i += 6;
                }
                _ => return None,
            },
            c if c < 0x20 => return None,
            _ => i += 1,
        }
    }
}

fn digits(b: &[u8], mut i: usize) -> Option<usize> {
    let from = i;
    while b.get(i).is_some_and(u8::is_ascii_digit) {
        i += 1;
    }
    (i > from).then_some(i)
}

fn number(b: &[u8], mut i: usize) -> Option<usize> {
    if b.get(i) == Some(&b'-') {
        i += 1;
    }
    i = if b.get(i) == Some(&b'0') { i + 1 } else { digits(b, i)? };
    if b.get(i) == Some(&b'.') {
        i = digits(b, i + 1)?;
    }
    if matches!(b.get(i), Some(b'e' | b'E')) {
        i += 1;
        if matches!(b.get(i), Some(b'+' | b'-')) {
            i += 1;
        }
        i = digits(b, i)?;
    }
    Some(i)
}

fn scalar(b: &[u8], i: usize) -> Option<usize> {
    for w in [&b"true"[..], b"false", b"null"] {
        if b[i..].starts_with(w) {
            return Some(i + w.len());
        }
    }
    match b.get(i)? {
        b'"' => string(b, i),
        _ => number(b, i),
    }
}

/// The end of the value at `i` (no leading space), checked whole. A stack of its own, so no depth ends the process.
fn value(b: &[u8], i: usize) -> Option<usize> {
    let mut i = i;
    let mut open: Vec<u8> = Vec::new();
    loop {
        // a value starts here
        match *b.get(i)? {
            c @ (b'{' | b'[') => {
                let close = if c == b'{' { b'}' } else { b']' };
                i = ws(b, i + 1);
                if b.get(i) == Some(&close) {
                    i += 1;
                } else {
                    open.push(close);
                    if close == b'}' {
                        i = key(b, i)?;
                    }
                    continue;
                }
            }
            _ => i = scalar(b, i)?,
        }
        // a value ended here
        loop {
            let Some(&close) = open.last() else { return Some(i) };
            i = ws(b, i);
            match *b.get(i)? {
                b',' => {
                    i = ws(b, i + 1);
                    if close == b'}' {
                        i = key(b, i)?;
                    }
                    break;
                }
                c if c == close => {
                    open.pop();
                    i += 1;
                }
                _ => return None,
            }
        }
    }
}

/// Past a member's name and colon, to its value.
fn key(b: &[u8], i: usize) -> Option<usize> {
    let i = ws(b, string(b, i)?);
    (b.get(i) == Some(&b':')).then(|| ws(b, i + 1))
}

/// One JSON value's text, known to be valid.
#[derive(Clone, Copy, PartialEq, Debug)]
pub struct Raw<'a>(&'a str);

impl<'a> Raw<'a> {
    /// The one value `b` holds, spaces around it aside; None when it is not UTF-8 or not JSON.
    pub fn parse(b: &'a [u8]) -> Option<Raw<'a>> {
        let t = std::str::from_utf8(b).ok()?;
        let b = t.as_bytes();
        let from = ws(b, 0);
        let to = value(b, from)?;
        (ws(b, to) == b.len()).then(|| Raw(&t[from..to]))
    }

    pub fn text(self) -> &'a str {
        self.0
    }

    pub fn is_object(self) -> bool {
        self.0.starts_with('{')
    }

    pub fn is_array(self) -> bool {
        self.0.starts_with('[')
    }

    pub fn is_string(self) -> bool {
        self.0.starts_with('"')
    }

    /// An object's member by name, the last of that name as Python's reader keeps; None for anything else.
    pub fn get(self, name: &str) -> Option<Raw<'a>> {
        if !self.is_object() {
            return None;
        }
        let b = self.0.as_bytes();
        let mut found = None;
        let mut i = ws(b, 1);
        while b[i] == b'"' {
            let end = string(b, i).expect("checked");
            let v = key(b, i).expect("checked");
            let to = value(b, v).expect("checked");
            let k = &self.0[i + 1..end - 1];
            if k == name || (k.contains('\\') && Raw(&self.0[i..end]).string().as_deref() == Some(name)) {
                found = Some(Raw(&self.0[v..to]));
            }
            i = ws(b, to);
            if b[i] != b',' {
                break;
            }
            i = ws(b, i + 1);
        }
        found
    }

    /// An array's items; none for anything else.
    pub fn items(self) -> Vec<Raw<'a>> {
        let mut out = Vec::new();
        if !self.is_array() {
            return out;
        }
        let b = self.0.as_bytes();
        let mut i = ws(b, 1);
        while b[i] != b']' {
            let to = value(b, i).expect("checked");
            out.push(Raw(&self.0[i..to]));
            i = ws(b, to);
            if b[i] == b',' {
                i = ws(b, i + 1);
            }
        }
        out
    }

    /// A string's text; a surrogate without its other half reads as U+FFFD. None for anything else.
    pub fn string(self) -> Option<String> {
        if !self.is_string() {
            return None;
        }
        let t = &self.0[1..self.0.len() - 1];
        let mut out = String::with_capacity(t.len());
        let mut rest = t;
        while let Some(at) = rest.find('\\') {
            out.push_str(&rest[..at]);
            let c = rest.as_bytes()[at + 1];
            rest = &rest[at + 2..];
            match c {
                b'n' => out.push('\n'),
                b't' => out.push('\t'),
                b'r' => out.push('\r'),
                b'b' => out.push('\u{8}'),
                b'f' => out.push('\u{c}'),
                b'u' => {
                    let hex = |s: &str| u32::from_str_radix(&s[..4], 16).expect("checked");
                    let mut u = hex(rest);
                    rest = &rest[4..];
                    if (0xd800..0xdc00).contains(&u) && rest.starts_with("\\u") {
                        let low = hex(&rest[2..]);
                        if (0xdc00..0xe000).contains(&low) {
                            u = 0x10000 + ((u - 0xd800) << 10) + (low - 0xdc00);
                            rest = &rest[6..];
                        }
                    }
                    out.push(char::from_u32(u).unwrap_or('\u{fffd}'));
                }
                c => out.push(c as char),
            }
        }
        out.push_str(rest);
        Some(out)
    }

    /// A number, whole or not, or None.
    pub fn number(self) -> Option<f64> {
        self.0.parse().ok().filter(|_| !self.is_string())
    }

    /// Python's truth: null, false, zero, and the empty string, list and object are false.
    pub fn truthy(self) -> bool {
        match self.0.as_bytes()[0] {
            b'n' | b'f' => false,
            b't' => true,
            b'"' => self.0.len() > 2,
            b'{' => self.0.as_bytes()[ws(self.0.as_bytes(), 1)] != b'}',
            b'[' => self.0.as_bytes()[ws(self.0.as_bytes(), 1)] != b']',
            _ => self.number() != Some(0.0),
        }
    }

    /// Python's str(x or ""): a string's own text, a number's text, "" for what is false.
    pub fn word(self) -> String {
        if !self.truthy() {
            return String::new();
        }
        self.string().unwrap_or_else(|| self.0.to_string())
    }
}

/// `x.get(name)`'s word, "" where there is none.
pub fn word(x: Raw, name: &str) -> String {
    x.get(name).map(Raw::word).unwrap_or_default()
}

/// A string as JSON.
pub fn quote(s: &str) -> String {
    let mut out = String::with_capacity(s.len() + 2);
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 || c as u32 == 0x7f || (0x2028..=0x2029).contains(&(c as u32)) => {
                out.push_str(&format!("\\u{:04x}", c as u32))
            }
            c => out.push(c),
        }
    }
    out.push('"');
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn p(s: &str) -> Option<Raw<'_>> {
        Raw::parse(s.as_bytes())
    }

    #[test]
    fn whole_json_or_nothing() {
        for ok in ["{}", " [1, -2.5e+3 ,{\"a\" : [ ] }] ", "\"\\ud83d\"", "0", "true", "{\"a\":1,\"a\":{}}", "\"\\u00e9\\/\""] {
            assert!(p(ok).is_some(), "{ok}");
        }
        for bad in ["", "{", "{}}", "[1,]", "{\"a\"}", "{\"a\":}", "{a:1}", "01", "1.", "-", "\"\\x\"", "\"a", "tru", "[1 2]", "{\"a\":1,}", "\"\n\"",
                    "\"\\u12g4\"", "nul", "{\"a\":1]"] {
            assert!(p(bad).is_none(), "{bad}");
        }
        assert!(Raw::parse(b"\"\xff\"").is_none());
    }

    #[test]
    fn no_depth_ends_it() {
        let deep = "[".repeat(300_000) + &"]".repeat(300_000);
        assert!(p(&deep).is_some());
        assert_eq!(p(&deep).unwrap().items().len(), 1);
    }

    #[test]
    fn members_are_found_by_name_the_last_one_counts() {
        let x = p(r#" {"a":1, "b" : {"a":[2,"}"]}, "a":"three", "\u0063":null} "#).unwrap();
        assert_eq!(x.get("a").unwrap().text(), "\"three\"");
        assert_eq!(x.get("b").unwrap().get("a").unwrap().items()[1].string().unwrap(), "}");
        assert_eq!(x.get("c").unwrap().text(), "null");
        assert!(x.get("d").is_none() && x.get("a").unwrap().get("a").is_none());
        assert!(p("{}").unwrap().get("a").is_none() && p("[]").unwrap().items().is_empty());
    }

    #[test]
    fn strings_decode_and_a_lone_surrogate_is_no_error() {
        assert_eq!(p(r#""a\n\u00e9\ud83d\ude00\"\\""#).unwrap().string().unwrap(), "a\né😀\"\\");
        assert_eq!(p(r#""x\ud83d""#).unwrap().string().unwrap(), "x\u{fffd}");
        assert_eq!(p(r#""\ud83dz\u0041""#).unwrap().string().unwrap(), "\u{fffd}zA");
        assert_eq!(p(r#""\ud83d\u0041""#).unwrap().string().unwrap(), "\u{fffd}A");
        for s in ["", "plain", "q\"\\\n\u{1}\u{2028}é😀"] {
            assert_eq!(p(&quote(s)).unwrap().string().unwrap(), s);
        }
    }

    #[test]
    fn words_and_truth_are_pythons() {
        for (t, truth, w) in [("null", false, ""), ("0", false, ""), ("0.0", false, ""), ("\"\"", false, ""), ("[ ]", false, ""), ("{ }", false, ""),
                              ("12", true, "12"), ("\"x\"", true, "x"), ("true", true, "true"), ("[0]", true, "[0]")] {
            assert_eq!((p(t).unwrap().truthy(), p(t).unwrap().word().as_str()), (truth, w), "{t}");
        }
    }
}

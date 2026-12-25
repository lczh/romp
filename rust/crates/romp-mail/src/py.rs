//! What the formats take from Python itself: how its str splits, strips and shows itself, how it reads a text file, how its errors read.
use crate::halves::{self, lossy, of_path};
use std::fmt::Write as _;
use std::io;
use std::path::Path;

pub fn is_space(c: char) -> bool {
    c.is_whitespace() || ('\x1c'..='\x1f').contains(&c)
}

pub fn strip(s: &str) -> &str {
    s.trim_matches(is_space)
}

/// `" ".join(s.split())`.
pub fn squeeze(s: &str) -> String {
    s.split(is_space).filter(|w| !w.is_empty()).collect::<Vec<_>>().join(" ")
}

pub fn first(s: &str, n: usize) -> &str {
    s.char_indices().nth(n).map_or(s, |(i, _)| &s[..i])
}

/// `s.splitlines()`.
pub fn lines(s: &str) -> Vec<&str> {
    let (mut out, mut from, mut it) = (Vec::new(), 0, s.char_indices().peekable());
    while let Some((i, c)) = it.next() {
        if !matches!(c, '\n' | '\r' | '\x0b' | '\x0c' | '\x1c'..='\x1e' | '\u{85}' | '\u{2028}' | '\u{2029}') {
            continue;
        }
        out.push(&s[from..i]);
        from = i + c.len_utf8();
        if c == '\r' && it.next_if(|(_, n)| *n == '\n').is_some() {
            from += 1;
        }
    }
    if from < s.len() {
        out.push(&s[from..]);
    }
    out
}

/// `urllib.parse.quote(s, safe=…)`; Python's fails on half a surrogate pair.
pub fn quote(s: &str, safe: &str) -> String {
    let mut out = String::new();
    for b in lossy(s).bytes() {
        if b.is_ascii_alphanumeric() || b"_.-~".contains(&b) || safe.as_bytes().contains(&b) {
            out.push(b as char);
        } else {
            let _ = write!(out, "%{b:02X}");
        }
    }
    out
}

/// A `%` text filled in: `%s`, `%d`, `%-18s` and `%%`.
pub fn fill(text: &str, args: &[&str]) -> String {
    let (mut out, mut args, mut rest) = (String::with_capacity(text.len()), args.iter(), text);
    while let Some(i) = rest.find('%') {
        out.push_str(&rest[..i]);
        let spec = &rest[i + 1..];
        let end = spec.find(|c: char| c != '-' && !c.is_ascii_digit()).expect("a % at the end of a text");
        if !spec[end..].starts_with('%') {
            let arg = args.next().expect("a text with more places than words");
            out.push_str(arg);
            if let Some(width) = spec[..end].strip_prefix('-').and_then(|w| w.parse::<usize>().ok()) {
                out.extend(std::iter::repeat_n(' ', width.saturating_sub(arg.chars().count())));
            }
        } else {
            out.push('%');
        }
        rest = &spec[end + 1..];
    }
    out + rest
}

/// `repr(s)`: every character Python would not print is spelled out.
pub fn repr(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') { '"' } else { '\'' };
    let mut out = String::from(quote);
    for c in halves::chars(s) {
        let _ = match c {
            Ok('\n') => out.write_str("\\n"),
            Ok('\r') => out.write_str("\\r"),
            Ok('\t') => out.write_str("\\t"),
            Ok(c) if c == '\\' || c == quote => write!(out, "\\{c}"),
            Ok(c) if is_printable(c) => write!(out, "{c}"),
            Ok(c) if c < '\u{100}' => write!(out, "\\x{:02x}", c as u32),
            Ok(c) if c > '\u{ffff}' => write!(out, "\\U{:08x}", c as u32),
            c => write!(out, "\\u{:04x}", c.map_or_else(|half| half, |c| c as u32)),
        };
    }
    out.push(quote);
    out
}

/// `c.isprintable()`, for every character that Unicode has assigned: controls, format characters, separators and private use are not.
fn is_printable(c: char) -> bool {
    !matches!(c as u32, 0..0x20 | 0x7f..=0xa0 | 0xad | 0x600..=0x605 | 0x61c | 0x6dd | 0x70f | 0x890..=0x891 | 0x8e2 | 0x1680 | 0x180e | 0x2000..=0x200f
              | 0x2028..=0x202f | 0x205f..=0x206f | 0x3000 | 0xe000..=0xf8ff | 0xfeff | 0xfff9..=0xfffb | 0x110bd | 0x110cd | 0x13430..=0x1343f
              | 0x1bca0..=0x1bca3 | 0x1d173..=0x1d17a | 0xe0001 | 0xe0020..=0xe007f | 0xf0000..=0x10ffff)
}

/// Why something could not be read, as Python names the exception and words it.
#[derive(Debug, Clone, PartialEq)]
pub struct Fault {
    pub kind: &'static str,
    pub text: String,
    /// The file is not there.
    pub missing: bool,
    /// Python 3.13 and later word it differently from the text here, which is 3.12's.
    pub by_version: bool,
}

impl Fault {
    pub fn value(kind: &'static str, text: String) -> Fault {
        Fault { kind, text, missing: false, by_version: false }
    }

    pub fn os(e: &io::Error, path: Option<&Path>) -> Fault {
        let named = path.map(|p| format!(": {}", repr(&of_path(p)))).unwrap_or_default();
        let kind = match e.raw_os_error() {
            Some(1 | 13) => "PermissionError",
            Some(2) => "FileNotFoundError",
            Some(17) => "FileExistsError",
            Some(20) => "NotADirectoryError",
            Some(21) => "IsADirectoryError",
            _ => "OSError",
        };
        Fault { kind, text: errno(e) + &named, missing: e.kind() == io::ErrorKind::NotFound, by_version: false }
    }
}

/// `str(e)` of an OSError with no file name.
pub fn errno(e: &io::Error) -> String {
    let Some(n) = e.raw_os_error() else { return e.to_string() };
    let said = e.to_string();
    format!("[Errno {n}] {}", said.strip_suffix(&format!(" (os error {n})")).unwrap_or(&said))
}

/// `bytes.decode()`.
pub fn decode(bytes: &[u8]) -> Result<&str, Fault> {
    std::str::from_utf8(bytes).map_err(|e| {
        let at = e.valid_up_to();
        let (n, why) = match (e.error_len(), bytes[at]) {
            (None, _) => (bytes.len() - at, "unexpected end of data"),
            (Some(_), 0x80..=0xc1 | 0xf5..) => (1, "invalid start byte"),
            (Some(n), _) => (n, "invalid continuation byte"),
        };
        let place = if n == 1 { format!("byte 0x{:02x} in position {at}", bytes[at]) } else { format!("bytes in position {at}-{}", at + n - 1) };
        Fault::value("UnicodeDecodeError", format!("'utf-8' codec can't decode {place}: {why}"))
    })
}

/// The newlines of a file opened as text: CRLF and CR read as LF.
pub fn newlines(s: String) -> String {
    if s.contains('\r') { s.replace("\r\n", "\n").replace('\r', "\n") } else { s }
}

/// `path.read_text()`.
pub fn read_text(path: &Path) -> Result<String, Fault> {
    let bytes = std::fs::read(path).map_err(|e| Fault::os(&e, Some(path)))?;
    decode(&bytes).map(|s| newlines(s.to_string()))
}

/// `path.read_text(errors="replace")`.
pub fn read_text_anyhow(path: &Path) -> io::Result<String> {
    Ok(newlines(String::from_utf8_lossy(&std::fs::read(path)?).into_owned()))
}

/// A path as pathlib writes it: no doubled slash, no `.` part, no slash at the end.
pub fn path(s: &str) -> String {
    let root = if s.starts_with("//") && !s.starts_with("///") { "//" } else if s.starts_with('/') { "/" } else { "" };
    let parts = s.split('/').filter(|p| !p.is_empty() && *p != ".").collect::<Vec<_>>().join("/");
    if root.is_empty() && parts.is_empty() { ".".into() } else { format!("{root}{parts}") }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::halves::carried;

    // What CPython 3.12 answers.
    #[test]
    fn strings_split_and_strip_as_pythons() {
        assert_eq!(lines("a\r\nb\rc\x0bd\x1ce\u{85}f\u{2028}g\n"), ["a", "b", "c", "d", "e", "f", "g"]);
        assert_eq!(lines("\n\na"), ["", "", "a"]);
        assert_eq!(strip("\x1c \u{3000}a b\u{200b}\x1f\n"), "a b\u{200b}");
        assert_eq!(squeeze(" a\x1f\u{a0} b\n"), "a b");
        assert_eq!((first("héllo", 2), first("hé", 8)), ("hé", "hé"));
    }

    #[test]
    fn texts_are_quoted_and_filled_as_pythons() {
        assert_eq!(quote("a b/ü~+%", "/"), "a%20b/%C3%BC~%2B%25");
        assert_eq!((quote("a/b", ""), quote(&carried("\u{10f800}"), "")), ("a%2Fb".into(), "%F4%8F%A0%80".into()));
        assert_eq!(fill("%-4s|%s|%d%%", &["é", "%s", "3"]), "é   |%s|3%");
        assert_eq!(repr("it's\n\u{7f}é"), "\"it's\\n\\x7fé\"");
        assert_eq!(repr("'\""), "'\\'\"'");
        assert_eq!(repr("a\\b\u{ad}\u{200b}\u{301}\u{e000}\u{1f642}\u{2028}\u{a0}é"), "'a\\\\b\\xad\\u200b\u{301}\\ue000\u{1f642}\\u2028\\xa0é'");
        assert_eq!(repr(&(carried("\u{f0000}\u{10f800}") + "\u{10f800}")), r"'\U000f0000\U0010f800\ud800'");
        for (given, want) in [("//a//b/./c/", "//a/b/c"), ("///a", "/a"), ("./x/..", "x/.."), ("", "."), ("/", "/")] {
            assert_eq!(path(given), want);
        }
    }

    #[test]
    fn errors_read_as_pythons() {
        assert_eq!(decode(b"ab\xff").unwrap_err().text, "'utf-8' codec can't decode byte 0xff in position 2: invalid start byte");
        assert_eq!(decode(b"\xe2\x82").unwrap_err().text, "'utf-8' codec can't decode bytes in position 0-1: unexpected end of data");
        assert_eq!(decode(b"\xe2\x82a").unwrap_err().text, "'utf-8' codec can't decode bytes in position 0-1: invalid continuation byte");
        assert_eq!(read_text(Path::new("/nowhere/at'all")).unwrap_err().text, "[Errno 2] No such file or directory: \"/nowhere/at'all\"");
    }
}

//! Texts as Python's str can hold them: with halves of surrogate pairs ("\ud800"), which a Rust string cannot. Here each of the 2048
//! halves is one of the last 2048 characters of Unicode. Those are characters too, if nobody's: so one that is meant has the character
//! before them all in front of it, and so has that one itself. The texts of this program are of that form, "carried". What comes in from
//! a file, a command line or the system goes through `carried` (json::loads does it for JSON), and goes out by json::dumps, or by `plain`,
//! `shown` or `lossy`.
use std::path::Path;

/// The first of the 2048.
const HALVES: char = '\u{10F800}';
/// The next character is that character.
const MEANT: char = '\u{10F7FF}';

/// Add a character, or a half by its number.
pub fn push(out: &mut String, c: Result<char, u32>) {
    match c {
        Ok(c) => {
            if c >= MEANT {
                out.push(MEANT);
            }
            out.push(c);
        }
        Err(half) => out.push(char::from_u32(HALVES as u32 + (half - 0xD800)).unwrap_or('\u{fffd}')),
    }
}

/// Whether a text is the same carried and not: nothing in it from U+100000 on.
fn is_same(text: &str) -> bool {
    !text.as_bytes().contains(&0xF4)
}

/// Add a text that comes from outside, where a text has no halves.
pub fn carry(out: &mut String, text: &str) {
    if is_same(text) {
        out.push_str(text);
    } else {
        text.chars().for_each(|c| push(out, Ok(c)));
    }
}

pub fn carried(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    carry(&mut out, text);
    out
}

/// A path, for a text.
pub fn of_path(path: &Path) -> String {
    carried(&path.to_string_lossy())
}

/// The characters of a carried text as Python has them, a half by its number.
pub fn chars(text: &str) -> impl Iterator<Item = Result<char, u32>> {
    let mut all = text.chars();
    std::iter::from_fn(move || match all.next()? {
        MEANT => all.next().map(Ok), // a text that was cut short may end here
        c if c >= HALVES => Some(Err(c as u32 - HALVES as u32 + 0xD800)),
        c => Some(Ok(c)),
    })
}

/// The text as it came, with each half as `half` has it.
fn undone(text: &str, half: impl Fn(u32) -> String) -> String {
    if is_same(text) {
        return text.into();
    }
    chars(text).fold(String::with_capacity(text.len()), |mut out, c| {
        match c {
            Ok(c) => out.push(c),
            Err(n) => out.push_str(&half(n)),
        }
        out
    })
}

/// The text as a file takes it; else where its first half stands, and which it is.
pub fn plain(text: &str) -> Result<String, (usize, u32)> {
    let first = if is_same(text) { None } else { chars(text).enumerate().find_map(|(at, c)| c.err().map(|half| (at, half))) };
    first.map_or_else(|| Ok(undone(text, |_| String::new())), Err)
}

/// The text as Python's stderr shows it.
pub fn shown(text: &str) -> String {
    undone(text, |half| format!("\\u{half:04x}"))
}

/// The text for a reader who is to have the rest of it: Python's print fails on a half.
pub fn lossy(text: &str) -> String {
    undone(text, |_| '\u{fffd}'.into())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn halves_and_the_characters_that_stand_for_them_are_told_apart() {
        for c in ["a", "\u{10F7FE}", "\u{10F7FF}", "\u{10F800}", "\u{10FBFF}", "\u{10FFFF}", "\u{10F7FF}\u{10F800}", "\u{10F800}\u{10F7FF}\u{10F7FF}"] {
            assert_eq!((plain(&carried(c)), shown(&carried(c)), lossy(&carried(c))), (Ok(c.into()), c.into(), c.into()));
            let mut half = carried(c);
            push(&mut half, Err(0xD801));
            half += "b";
            let n = c.chars().count();
            assert_eq!((plain(&half), shown(&half), lossy(&half)), (Err((n, 0xD801)), format!("{c}\\ud801b"), format!("{c}\u{fffd}b")), "the place is the one in the text itself");
        }
        assert_eq!(plain("cut\u{10F7FF}"), Ok("cut".into()));
    }
}

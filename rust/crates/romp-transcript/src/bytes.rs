//! The scans that touch every byte, eight at a time: a word's bytes are tested together (the classic "has a zero byte"
//! subtraction), and in little-endian order the lowest flag set is the first match; flags above it can be false.

const LOW: u64 = 0x0101_0101_0101_0101;
const HIGH: u64 = 0x8080_8080_8080_8080;

#[inline(always)]
fn below(w: u64, n: u8) -> u64 {
    w.wrapping_sub(LOW * n as u64) & !w & HIGH
}

#[inline(always)]
fn equals(w: u64, b: u8) -> u64 {
    below(w ^ (LOW * b as u64), 1)
}

#[inline(always)]
fn find(s: &[u8], from: usize, word: impl Fn(u64) -> u64, byte: impl Fn(u8) -> bool) -> usize {
    let mut i = from.min(s.len());
    while let Some(w) = s.get(i..i + 8) {
        let hit = word(u64::from_le_bytes(w.try_into().expect("eight bytes")));
        if hit != 0 {
            return i + (hit.trailing_zeros() / 8) as usize;
        }
        i += 8;
    }
    while i < s.len() && !byte(s[i]) {
        i += 1;
    }
    i
}

/// The first `"`, `\` or control byte (below 0x20) at or after `from`, or `s.len()`: where a JSON string's plain run ends.
#[inline]
pub(crate) fn string_stop(s: &[u8], from: usize) -> usize {
    find(s, from, |w| below(w, 0x20) | equals(w, b'"') | equals(w, b'\\'), |b| b < 0x20 || b == b'"' || b == b'\\')
}

/// The first `\n` or `\r` at or after `from`, or `s.len()`.
#[inline]
pub(crate) fn line_stop(s: &[u8], from: usize) -> usize {
    find(s, from, |w| equals(w, b'\n') | equals(w, b'\r'), |b| b == b'\n' || b == b'\r')
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn every_byte_at_every_place_as_a_byte_loop_finds_it() {
        let stop = |b: u8| b < 0x20 || b == b'"' || b == b'\\';
        for b in 0..=255u8 {
            for at in 0..20 {
                for fill in [b' ', b'a', 0x21, 0x7f, 0x80, 0xff, 0xa2, 0xdc, 0x8a] {
                    let mut s = vec![fill; 24];
                    s[at] = b;
                    s[at + 2] = b'"';
                    for from in 0..s.len() {
                        assert_eq!(string_stop(&s, from), (from..24).find(|&i| stop(s[i])).unwrap_or(24));
                        assert_eq!(line_stop(&s, from), (from..24).find(|&i| s[i] == 10 || s[i] == 13).unwrap_or(24));
                    }
                }
            }
        }
        assert_eq!(string_stop(b"abc", 9), 3);
    }
}

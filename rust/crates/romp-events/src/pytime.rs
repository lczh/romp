//! `event_model.parse_z`: a transcript timestamp to epoch seconds, or None.
//!
//! Python tries `datetime.fromisoformat` after turning every `Z` into `+00:00`, then two `strptime` formats that accept
//! more (one-digit fields, any Unicode digit). The spelling every record has is ported here; a string that holds no
//! digit is None under both; any other string is refused rather than guessed.

use crate::Refused;
use romp_views::pystr;

const WHY: Refused = Refused("a timestamp in a spelling not ported");

/// `parse_z(s)` for a string: `int()` truncates toward zero.
pub fn parse_z(s: &str) -> Result<Option<i64>, Refused> {
    Ok(parse_us(s)?.map(|us| us / 1_000_000))
}

/// The same instant in microseconds, what `datetime` holds.
pub fn parse_us(s: &str) -> Result<Option<i64>, Refused> {
    let s = pystr::strip(s);
    if !s.chars().any(char::is_numeric) {
        return Ok(None);
    }
    let b = s.as_bytes();
    // YYYY-MM-DDTHH:MM:SS
    let two = |i: usize| -> Option<i64> {
        let (a, c) = (*b.get(i)?, *b.get(i + 1)?);
        (a.is_ascii_digit() && c.is_ascii_digit()).then(|| i64::from(a - b'0') * 10 + i64::from(c - b'0'))
    };
    let at = |i: usize, c: u8| b.get(i) == Some(&c);
    let head = || Some((two(0)? * 100 + two(2)?, two(5)?, two(8)?, two(11)?, two(14)?, two(17)?));
    let Some((y, mo, d, h, mi, sec)) = head() else { return Err(WHY) };
    if !(at(4, b'-') && at(7, b'-') && at(10, b'T') && at(13, b':') && at(16, b':')) {
        return Err(WHY);
    }
    let mut i = 19;
    let mut us = 0i64;
    if at(i, b'.') {
        let from = i + 1;
        i = from;
        while b.get(i).is_some_and(u8::is_ascii_digit) {
            if i - from < 6 {
                us = us * 10 + i64::from(b[i] - b'0');
            }
            i += 1;
        }
        if i == from {
            return Err(WHY);
        }
        for _ in (i - from)..6 {
            us *= 10;
        }
    }
    let off = match &b[i..] {
        b"Z" => 0,
        [sign @ (b'+' | b'-'), _, _, b':', _, _] => {
            let (Some(oh), Some(om)) = (two(i + 1), two(i + 4)) else { return Err(WHY) };
            if oh > 23 || om > 59 {
                return Err(WHY);
            }
            (oh * 3600 + om * 60) * if *sign == b'-' { -1 } else { 1 }
        }
        _ => return Err(WHY),
    };
    if !(1900..=2200).contains(&y) || h == 24 {
        return Err(WHY); // past 2200 a float no longer holds the microseconds int() truncates; 24:00 differs by version
    }
    let leap = y % 4 == 0 && (y % 100 != 0 || y % 400 == 0);
    let dim = match mo {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 => 28 + i64::from(leap),
        _ => return Ok(None),
    };
    if d < 1 || d > dim || h > 23 || mi > 59 || sec > 59 {
        return Ok(None); // a field out of range: both parsers raise
    }
    // days from 1970-01-01 (Howard Hinnant's civil calendar)
    let (yy, mm) = if mo <= 2 { (y - 1, mo + 9) } else { (y, mo - 3) };
    let era = yy.div_euclid(400);
    let yoe = yy - era * 400;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + (153 * mm + 2) / 5 + d - 1;
    let days = era * 146_097 + doe - 719_468;
    Ok(Some((days * 86400 + h * 3600 + mi * 60 + sec - off) * 1_000_000 + us))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn stamps() {
        assert_eq!(parse_z("2026-12-22T15:14:53.123Z"), Ok(Some(1_797_952_493)));
        assert_eq!(parse_z(" 2026-12-22T10:14:53-05:00\n"), Ok(Some(1_797_952_493)));
        assert_eq!(parse_z("1969-12-31T23:59:58.5Z"), Ok(Some(-1)));
        assert_eq!(parse_z("2026-02-29T00:00:00Z"), Ok(None));
        assert_eq!(parse_z("not a time"), Ok(None));
        assert_eq!(parse_z(""), Ok(None));
        assert!(parse_z("2026-1-2T3:4:5Z").is_err());
        assert!(parse_z("2026-12-22T15:14:53").is_err());
    }
}

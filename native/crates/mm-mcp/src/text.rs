//! CPython text behaviour that Rust's standard library answers differently.

use crate::text_tables::{DECIMAL_ZEROS, PRINTABLE};
use std::cmp::Ordering;
use std::fmt::Write;

/// `str.isprintable()` for one character.
pub fn is_printable(c: char) -> bool {
    let c = c as u32;
    PRINTABLE
        .binary_search_by(|&(low, high)| {
            if high < c {
                Ordering::Less
            } else if low > c {
                Ordering::Greater
            } else {
                Ordering::Equal
            }
        })
        .is_ok()
}

/// The value of a character that `\d` matches.
pub fn decimal(c: char) -> Option<u32> {
    let c = c as u32;
    let at = DECIMAL_ZEROS.partition_point(|&zero| zero <= c);
    let value = c - DECIMAL_ZEROS.get(at.checked_sub(1)?)?;
    (value < 10).then_some(value)
}

/// `repr(text)`.
pub fn str_repr(text: &str) -> String {
    let quote = if text.contains('\'') && !text.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::with_capacity(text.len() + 2);
    out.push(quote);
    for c in text.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if c == quote => {
                out.push('\\');
                out.push(c);
            }
            c if is_printable(c) => out.push(c),
            c => {
                let cp = c as u32;
                let _ = match cp {
                    0..=0xff => write!(out, "\\x{cp:02x}"),
                    0x100..=0xffff => write!(out, "\\u{cp:04x}"),
                    _ => write!(out, "\\U{cp:08x}"),
                };
            }
        }
    }
    out.push(quote);
    out
}

/// `repr(value)`: the shortest digits that read back, an exponent from 1e16 and below 1e-4.
pub fn float_repr(value: f64) -> String {
    if value.is_nan() {
        return "nan".into();
    }
    if value.is_infinite() {
        return if value > 0.0 { "inf" } else { "-inf" }.into();
    }
    if value == 0.0 {
        return if value.is_sign_negative() {
            "-0.0"
        } else {
            "0.0"
        }
        .into();
    }
    let shortest = format!("{value:e}");
    let mantissa = shortest.split('e').next().unwrap_or_default();
    let digits = mantissa.bytes().filter(u8::is_ascii_digit).count();
    // Between two shortest spellings at the same distance CPython takes the even digit, which is
    // what rounding to that many digits gives.
    let even = format!("{value:.*e}", digits - 1);
    let text = if even.parse() == Ok(value) {
        even
    } else {
        shortest
    };
    let (mantissa, exponent) = text.split_once('e').unwrap_or((&text, "0"));
    let exponent: i32 = exponent.parse().unwrap_or(0);
    if (-4..16).contains(&exponent) {
        let decimals = usize::try_from(digits as i32 - 1 - exponent).unwrap_or(0);
        return format!("{value:.*}", decimals.max(1));
    }
    let sign = if exponent < 0 { '-' } else { '+' };
    format!("{mantissa}e{sign}{:02}", exponent.abs())
}

/// `round(value, places)`.
pub fn round(value: f64, places: usize) -> f64 {
    if value.is_finite() {
        format!("{value:.places$}").parse().unwrap_or(value)
    } else {
        value
    }
}

/// `text[:count]`.
pub fn head(text: &str, count: usize) -> &str {
    text.char_indices()
        .nth(count)
        .map_or(text, |(at, _)| &text[..at])
}

/// `text[-count:]`.
pub fn tail(text: &str, count: usize) -> &str {
    match count.checked_sub(1) {
        Some(back) => text
            .char_indices()
            .rev()
            .nth(back)
            .map_or(text, |(at, _)| &text[at..]),
        None => text,
    }
}

/// `len(text)`.
pub fn len(text: &str) -> usize {
    text.chars().count()
}

/// `text.ljust(width)`.
pub fn ljust(text: &str, width: usize) -> String {
    let missing = width.saturating_sub(len(text));
    let mut out = String::with_capacity(text.len() + missing);
    out.push_str(text);
    out.extend(std::iter::repeat_n(' ', missing));
    out
}

/// `memtomem._runtime_paths.scrub_text`: every unprintable character as `\xNN` bytes.
pub fn scrub(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for c in text.chars() {
        if is_printable(c) {
            out.push(c);
        } else {
            let mut bytes = [0; 4];
            for b in c.encode_utf8(&mut bytes).bytes() {
                let _ = write!(out, "\\x{b:02x}");
            }
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn floats() {
        for (value, text) in [
            (1.0, "1.0"),
            (0.1, "0.1"),
            (1e16, "1e+16"),
            (1e15, "1000000000000000.0"),
            (0.0001, "0.0001"),
            (0.00001, "1e-05"),
            (1.5e300, "1.5e+300"),
            (-0.0, "-0.0"),
            (123456789.125, "123456789.125"),
            (542_824_703_525_113.0 / 16.0, "33926543970319.562"),
        ] {
            assert_eq!(float_repr(value), text);
        }
        assert_eq!(round(0.00005, 4), 0.0001);
        assert_eq!(round(2.67525, 4), 2.6753);
        assert_eq!(format!("{:.2}", 0.125), "0.12");
    }

    #[test]
    fn strings() {
        assert_eq!(str_repr("a'b"), "\"a'b\"");
        assert_eq!(
            str_repr("a'\"\u{7f}\u{200b}\u{e000}é"),
            "'a\\'\"\\x7f\\u200b\\ue000é'"
        );
        assert_eq!(scrub("a\u{85}b\n"), "a\\xc2\\x85b\\x0a");
        assert_eq!(
            (head("가나다", 2), tail("가나다", 2), tail("a", 5)),
            ("가나", "나다", "a")
        );
        assert_eq!(
            (decimal('٣'), decimal('9'), decimal('a')),
            (Some(3), Some(9), None)
        );
        assert_eq!(ljust("ab", 4), "ab  ");
    }
}

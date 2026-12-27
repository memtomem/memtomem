//! CPython text semantics that differ from Rust's. Use these wherever the Python code calls
//! the `str` method of the same name; `str::trim`, `split_whitespace`, `to_lowercase` and the
//! regex crate's `\w` are not equivalent.
//!
//! Character classes answer as the reference interpreter does (`UNIDATA_VERSION`), whatever
//! Unicode version the Rust toolchain has.

use std::borrow::Cow;
use std::fmt::Write as _;

use unicode_normalization::{IsNormalized, UnicodeNormalization, is_nfc_quick};

pub use crate::py_tables::UNIDATA_VERSION;
use crate::py_tables::{ALNUM, CASE_IGNORABLE, CASED, DECIMAL_ZEROS, FOLD, PRINTABLE, UNASSIGNED};

fn within(table: &[(u32, u32)], c: char) -> bool {
    let cp = c as u32;
    let after = table.partition_point(|&(low, _)| low <= cp);
    after > 0 && cp <= table[after - 1].1
}

/// `str.isspace()` for one character: Unicode White_Space plus U+001C..U+001F. Also `\s`.
pub fn is_space(c: char) -> bool {
    c.is_whitespace() || ('\u{1c}'..='\u{1f}').contains(&c)
}

/// `str.isalnum()` for one character.
pub fn is_alnum(c: char) -> bool {
    if c.is_ascii() {
        c.is_ascii_alphanumeric()
    } else {
        within(ALNUM, c)
    }
}

/// `\w` in a `str` pattern.
pub fn is_word(c: char) -> bool {
    c == '_' || is_alnum(c)
}

/// `str.isprintable()` for one character.
pub fn is_printable(c: char) -> bool {
    if c.is_ascii() {
        (' '..='~').contains(&c)
    } else {
        within(PRINTABLE, c)
    }
}

/// The value of a decimal digit in any script. `Some` exactly where `str.isdecimal()` is true
/// and `\d` matches.
pub fn decimal_digit(c: char) -> Option<u32> {
    if c.is_ascii() {
        return c.to_digit(10);
    }
    let cp = c as u32;
    let after = DECIMAL_ZEROS.partition_point(|&zero| zero <= cp);
    let value = cp - DECIMAL_ZEROS.get(after.checked_sub(1)?)?;
    (value < 10).then_some(value)
}

/// `str.strip()`.
pub fn strip(s: &str) -> &str {
    s.trim_matches(is_space)
}

/// `str.rstrip()`.
pub fn rstrip(s: &str) -> &str {
    s.trim_end_matches(is_space)
}

/// `str.lstrip()`.
pub fn lstrip(s: &str) -> &str {
    s.trim_start_matches(is_space)
}

/// `str.split()`.
pub fn split(s: &str) -> impl Iterator<Item = &str> {
    s.split(is_space).filter(|w| !w.is_empty())
}

/// `str.splitlines()`.
pub fn splitlines(s: &str) -> Vec<&str> {
    let mut lines = Vec::new();
    let mut start = 0;
    let mut chars = s.char_indices().peekable();
    while let Some((at, c)) = chars.next() {
        let boundary = matches!(
            c,
            '\n' | '\r' | '\u{b}' | '\u{c}' | '\u{1c}'
                ..='\u{1e}' | '\u{85}' | '\u{2028}' | '\u{2029}'
        );
        if !boundary {
            continue;
        }
        lines.push(&s[start..at]);
        start = at + c.len_utf8();
        if c == '\r' && chars.next_if(|&(_, next)| next == '\n').is_some() {
            start += 1;
        }
    }
    if start < s.len() {
        lines.push(&s[start..]);
    }
    lines
}

/// `s[:n]`: the first `n` code points.
pub fn head(s: &str, n: usize) -> &str {
    s.char_indices().nth(n).map_or(s, |(at, _)| &s[..at])
}

/// `s[-n:]` for `n > 0`: the last `n` code points.
pub fn tail(s: &str, n: usize) -> &str {
    s.char_indices()
        .rev()
        .nth(n.saturating_sub(1))
        .map_or(s, |(at, _)| &s[at..])
}

/// `f"{s:<width}"`: pads by code points.
pub fn ljust(s: &str, width: usize) -> String {
    let missing = width.saturating_sub(s.chars().count());
    format!("{s}{}", " ".repeat(missing))
}

/// `str.lower()`.
pub fn lower(s: &str) -> String {
    if s.is_ascii() {
        return s.to_ascii_lowercase();
    }
    let mut out = String::with_capacity(s.len());
    for (at, c) in s.char_indices() {
        if c == 'Σ' {
            let nearest = |mut side: &mut dyn Iterator<Item = char>| {
                Iterator::find(&mut side, |&c| !within(CASE_IGNORABLE, c))
                    .is_some_and(|c| within(CASED, c))
            };
            let last = nearest(&mut s[..at].chars().rev())
                && !nearest(&mut s[at + c.len_utf8()..].chars());
            out.push(if last { 'ς' } else { 'σ' });
        } else {
            push_lower(&mut out, c);
        }
    }
    out
}

fn push_lower(out: &mut String, c: char) {
    if !c.is_ascii() && within(UNASSIGNED, c) {
        out.push(c);
    } else {
        out.extend(c.to_lowercase());
    }
}

/// `str.casefold()`.
pub fn casefold(s: &str) -> String {
    if s.is_ascii() {
        return s.to_ascii_lowercase();
    }
    let mut out = String::with_capacity(s.len());
    for c in s.chars() {
        if c.is_ascii() {
            out.push(c.to_ascii_lowercase());
        } else if let Ok(at) = FOLD.binary_search_by_key(&(c as u32), |&(cp, _)| cp) {
            out.push_str(FOLD[at].1);
        } else {
            push_lower(&mut out, c);
        }
    }
    out
}

/// `unicodedata.normalize("NFC", s)`.
pub fn nfc(s: &str) -> Cow<'_, str> {
    if s.is_ascii() || is_nfc_quick(s.chars()) == IsNormalized::Yes {
        return Cow::Borrowed(s);
    }
    // A character the reference does not know is a starter that composes with nothing.
    let mut out = String::with_capacity(s.len());
    let mut rest = s;
    while let Some((at, c)) = rest.char_indices().find(|&(_, c)| within(UNASSIGNED, c)) {
        out.extend(rest[..at].nfc());
        out.push(c);
        rest = &rest[at + c.len_utf8()..];
    }
    out.extend(rest.nfc());
    Cow::Owned(out)
}

/// `repr(s)`.
pub fn repr_str(s: &str) -> String {
    let quote = if s.contains('\'') && !s.contains('"') {
        '"'
    } else {
        '\''
    };
    let mut out = String::with_capacity(s.len() + 2);
    out.push(quote);
    for c in s.chars() {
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

/// `repr([...])` for a list of strings.
pub fn repr_str_list<S: AsRef<str>>(items: &[S]) -> String {
    let items: Vec<String> = items.iter().map(|s| repr_str(s.as_ref())).collect();
    format!("[{}]", items.join(", "))
}

/// `repr(x)`, which is also `str(x)`.
pub fn repr_float(x: f64) -> String {
    if x.is_nan() {
        return "nan".into();
    }
    if x.is_infinite() {
        return if x > 0.0 { "inf" } else { "-inf" }.into();
    }
    // `{:e}` gives as few digits as read back as `x`, as CPython's repr does. Of two such
    // numbers equally near `x` CPython takes the even one, which is what a fixed precision gives.
    let mut shortest = format!("{x:e}");
    let digits = shortest
        .bytes()
        .take_while(|&b| b != b'e')
        .filter(u8::is_ascii_digit)
        .count();
    let nearest = format!("{x:.*e}", digits - 1);
    if nearest.parse() == Ok(x) {
        shortest = nearest;
    }
    let (mantissa, exponent) = shortest.split_once('e').unwrap_or((&shortest, "0"));
    let exponent: i32 = exponent.parse().unwrap_or(0);
    if !(-4..16).contains(&exponent) {
        let sign = if exponent < 0 { '-' } else { '+' };
        return format!("{mantissa}e{sign}{:02}", exponent.abs());
    }
    let (sign, mantissa) = match mantissa.strip_prefix('-') {
        Some(rest) => ("-", rest),
        None => ("", mantissa),
    };
    let digits = mantissa.replace('.', "");
    if exponent < 0 {
        return format!("{sign}0.{}{digits}", "0".repeat(-exponent as usize - 1));
    }
    let whole = exponent as usize + 1;
    match digits.split_at_checked(whole) {
        Some((whole, "")) => format!("{sign}{whole}.0"),
        Some((whole, part)) => format!("{sign}{whole}.{part}"),
        None => format!("{sign}{digits:0<whole$}.0"),
    }
}

/// `f"{x:.{digits}f}"`.
pub fn fixed(x: f64, digits: usize) -> String {
    if x.is_nan() {
        return "nan".into();
    }
    if x.is_infinite() {
        return if x > 0.0 { "inf" } else { "-inf" }.into();
    }
    format!("{x:.digits$}")
}

/// `f"{x:g}"`.
pub fn general(x: f64) -> String {
    if !x.is_finite() {
        return fixed(x, 0);
    }
    if x == 0.0 {
        return if x.is_sign_negative() { "-0" } else { "0" }.into();
    }
    let rounded = format!("{x:.5e}");
    let (mantissa, exponent) = rounded.split_once('e').unwrap_or((&rounded, "0"));
    let exponent: i32 = exponent.parse().unwrap_or(0);
    let trim = |s: &str| {
        if s.contains('.') {
            s.trim_end_matches('0').trim_end_matches('.').to_owned()
        } else {
            s.to_owned()
        }
    };
    if (-4..6).contains(&exponent) {
        return trim(&format!("{x:.*}", (5 - exponent).max(0) as usize));
    }
    let sign = if exponent < 0 { '-' } else { '+' };
    format!("{}e{sign}{:02}", trim(mantissa), exponent.abs())
}

/// `round(x, digits)` for a float and `digits >= 0`.
pub fn round(x: f64, digits: usize) -> f64 {
    if !x.is_finite() {
        return x;
    }
    // Both CPython and Rust round the exact binary value half to even.
    format!("{x:.digits$}").parse().unwrap_or(x)
}

/// The ASCII spelling `int()` and `float()` read: stripped, with every decimal digit in 0-9.
/// `None` when a character other than a digit is not ASCII.
fn numeric_ascii(s: &str) -> Option<String> {
    strip(s)
        .chars()
        .map(|c| match decimal_digit(c) {
            Some(value) => char::from_digit(value, 10),
            None => c.is_ascii().then_some(c),
        })
        .collect()
}

/// Drops the underscores of a numeric literal. `None` when one is not between two digits.
fn without_underscores(s: &str) -> Option<String> {
    let bytes = s.as_bytes();
    let digit = |at: Option<usize>| {
        at.and_then(|at| bytes.get(at))
            .is_some_and(u8::is_ascii_digit)
    };
    for (at, &b) in bytes.iter().enumerate() {
        if b == b'_' && !(digit(at.checked_sub(1)) && digit(Some(at + 1))) {
            return None;
        }
    }
    Some(s.replace('_', ""))
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum IntError {
    /// `int()` raises `ValueError`.
    Invalid,
    /// `int()` gives a value that does not fit in an `i128`.
    TooLarge,
}

/// `int(s)`.
pub fn int_from_str(s: &str) -> Result<i128, IntError> {
    let text = numeric_ascii(s)
        .and_then(|s| without_underscores(&s))
        .ok_or(IntError::Invalid)?;
    let digits = text.strip_prefix(['+', '-']).unwrap_or(&text);
    if digits.is_empty() || !digits.bytes().all(|b| b.is_ascii_digit()) {
        return Err(IntError::Invalid);
    }
    text.parse().map_err(|_| IntError::TooLarge)
}

/// `float(s)`. `None` where it raises `ValueError`.
pub fn float_from_str(s: &str) -> Option<f64> {
    let text = without_underscores(&numeric_ascii(s)?)?;
    // Rust reads the same grammar once the underscores are gone.
    text.parse().ok()
}

/// `bytes.decode("utf-8")`, with the message of the `UnicodeDecodeError` it raises.
pub fn decode_utf8(bytes: &[u8]) -> Result<&str, String> {
    std::str::from_utf8(bytes).map_err(|error| {
        let at = error.valid_up_to();
        let first = bytes[at];
        let (len, reason) = match error.error_len() {
            None => (bytes.len() - at, "unexpected end of data"),
            Some(1) if !(0xc2..=0xf4).contains(&first) => (1, "invalid start byte"),
            Some(len) => (len, "invalid continuation byte"),
        };
        if len == 1 {
            format!("'utf-8' codec can't decode byte 0x{first:02x} in position {at}: {reason}")
        } else {
            let last = at + len - 1;
            format!("'utf-8' codec can't decode bytes in position {at}-{last}: {reason}")
        }
    })
}

/// `memtomem._runtime_paths.scrub_text`: text that is safe to print as prose.
pub fn scrub_text(text: &str) -> Cow<'_, str> {
    if text.chars().all(is_printable) {
        return Cow::Borrowed(text);
    }
    let mut out = String::with_capacity(text.len());
    for c in text.chars() {
        if is_printable(c) {
            out.push(c);
        } else {
            for b in c.encode_utf8(&mut [0; 4]).bytes() {
                let _ = write!(out, "\\x{b:02x}");
            }
        }
    }
    Cow::Owned(out)
}

/// `repr(bytes)`.
pub fn repr_bytes(bytes: &[u8]) -> String {
    let quote = if bytes.contains(&b'\'') && !bytes.contains(&b'"') {
        '"'
    } else {
        '\''
    };
    let mut out = format!("b{quote}");
    for &b in bytes {
        match b {
            b'\t' => out += "\\t",
            b'\n' => out += "\\n",
            b'\r' => out += "\\r",
            b'\\' => out += "\\\\",
            b' '..=b'~' if char::from(b) == quote => out.extend(['\\', quote]),
            b' '..=b'~' => out.push(b.into()),
            _ => out += &format!("\\x{b:02x}"),
        }
    }
    out.push(quote);
    out
}

/// Appends `s` as `json.dumps` writes a string.
pub fn push_json_str(out: &mut String, s: &str, ensure_ascii: bool) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            c if c < ' ' || (ensure_ascii && c > '~') => {
                for unit in c.encode_utf16(&mut [0; 2]) {
                    let _ = write!(out, "\\u{unit:04x}");
                }
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

/// Appends `x` as `json.dumps` writes a float.
pub fn push_json_float(out: &mut String, x: f64) {
    if x.is_nan() {
        out.push_str("NaN");
    } else if x.is_infinite() {
        out.push_str(if x > 0.0 { "Infinity" } else { "-Infinity" });
    } else {
        out.push_str(&repr_float(x));
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn bytes_are_shown_as_python_shows_them() {
        assert_eq!(repr_bytes(b"a\n\xff\\'"), r#"b"a\n\xff\\'""#);
        assert_eq!(repr_bytes(b"'\""), r#"b'\'"'"#);
    }

    #[test]
    fn information_separators_are_space() {
        assert_eq!(
            split("a\u{1c}b\u{1f} c").collect::<Vec<_>>(),
            ["a", "b", "c"]
        );
        assert_eq!(strip("\u{1d} a \u{85}"), "a");
    }

    #[test]
    fn slices_count_code_points() {
        assert_eq!(head("가나다", 2), "가나");
        assert_eq!(head("가", 2), "가");
        assert_eq!(tail("가나다", 2), "나다");
        assert_eq!(tail("가", 2), "가");
        assert_eq!(ljust("가", 3), "가  ");
    }
}

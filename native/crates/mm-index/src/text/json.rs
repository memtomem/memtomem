//! `json.loads` and `JSONDecoder.raw_decode`, with CPython's extensions (`NaN`, big integers,
//! duplicate keys) and its strictness about control characters.

use super::pyval::{Dict, MAX_DEPTH, ParseError, Parsed, PyVal, int_from_decimal};

/// How a repeated object key is read.
#[derive(Clone, Copy, PartialEq)]
pub enum Duplicates {
    LastWins,
    Reject,
}

struct Scanner<'t> {
    s: &'t [u8],
    text: &'t str,
    duplicates: Duplicates,
}

/// `json.loads(text)`.
pub fn loads(text: &str) -> Parsed<PyVal> {
    if text.starts_with('\u{feff}') {
        return Err(ParseError::Invalid);
    }
    let sc = Scanner {
        s: text.as_bytes(),
        text,
        duplicates: Duplicates::LastWins,
    };
    let (v, end) = sc.value(sc.ws(0), 0)?;
    if sc.ws(end) != text.len() {
        return Err(ParseError::Invalid);
    }
    Ok(v)
}

/// `decoder.raw_decode(text, pos)` with byte offsets. No leading whitespace is skipped.
pub fn raw_decode(text: &str, pos: usize, duplicates: Duplicates) -> Parsed<(PyVal, usize)> {
    Scanner {
        s: text.as_bytes(),
        text,
        duplicates,
    }
    .value(pos, 0)
}

impl Scanner<'_> {
    fn ws(&self, mut i: usize) -> usize {
        while matches!(self.s.get(i), Some(b' ' | b'\t' | b'\n' | b'\r')) {
            i += 1;
        }
        i
    }

    fn value(&self, i: usize, depth: usize) -> Parsed<(PyVal, usize)> {
        if depth > MAX_DEPTH {
            return Err(ParseError::Unsupported("deeply nested JSON"));
        }
        let rest = self.s.get(i..).unwrap_or_default();
        match rest.first() {
            Some(b'"') => self.string(i + 1).map(|(s, e)| (PyVal::Str(s), e)),
            Some(b'{') => self.object(i + 1, depth),
            Some(b'[') => self.array(i + 1, depth),
            Some(b'n') if rest.starts_with(b"null") => Ok((PyVal::None, i + 4)),
            Some(b't') if rest.starts_with(b"true") => Ok((PyVal::Bool(true), i + 4)),
            Some(b'f') if rest.starts_with(b"false") => Ok((PyVal::Bool(false), i + 5)),
            Some(b'N') if rest.starts_with(b"NaN") => Ok((PyVal::Float(f64::NAN), i + 3)),
            Some(b'I') if rest.starts_with(b"Infinity") => Ok((PyVal::Float(f64::INFINITY), i + 8)),
            Some(b'-') if rest.starts_with(b"-Infinity") => {
                Ok((PyVal::Float(f64::NEG_INFINITY), i + 9))
            }
            Some(b'-' | b'0'..=b'9') => self.number(i),
            _ => Err(ParseError::Invalid),
        }
    }

    fn digits(&self, mut i: usize) -> usize {
        while self.s.get(i).is_some_and(u8::is_ascii_digit) {
            i += 1;
        }
        i
    }

    fn number(&self, start: usize) -> Parsed<(PyVal, usize)> {
        let negative = self.s[start] == b'-';
        let int_start = start + usize::from(negative);
        let mut end = match self.s.get(int_start) {
            Some(b'0') => int_start + 1,
            Some(b'1'..=b'9') => self.digits(int_start),
            _ => return Err(ParseError::Invalid),
        };
        let int_end = end;
        if self.s.get(end) == Some(&b'.') {
            let frac = self.digits(end + 1);
            if frac > end + 1 {
                end = frac;
            }
        }
        if matches!(self.s.get(end), Some(b'e' | b'E')) {
            let sign = usize::from(matches!(self.s.get(end + 1), Some(b'+' | b'-')));
            let exp = self.digits(end + 1 + sign);
            if exp > end + 1 + sign {
                end = exp;
            }
        }
        if end == int_end {
            let v = int_from_decimal(negative, &self.text[int_start..int_end])
                .map_err(|_| ParseError::Invalid)?;
            return Ok((v, end));
        }
        let f = self.text[start..end]
            .parse::<f64>()
            .map_err(|_| ParseError::Invalid)?;
        Ok((PyVal::Float(f), end))
    }

    fn hex4(&self, i: usize) -> Parsed<u32> {
        let h = self.s.get(i..i + 4).ok_or(ParseError::Invalid)?;
        h.iter().try_fold(0, |n, b| {
            (*b as char)
                .to_digit(16)
                .map(|d| n * 16 + d)
                .ok_or(ParseError::Invalid)
        })
    }

    /// `i` is after the opening quote.
    fn string(&self, mut i: usize) -> Parsed<(String, usize)> {
        let mut out = String::new();
        let mut lone_surrogate = false;
        loop {
            let from = i;
            while self
                .s
                .get(i)
                .is_some_and(|b| *b != b'"' && *b != b'\\' && *b >= 0x20)
            {
                i += 1;
            }
            out.push_str(&self.text[from..i]);
            match self.s.get(i) {
                Some(b'"') if lone_surrogate => {
                    return Err(ParseError::Unsupported("a string with a lone surrogate"));
                }
                Some(b'"') => return Ok((out, i + 1)),
                Some(b'\\') => {}
                _ => return Err(ParseError::Invalid),
            }
            i += 2;
            out.push(match self.s.get(i - 1) {
                Some(b'"') => '"',
                Some(b'\\') => '\\',
                Some(b'/') => '/',
                Some(b'b') => '\u{8}',
                Some(b'f') => '\u{c}',
                Some(b'n') => '\n',
                Some(b'r') => '\r',
                Some(b't') => '\t',
                Some(b'u') => {
                    let mut code = self.hex4(i)?;
                    i += 4;
                    if (0xd800..0xdc00).contains(&code) && self.s.get(i..i + 2) == Some(b"\\u") {
                        let low = self.hex4(i + 2)?;
                        if (0xdc00..0xe000).contains(&low) {
                            code = 0x10000 + ((code - 0xd800) << 10 | (low - 0xdc00));
                            i += 6;
                        }
                    }
                    char::from_u32(code).unwrap_or_else(|| {
                        lone_surrogate = true;
                        '\u{fffd}'
                    })
                }
                _ => return Err(ParseError::Invalid),
            });
        }
    }

    fn object(&self, i: usize, depth: usize) -> Parsed<(PyVal, usize)> {
        let mut d = Dict::default();
        let mut i = self.ws(i);
        if self.s.get(i) == Some(&b'}') {
            return Ok((PyVal::Dict(d), i + 1));
        }
        loop {
            if self.s.get(i) != Some(&b'"') {
                return Err(ParseError::Invalid);
            }
            let (key, end) = self.string(i + 1)?;
            i = self.ws(end);
            if self.s.get(i) != Some(&b':') {
                return Err(ParseError::Invalid);
            }
            let (v, end) = self.value(self.ws(i + 1), depth + 1)?;
            if self.duplicates == Duplicates::Reject && d.get_str(&key).is_some() {
                return Err(ParseError::Invalid);
            }
            d.insert(PyVal::Str(key), v);
            i = self.ws(end);
            match self.s.get(i) {
                Some(b'}') => return Ok((PyVal::Dict(d), i + 1)),
                Some(b',') => i = self.ws(i + 1),
                _ => return Err(ParseError::Invalid),
            }
        }
    }

    fn array(&self, i: usize, depth: usize) -> Parsed<(PyVal, usize)> {
        let mut items = Vec::new();
        let mut i = self.ws(i);
        if self.s.get(i) == Some(&b']') {
            return Ok((PyVal::List(items), i + 1));
        }
        loop {
            let (v, end) = self.value(i, depth + 1)?;
            items.push(v);
            i = self.ws(end);
            match self.s.get(i) {
                Some(b']') => return Ok((PyVal::List(items), i + 1)),
                Some(b',') => i = self.ws(i + 1),
                _ => return Err(ParseError::Invalid),
            }
        }
    }
}

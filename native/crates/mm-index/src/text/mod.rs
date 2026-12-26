//! CPython text semantics the chunkers rely on. Positions are code points, as in Python.

pub mod json;
pub mod pyre;
pub mod pyval;
pub mod toml;
pub mod yaml;

use sha2::{Digest, Sha256};

pub use mm_core::py::{
    decimal_digit as decimal, is_space, is_word, lstrip, nfc, repr_float as float_repr, rstrip,
    split, splitlines, strip,
};

/// `not s.strip()`.
pub fn is_blank(s: &str) -> bool {
    s.chars().all(is_space)
}

pub fn char_len(s: &str) -> usize {
    if s.is_ascii() {
        s.len()
    } else {
        s.chars().count()
    }
}

/// `s[:n]`.
pub fn char_prefix(s: &str, n: usize) -> &str {
    match s.char_indices().nth(n) {
        Some((i, _)) => &s[..i],
        None => s,
    }
}

/// `s[-n:]` for `n > 0`.
pub fn char_suffix(s: &str, n: usize) -> &str {
    match s.char_indices().rev().nth(n.saturating_sub(1)) {
        Some((i, _)) => &s[i..],
        None => s,
    }
}

fn is_line_boundary(c: char) -> bool {
    matches!(
        c,
        '\n' | '\r' | '\u{b}' | '\u{c}' | '\u{1c}'..='\u{1e}' | '\u{85}' | '\u{2028}' | '\u{2029}'
    )
}

/// `str.splitlines(keepends=True)`.
pub fn splitlines_keepends(s: &str) -> Vec<&str> {
    let mut out = Vec::new();
    let mut start = 0;
    let mut chars = s.char_indices().peekable();
    while let Some((i, c)) = chars.next() {
        if !is_line_boundary(c) {
            continue;
        }
        let mut end = i + c.len_utf8();
        if c == '\r' && matches!(chars.peek(), Some((_, '\n'))) {
            chars.next();
            end += 1;
        }
        out.push(&s[start..end]);
        start = end;
    }
    if start < s.len() {
        out.push(&s[start..]);
    }
    out
}

/// `chunking.base.split_source_lines(text, keepends=True)`: a line ends at `\n` only.
pub fn source_lines_keepends(s: &str) -> Vec<&str> {
    s.split_inclusive('\n').collect()
}

/// `chunking.base.split_source_lines(text)`: also drops one `\r` before the end of a line.
pub fn source_lines(s: &str) -> Vec<&str> {
    s.split_inclusive('\n')
        .map(|l| {
            let l = l.strip_suffix('\n').unwrap_or(l);
            l.strip_suffix('\r').unwrap_or(l)
        })
        .collect()
}

pub fn newlines(s: &str) -> usize {
    s.bytes().filter(|&b| b == b'\n').count()
}

pub fn sha256_hex(bytes: &[u8]) -> String {
    let digest = Sha256::digest(bytes);
    let mut out = String::with_capacity(64);
    for b in digest.iter() {
        out.push(char::from_digit((b >> 4) as u32, 16).unwrap_or('0'));
        out.push(char::from_digit((b & 15) as u32, 16).unwrap_or('0'));
    }
    out
}

/// `Chunk.content_hash`.
pub fn content_hash(content: &str) -> String {
    sha256_hex(nfc(content).as_bytes())
}

/// What `open(path, encoding="utf-8", errors="replace").read()` gives: universal newlines.
pub fn indexer_text(data: &[u8]) -> String {
    let text = String::from_utf8_lossy(data);
    if !text.contains('\r') {
        return text.into_owned();
    }
    text.replace("\r\n", "\n").replace('\r', "\n")
}

/// The parts of a path the chunkers read, with `pathlib.PurePath` rules (Python 3.12 and 3.13).
#[derive(Debug, Clone, PartialEq)]
pub struct FileName {
    pub name: String,
    pub stem: String,
    pub suffix: String,
}

impl FileName {
    pub fn of(path: &str) -> FileName {
        let seps: &[char] = if cfg!(windows) { &['/', '\\'] } else { &['/'] };
        let name = path
            .trim_end_matches(seps)
            .rsplit(seps)
            .next()
            .unwrap_or("");
        let (stem, suffix) = match name.rfind('.') {
            Some(i) if i > 0 && i + 1 < name.len() => name.split_at(i),
            _ => (name, ""),
        };
        FileName {
            name: name.to_string(),
            stem: stem.to_string(),
            suffix: suffix.to_string(),
        }
    }

    pub fn suffix_lower(&self) -> String {
        self.suffix.to_lowercase()
    }
}

/// `json.dumps(s, ensure_ascii=False)`.
pub fn json_unicode(s: &str, out: &mut String) {
    mm_core::py::push_json_str(out, s, false);
}

/// `json.dumps(list_of_str)`.
pub fn json_str_list<S: AsRef<str>>(items: &[S]) -> String {
    let mut out = String::from("[");
    for (i, item) in items.iter().enumerate() {
        if i > 0 {
            out.push_str(", ");
        }
        mm_core::py::push_json_str(&mut out, item.as_ref(), true);
    }
    out.push(']');
    out
}

/// `key_spellings`: a stored key, and on macOS the decomposed form older rows may have.
pub fn nfc_forms(key: &str) -> Vec<String> {
    let mut out = vec![key.to_string()];
    if mm_core::paths::FOLDS_UNICODE_FORMS && !key.is_ascii() {
        use unicode_normalization::UnicodeNormalization;
        let decomposed: String = key.nfd().collect();
        if decomposed != key {
            out.push(decomposed);
        }
    }
    out
}

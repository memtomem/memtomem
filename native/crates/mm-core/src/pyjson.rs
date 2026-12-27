//! Python values as `json.loads` builds them and `json.dumps` writes them.
//!
//! `serde_json` differs where a config file or an environment variable can show it: it refuses
//! `NaN`, `Infinity` and `1e400`, and its error messages are not CPython's.

use std::collections::BTreeSet;

use crate::py;

/// A namespace rule that passed validation (`NamespacePolicyRule`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Rule {
    pub path_glob: String,
    pub namespace: String,
}

#[derive(Debug, Clone)]
pub enum Val {
    None,
    Bool(bool),
    Int(i128),
    Float(f64),
    Str(String),
    List(Vec<Val>),
    Dict(Vec<(String, Val)>),
    /// `pathlib.Path`, as `str()` spells it.
    Path(String),
    Set(BTreeSet<String>),
    Rule(Rule),
}

impl Val {
    /// `type(v).__name__`.
    pub fn type_name(&self) -> &'static str {
        match self {
            Val::None => "NoneType",
            Val::Bool(_) => "bool",
            Val::Int(_) => "int",
            Val::Float(_) => "float",
            Val::Str(_) => "str",
            Val::List(_) => "list",
            Val::Dict(_) => "dict",
            Val::Path(_) if cfg!(windows) => "WindowsPath",
            Val::Path(_) => "PosixPath",
            Val::Set(_) => "frozenset",
            Val::Rule(_) => "NamespacePolicyRule",
        }
    }

    pub fn as_str(&self) -> Option<&str> {
        match self {
            Val::Str(s) => Some(s),
            _ => None,
        }
    }

    pub fn as_dict(&self) -> Option<&[(String, Val)]> {
        match self {
            Val::Dict(items) => Some(items),
            _ => None,
        }
    }

    /// The number this value is to Python's arithmetic, where `True` is 1.
    pub fn as_number(&self) -> Option<f64> {
        match self {
            Val::Bool(b) => Some(f64::from(u8::from(*b))),
            Val::Int(i) => Some(*i as f64),
            Val::Float(f) => Some(*f),
            _ => None,
        }
    }

    /// `a == b`, except that NaN equals itself.
    pub fn py_eq(&self, other: &Val) -> bool {
        match (self, other) {
            (Val::None, Val::None) => true,
            (Val::Str(a), Val::Str(b)) | (Val::Path(a), Val::Path(b)) => a == b,
            (Val::List(a), Val::List(b)) => {
                a.len() == b.len() && a.iter().zip(b).all(|(a, b)| a.py_eq(b))
            }
            (Val::Dict(a), Val::Dict(b)) => {
                a.len() == b.len()
                    && a.iter()
                        .all(|(k, v)| get(b, k).is_some_and(|other| v.py_eq(other)))
            }
            (Val::Set(a), Val::Set(b)) => a == b,
            (Val::Rule(a), Val::Rule(b)) => a == b,
            (Val::Int(a), Val::Int(b)) => a == b,
            _ => match (self.as_number(), other.as_number()) {
                (Some(a), Some(b)) => a == b || (a.is_nan() && b.is_nan()),
                _ => false,
            },
        }
    }

    /// `str(v)` for the scalars a config file can hold.
    pub fn py_str(&self) -> String {
        match self {
            Val::Str(s) | Val::Path(s) => s.clone(),
            other => other.py_repr(),
        }
    }

    /// `repr(v)`.
    pub fn py_repr(&self) -> String {
        match self {
            Val::None => "None".into(),
            Val::Bool(true) => "True".into(),
            Val::Bool(false) => "False".into(),
            Val::Int(i) => i.to_string(),
            Val::Float(f) => py::repr_float(*f),
            Val::Str(s) => py::repr_str(s),
            Val::List(items) => {
                let items: Vec<_> = items.iter().map(Val::py_repr).collect();
                format!("[{}]", items.join(", "))
            }
            Val::Dict(items) => {
                let items: Vec<_> = items
                    .iter()
                    .map(|(k, v)| format!("{}: {}", py::repr_str(k), v.py_repr()))
                    .collect();
                format!("{{{}}}", items.join(", "))
            }
            Val::Path(s) => format!("{}({})", self.type_name(), py::repr_str(s)),
            Val::Set(items) => {
                let items: Vec<_> = items.iter().map(|s| py::repr_str(s)).collect();
                format!("frozenset({{{}}})", items.join(", "))
            }
            Val::Rule(r) => format!(
                "NamespacePolicyRule(path_glob={}, namespace={})",
                py::repr_str(&r.path_glob),
                py::repr_str(&r.namespace)
            ),
        }
    }
}

/// `items[key]`.
pub fn get<'a>(items: &'a [(String, Val)], key: &str) -> Option<&'a Val> {
    items.iter().find(|(k, _)| k == key).map(|(_, v)| v)
}

/// `items[key] = value`: an existing key keeps its place.
pub fn set(items: &mut Vec<(String, Val)>, key: &str, value: Val) {
    match items.iter_mut().find(|(k, _)| k == key) {
        Some((_, slot)) => *slot = value,
        None => items.push((key.to_owned(), value)),
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum JsonError {
    /// `json.JSONDecodeError`, with its `str()`.
    Decode(String),
    /// CPython reads the text and this parser does not hold the value.
    Unsupported(&'static str),
}

/// Far below CPython's own limit, whose place depends on the platform's stack.
const MAX_DEPTH: usize = 200;

/// `json.loads(text)`.
pub fn loads(text: &str) -> Result<Val, JsonError> {
    match loads_replacing(text)? {
        (value, None) => Ok(value),
        (_, Some(what)) => Err(JsonError::Unsupported(what)),
    }
}

/// What [`loads_replacing`] puts for half a surrogate pair: a noncharacter, which no text means.
pub const HALF_PAIR: char = '\u{ffff}';

/// `json.loads(text)` with a stand-in for each part that `Val` cannot hold ([`HALF_PAIR`] for half
/// a surrogate pair), and what the last of them was.
pub fn loads_replacing(text: &str) -> Result<(Val, Option<&'static str>), JsonError> {
    if text.starts_with('\u{feff}') {
        return Err(decode_error(
            "Unexpected UTF-8 BOM (decode using utf-8-sig)",
            text,
            0,
        ));
    }
    let mut parser = Parser::new(text);
    let value = parser.whole()?;
    Ok((value, parser.unsupported))
}

/// `json.loads(text)` with an `object_pairs_hook` that refuses a key that comes twice in one
/// object. `None` when the text is refused.
pub fn loads_unique(text: &str) -> Option<Val> {
    let mut parser = Parser::new(text);
    let value = parser.whole().ok()?;
    (!parser.repeats && !text.starts_with('\u{feff}')).then_some(value)
}

/// `at` is a byte offset at a character boundary, or one past it inside an escape.
fn decode_error(what: &str, text: &str, at: usize) -> JsonError {
    let before = &text[..at.min(text.len())];
    let line = before.matches('\n').count() + 1;
    let column = before.rsplit('\n').next().unwrap_or("").chars().count() + 1;
    let position = before.chars().count();
    JsonError::Decode(format!(
        "{what}: line {line} column {column} (char {position})"
    ))
}

struct Parser<'a> {
    text: &'a str,
    bytes: &'a [u8],
    /// A value CPython holds and `Val` cannot. Reported only when the rest of the text parses.
    unsupported: Option<&'static str>,
    /// Some object has a key twice.
    repeats: bool,
}

type Parsed<T> = Result<(T, usize), JsonError>;

impl<'a> Parser<'a> {
    fn new(text: &'a str) -> Self {
        Parser {
            text,
            bytes: text.as_bytes(),
            unsupported: None,
            repeats: false,
        }
    }
}

impl Parser<'_> {
    fn whole(&mut self) -> Result<Val, JsonError> {
        let start = self.skip_space(0);
        let (value, end) = self.value(start, 0)?;
        let end = self.skip_space(end);
        if end != self.text.len() {
            return Err(decode_error("Extra data", self.text, end));
        }
        Ok(value)
    }

    fn skip_space(&self, mut at: usize) -> usize {
        while matches!(self.bytes.get(at), Some(b' ' | b'\t' | b'\n' | b'\r')) {
            at += 1;
        }
        at
    }

    fn fail<T>(&self, what: &str, at: usize) -> Result<T, JsonError> {
        Err(decode_error(what, self.text, at))
    }

    fn value(&mut self, at: usize, depth: usize) -> Parsed<Val> {
        if depth > MAX_DEPTH {
            return Err(JsonError::Unsupported(
                "JSON nested more than 200 levels deep",
            ));
        }
        let rest = &self.bytes[at.min(self.bytes.len())..];
        match rest.first() {
            Some(b'"') => {
                let (s, end) = self.string(at)?;
                return Ok((Val::Str(s), end));
            }
            Some(b'{') => return self.object(at, depth),
            Some(b'[') => return self.array(at, depth),
            _ => {}
        }
        for (word, value) in [
            ("null", Val::None),
            ("true", Val::Bool(true)),
            ("false", Val::Bool(false)),
            ("NaN", Val::Float(f64::NAN)),
            ("Infinity", Val::Float(f64::INFINITY)),
            ("-Infinity", Val::Float(f64::NEG_INFINITY)),
        ] {
            if rest.starts_with(word.as_bytes()) {
                return Ok((value, at + word.len()));
            }
        }
        self.number(at)
    }

    fn number(&mut self, start: usize) -> Parsed<Val> {
        let bytes = self.bytes;
        let digits = |mut at: usize| {
            while bytes.get(at).is_some_and(u8::is_ascii_digit) {
                at += 1;
            }
            at
        };
        let first = start + usize::from(self.bytes.get(start) == Some(&b'-'));
        let mut end = match self.bytes.get(first) {
            Some(b'0') => first + 1,
            Some(b'1'..=b'9') => digits(first),
            _ => return self.fail("Expecting value", start),
        };
        let mut is_float = false;
        if self.bytes.get(end) == Some(&b'.') && digits(end + 1) > end + 1 {
            end = digits(end + 1);
            is_float = true;
        }
        if matches!(self.bytes.get(end), Some(b'e' | b'E')) {
            let exponent =
                end + 1 + usize::from(matches!(self.bytes.get(end + 1), Some(b'+' | b'-')));
            if digits(exponent) > exponent {
                end = digits(exponent);
                is_float = true;
            }
        }
        let text = &self.text[start..end];
        if is_float {
            return Ok((Val::Float(text.parse().unwrap_or(f64::NAN)), end));
        }
        match text.parse() {
            Ok(value) => Ok((Val::Int(value), end)),
            Err(_) => {
                self.unsupported = Some("an integer of more than 38 digits");
                Ok((Val::Int(0), end))
            }
        }
    }

    fn object(&mut self, open: usize, depth: usize) -> Parsed<Val> {
        let mut items = Vec::new();
        let mut at = self.skip_space(open + 1);
        if self.bytes.get(at) == Some(&b'}') {
            return Ok((Val::Dict(items), at + 1));
        }
        loop {
            if self.bytes.get(at) != Some(&b'"') {
                return self.fail("Expecting property name enclosed in double quotes", at);
            }
            let (key, end) = self.string(at)?;
            at = self.skip_space(end);
            if self.bytes.get(at) != Some(&b':') {
                return self.fail("Expecting ':' delimiter", at);
            }
            let (value, end) = self.value(self.skip_space(at + 1), depth + 1)?;
            self.repeats |= get(&items, &key).is_some();
            set(&mut items, &key, value);
            at = self.skip_space(end);
            match self.bytes.get(at) {
                Some(b'}') => return Ok((Val::Dict(items), at + 1)),
                Some(b',') => {}
                _ => return self.fail("Expecting ',' delimiter", at),
            }
            let comma = at;
            at = self.skip_space(at + 1);
            if self.bytes.get(at) == Some(&b'}') {
                return self.fail("Illegal trailing comma before end of object", comma);
            }
        }
    }

    fn array(&mut self, open: usize, depth: usize) -> Parsed<Val> {
        let mut items = Vec::new();
        let mut at = self.skip_space(open + 1);
        if self.bytes.get(at) == Some(&b']') {
            return Ok((Val::List(items), at + 1));
        }
        loop {
            let (value, end) = self.value(at, depth + 1)?;
            items.push(value);
            at = self.skip_space(end);
            match self.bytes.get(at) {
                Some(b']') => return Ok((Val::List(items), at + 1)),
                Some(b',') => {}
                _ => return self.fail("Expecting ',' delimiter", at),
            }
            let comma = at;
            at = self.skip_space(at + 1);
            if self.bytes.get(at) == Some(&b']') {
                return self.fail("Illegal trailing comma before end of array", comma);
            }
        }
    }

    fn string(&mut self, open: usize) -> Parsed<String> {
        let mut out = String::new();
        let mut from = open + 1;
        let mut at = from;
        loop {
            match self.bytes.get(at) {
                None => return self.fail("Unterminated string starting at", open),
                Some(b'"') => {
                    out.push_str(&self.text[from..at]);
                    return Ok((out, at + 1));
                }
                Some(b'\\') => {
                    out.push_str(&self.text[from..at]);
                    let (c, end) = self.escape(open, at)?;
                    out.push(c);
                    from = end;
                    at = end;
                }
                Some(0..=0x1f) => return self.fail("Invalid control character at", at),
                Some(_) => at += 1,
            }
        }
    }

    /// The character the escape whose backslash is at `slash` stands for.
    fn escape(&mut self, open: usize, slash: usize) -> Parsed<char> {
        let simple = match self.bytes.get(slash + 1) {
            None => return self.fail("Unterminated string starting at", open),
            Some(b'u') => return self.unicode_escape(slash),
            Some(b'"') => '"',
            Some(b'\\') => '\\',
            Some(b'/') => '/',
            Some(b'b') => '\u{8}',
            Some(b'f') => '\u{c}',
            Some(b'n') => '\n',
            Some(b'r') => '\r',
            Some(b't') => '\t',
            Some(_) => return self.fail("Invalid \\escape", slash),
        };
        Ok((simple, slash + 2))
    }

    /// Four hex digits at `at`, which something has to follow.
    fn hex4(&self, at: usize) -> Option<u32> {
        let digits = self.text.get(at..at + 4)?;
        if at + 4 >= self.bytes.len() || !digits.bytes().all(|b| b.is_ascii_hexdigit()) {
            return None;
        }
        u32::from_str_radix(digits, 16).ok()
    }

    fn unicode_escape(&mut self, slash: usize) -> Parsed<char> {
        let Some(unit) = self.hex4(slash + 2) else {
            return self.fail("Invalid \\uXXXX escape", slash + 1);
        };
        let mut end = slash + 6;
        let mut cp = unit;
        if (0xd800..0xdc00).contains(&unit) && self.bytes[end..].starts_with(b"\\u") {
            // CPython looks at the second escape only when text follows it.
            let room = self.text[end..].chars().nth(6).is_some();
            match self.hex4(end + 2) {
                Some(low) if (0xdc00..0xe000).contains(&low) => {
                    cp = 0x10000 + ((unit - 0xd800) << 10) + (low - 0xdc00);
                    end += 6;
                }
                None if room => return self.fail("Invalid \\uXXXX escape", end + 1),
                _ => {}
            }
        }
        match char::from_u32(cp) {
            Some(c) => Ok((c, end)),
            None => {
                self.unsupported = Some("text with an unpaired surrogate");
                Ok((HALF_PAIR, end))
            }
        }
    }
}

/// `json.dumps(value, indent=2)`, or `json.dumps(value)` for `indent` `None`.
pub fn dumps(value: &Val, indent: Option<usize>, ensure_ascii: bool) -> String {
    let mut out = String::new();
    write(&mut out, value, indent, ensure_ascii, 0);
    out
}

fn write(out: &mut String, value: &Val, indent: Option<usize>, ascii: bool, level: usize) {
    let newline = |out: &mut String, level: usize| {
        if let Some(width) = indent {
            out.push('\n');
            out.extend(std::iter::repeat_n(' ', width * level));
        }
    };
    let comma = if indent.is_some() { "," } else { ", " };
    match value {
        Val::None => out.push_str("null"),
        Val::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Val::Int(i) => out.push_str(&i.to_string()),
        Val::Float(f) => py::push_json_float(out, *f),
        Val::Str(s) | Val::Path(s) => py::push_json_str(out, s, ascii),
        Val::List(items) if items.is_empty() => out.push_str("[]"),
        Val::List(items) => {
            out.push('[');
            for (at, item) in items.iter().enumerate() {
                if at > 0 {
                    out.push_str(comma);
                }
                newline(out, level + 1);
                write(out, item, indent, ascii, level + 1);
            }
            newline(out, level);
            out.push(']');
        }
        Val::Dict(items) if items.is_empty() => out.push_str("{}"),
        Val::Dict(items) => {
            out.push('{');
            for (at, (key, item)) in items.iter().enumerate() {
                if at > 0 {
                    out.push_str(comma);
                }
                newline(out, level + 1);
                py::push_json_str(out, key, ascii);
                out.push_str(": ");
                write(out, item, indent, ascii, level + 1);
            }
            newline(out, level);
            out.push('}');
        }
        Val::Set(items) => {
            let items = items.iter().cloned().map(Val::Str).collect();
            write(out, &Val::List(items), indent, ascii, level);
        }
        Val::Rule(rule) => write(out, &rule_dict(rule), indent, ascii, level),
    }
}

/// `rule.model_dump()`.
pub fn rule_dict(rule: &Rule) -> Val {
    Val::Dict(vec![
        ("path_glob".into(), Val::Str(rule.path_glob.clone())),
        ("namespace".into(), Val::Str(rule.namespace.clone())),
    ])
}

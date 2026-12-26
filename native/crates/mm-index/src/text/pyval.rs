//! The Python objects `json.loads`, `yaml.safe_load` and `tomllib.loads` return, as far as
//! `str()` and `json.dumps(..., indent=2, ensure_ascii=False, default=str)` can see them.

use super::{float_repr, json_unicode};
use std::collections::HashMap;

/// Nesting past this is handed to Python: where its recursion limit falls depends on the caller.
pub const MAX_DEPTH: usize = 100;

/// CPython refuses `int(str)` and `str(int)` past this many decimal digits.
pub const MAX_INT_DIGITS: usize = 4300;

const MAX_DUMP_BYTES: usize = 64 << 20;

#[derive(Debug, Clone, PartialEq)]
pub enum ParseError {
    /// The parser's own error, or another exception the caller treats the same way.
    Invalid,
    /// An exception outside the parser's error class.
    Raised,
    /// Python has an answer that this port does not reproduce.
    Unsupported(&'static str),
}

pub type Parsed<T> = Result<T, ParseError>;

#[derive(Debug, Clone, PartialEq)]
pub enum PyVal {
    None,
    Bool(bool),
    /// Canonical decimal text.
    Int(String),
    Float(f64),
    Str(String),
    /// A date, time or datetime, as `str()` renders it.
    Temporal(String),
    Bytes(Vec<u8>),
    List(Vec<PyVal>),
    Dict(Dict),
    /// Built, but rendering it is not reproduced (a set, a pair list, a self-reference).
    Opaque,
}

#[derive(Debug, Clone, PartialEq, Eq, Hash)]
enum Key {
    None,
    Num(String),
    Str(String),
    Temporal(String),
    Bytes(Vec<u8>),
    Unique(usize),
}

/// A dict: first insertion fixes the position and the key object, later ones replace the value.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Dict {
    pub entries: Vec<(PyVal, PyVal)>,
    index: HashMap<Key, usize>,
}

impl Dict {
    fn key(&self, k: &PyVal) -> Key {
        match k {
            PyVal::None => Key::None,
            PyVal::Bool(b) => Key::Num(if *b { "1".into() } else { "0".into() }),
            PyVal::Int(i) => Key::Num(i.clone()),
            PyVal::Float(f) if f.is_nan() => Key::Unique(self.entries.len()),
            PyVal::Float(f) if f.is_finite() && f.fract() == 0.0 => Key::Num(if *f == 0.0 {
                "0".into()
            } else {
                format!("{f:.0}")
            }),
            PyVal::Float(f) => Key::Num(float_repr(*f)),
            PyVal::Str(s) => Key::Str(s.clone()),
            PyVal::Temporal(s) => Key::Temporal(s.clone()),
            PyVal::Bytes(b) => Key::Bytes(b.clone()),
            PyVal::List(_) | PyVal::Dict(_) | PyVal::Opaque => Key::Unique(self.entries.len()),
        }
    }

    pub fn insert(&mut self, k: PyVal, v: PyVal) {
        let key = self.key(&k);
        if let Some(&i) = self.index.get(&key) {
            self.entries[i].1 = v;
        } else {
            self.index.insert(key, self.entries.len());
            self.entries.push((k, v));
        }
    }

    pub fn get_str(&self, k: &str) -> Option<&PyVal> {
        let &i = self.index.get(&Key::Str(k.to_string()))?;
        Some(&self.entries[i].1)
    }

    pub fn get_str_mut(&mut self, k: &str) -> Option<&mut PyVal> {
        let &i = self.index.get(&Key::Str(k.to_string()))?;
        Some(&mut self.entries[i].1)
    }

    pub fn len(&self) -> usize {
        self.entries.len()
    }

    pub fn is_empty(&self) -> bool {
        self.entries.is_empty()
    }
}

/// `str(value)` for the values a mapping key can take.
pub fn py_str(v: &PyVal) -> Parsed<String> {
    Ok(match v {
        PyVal::None => "None".into(),
        PyVal::Bool(true) => "True".into(),
        PyVal::Bool(false) => "False".into(),
        PyVal::Int(i) => i.clone(),
        PyVal::Float(f) => float_repr(*f),
        PyVal::Str(s) | PyVal::Temporal(s) => s.clone(),
        PyVal::Bytes(b) => bytes_repr(b),
        PyVal::List(_) | PyVal::Dict(_) | PyVal::Opaque => {
            return Err(ParseError::Unsupported("str() of a container"));
        }
    })
}

fn bytes_repr(b: &[u8]) -> String {
    let quote = if b.contains(&b'\'') && !b.contains(&b'"') {
        '"'
    } else {
        '\''
    };
    let mut out = format!("b{quote}");
    for &c in b {
        match c {
            b'\\' => out.push_str("\\\\"),
            b'\n' => out.push_str("\\n"),
            b'\r' => out.push_str("\\r"),
            b'\t' => out.push_str("\\t"),
            _ if c as char == quote => {
                out.push('\\');
                out.push(quote);
            }
            b' '..=b'~' => out.push(c as char),
            _ => out.push_str(&format!("\\x{c:02x}")),
        }
    }
    out.push(quote);
    out
}

fn json_float(f: f64) -> String {
    if f.is_nan() {
        "NaN".into()
    } else if f.is_infinite() {
        if f > 0.0 {
            "Infinity".into()
        } else {
            "-Infinity".into()
        }
    } else {
        float_repr(f)
    }
}

/// `json.dumps(v, indent=2, ensure_ascii=False, default=str)`.
pub fn dumps_indent2(v: &PyVal) -> Parsed<String> {
    let mut out = String::new();
    dump(v, 0, &mut out)?;
    Ok(out)
}

fn newline(depth: usize, out: &mut String) {
    out.push('\n');
    for _ in 0..depth {
        out.push_str("  ");
    }
}

fn dump(v: &PyVal, depth: usize, out: &mut String) -> Parsed<()> {
    if out.len() > MAX_DUMP_BYTES || depth > MAX_DEPTH {
        return Err(ParseError::Unsupported("a serialised value of this size"));
    }
    match v {
        PyVal::None => out.push_str("null"),
        PyVal::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        PyVal::Int(i) => out.push_str(i),
        PyVal::Float(f) => out.push_str(&json_float(*f)),
        PyVal::Str(s) | PyVal::Temporal(s) => json_unicode(s, out),
        PyVal::Bytes(b) => json_unicode(&bytes_repr(b), out),
        PyVal::List(items) if items.is_empty() => out.push_str("[]"),
        PyVal::List(items) => {
            out.push('[');
            for (i, item) in items.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                newline(depth + 1, out);
                dump(item, depth + 1, out)?;
            }
            newline(depth, out);
            out.push(']');
        }
        PyVal::Dict(d) if d.is_empty() => out.push_str("{}"),
        PyVal::Dict(d) => {
            out.push('{');
            for (i, (k, item)) in d.entries.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                newline(depth + 1, out);
                match k {
                    PyVal::Str(s) => json_unicode(s, out),
                    PyVal::None => out.push_str("\"null\""),
                    PyVal::Bool(b) => out.push_str(if *b { "\"true\"" } else { "\"false\"" }),
                    PyVal::Int(i) => json_unicode(i, out),
                    PyVal::Float(f) => json_unicode(&json_float(*f), out),
                    _ => return Err(ParseError::Unsupported("a key json.dumps refuses")),
                }
                out.push_str(": ");
                dump(item, depth + 1, out)?;
            }
            newline(depth, out);
            out.push('}');
        }
        PyVal::Opaque => return Err(ParseError::Unsupported("str() of a set or a cycle")),
    }
    Ok(())
}

/// `int(digits)` for ASCII decimal digits: `Raised` past the interpreter's digit limit.
pub fn int_from_decimal(negative: bool, digits: &str) -> Parsed<PyVal> {
    if digits.len() > MAX_INT_DIGITS {
        return Err(ParseError::Raised);
    }
    let trimmed = digits.trim_start_matches('0');
    Ok(PyVal::Int(if trimmed.is_empty() {
        "0".into()
    } else if negative {
        format!("-{trimmed}")
    } else {
        trimmed.to_string()
    }))
}

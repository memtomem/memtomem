//! JSON as the Python server reads and writes it: arbitrary integers, `NaN`, the order of keys,
//! CPython's `repr`, and the three output layouts (`model_dump_json`, `json.dumps`, `indent=2`).

use crate::text::{float_repr, str_repr};
use mm_core::pyjson::{self, Val};
use std::borrow::Cow;
use std::collections::HashMap;
use std::fmt::Write;

#[derive(Debug, Clone, PartialEq)]
pub enum Json {
    Null,
    Bool(bool),
    Int(i64),
    /// An integer outside `i64`, as canonical decimal digits with an optional `-`.
    Big(String),
    Float(f64),
    Str(String),
    List(Vec<Json>),
    Dict(Vec<(String, Json)>),
    /// Text that is already JSON in the target layout.
    Raw(Cow<'static, str>),
}

impl From<Val> for Json {
    fn from(value: Val) -> Self {
        match value {
            Val::None => Json::Null,
            Val::Bool(b) => Json::Bool(b),
            Val::Int(n) => i64::try_from(n).map_or_else(|_| Json::Big(n.to_string()), Json::Int),
            Val::Float(x) => Json::Float(x),
            Val::Str(s) | Val::Path(s) => Json::Str(s),
            Val::List(items) => Json::List(items.into_iter().map(Json::from).collect()),
            Val::Dict(items) => {
                let items = items.into_iter();
                Json::Dict(items.map(|(key, value)| (key, value.into())).collect())
            }
            Val::Set(items) => Json::List(items.into_iter().map(Json::Str).collect()),
            Val::Rule(rule) => pyjson::rule_dict(&rule).into(),
        }
    }
}

impl Json {
    pub fn str(s: impl Into<String>) -> Json {
        Json::Str(s.into())
    }

    pub fn dict<const N: usize>(items: [(&str, Json); N]) -> Json {
        Json::Dict(items.into_iter().map(|(k, v)| (k.to_owned(), v)).collect())
    }

    pub fn get(&self, key: &str) -> Option<&Json> {
        match self {
            Json::Dict(items) => items.iter().find(|(k, _)| k == key).map(|(_, v)| v),
            _ => None,
        }
    }

    pub fn as_str(&self) -> Option<&str> {
        match self {
            Json::Str(s) => Some(s),
            _ => None,
        }
    }

    pub fn as_i64(&self) -> Option<i64> {
        match self {
            Json::Int(i) => Some(*i),
            _ => None,
        }
    }

    pub fn is_null(&self) -> bool {
        matches!(self, Json::Null)
    }

    /// `type(value).__name__`.
    pub fn type_name(&self) -> &'static str {
        match self {
            Json::Null => "NoneType",
            Json::Bool(_) => "bool",
            Json::Int(_) | Json::Big(_) => "int",
            Json::Float(_) => "float",
            Json::Str(_) | Json::Raw(_) => "str",
            Json::List(_) => "list",
            Json::Dict(_) => "dict",
        }
    }

    /// `repr(value)`.
    pub fn repr(&self) -> String {
        let mut out = String::new();
        self.write_repr(&mut out);
        out
    }

    fn write_repr(&self, out: &mut String) {
        match self {
            Json::Null => out.push_str("None"),
            Json::Bool(true) => out.push_str("True"),
            Json::Bool(false) => out.push_str("False"),
            Json::Int(i) => {
                let _ = write!(out, "{i}");
            }
            Json::Big(s) => out.push_str(s),
            Json::Float(f) => out.push_str(&float_repr(*f)),
            Json::Str(s) => out.push_str(&str_repr(s)),
            Json::Raw(s) => out.push_str(&str_repr(s)),
            Json::List(items) => {
                out.push('[');
                for (i, item) in items.iter().enumerate() {
                    if i > 0 {
                        out.push_str(", ");
                    }
                    item.write_repr(out);
                }
                out.push(']');
            }
            Json::Dict(items) => {
                out.push('{');
                for (i, (k, v)) in items.iter().enumerate() {
                    if i > 0 {
                        out.push_str(", ");
                    }
                    out.push_str(&str_repr(k));
                    out.push_str(": ");
                    v.write_repr(out);
                }
                out.push('}');
            }
        }
    }

    /// `str(value)`.
    pub fn py_str(&self) -> String {
        match self {
            Json::Str(s) => s.clone(),
            other => other.repr(),
        }
    }

    /// The wire form: no spaces, UTF-8 as is.
    pub fn compact(&self) -> String {
        let mut out = String::new();
        self.write(&mut out, &Layout::WIRE, 0);
        out
    }

    /// `json.dumps(value, ensure_ascii=ensure_ascii)`.
    pub fn dumps(&self, ensure_ascii: bool) -> String {
        let mut out = String::new();
        let layout = Layout {
            ensure_ascii,
            ..Layout::DUMPS
        };
        self.write(&mut out, &layout, 0);
        out
    }

    /// `json.dumps(value, indent=2)`.
    pub fn dumps_indented(&self) -> String {
        let mut out = String::new();
        self.write(&mut out, &Layout::INDENTED, 0);
        out
    }

    fn write(&self, out: &mut String, layout: &Layout, depth: usize) {
        match self {
            Json::Null => out.push_str("null"),
            Json::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
            Json::Int(i) => {
                let _ = write!(out, "{i}");
            }
            Json::Big(s) => out.push_str(s),
            Json::Float(f) if f.is_nan() => out.push_str("NaN"),
            Json::Float(f) if f.is_infinite() => {
                out.push_str(if *f > 0.0 { "Infinity" } else { "-Infinity" })
            }
            Json::Float(f) => out.push_str(&float_repr(*f)),
            Json::Str(s) => write_string(out, s, layout.ensure_ascii),
            Json::Raw(s) => out.push_str(s),
            Json::List(items) if items.is_empty() => out.push_str("[]"),
            Json::Dict(items) if items.is_empty() => out.push_str("{}"),
            Json::List(items) => {
                out.push('[');
                for (i, item) in items.iter().enumerate() {
                    layout.separate(out, i, depth + 1);
                    item.write(out, layout, depth + 1);
                }
                layout.close(out, depth);
                out.push(']');
            }
            Json::Dict(items) => {
                out.push('{');
                for (i, (k, v)) in items.iter().enumerate() {
                    layout.separate(out, i, depth + 1);
                    write_string(out, k, layout.ensure_ascii);
                    out.push_str(layout.colon);
                    v.write(out, layout, depth + 1);
                }
                layout.close(out, depth);
                out.push('}');
            }
        }
    }
}

struct Layout {
    comma: &'static str,
    colon: &'static str,
    indent: Option<usize>,
    ensure_ascii: bool,
}

impl Layout {
    const WIRE: Layout = Layout {
        comma: ",",
        colon: ":",
        indent: None,
        ensure_ascii: false,
    };
    const DUMPS: Layout = Layout {
        comma: ", ",
        colon: ": ",
        indent: None,
        ensure_ascii: true,
    };
    const INDENTED: Layout = Layout {
        comma: ",",
        colon: ": ",
        indent: Some(2),
        ensure_ascii: true,
    };

    fn separate(&self, out: &mut String, index: usize, depth: usize) {
        if index > 0 {
            out.push_str(self.comma);
        }
        self.newline(out, depth);
    }

    fn close(&self, out: &mut String, depth: usize) {
        self.newline(out, depth);
    }

    fn newline(&self, out: &mut String, depth: usize) {
        if let Some(width) = self.indent {
            out.push('\n');
            out.extend(std::iter::repeat_n(' ', width * depth));
        }
    }
}

/// `json.dumps(text, ensure_ascii=ensure_ascii)`.
pub fn string(text: &str, ensure_ascii: bool) -> String {
    let mut out = String::with_capacity(text.len() + 2);
    write_string(&mut out, text, ensure_ascii);
    out
}

fn write_string(out: &mut String, text: &str, ensure_ascii: bool) {
    out.push('"');
    for c in text.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            '\u{8}' => out.push_str("\\b"),
            '\u{c}' => out.push_str("\\f"),
            c if c < ' ' => {
                let _ = write!(out, "\\u{:04x}", c as u32);
            }
            c if ensure_ascii && (c == '\u{7f}' || !c.is_ascii()) => {
                let mut units = [0u16; 2];
                for unit in c.encode_utf16(&mut units) {
                    let _ = write!(out, "\\u{unit:04x}");
                }
            }
            c => out.push(c),
        }
    }
    out.push('"');
}

/// What a reader accepts beyond the JSON grammar. Both of ours take `NaN` and `Infinity`.
#[derive(Clone, Copy)]
pub struct Reader {
    depth: usize,
    max_int_digits: usize,
}

impl Reader {
    /// The transport's parser (jiter, as pydantic drives it).
    pub const WIRE: Reader = Reader {
        depth: 200,
        max_int_digits: 4300,
    };
    /// `json.loads`. A document it accepts and we do not (a lone surrogate, deeper nesting than
    /// this) is left as text by the only caller, which is what an unparsable one gets.
    pub const PYTHON: Reader = Reader {
        depth: 900,
        max_int_digits: 4300,
    };

    pub fn parse(self, text: &str) -> Option<Json> {
        let mut p = Parser {
            bytes: text.as_bytes(),
            text,
            at: 0,
            limits: self,
        };
        p.space();
        let value = p.value(0)?;
        p.space();
        (p.at == text.len()).then_some(value)
    }
}

struct Parser<'a> {
    bytes: &'a [u8],
    text: &'a str,
    at: usize,
    limits: Reader,
}

impl Parser<'_> {
    fn space(&mut self) {
        while matches!(self.bytes.get(self.at), Some(b' ' | b'\t' | b'\n' | b'\r')) {
            self.at += 1;
        }
    }

    fn eat(&mut self, literal: &str) -> Option<()> {
        self.bytes[self.at..]
            .starts_with(literal.as_bytes())
            .then(|| self.at += literal.len())
    }

    fn value(&mut self, depth: usize) -> Option<Json> {
        match self.bytes.get(self.at)? {
            b'{' => self.dict(depth + 1),
            b'[' => self.list(depth + 1),
            b'"' => self.string().map(Json::Str),
            b't' => self.eat("true").map(|()| Json::Bool(true)),
            b'f' => self.eat("false").map(|()| Json::Bool(false)),
            b'n' => self.eat("null").map(|()| Json::Null),
            b'N' => self.eat("NaN").map(|()| Json::Float(f64::NAN)),
            b'I' => self.eat("Infinity").map(|()| Json::Float(f64::INFINITY)),
            b'-' if self.bytes.get(self.at + 1) == Some(&b'I') => self
                .eat("-Infinity")
                .map(|()| Json::Float(f64::NEG_INFINITY)),
            b'-' | b'0'..=b'9' => self.number(),
            _ => None,
        }
    }

    fn digits(&mut self) -> usize {
        let start = self.at;
        while matches!(self.bytes.get(self.at), Some(b'0'..=b'9')) {
            self.at += 1;
        }
        self.at - start
    }

    fn number(&mut self) -> Option<Json> {
        let start = self.at;
        if self.bytes[self.at] == b'-' {
            self.at += 1;
        }
        let first = *self.bytes.get(self.at)?;
        let whole = self.digits();
        if whole == 0 || (first == b'0' && whole > 1) {
            return None;
        }
        let mut float = false;
        if self.bytes.get(self.at) == Some(&b'.') {
            float = true;
            self.at += 1;
            if self.digits() == 0 {
                return None;
            }
        }
        if matches!(self.bytes.get(self.at), Some(b'e' | b'E')) {
            float = true;
            self.at += 1;
            if matches!(self.bytes.get(self.at), Some(b'+' | b'-')) {
                self.at += 1;
            }
            if self.digits() == 0 {
                return None;
            }
        }
        let text = &self.text[start..self.at];
        if float {
            return text.parse().ok().map(Json::Float);
        }
        if whole > self.limits.max_int_digits {
            return None;
        }
        Some(integer(text))
    }

    fn string(&mut self) -> Option<String> {
        self.at += 1;
        let mut out = String::new();
        let mut run = self.at;
        loop {
            match *self.bytes.get(self.at)? {
                b'"' => {
                    out.push_str(&self.text[run..self.at]);
                    self.at += 1;
                    return Some(out);
                }
                b'\\' => {
                    out.push_str(&self.text[run..self.at]);
                    self.at += 1;
                    out.push(self.escape()?);
                    run = self.at;
                }
                0..=0x1f => return None,
                _ => self.at += 1,
            }
        }
    }

    fn escape(&mut self) -> Option<char> {
        let c = *self.bytes.get(self.at)?;
        self.at += 1;
        Some(match c {
            b'"' => '"',
            b'\\' => '\\',
            b'/' => '/',
            b'b' => '\u{8}',
            b'f' => '\u{c}',
            b'n' => '\n',
            b'r' => '\r',
            b't' => '\t',
            b'u' => {
                let high = self.hex4()?;
                if (0xd800..0xdc00).contains(&high) {
                    self.eat("\\u")?;
                    let low = self.hex4()?;
                    if !(0xdc00..0xe000).contains(&low) {
                        return None;
                    }
                    char::from_u32(0x10000 + ((high - 0xd800) << 10) + (low - 0xdc00))?
                } else {
                    char::from_u32(high)?
                }
            }
            _ => return None,
        })
    }

    fn hex4(&mut self) -> Option<u32> {
        let digits = self.bytes.get(self.at..self.at + 4)?;
        self.at += 4;
        digits
            .iter()
            .try_fold(0, |n, d| Some(n * 16 + char::from(*d).to_digit(16)?))
    }

    fn list(&mut self, depth: usize) -> Option<Json> {
        if depth > self.limits.depth {
            return None;
        }
        self.at += 1;
        let mut items = Vec::new();
        self.space();
        if self.eat("]").is_some() {
            return Some(Json::List(items));
        }
        loop {
            self.space();
            items.push(self.value(depth)?);
            self.space();
            if self.eat("]").is_some() {
                return Some(Json::List(items));
            }
            self.eat(",")?;
        }
    }

    fn dict(&mut self, depth: usize) -> Option<Json> {
        if depth > self.limits.depth {
            return None;
        }
        self.at += 1;
        let mut items: Vec<(String, Json)> = Vec::new();
        let mut places: HashMap<String, usize> = HashMap::new();
        self.space();
        if self.eat("}").is_some() {
            return Some(Json::Dict(items));
        }
        loop {
            self.space();
            if self.bytes.get(self.at) != Some(&b'"') {
                return None;
            }
            let key = self.string()?;
            self.space();
            self.eat(":")?;
            self.space();
            let value = self.value(depth)?;
            // A repeated key keeps its first place and takes the last value, as in a dict.
            match places.get(&key) {
                Some(&at) => items[at].1 = value,
                None => {
                    places.insert(key.clone(), items.len());
                    items.push((key, value));
                }
            }
            self.space();
            if self.eat("}").is_some() {
                return Some(Json::Dict(items));
            }
            self.eat(",")?;
        }
    }
}

/// An integer from decimal digits with an optional sign, of any size.
pub fn integer(text: &str) -> Json {
    if let Ok(i) = text.parse() {
        return Json::Int(i);
    }
    let (sign, digits) = match text.strip_prefix('-') {
        Some(rest) => ("-", rest),
        None => ("", text.strip_prefix('+').unwrap_or(text)),
    };
    let digits = digits.trim_start_matches('0');
    if let Ok(i) = format!("{sign}{digits}").parse() {
        return Json::Int(i);
    }
    if digits.is_empty() {
        Json::Int(0)
    } else {
        Json::Big(format!("{sign}{digits}"))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn wire(text: &str) -> Option<String> {
        Reader::WIRE.parse(text).map(|v| v.compact())
    }

    #[test]
    fn keeps_what_python_keeps() {
        assert_eq!(
            wire(r#" {"b":1,"a":[NaN,-Infinity,1e2],"b":2} "#).unwrap(),
            r#"{"b":2,"a":[NaN,-Infinity,100.0]}"#
        );
        assert_eq!(
            wire("123456789012345678901234567890").unwrap(),
            "123456789012345678901234567890"
        );
        assert_eq!(
            wire(r#""\ud83d\ude42\u001f""#).unwrap(),
            "\"\u{1f642}\\u001f\""
        );
    }

    #[test]
    fn refuses_what_the_transport_drops() {
        for bad in [
            "",
            "01",
            "1.",
            "[1,]",
            "{\"a\"}",
            r#""\ud800""#,
            "\"\n\"",
            "1 2",
            "+1",
            "nul",
        ] {
            assert_eq!(wire(bad), None, "{bad:?}");
        }
        assert!(wire(&("[".repeat(201) + &"]".repeat(201))).is_none());
    }

    #[test]
    fn layouts() {
        let v = Reader::WIRE.parse(r#"{"a":[1,"é"],"b":{}}"#).unwrap();
        assert_eq!(v.dumps(true), r#"{"a": [1, "\u00e9"], "b": {}}"#);
        assert_eq!(
            v.dumps_indented(),
            "{\n  \"a\": [\n    1,\n    \"\\u00e9\"\n  ],\n  \"b\": {}\n}"
        );
        assert_eq!(v.repr(), "{'a': [1, 'é'], 'b': {}}");
    }
}

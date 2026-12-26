//! `tomllib.loads`, rule for rule: which documents it refuses decides how a file is chunked.

use super::pyval::{Dict, MAX_DEPTH, ParseError, Parsed, PyVal, int_from_decimal};
use std::collections::{HashMap, HashSet};

const INVALID: ParseError = ParseError::Invalid;

#[derive(Default)]
struct FlagNode {
    frozen: bool,
    explicit: bool,
    recursive_frozen: bool,
    nested: HashMap<String, FlagNode>,
}

#[derive(Default)]
struct Flags {
    root: HashMap<String, FlagNode>,
    pending: HashSet<Vec<String>>,
}

#[derive(Clone, Copy, PartialEq)]
enum Flag {
    Frozen,
    Explicit,
}

impl Flags {
    fn node(&mut self, key: &[String]) -> Option<&mut FlagNode> {
        let (last, parents) = key.split_last()?;
        let mut cont = &mut self.root;
        for k in parents {
            cont = &mut cont.entry(k.clone()).or_default().nested;
        }
        Some(cont.entry(last.clone()).or_default())
    }

    fn set_explicit(&mut self, key: &[String]) {
        if let Some(n) = self.node(key) {
            n.explicit = true;
        }
    }

    fn freeze(&mut self, key: &[String]) {
        if let Some(n) = self.node(key) {
            n.recursive_frozen = true;
        }
    }

    fn finalize_pending(&mut self) {
        for key in std::mem::take(&mut self.pending) {
            self.set_explicit(&key);
        }
    }

    fn unset_all(&mut self, key: &[String]) {
        let Some((last, parents)) = key.split_last() else {
            return;
        };
        let mut cont = &mut self.root;
        for k in parents {
            match cont.get_mut(k) {
                Some(n) => cont = &mut n.nested,
                None => return,
            }
        }
        cont.remove(last);
    }

    fn is(&self, key: &[String], flag: Flag) -> bool {
        let Some((last, parents)) = key.split_last() else {
            return false;
        };
        let mut cont = &self.root;
        for k in parents {
            let Some(n) = cont.get(k) else { return false };
            if flag == Flag::Frozen && n.recursive_frozen {
                return true;
            }
            cont = &n.nested;
        }
        cont.get(last).is_some_and(|n| match flag {
            Flag::Frozen => n.frozen || n.recursive_frozen,
            Flag::Explicit => n.explicit,
        })
    }
}

fn nest<'d>(root: &'d mut Dict, key: &[String], access_lists: bool) -> Parsed<&'d mut Dict> {
    let mut cont = root;
    for k in key {
        if cont.get_str(k).is_none() {
            cont.insert(PyVal::Str(k.clone()), PyVal::Dict(Dict::default()));
        }
        let mut v = cont.get_str_mut(k).ok_or(INVALID)?;
        if access_lists && let PyVal::List(items) = v {
            // An empty array raises IndexError here, which `loads` lets through.
            v = items.last_mut().ok_or(ParseError::Raised)?;
        }
        cont = match v {
            PyVal::Dict(d) => d,
            _ => return Err(INVALID),
        };
    }
    Ok(cont)
}

struct Parser {
    src: Vec<char>,
}

type Key = Vec<String>;

fn is_ws(c: char) -> bool {
    c == ' ' || c == '\t'
}

fn is_ws_nl(c: char) -> bool {
    is_ws(c) || c == '\n'
}

fn is_bare(c: char) -> bool {
    c.is_ascii_alphanumeric() || c == '-' || c == '_'
}

fn illegal(c: char) -> bool {
    c.is_ascii_control() && c != '\t'
}

pub fn loads(text: &str) -> Parsed<PyVal> {
    let p = Parser {
        src: text.replace("\r\n", "\n").chars().collect(),
    };
    let mut data = Dict::default();
    let mut flags = Flags::default();
    let mut header: Key = Vec::new();
    let mut pos = 0;
    loop {
        pos = p.skip(pos, is_ws);
        let Some(c) = p.at(pos) else { break };
        if c == '\n' {
            pos += 1;
            continue;
        }
        if is_bare(c) || c == '"' || c == '\'' {
            pos = p.key_value_rule(pos, &mut data, &mut flags, &header)?;
            pos = p.skip(pos, is_ws);
        } else if c == '[' {
            flags.finalize_pending();
            let array = p.at(pos + 1) == Some('[');
            pos = p.skip(pos + if array { 2 } else { 1 }, is_ws);
            let (end, key) = p.key(pos)?;
            pos = end;
            if array {
                p.list_rule(pos, &key, &mut data, &mut flags)?;
                pos += 2;
            } else {
                p.dict_rule(pos, &key, &mut data, &mut flags)?;
                pos += 1;
            }
            header = key;
            pos = p.skip(pos, is_ws);
        } else if c != '#' {
            return Err(INVALID);
        }
        pos = p.comment(pos)?;
        match p.at(pos) {
            None => break,
            Some('\n') => pos += 1,
            Some(_) => return Err(INVALID),
        }
    }
    Ok(PyVal::Dict(data))
}

impl Parser {
    fn at(&self, pos: usize) -> Option<char> {
        self.src.get(pos).copied()
    }

    fn starts(&self, pos: usize, s: &str) -> bool {
        s.chars()
            .enumerate()
            .all(|(i, c)| self.at(pos + i) == Some(c))
    }

    fn text(&self, from: usize, to: usize) -> String {
        self.src[from..to].iter().collect()
    }

    fn skip(&self, mut pos: usize, f: fn(char) -> bool) -> usize {
        while self.at(pos).is_some_and(f) {
            pos += 1;
        }
        pos
    }

    fn comment(&self, pos: usize) -> Parsed<usize> {
        if self.at(pos) != Some('#') {
            return Ok(pos);
        }
        let mut i = pos + 1;
        while let Some(c) = self.at(i) {
            if c == '\n' {
                break;
            }
            if illegal(c) {
                return Err(INVALID);
            }
            i += 1;
        }
        Ok(i)
    }

    fn comments_and_ws(&self, mut pos: usize) -> Parsed<usize> {
        loop {
            let before = pos;
            pos = self.comment(self.skip(pos, is_ws_nl))?;
            if pos == before {
                return Ok(pos);
            }
        }
    }

    fn dict_rule(&self, pos: usize, key: &Key, data: &mut Dict, flags: &mut Flags) -> Parsed<()> {
        if flags.is(key, Flag::Explicit) || flags.is(key, Flag::Frozen) {
            return Err(INVALID);
        }
        flags.set_explicit(key);
        nest(data, key, true)?;
        if self.at(pos) == Some(']') {
            Ok(())
        } else {
            Err(INVALID)
        }
    }

    fn list_rule(&self, pos: usize, key: &Key, data: &mut Dict, flags: &mut Flags) -> Parsed<()> {
        if flags.is(key, Flag::Frozen) {
            return Err(INVALID);
        }
        flags.unset_all(key);
        flags.set_explicit(key);
        let (last, parents) = key.split_last().ok_or(INVALID)?;
        let cont = nest(data, parents, true)?;
        match cont.get_str_mut(last) {
            Some(PyVal::List(items)) => items.push(PyVal::Dict(Dict::default())),
            Some(_) => return Err(INVALID),
            None => cont.insert(
                PyVal::Str(last.clone()),
                PyVal::List(vec![PyVal::Dict(Dict::default())]),
            ),
        }
        if self.starts(pos, "]]") {
            Ok(())
        } else {
            Err(INVALID)
        }
    }

    fn key_value_rule(
        &self,
        pos: usize,
        data: &mut Dict,
        flags: &mut Flags,
        header: &Key,
    ) -> Parsed<usize> {
        let (pos, key, value) = self.pair(pos, 0)?;
        let full: Key = header.iter().chain(&key).cloned().collect();
        for i in 1..key.len() {
            let cont = &full[..header.len() + i];
            if flags.is(cont, Flag::Explicit) {
                return Err(INVALID);
            }
            flags.pending.insert(cont.to_vec());
        }
        let (stem, parent) = full.split_last().ok_or(INVALID)?;
        if flags.is(parent, Flag::Frozen) {
            return Err(INVALID);
        }
        let cont = nest(data, parent, true)?;
        if cont.get_str(stem).is_some() {
            return Err(INVALID);
        }
        if matches!(value, PyVal::Dict(_) | PyVal::List(_)) {
            flags.freeze(&full);
        }
        cont.insert(PyVal::Str(stem.clone()), value);
        Ok(pos)
    }

    fn pair(&self, pos: usize, depth: usize) -> Parsed<(usize, Key, PyVal)> {
        let (pos, key) = self.key(pos)?;
        if self.at(pos) != Some('=') {
            return Err(INVALID);
        }
        let (pos, value) = self.value(self.skip(pos + 1, is_ws), depth)?;
        Ok((pos, key, value))
    }

    fn key(&self, pos: usize) -> Parsed<(usize, Key)> {
        let (mut pos, part) = self.key_part(pos)?;
        let mut key = vec![part];
        loop {
            pos = self.skip(pos, is_ws);
            if self.at(pos) != Some('.') {
                return Ok((pos, key));
            }
            let (end, part) = self.key_part(self.skip(pos + 1, is_ws))?;
            pos = end;
            key.push(part);
        }
    }

    fn key_part(&self, pos: usize) -> Parsed<(usize, String)> {
        match self.at(pos) {
            Some('\'') => self.literal(pos),
            Some('"') => self.basic(pos + 1, false),
            Some(c) if is_bare(c) => {
                let end = self.skip(pos, is_bare);
                Ok((end, self.text(pos, end)))
            }
            _ => Err(INVALID),
        }
    }

    fn literal(&self, pos: usize) -> Parsed<(usize, String)> {
        let start = pos + 1;
        let mut i = start;
        loop {
            match self.at(i) {
                Some('\'') => return Ok((i + 1, self.text(start, i))),
                Some(c) if !illegal(c) => i += 1,
                _ => return Err(INVALID),
            }
        }
    }

    fn multiline(&self, pos: usize, literal: bool) -> Parsed<(usize, String)> {
        let mut pos = pos + 3;
        if self.at(pos) == Some('\n') {
            pos += 1;
        }
        let quote = if literal { '\'' } else { '"' };
        let (mut end, mut out) = if literal {
            let start = pos;
            while !self.starts(pos, "'''") {
                match self.at(pos) {
                    Some(c) if c == '\n' || !illegal(c) => pos += 1,
                    _ => return Err(INVALID),
                }
            }
            (pos + 3, self.text(start, pos))
        } else {
            self.basic(pos, true)?
        };
        for _ in 0..2 {
            if self.at(end) != Some(quote) {
                break;
            }
            out.push(quote);
            end += 1;
        }
        Ok((end, out))
    }

    fn basic(&self, mut pos: usize, multiline: bool) -> Parsed<(usize, String)> {
        let mut out = String::new();
        loop {
            match self.at(pos).ok_or(INVALID)? {
                '"' if !multiline => return Ok((pos + 1, out)),
                '"' if self.starts(pos, "\"\"\"") => return Ok((pos + 3, out)),
                '\\' => pos = self.escape(pos, multiline, &mut out)?,
                c if illegal(c) && !(multiline && c == '\n') => return Err(INVALID),
                c => {
                    out.push(c);
                    pos += 1;
                }
            }
        }
    }

    fn escape(&self, pos: usize, multiline: bool, out: &mut String) -> Parsed<usize> {
        let id = self.at(pos + 1);
        let pos = pos + 2;
        let hex = match id {
            Some(' ' | '\t' | '\n') if multiline => {
                let mut pos = pos;
                if id != Some('\n') {
                    pos = self.skip(pos, is_ws);
                    match self.at(pos) {
                        None => return Ok(pos),
                        Some('\n') => pos += 1,
                        Some(_) => return Err(INVALID),
                    }
                }
                return Ok(self.skip(pos, is_ws_nl));
            }
            Some('u') => 4,
            Some('U') => 8,
            _ => {
                out.push(match id {
                    Some('b') => '\u{8}',
                    Some('t') => '\t',
                    Some('n') => '\n',
                    Some('f') => '\u{c}',
                    Some('r') => '\r',
                    Some('"') => '"',
                    Some('\\') => '\\',
                    _ => return Err(INVALID),
                });
                return Ok(pos);
            }
        };
        let mut code = 0u32;
        for i in 0..hex {
            let d = self
                .at(pos + i)
                .and_then(|c| c.to_digit(16))
                .ok_or(INVALID)?;
            code = code.checked_mul(16).ok_or(INVALID)? + d;
        }
        out.push(char::from_u32(code).ok_or(INVALID)?);
        Ok(pos + hex)
    }

    fn array(&self, pos: usize, depth: usize) -> Parsed<(usize, PyVal)> {
        let mut items = Vec::new();
        let mut pos = self.comments_and_ws(pos + 1)?;
        if self.at(pos) == Some(']') {
            return Ok((pos + 1, PyVal::List(items)));
        }
        loop {
            let (end, v) = self.value(pos, depth + 1)?;
            items.push(v);
            pos = self.comments_and_ws(end)?;
            match self.at(pos) {
                Some(']') => return Ok((pos + 1, PyVal::List(items))),
                Some(',') => pos = self.comments_and_ws(pos + 1)?,
                _ => return Err(INVALID),
            }
            if self.at(pos) == Some(']') {
                return Ok((pos + 1, PyVal::List(items)));
            }
        }
    }

    fn inline_table(&self, pos: usize, depth: usize) -> Parsed<(usize, PyVal)> {
        let mut d = Dict::default();
        let mut flags = Flags::default();
        let mut pos = self.skip(pos + 1, is_ws);
        if self.at(pos) == Some('}') {
            return Ok((pos + 1, PyVal::Dict(d)));
        }
        loop {
            let (end, key, value) = self.pair(pos, depth + 1)?;
            pos = end;
            if flags.is(&key, Flag::Frozen) {
                return Err(INVALID);
            }
            let (stem, parent) = key.split_last().ok_or(INVALID)?;
            let cont = nest(&mut d, parent, false)?;
            if cont.get_str(stem).is_some() {
                return Err(INVALID);
            }
            let container = matches!(value, PyVal::Dict(_) | PyVal::List(_));
            cont.insert(PyVal::Str(stem.clone()), value);
            pos = self.skip(pos, is_ws);
            match self.at(pos) {
                Some('}') => return Ok((pos + 1, PyVal::Dict(d))),
                Some(',') => {}
                _ => return Err(INVALID),
            }
            if container {
                flags.freeze(&key);
            }
            pos = self.skip(pos + 1, is_ws);
        }
    }

    fn value(&self, pos: usize, depth: usize) -> Parsed<(usize, PyVal)> {
        if depth > MAX_DEPTH {
            return Err(ParseError::Unsupported("deeply nested TOML"));
        }
        let string = |(end, s): (usize, String)| (end, PyVal::Str(s));
        match self.at(pos) {
            Some('"') if self.starts(pos, "\"\"\"") => {
                return self.multiline(pos, false).map(string);
            }
            Some('"') => return self.basic(pos + 1, false).map(string),
            Some('\'') if self.starts(pos, "'''") => return self.multiline(pos, true).map(string),
            Some('\'') => return self.literal(pos).map(string),
            Some('t') if self.starts(pos, "true") => return Ok((pos + 4, PyVal::Bool(true))),
            Some('f') if self.starts(pos, "false") => return Ok((pos + 5, PyVal::Bool(false))),
            Some('[') => return self.array(pos, depth),
            Some('{') => return self.inline_table(pos, depth),
            _ => {}
        }
        if let Some(found) = self.datetime(pos)? {
            return Ok(found);
        }
        if let Some((end, time)) = self.time(pos) {
            return Ok((end, PyVal::Temporal(time)));
        }
        if let Some(found) = self.number(pos)? {
            return Ok(found);
        }
        for (word, v) in [
            ("inf", f64::INFINITY),
            ("nan", f64::NAN),
            ("-inf", f64::NEG_INFINITY),
            ("+inf", f64::INFINITY),
            ("-nan", f64::NAN),
            ("+nan", f64::NAN),
        ] {
            if self.starts(pos, word) {
                return Ok((pos + word.len(), PyVal::Float(v)));
            }
        }
        Err(INVALID)
    }

    fn two(&self, pos: usize, max: u32) -> Option<u32> {
        let d = |i: usize| {
            self.at(i)
                .filter(char::is_ascii_digit)
                .and_then(|c| c.to_digit(10))
        };
        Some(d(pos)? * 10 + d(pos + 1)?).filter(|n| *n <= max)
    }

    /// `HH:MM:SS[.f+]`, as `str(datetime.time)` renders it.
    fn time(&self, pos: usize) -> Option<(usize, String)> {
        let h = self.two(pos, 23)?;
        let m = self.two(pos + 3, 59)?;
        let s = self.two(pos + 6, 59)?;
        if self.at(pos + 2) != Some(':') || self.at(pos + 5) != Some(':') {
            return None;
        }
        let mut out = format!("{h:02}:{m:02}:{s:02}");
        let mut end = pos + 8;
        if self.at(end) == Some('.') {
            let stop = self.skip(end + 1, |c| c.is_ascii_digit());
            if stop > end + 1 {
                let micros: String = self
                    .text(end + 1, stop)
                    .chars()
                    .chain("000000".chars())
                    .take(6)
                    .collect();
                if micros != "000000" {
                    out.push('.');
                    out.push_str(&micros);
                }
                end = stop;
            }
        }
        Some((end, out))
    }

    fn datetime(&self, pos: usize) -> Parsed<Option<(usize, PyVal)>> {
        let (Some(century), Some(yy)) = (self.two(pos, 99), self.two(pos + 2, 99)) else {
            return Ok(None);
        };
        let month = self.two(pos + 5, 12).filter(|m| *m > 0);
        let day = self.two(pos + 8, 31).filter(|d| *d > 0);
        let (Some(month), Some(day)) = (month, day) else {
            return Ok(None);
        };
        if self.at(pos + 4) != Some('-') || self.at(pos + 7) != Some('-') {
            return Ok(None);
        }
        let year = century * 100 + yy;
        if year == 0 || day > crate::dates::days_in_month(year as i64, month) {
            return Err(INVALID);
        }
        let mut out = format!("{year:04}-{month:02}-{day:02}");
        let mut end = pos + 10;
        if matches!(self.at(end), Some('T' | 't' | ' '))
            && let Some((stop, time)) = self.time(end + 1)
        {
            out.push(' ');
            out.push_str(&time);
            end = stop;
            match self.at(end) {
                Some('Z' | 'z') => {
                    out.push_str("+00:00");
                    end += 1;
                }
                Some(sign @ ('+' | '-')) => {
                    let hour = self.two(end + 1, 23);
                    let minute = self.two(end + 4, 59);
                    if let (Some(h), Some(':'), Some(m)) = (hour, self.at(end + 3), minute) {
                        let sign = if h == 0 && m == 0 { '+' } else { sign };
                        out.push_str(&format!("{sign}{h:02}:{m:02}"));
                        end += 6;
                    }
                }
                _ => {}
            }
        }
        Ok(Some((end, PyVal::Temporal(out))))
    }

    /// `D(?:_?D)*` from `pos`, or `pos` when the first character is not one.
    fn run(&self, mut pos: usize, f: fn(char) -> bool) -> usize {
        if !self.at(pos).is_some_and(f) {
            return pos;
        }
        loop {
            pos += 1;
            if self.at(pos).is_some_and(f) {
                continue;
            }
            if self.at(pos) == Some('_') && self.at(pos + 1).is_some_and(f) {
                continue;
            }
            return pos;
        }
    }

    fn number(&self, pos: usize) -> Parsed<Option<(usize, PyVal)>> {
        let digit = |c: char| c.is_ascii_digit();
        if self.at(pos) == Some('0') {
            let (radix, f): (u32, fn(char) -> bool) = match self.at(pos + 1) {
                Some('x') => (16, |c| c.is_ascii_hexdigit()),
                Some('b') => (2, |c| c == '0' || c == '1'),
                Some('o') => (8, |c| ('0'..='7').contains(&c)),
                _ => (10, digit),
            };
            if radix != 10 {
                let end = self.run(pos + 2, f);
                if end > pos + 2 {
                    let text = self.text(pos + 2, end).replace('_', "");
                    let n = u128::from_str_radix(&text, radix)
                        .map_err(|_| ParseError::Unsupported("an integer past 128 bits"))?;
                    return Ok(Some((end, PyVal::Int(n.to_string()))));
                }
            }
        }
        let negative = self.at(pos) == Some('-');
        let int_start = pos + usize::from(matches!(self.at(pos), Some('+' | '-')));
        let int_end = match self.at(int_start) {
            Some('0') => int_start + 1,
            Some('1'..='9') => self.run(int_start, digit),
            _ => return Ok(None),
        };
        let mut end = int_end;
        if self.at(end) == Some('.') {
            let stop = self.run(end + 1, digit);
            if stop > end + 1 {
                end = stop;
            }
        }
        if matches!(self.at(end), Some('e' | 'E')) {
            let from = end + 1 + usize::from(matches!(self.at(end + 1), Some('+' | '-')));
            let stop = self.run(from, digit);
            if stop > from {
                end = stop;
            }
        }
        if end > int_end {
            let f = self
                .text(pos, end)
                .replace('_', "")
                .parse::<f64>()
                .map_err(|_| INVALID)?;
            return Ok(Some((end, PyVal::Float(f))));
        }
        let digits = self.text(int_start, int_end).replace('_', "");
        Ok(Some((end, int_from_decimal(negative, &digits)?)))
    }
}

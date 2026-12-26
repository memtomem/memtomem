//! PyYAML's `SafeLoader`, stage for stage: scanner, parser, composer, resolver, constructor.
//! Marks are code-point offsets, as in PyYAML. Its quirks are kept on purpose: they decide how
//! existing notes were read.

use super::pyval::{Dict, MAX_DEPTH, ParseError, Parsed, PyVal, int_from_decimal};
use std::collections::{HashMap, VecDeque};
use std::rc::Rc;

const INVALID: ParseError = ParseError::Invalid;

#[derive(Debug, Clone, Copy, PartialEq, Default)]
pub struct Mark {
    pub index: usize,
    pub line: usize,
    pub column: usize,
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub enum Style {
    Plain,
    Single,
    Double,
    Literal,
    Folded,
}

#[derive(Debug, Clone, PartialEq)]
enum Tok {
    StreamStart,
    StreamEnd,
    /// `%YAML` major version, `%TAG` handle and prefix, or neither for any other name.
    Directive(Option<String>, Option<(String, String)>),
    DocumentStart,
    DocumentEnd,
    BlockSequenceStart,
    BlockMappingStart,
    BlockEnd,
    FlowSequenceStart,
    FlowMappingStart,
    FlowSequenceEnd,
    FlowMappingEnd,
    BlockEntry,
    FlowEntry,
    Key,
    Value,
    Alias(String),
    Anchor(String),
    Tag(Option<String>, String),
    Scalar(String, Style),
}

#[derive(Debug, Clone, PartialEq)]
struct Token {
    kind: Tok,
    start: Mark,
    end: Mark,
}

#[derive(Debug, Clone, PartialEq)]
pub enum EventKind {
    StreamStart,
    StreamEnd,
    DocumentStart,
    DocumentEnd,
    Alias(String),
    Scalar {
        anchor: Option<String>,
        tag: Option<String>,
        value: String,
        style: Style,
        plain: bool,
    },
    SequenceStart {
        anchor: Option<String>,
        tag: Option<String>,
    },
    SequenceEnd,
    MappingStart {
        anchor: Option<String>,
        tag: Option<String>,
    },
    MappingEnd,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Event {
    pub kind: EventKind,
    pub start: Mark,
    pub end: Mark,
}

struct SimpleKey {
    token_number: usize,
    required: bool,
    mark: Mark,
}

struct Scanner {
    buf: Vec<char>,
    at: Mark,
    done: bool,
    flow_level: usize,
    tokens: VecDeque<Token>,
    taken: usize,
    indent: i64,
    indents: Vec<i64>,
    allow_simple_key: bool,
    simple_keys: HashMap<usize, SimpleKey>,
}

fn is_break(c: char) -> bool {
    matches!(c, '\r' | '\n' | '\u{85}' | '\u{2028}' | '\u{2029}')
}

fn is_break_z(c: char) -> bool {
    c == '\0' || is_break(c)
}

fn is_blank_z(c: char) -> bool {
    c == ' ' || c == '\t' || is_break_z(c)
}

fn is_space_z(c: char) -> bool {
    c == ' ' || is_break_z(c)
}

fn is_name(c: char) -> bool {
    c.is_ascii_alphanumeric() || c == '-' || c == '_'
}

fn printable(c: char) -> bool {
    matches!(c, '\t' | '\n' | '\r' | ' '..='~' | '\u{85}' | '\u{a0}'..='\u{d7ff}'
        | '\u{e000}'..='\u{fffd}' | '\u{10000}'..)
}

impl Scanner {
    fn new(text: &str) -> Parsed<Scanner> {
        if !text.chars().all(printable) {
            return Err(INVALID);
        }
        let mut s = Scanner {
            buf: text.chars().chain(['\0']).collect(),
            at: Mark::default(),
            done: false,
            flow_level: 0,
            tokens: VecDeque::new(),
            taken: 0,
            indent: -1,
            indents: Vec::new(),
            allow_simple_key: true,
            simple_keys: HashMap::new(),
        };
        s.push(Tok::StreamStart, s.at, s.at);
        Ok(s)
    }

    fn push(&mut self, kind: Tok, start: Mark, end: Mark) {
        self.tokens.push_back(Token { kind, start, end });
    }

    fn peek(&self, i: usize) -> char {
        self.buf.get(self.at.index + i).copied().unwrap_or('\0')
    }

    fn column(&self) -> i64 {
        self.at.column as i64
    }

    fn forward(&mut self, n: usize) {
        for _ in 0..n {
            let c = self.peek(0);
            self.at.index += 1;
            if matches!(c, '\n' | '\u{85}' | '\u{2028}' | '\u{2029}')
                || (c == '\r' && self.peek(0) != '\n')
            {
                self.at.line += 1;
                self.at.column = 0;
            } else if c != '\u{feff}' {
                self.at.column += 1;
            }
        }
    }

    fn take(&mut self, n: usize) -> String {
        let from = self.at.index;
        let to = (from + n).min(self.buf.len());
        let s = self.buf[from..to].iter().collect();
        self.forward(n);
        s
    }

    fn separator_here(&self) -> bool {
        let c = self.peek(0);
        (c == '-' || c == '.') && self.peek(1) == c && self.peek(2) == c && is_blank_z(self.peek(3))
    }

    fn first(&mut self) -> Parsed<&Tok> {
        self.fill()?;
        self.tokens.front().map(|t| &t.kind).ok_or(INVALID)
    }

    fn first_token(&mut self) -> Parsed<&Token> {
        self.fill()?;
        self.tokens.front().ok_or(INVALID)
    }

    fn get(&mut self) -> Parsed<Token> {
        self.fill()?;
        self.taken += 1;
        self.tokens.pop_front().ok_or(INVALID)
    }

    fn fill(&mut self) -> Parsed<()> {
        loop {
            if self.done {
                return Ok(());
            }
            if !self.tokens.is_empty() {
                self.stale_keys()?;
                if self.simple_keys.values().map(|k| k.token_number).min() != Some(self.taken) {
                    return Ok(());
                }
            }
            self.fetch_more()?;
        }
    }

    fn fetch_more(&mut self) -> Parsed<()> {
        self.skip_to_token();
        self.stale_keys()?;
        self.unwind_indent(self.column());
        let c = self.peek(0);
        let block = self.flow_level == 0;
        match c {
            '\0' => {
                self.unwind_indent(-1);
                self.remove_simple_key()?;
                self.allow_simple_key = false;
                self.simple_keys.clear();
                self.push(Tok::StreamEnd, self.at, self.at);
                self.done = true;
                Ok(())
            }
            '%' if self.at.column == 0 => {
                self.unwind_indent(-1);
                self.remove_simple_key()?;
                self.allow_simple_key = false;
                self.directive()
            }
            '-' | '.' if self.at.column == 0 && self.separator_here() => {
                self.unwind_indent(-1);
                self.remove_simple_key()?;
                self.allow_simple_key = false;
                self.indicator(
                    3,
                    if c == '-' {
                        Tok::DocumentStart
                    } else {
                        Tok::DocumentEnd
                    },
                );
                Ok(())
            }
            '[' | '{' => {
                self.save_simple_key()?;
                self.flow_level += 1;
                if self.flow_level > MAX_DEPTH {
                    return Err(ParseError::Unsupported("deeply nested YAML"));
                }
                self.allow_simple_key = true;
                self.indicator(
                    1,
                    if c == '[' {
                        Tok::FlowSequenceStart
                    } else {
                        Tok::FlowMappingStart
                    },
                );
                Ok(())
            }
            ']' | '}' => {
                self.remove_simple_key()?;
                // PyYAML lets the level go below zero; the parser then refuses the token.
                if self.flow_level == 0 {
                    return Err(INVALID);
                }
                self.flow_level -= 1;
                self.allow_simple_key = false;
                self.indicator(
                    1,
                    if c == ']' {
                        Tok::FlowSequenceEnd
                    } else {
                        Tok::FlowMappingEnd
                    },
                );
                Ok(())
            }
            ',' => {
                self.allow_simple_key = true;
                self.remove_simple_key()?;
                self.indicator(1, Tok::FlowEntry);
                Ok(())
            }
            '-' if is_blank_z(self.peek(1)) => {
                self.block_start(Tok::BlockSequenceStart)?;
                self.allow_simple_key = true;
                self.remove_simple_key()?;
                self.indicator(1, Tok::BlockEntry);
                Ok(())
            }
            '?' if !block || is_blank_z(self.peek(1)) => {
                self.block_start(Tok::BlockMappingStart)?;
                self.allow_simple_key = block;
                self.remove_simple_key()?;
                self.indicator(1, Tok::Key);
                Ok(())
            }
            ':' if !block || is_blank_z(self.peek(1)) => self.value(),
            '*' | '&' => {
                self.save_simple_key()?;
                self.allow_simple_key = false;
                self.anchor(c == '*')
            }
            '!' => {
                self.save_simple_key()?;
                self.allow_simple_key = false;
                self.tag()
            }
            '|' | '>' if block => {
                self.allow_simple_key = true;
                self.remove_simple_key()?;
                self.block_scalar(c == '>')
            }
            '\'' | '"' => {
                self.save_simple_key()?;
                self.allow_simple_key = false;
                self.flow_scalar(c == '"')
            }
            _ => {
                let plain = !(is_blank_z(c) || "-?:,[]{}#&*!|>'\"%@`".contains(c))
                    || (!is_blank_z(self.peek(1))
                        && (c == '-' || (block && (c == '?' || c == ':'))));
                if !plain {
                    return Err(INVALID);
                }
                self.save_simple_key()?;
                self.allow_simple_key = false;
                self.plain();
                Ok(())
            }
        }
    }

    fn indicator(&mut self, n: usize, kind: Tok) {
        let start = self.at;
        self.forward(n);
        self.push(kind, start, self.at);
    }

    fn block_start(&mut self, kind: Tok) -> Parsed<()> {
        if self.flow_level == 0 {
            if !self.allow_simple_key {
                return Err(INVALID);
            }
            if self.add_indent(self.column()) {
                self.push(kind, self.at, self.at);
            }
        }
        Ok(())
    }

    fn stale_keys(&mut self) -> Parsed<()> {
        let at = self.at;
        let stale = |k: &SimpleKey| k.mark.line != at.line || at.index - k.mark.index > 1024;
        if self.simple_keys.values().any(|k| k.required && stale(k)) {
            return Err(INVALID);
        }
        self.simple_keys.retain(|_, k| !stale(k));
        Ok(())
    }

    fn save_simple_key(&mut self) -> Parsed<()> {
        if self.allow_simple_key {
            let required = self.flow_level == 0 && self.indent == self.column();
            self.remove_simple_key()?;
            let token_number = self.taken + self.tokens.len();
            let key = SimpleKey {
                token_number,
                required,
                mark: self.at,
            };
            self.simple_keys.insert(self.flow_level, key);
        }
        Ok(())
    }

    fn remove_simple_key(&mut self) -> Parsed<()> {
        match self.simple_keys.remove(&self.flow_level) {
            Some(k) if k.required => Err(INVALID),
            _ => Ok(()),
        }
    }

    fn unwind_indent(&mut self, column: i64) {
        if self.flow_level > 0 {
            return;
        }
        while self.indent > column {
            self.indent = self.indents.pop().unwrap_or(-1);
            self.push(Tok::BlockEnd, self.at, self.at);
        }
    }

    fn add_indent(&mut self, column: i64) -> bool {
        if self.indent < column {
            self.indents.push(self.indent);
            self.indent = column;
            return true;
        }
        false
    }

    fn value(&mut self) -> Parsed<()> {
        if let Some(key) = self.simple_keys.remove(&self.flow_level) {
            let at = key.token_number - self.taken;
            let token = |kind| Token {
                kind,
                start: key.mark,
                end: key.mark,
            };
            self.tokens.insert(at, token(Tok::Key));
            if self.flow_level == 0 && self.add_indent(key.mark.column as i64) {
                self.tokens.insert(at, token(Tok::BlockMappingStart));
            }
            self.allow_simple_key = false;
        } else {
            self.block_start(Tok::BlockMappingStart)?;
            self.allow_simple_key = self.flow_level == 0;
            self.remove_simple_key()?;
        }
        self.indicator(1, Tok::Value);
        Ok(())
    }

    fn skip_to_token(&mut self) {
        if self.at.index == 0 && self.peek(0) == '\u{feff}' {
            self.forward(1);
        }
        loop {
            self.skip_spaces();
            if self.peek(0) == '#' {
                self.skip_to_break();
            }
            if self.line_break().is_none() {
                return;
            }
            if self.flow_level == 0 {
                self.allow_simple_key = true;
            }
        }
    }

    fn skip_spaces(&mut self) {
        while self.peek(0) == ' ' {
            self.forward(1);
        }
    }

    fn skip_to_break(&mut self) {
        while !is_break_z(self.peek(0)) {
            self.forward(1);
        }
    }

    fn line_break(&mut self) -> Option<char> {
        let c = self.peek(0);
        match c {
            '\r' if self.peek(1) == '\n' => {
                self.forward(2);
                Some('\n')
            }
            '\r' | '\n' | '\u{85}' => {
                self.forward(1);
                Some('\n')
            }
            '\u{2028}' | '\u{2029}' => {
                self.forward(1);
                Some(c)
            }
            _ => None,
        }
    }

    fn name_length(&self) -> usize {
        (0..).take_while(|&i| is_name(self.peek(i))).count()
    }

    fn directive(&mut self) -> Parsed<()> {
        let start = self.at;
        self.forward(1);
        let n = self.name_length();
        if n == 0 {
            return Err(INVALID);
        }
        let name = self.take(n);
        if !is_space_z(self.peek(0)) {
            return Err(INVALID);
        }
        let (mut version, mut tag) = (None, None);
        let mut end = self.at;
        match name.as_str() {
            "YAML" => {
                self.skip_spaces();
                let major = self.version_number()?;
                if self.peek(0) != '.' {
                    return Err(INVALID);
                }
                self.forward(1);
                self.version_number()?;
                if !is_space_z(self.peek(0)) {
                    return Err(INVALID);
                }
                version = Some(major);
                end = self.at;
            }
            "TAG" => {
                self.skip_spaces();
                let handle = self.tag_handle()?;
                if self.peek(0) != ' ' {
                    return Err(INVALID);
                }
                self.skip_spaces();
                let prefix = self.tag_uri()?;
                if !is_space_z(self.peek(0)) {
                    return Err(INVALID);
                }
                tag = Some((handle, prefix));
                end = self.at;
            }
            _ => self.skip_to_break(),
        }
        self.ignored_line()?;
        self.push(Tok::Directive(version, tag), start, end);
        Ok(())
    }

    fn version_number(&mut self) -> Parsed<String> {
        let n = (0..).take_while(|&i| self.peek(i).is_ascii_digit()).count();
        if n == 0 {
            return Err(INVALID);
        }
        let digits = self.take(n);
        match int_from_decimal(false, &digits)? {
            PyVal::Int(i) => Ok(i),
            _ => Err(INVALID),
        }
    }

    /// Spaces, an optional comment, then the end of the line.
    fn ignored_line(&mut self) -> Parsed<()> {
        self.skip_spaces();
        if self.peek(0) == '#' {
            self.skip_to_break();
        }
        if !is_break_z(self.peek(0)) {
            return Err(INVALID);
        }
        self.line_break();
        Ok(())
    }

    fn anchor(&mut self, alias: bool) -> Parsed<()> {
        let start = self.at;
        self.forward(1);
        let n = self.name_length();
        if n == 0 {
            return Err(INVALID);
        }
        let name = self.take(n);
        let c = self.peek(0);
        if !is_blank_z(c) && !"?:,]}%@`".contains(c) {
            return Err(INVALID);
        }
        self.push(
            if alias {
                Tok::Alias(name)
            } else {
                Tok::Anchor(name)
            },
            start,
            self.at,
        );
        Ok(())
    }

    fn tag(&mut self) -> Parsed<()> {
        let start = self.at;
        let c = self.peek(1);
        let (handle, suffix);
        if c == '<' {
            handle = None;
            self.forward(2);
            suffix = self.tag_uri()?;
            if self.peek(0) != '>' {
                return Err(INVALID);
            }
            self.forward(1);
        } else if is_blank_z(c) {
            handle = None;
            suffix = "!".to_string();
            self.forward(1);
        } else {
            let named = (1..)
                .map(|i| self.peek(i))
                .take_while(|c| !is_space_z(*c))
                .any(|c| c == '!');
            if named {
                handle = Some(self.tag_handle()?);
            } else {
                handle = Some("!".to_string());
                self.forward(1);
            }
            suffix = self.tag_uri()?;
        }
        if !is_space_z(self.peek(0)) {
            return Err(INVALID);
        }
        self.push(Tok::Tag(handle, suffix), start, self.at);
        Ok(())
    }

    fn tag_handle(&mut self) -> Parsed<String> {
        if self.peek(0) != '!' {
            return Err(INVALID);
        }
        let mut n = 1;
        if self.peek(n) != ' ' {
            while is_name(self.peek(n)) {
                n += 1;
            }
            if self.peek(n) != '!' {
                return Err(INVALID);
            }
            n += 1;
        }
        Ok(self.take(n))
    }

    fn tag_uri(&mut self) -> Parsed<String> {
        let mut out = String::new();
        let mut any = false;
        loop {
            let c = self.peek(0);
            if c == '%' {
                let mut bytes = Vec::new();
                while self.peek(0) == '%' {
                    self.forward(1);
                    let (a, b) = (self.peek(0).to_digit(16), self.peek(1).to_digit(16));
                    let (Some(a), Some(b)) = (a, b) else {
                        return Err(INVALID);
                    };
                    bytes.push((a * 16 + b) as u8);
                    self.forward(2);
                }
                out.push_str(std::str::from_utf8(&bytes).map_err(|_| INVALID)?);
            } else if c.is_ascii_alphanumeric()
                || (c != '\0' && "-;/?:@&=+$,_.!~*'()[]".contains(c))
            {
                out.push(c);
                self.forward(1);
            } else {
                break;
            }
            any = true;
        }
        if any { Ok(out) } else { Err(INVALID) }
    }

    fn block_scalar(&mut self, folded: bool) -> Parsed<()> {
        let start = self.at;
        self.forward(1);
        let (mut chomp, mut increment) = (None, None);
        for _ in 0..2 {
            match self.peek(0) {
                c @ ('+' | '-') if chomp.is_none() => chomp = Some(c == '+'),
                '0' if increment.is_none() => return Err(INVALID),
                c @ '1'..='9' if increment.is_none() => increment = c.to_digit(10).map(i64::from),
                _ => break,
            }
            self.forward(1);
        }
        if !is_space_z(self.peek(0)) {
            return Err(INVALID);
        }
        self.ignored_line()?;
        let min_indent = (self.indent + 1).max(1);
        let (mut breaks, mut end, indent);
        match increment {
            None => {
                let mut max_indent = 0;
                breaks = String::new();
                end = self.at;
                loop {
                    if self.peek(0) == ' ' {
                        self.forward(1);
                        max_indent = max_indent.max(self.column());
                    } else if let Some(b) = self.line_break() {
                        breaks.push(b);
                        end = self.at;
                    } else {
                        break;
                    }
                }
                indent = min_indent.max(max_indent);
            }
            Some(n) => {
                indent = min_indent + n - 1;
                (breaks, end) = self.block_breaks(indent);
            }
        }
        let mut out = String::new();
        let mut line_break = None;
        while self.column() == indent && self.peek(0) != '\0' {
            out.push_str(&breaks);
            let leading_non_space = !matches!(self.peek(0), ' ' | '\t');
            let n = (0..).take_while(|&i| !is_break_z(self.peek(i))).count();
            out.push_str(&self.take(n));
            line_break = self.line_break();
            (breaks, end) = self.block_breaks(indent);
            if self.column() != indent || self.peek(0) == '\0' {
                break;
            }
            if folded
                && line_break == Some('\n')
                && leading_non_space
                && !matches!(self.peek(0), ' ' | '\t')
            {
                if breaks.is_empty() {
                    out.push(' ');
                }
            } else {
                out.extend(line_break);
            }
        }
        if chomp != Some(false) {
            out.extend(line_break);
        }
        if chomp == Some(true) {
            out.push_str(&breaks);
        }
        let style = if folded {
            Style::Folded
        } else {
            Style::Literal
        };
        self.push(Tok::Scalar(out, style), start, end);
        Ok(())
    }

    fn block_breaks(&mut self, indent: i64) -> (String, Mark) {
        let mut out = String::new();
        let mut end = self.at;
        loop {
            while self.column() < indent && self.peek(0) == ' ' {
                self.forward(1);
            }
            match self.line_break() {
                Some(b) => {
                    out.push(b);
                    end = self.at;
                }
                None => return (out, end),
            }
        }
    }

    fn flow_scalar(&mut self, double: bool) -> Parsed<()> {
        let start = self.at;
        let quote = self.peek(0);
        let mut out = String::new();
        self.forward(1);
        self.flow_text(double, &mut out)?;
        while self.peek(0) != quote {
            let n = (0..)
                .take_while(|&i| matches!(self.peek(i), ' ' | '\t'))
                .count();
            let spaces = self.take(n);
            if self.peek(0) == '\0' {
                return Err(INVALID);
            }
            match self.line_break() {
                Some(b) => {
                    let breaks = self.flow_breaks()?;
                    if b != '\n' {
                        out.push(b);
                    } else if breaks.is_empty() {
                        out.push(' ');
                    }
                    out.push_str(&breaks);
                }
                None => out.push_str(&spaces),
            }
            self.flow_text(double, &mut out)?;
        }
        self.forward(1);
        let style = if double { Style::Double } else { Style::Single };
        self.push(Tok::Scalar(out, style), start, self.at);
        Ok(())
    }

    fn flow_text(&mut self, double: bool, out: &mut String) -> Parsed<()> {
        loop {
            let c = self.peek(0);
            if !double && c == '\'' && self.peek(1) == '\'' {
                out.push('\'');
                self.forward(2);
            } else if (double && c == '\'') || (!double && (c == '"' || c == '\\')) {
                out.push(c);
                self.forward(1);
            } else if double && c == '\\' {
                self.forward(1);
                self.escape(out)?;
            } else if c == '\'' || c == '"' || is_blank_z(c) {
                return Ok(());
            } else {
                out.push(c);
                self.forward(1);
            }
        }
    }

    fn escape(&mut self, out: &mut String) -> Parsed<()> {
        let c = self.peek(0);
        let hex = match c {
            'x' => 2,
            'u' => 4,
            'U' => 8,
            _ if is_break(c) => {
                self.line_break();
                let breaks = self.flow_breaks()?;
                out.push_str(&breaks);
                return Ok(());
            }
            _ => {
                out.push(match c {
                    '0' => '\0',
                    'a' => '\u{7}',
                    'b' => '\u{8}',
                    't' | '\t' => '\t',
                    'n' => '\n',
                    'v' => '\u{b}',
                    'f' => '\u{c}',
                    'r' => '\r',
                    'e' => '\u{1b}',
                    ' ' | '"' | '\\' | '/' => c,
                    'N' => '\u{85}',
                    '_' => '\u{a0}',
                    'L' => '\u{2028}',
                    'P' => '\u{2029}',
                    _ => return Err(INVALID),
                });
                self.forward(1);
                return Ok(());
            }
        };
        self.forward(1);
        let mut code = 0u32;
        for i in 0..hex {
            code = code << 4 | self.peek(i).to_digit(16).ok_or(INVALID)?;
        }
        out.push(char::from_u32(code).ok_or(if code > 0x10ffff {
            ParseError::Raised
        } else {
            ParseError::Unsupported("a YAML string with a surrogate")
        })?);
        self.forward(hex);
        Ok(())
    }

    fn flow_breaks(&mut self) -> Parsed<String> {
        let mut out = String::new();
        loop {
            if self.separator_here() {
                return Err(INVALID);
            }
            while matches!(self.peek(0), ' ' | '\t') {
                self.forward(1);
            }
            match self.line_break() {
                Some(b) => out.push(b),
                None => return Ok(out),
            }
        }
    }

    fn plain(&mut self) {
        let start = self.at;
        let mut end = start;
        let indent = self.indent + 1;
        let flow = self.flow_level > 0;
        let mut out = String::new();
        let mut spaces = String::new();
        while self.peek(0) != '#' {
            let n = (0..)
                .take_while(|&i| {
                    let c = self.peek(i);
                    let next = || self.peek(i + 1);
                    !(is_blank_z(c)
                        || (c == ':' && (is_blank_z(next()) || (flow && ",[]{}".contains(next()))))
                        || (flow && ",?[]{}".contains(c)))
                })
                .count();
            if n == 0 {
                break;
            }
            self.allow_simple_key = false;
            out.push_str(&spaces);
            out.push_str(&self.take(n));
            end = self.at;
            spaces = self.plain_spaces();
            if spaces.is_empty() || self.peek(0) == '#' || (!flow && self.column() < indent) {
                break;
            }
        }
        self.push(Tok::Scalar(out, Style::Plain), start, end);
    }

    fn plain_spaces(&mut self) -> String {
        let n = (0..).take_while(|&i| self.peek(i) == ' ').count();
        let spaces = self.take(n);
        let Some(first) = self.line_break() else {
            return spaces;
        };
        self.allow_simple_key = true;
        if self.separator_here() {
            return String::new();
        }
        let mut breaks = String::new();
        loop {
            if self.peek(0) == ' ' {
                self.forward(1);
            } else if let Some(b) = self.line_break() {
                breaks.push(b);
                if self.separator_here() {
                    return String::new();
                }
            } else {
                break;
            }
        }
        if first != '\n' {
            breaks.insert(0, first);
        } else if breaks.is_empty() {
            breaks.push(' ');
        }
        breaks
    }
}

#[derive(Clone, Copy)]
enum State {
    StreamStart,
    ImplicitDocumentStart,
    DocumentStart,
    DocumentEnd,
    DocumentContent,
    BlockNode,
    BlockSequenceEntry { first: bool },
    IndentlessSequenceEntry,
    BlockMappingKey { first: bool },
    BlockMappingValue,
    FlowSequenceEntry { first: bool },
    FlowSequenceEntryMappingKey,
    FlowSequenceEntryMappingValue,
    FlowSequenceEntryMappingEnd,
    FlowMappingKey { first: bool },
    FlowMappingValue,
    FlowMappingEmptyValue,
}

struct Parser {
    scan: Scanner,
    states: Vec<State>,
    state: Option<State>,
    handles: HashMap<String, String>,
    current: Option<Event>,
}

fn empty_scalar(mark: Mark) -> Event {
    let kind = EventKind::Scalar {
        anchor: None,
        tag: None,
        value: String::new(),
        style: Style::Plain,
        plain: true,
    };
    Event {
        kind,
        start: mark,
        end: mark,
    }
}

impl Parser {
    fn new(text: &str) -> Parsed<Parser> {
        Ok(Parser {
            scan: Scanner::new(text)?,
            states: Vec::new(),
            state: Some(State::StreamStart),
            handles: HashMap::new(),
            current: None,
        })
    }

    fn peek(&mut self) -> Parsed<&Event> {
        if self.current.is_none()
            && let Some(state) = self.state
        {
            self.current = Some(self.step(state)?);
        }
        self.current.as_ref().ok_or(INVALID)
    }

    fn next(&mut self) -> Parsed<Event> {
        self.peek()?;
        self.current.take().ok_or(INVALID)
    }

    fn pop(&mut self) {
        self.state = self.states.pop();
    }

    fn default_handles(&mut self) {
        for (h, p) in [("!", "!"), ("!!", "tag:yaml.org,2002:")] {
            self.handles.entry(h.into()).or_insert_with(|| p.into());
        }
    }

    fn step(&mut self, state: State) -> Parsed<Event> {
        use State as S;
        match state {
            S::StreamStart => {
                let t = self.scan.get()?;
                self.state = Some(S::ImplicitDocumentStart);
                Ok(Event {
                    kind: EventKind::StreamStart,
                    start: t.start,
                    end: t.end,
                })
            }
            S::ImplicitDocumentStart => {
                let t = self.scan.first_token()?;
                if matches!(
                    t.kind,
                    Tok::Directive(..) | Tok::DocumentStart | Tok::StreamEnd
                ) {
                    return self.step(S::DocumentStart);
                }
                let mark = t.start;
                self.handles.clear();
                self.default_handles();
                self.states.push(S::DocumentEnd);
                self.state = Some(S::BlockNode);
                Ok(Event {
                    kind: EventKind::DocumentStart,
                    start: mark,
                    end: mark,
                })
            }
            S::DocumentStart => {
                while matches!(self.scan.first()?, Tok::DocumentEnd) {
                    self.scan.get()?;
                }
                let start = self.scan.first_token()?.start;
                if matches!(self.scan.first()?, Tok::StreamEnd) {
                    let t = self.scan.get()?;
                    self.state = None;
                    return Ok(Event {
                        kind: EventKind::StreamEnd,
                        start,
                        end: t.end,
                    });
                }
                self.directives()?;
                let t = self.scan.get()?;
                if t.kind != Tok::DocumentStart {
                    return Err(INVALID);
                }
                self.states.push(S::DocumentEnd);
                self.state = Some(S::DocumentContent);
                Ok(Event {
                    kind: EventKind::DocumentStart,
                    start,
                    end: t.end,
                })
            }
            S::DocumentEnd => {
                let start = self.scan.first_token()?.start;
                let mut end = start;
                if matches!(self.scan.first()?, Tok::DocumentEnd) {
                    end = self.scan.get()?.end;
                }
                self.state = Some(S::DocumentStart);
                Ok(Event {
                    kind: EventKind::DocumentEnd,
                    start,
                    end,
                })
            }
            S::DocumentContent => {
                let t = self.scan.first_token()?;
                if matches!(
                    t.kind,
                    Tok::Directive(..) | Tok::DocumentStart | Tok::DocumentEnd | Tok::StreamEnd
                ) {
                    let mark = t.start;
                    self.pop();
                    return Ok(empty_scalar(mark));
                }
                self.node(true, false)
            }
            S::BlockNode => self.node(true, false),
            S::BlockSequenceEntry { first } => {
                if first {
                    self.scan.get()?;
                }
                let t = self.scan.get()?;
                match t.kind {
                    Tok::BlockEntry => {
                        let again = S::BlockSequenceEntry { first: false };
                        if matches!(self.scan.first()?, Tok::BlockEntry | Tok::BlockEnd) {
                            self.state = Some(again);
                            return Ok(empty_scalar(t.end));
                        }
                        self.states.push(again);
                        self.node(true, false)
                    }
                    Tok::BlockEnd => {
                        self.pop();
                        Ok(Event {
                            kind: EventKind::SequenceEnd,
                            start: t.start,
                            end: t.end,
                        })
                    }
                    _ => Err(INVALID),
                }
            }
            S::IndentlessSequenceEntry => {
                if !matches!(self.scan.first()?, Tok::BlockEntry) {
                    let mark = self.scan.first_token()?.start;
                    self.pop();
                    return Ok(Event {
                        kind: EventKind::SequenceEnd,
                        start: mark,
                        end: mark,
                    });
                }
                let t = self.scan.get()?;
                if matches!(
                    self.scan.first()?,
                    Tok::BlockEntry | Tok::Key | Tok::Value | Tok::BlockEnd
                ) {
                    self.state = Some(S::IndentlessSequenceEntry);
                    return Ok(empty_scalar(t.end));
                }
                self.states.push(S::IndentlessSequenceEntry);
                self.node(true, false)
            }
            S::BlockMappingKey { first } => {
                if first {
                    self.scan.get()?;
                }
                let t = self.scan.get()?;
                match t.kind {
                    Tok::Key => {
                        if matches!(self.scan.first()?, Tok::Key | Tok::Value | Tok::BlockEnd) {
                            self.state = Some(S::BlockMappingValue);
                            return Ok(empty_scalar(t.end));
                        }
                        self.states.push(S::BlockMappingValue);
                        self.node(true, true)
                    }
                    Tok::BlockEnd => {
                        self.pop();
                        Ok(Event {
                            kind: EventKind::MappingEnd,
                            start: t.start,
                            end: t.end,
                        })
                    }
                    _ => Err(INVALID),
                }
            }
            S::BlockMappingValue => {
                let again = S::BlockMappingKey { first: false };
                if !matches!(self.scan.first()?, Tok::Value) {
                    let mark = self.scan.first_token()?.start;
                    self.state = Some(again);
                    return Ok(empty_scalar(mark));
                }
                let t = self.scan.get()?;
                if matches!(self.scan.first()?, Tok::Key | Tok::Value | Tok::BlockEnd) {
                    self.state = Some(again);
                    return Ok(empty_scalar(t.end));
                }
                self.states.push(again);
                self.node(true, true)
            }
            S::FlowSequenceEntry { first } => {
                if first {
                    self.scan.get()?;
                }
                if !matches!(self.scan.first()?, Tok::FlowSequenceEnd) {
                    if !first && self.scan.get()?.kind != Tok::FlowEntry {
                        return Err(INVALID);
                    }
                    let t = self.scan.first_token()?;
                    if t.kind == Tok::Key {
                        let (start, end) = (t.start, t.end);
                        self.state = Some(S::FlowSequenceEntryMappingKey);
                        let kind = EventKind::MappingStart {
                            anchor: None,
                            tag: None,
                        };
                        return Ok(Event { kind, start, end });
                    }
                    if t.kind != Tok::FlowSequenceEnd {
                        self.states.push(S::FlowSequenceEntry { first: false });
                        return self.node(false, false);
                    }
                }
                let t = self.scan.get()?;
                self.pop();
                Ok(Event {
                    kind: EventKind::SequenceEnd,
                    start: t.start,
                    end: t.end,
                })
            }
            S::FlowSequenceEntryMappingKey => {
                let t = self.scan.get()?;
                self.flow_part(
                    t.end,
                    &[Tok::Value, Tok::FlowEntry, Tok::FlowSequenceEnd],
                    S::FlowSequenceEntryMappingValue,
                )
            }
            S::FlowSequenceEntryMappingValue => self.flow_value(
                &[Tok::FlowEntry, Tok::FlowSequenceEnd],
                S::FlowSequenceEntryMappingEnd,
            ),
            S::FlowSequenceEntryMappingEnd => {
                self.state = Some(S::FlowSequenceEntry { first: false });
                let mark = self.scan.first_token()?.start;
                Ok(Event {
                    kind: EventKind::MappingEnd,
                    start: mark,
                    end: mark,
                })
            }
            S::FlowMappingKey { first } => {
                if first {
                    self.scan.get()?;
                }
                if !matches!(self.scan.first()?, Tok::FlowMappingEnd) {
                    if !first && self.scan.get()?.kind != Tok::FlowEntry {
                        return Err(INVALID);
                    }
                    if matches!(self.scan.first()?, Tok::Key) {
                        let t = self.scan.get()?;
                        return self.flow_part(
                            t.end,
                            &[Tok::Value, Tok::FlowEntry, Tok::FlowMappingEnd],
                            S::FlowMappingValue,
                        );
                    }
                    if !matches!(self.scan.first()?, Tok::FlowMappingEnd) {
                        self.states.push(S::FlowMappingEmptyValue);
                        return self.node(false, false);
                    }
                }
                let t = self.scan.get()?;
                self.pop();
                Ok(Event {
                    kind: EventKind::MappingEnd,
                    start: t.start,
                    end: t.end,
                })
            }
            S::FlowMappingValue => self.flow_value(
                &[Tok::FlowEntry, Tok::FlowMappingEnd],
                S::FlowMappingKey { first: false },
            ),
            S::FlowMappingEmptyValue => {
                self.state = Some(S::FlowMappingKey { first: false });
                Ok(empty_scalar(self.scan.first_token()?.start))
            }
        }
    }

    fn flow_value(&mut self, ends: &[Tok], then: State) -> Parsed<Event> {
        if matches!(self.scan.first()?, Tok::Value) {
            let t = self.scan.get()?;
            return self.flow_part(t.end, ends, then);
        }
        self.state = Some(then);
        Ok(empty_scalar(self.scan.first_token()?.start))
    }

    fn flow_part(&mut self, mark: Mark, ends: &[Tok], then: State) -> Parsed<Event> {
        if ends.contains(self.scan.first()?) {
            self.state = Some(then);
            return Ok(empty_scalar(mark));
        }
        self.states.push(then);
        self.node(false, false)
    }

    fn directives(&mut self) -> Parsed<()> {
        self.handles.clear();
        let mut version = false;
        while matches!(self.scan.first()?, Tok::Directive(..)) {
            let Tok::Directive(major, tag) = self.scan.get()?.kind else {
                break;
            };
            if let Some(major) = major {
                if version || major != "1" {
                    return Err(INVALID);
                }
                version = true;
            }
            if let Some((handle, prefix)) = tag
                && self.handles.insert(handle, prefix).is_some()
            {
                return Err(INVALID);
            }
        }
        self.default_handles();
        Ok(())
    }

    fn node(&mut self, block: bool, indentless: bool) -> Parsed<Event> {
        if let Tok::Alias(name) = self.scan.first()? {
            let kind = EventKind::Alias(name.clone());
            let t = self.scan.get()?;
            self.pop();
            return Ok(Event {
                kind,
                start: t.start,
                end: t.end,
            });
        }
        let mut start = None;
        let mut end = Mark::default();
        let (mut anchor, mut raw_tag) = (None, None);
        for _ in 0..2 {
            let wanted = match self.scan.first()? {
                Tok::Anchor(_) => anchor.is_none(),
                Tok::Tag(..) => raw_tag.is_none(),
                _ => false,
            };
            if !wanted {
                break;
            }
            let t = self.scan.get()?;
            start.get_or_insert(t.start);
            end = t.end;
            match t.kind {
                Tok::Anchor(name) => anchor = Some(name),
                Tok::Tag(handle, suffix) => raw_tag = Some((handle, suffix)),
                _ => {}
            }
        }
        let tag = match raw_tag {
            Some((Some(handle), suffix)) => {
                Some(self.handles.get(&handle).ok_or(INVALID)?.clone() + &suffix)
            }
            Some((None, suffix)) => Some(suffix),
            None => None,
        };
        let front = self.scan.first_token()?;
        let start = match start {
            Some(mark) => mark,
            None => {
                end = front.start;
                front.start
            }
        };
        let (front_start, front_end) = (front.start, front.end);
        let (kind, state) = match &front.kind {
            Tok::BlockEntry if indentless => {
                end = front_end;
                (
                    EventKind::SequenceStart { anchor, tag },
                    S::IndentlessSequenceEntry,
                )
            }
            Tok::Scalar(..) => {
                let t = self.scan.get()?;
                let Tok::Scalar(value, style) = t.kind else {
                    return Err(INVALID);
                };
                self.pop();
                let plain = (style == Style::Plain && tag.is_none()) || tag.as_deref() == Some("!");
                let kind = EventKind::Scalar {
                    anchor,
                    tag,
                    value,
                    style,
                    plain,
                };
                return Ok(Event {
                    kind,
                    start,
                    end: t.end,
                });
            }
            Tok::FlowSequenceStart => {
                end = front_end;
                (
                    EventKind::SequenceStart { anchor, tag },
                    S::FlowSequenceEntry { first: true },
                )
            }
            Tok::FlowMappingStart => {
                end = front_end;
                (
                    EventKind::MappingStart { anchor, tag },
                    S::FlowMappingKey { first: true },
                )
            }
            Tok::BlockSequenceStart if block => {
                end = front_start;
                (
                    EventKind::SequenceStart { anchor, tag },
                    S::BlockSequenceEntry { first: true },
                )
            }
            Tok::BlockMappingStart if block => {
                end = front_start;
                (
                    EventKind::MappingStart { anchor, tag },
                    S::BlockMappingKey { first: true },
                )
            }
            _ if anchor.is_some() || tag.is_some() => {
                self.pop();
                let plain = tag.is_none() || tag.as_deref() == Some("!");
                let (value, style) = (String::new(), Style::Plain);
                let kind = EventKind::Scalar {
                    anchor,
                    tag,
                    value,
                    style,
                    plain,
                };
                return Ok(Event { kind, start, end });
            }
            _ => return Err(INVALID),
        };
        self.state = Some(state);
        Ok(Event { kind, start, end })
    }
}

use State as S;

/// `list(yaml.parse(text))`.
pub fn parse_events(text: &str) -> Parsed<Vec<Event>> {
    let mut p = Parser::new(text)?;
    let mut out = Vec::new();
    let mut depth = 0usize;
    while p.state.is_some() {
        let e = p.next()?;
        match e.kind {
            EventKind::MappingStart { .. } | EventKind::SequenceStart { .. } => depth += 1,
            EventKind::MappingEnd | EventKind::SequenceEnd => depth = depth.saturating_sub(1),
            _ => {}
        }
        if depth > MAX_DEPTH {
            return Err(ParseError::Unsupported("deeply nested YAML"));
        }
        out.push(e);
    }
    Ok(out)
}

/// Start offsets of `yaml.scan(text)`, in order.
pub fn token_starts(text: &str) -> Parsed<Vec<usize>> {
    let mut s = Scanner::new(text)?;
    let mut out = Vec::new();
    loop {
        s.fill()?;
        if s.tokens.is_empty() {
            return Ok(out);
        }
        out.push(s.get()?.start.index);
    }
}

pub type NodeId = usize;

#[derive(Debug, Clone, PartialEq)]
pub enum NodeValue {
    Scalar { value: Rc<str>, style: Style },
    Sequence(Vec<NodeId>),
    Mapping(Vec<(NodeId, NodeId)>),
}

#[derive(Debug, Clone, PartialEq)]
pub struct Node {
    pub tag: String,
    pub start: Mark,
    pub end: Mark,
    pub value: NodeValue,
}

#[derive(Debug, Default)]
pub struct Graph {
    pub nodes: Vec<Node>,
}

struct Composer {
    parser: Parser,
    graph: Graph,
    anchors: HashMap<String, NodeId>,
}

const T: &str = "tag:yaml.org,2002:";

impl Composer {
    fn document(&mut self) -> Parsed<NodeId> {
        self.parser.next()?;
        let root = self.node(0)?;
        self.parser.next()?;
        self.anchors.clear();
        Ok(root)
    }

    fn add(&mut self, anchor: Option<String>, node: Node) -> NodeId {
        self.graph.nodes.push(node);
        let id = self.graph.nodes.len() - 1;
        if let Some(a) = anchor {
            self.anchors.insert(a, id);
        }
        id
    }

    fn node(&mut self, depth: usize) -> Parsed<NodeId> {
        if depth > MAX_DEPTH {
            return Err(ParseError::Unsupported("deeply nested YAML"));
        }
        let e = self.parser.next()?;
        let anchor = match &e.kind {
            EventKind::Alias(name) => return self.anchors.get(name).copied().ok_or(INVALID),
            EventKind::Scalar { anchor, .. }
            | EventKind::SequenceStart { anchor, .. }
            | EventKind::MappingStart { anchor, .. } => anchor.clone(),
            _ => return Err(INVALID),
        };
        if anchor
            .as_ref()
            .is_some_and(|a| self.anchors.contains_key(a))
        {
            return Err(INVALID);
        }
        let collection_tag = |tag: Option<String>, kind: &str| match tag {
            Some(t) if t != "!" => t,
            _ => format!("{T}{kind}"),
        };
        let (start, end) = (e.start, e.end);
        match e.kind {
            EventKind::Scalar {
                tag,
                value,
                style,
                plain,
                ..
            } => {
                let tag = match tag {
                    Some(t) if t != "!" => t,
                    _ if plain => resolve(&value).to_string(),
                    _ => format!("{T}str"),
                };
                let value = NodeValue::Scalar {
                    value: value.into(),
                    style,
                };
                Ok(self.add(
                    anchor,
                    Node {
                        tag,
                        start,
                        end,
                        value,
                    },
                ))
            }
            EventKind::SequenceStart { tag, .. } => {
                let tag = collection_tag(tag, "seq");
                let value = NodeValue::Sequence(Vec::new());
                let id = self.add(
                    anchor,
                    Node {
                        tag,
                        start,
                        end,
                        value,
                    },
                );
                let mut items = Vec::new();
                while self.parser.peek()?.kind != EventKind::SequenceEnd {
                    items.push(self.node(depth + 1)?);
                }
                self.graph.nodes[id].end = self.parser.next()?.end;
                self.graph.nodes[id].value = NodeValue::Sequence(items);
                Ok(id)
            }
            EventKind::MappingStart { tag, .. } => {
                let tag = collection_tag(tag, "map");
                let value = NodeValue::Mapping(Vec::new());
                let id = self.add(
                    anchor,
                    Node {
                        tag,
                        start,
                        end,
                        value,
                    },
                );
                let mut items = Vec::new();
                while self.parser.peek()?.kind != EventKind::MappingEnd {
                    let key = self.node(depth + 1)?;
                    items.push((key, self.node(depth + 1)?));
                }
                self.graph.nodes[id].end = self.parser.next()?.end;
                self.graph.nodes[id].value = NodeValue::Mapping(items);
                Ok(id)
            }
            _ => Err(INVALID),
        }
    }
}

fn composer(text: &str) -> Parsed<Composer> {
    let mut parser = Parser::new(text)?;
    parser.next()?;
    Ok(Composer {
        parser,
        graph: Graph::default(),
        anchors: HashMap::new(),
    })
}

/// `yaml.compose(text)`.
pub fn compose(text: &str) -> Parsed<(Graph, Option<NodeId>)> {
    let mut c = composer(text)?;
    let mut root = None;
    if c.parser.peek()?.kind != EventKind::StreamEnd {
        root = Some(c.document()?);
    }
    if c.parser.next()?.kind != EventKind::StreamEnd {
        return Err(INVALID);
    }
    Ok((c.graph, root))
}

/// `list(yaml.compose_all(text))`.
pub fn compose_all(text: &str) -> Parsed<(Graph, Vec<NodeId>)> {
    let mut c = composer(text)?;
    let mut roots = Vec::new();
    while c.parser.peek()?.kind != EventKind::StreamEnd {
        roots.push(c.document()?);
    }
    Ok((c.graph, roots))
}

fn count(b: &[u8], f: impl Fn(u8) -> bool) -> usize {
    b.iter().take_while(|c| f(**c)).count()
}

fn digit(c: u8) -> bool {
    c.is_ascii_digit()
}

fn digit_(c: u8) -> bool {
    c.is_ascii_digit() || c == b'_'
}

fn unsigned(b: &[u8]) -> &[u8] {
    match b {
        [b'-' | b'+', rest @ ..] => rest,
        _ => b,
    }
}

/// The rest after `(?::[0-5]?[0-9])+`, if it matches at all.
fn sexagesimal(mut b: &[u8]) -> Option<&[u8]> {
    let mut any = false;
    while let [b':', rest @ ..] = b {
        let n = match rest {
            [b'0'..=b'5', b'0'..=b'9', ..] => 2,
            [b'0'..=b'9', ..] => 1,
            _ => break,
        };
        b = &rest[n..];
        any = true;
    }
    any.then_some(b)
}

/// `(?:[eE][-+][0-9]+)?$`.
fn exponent_to_end(b: &[u8]) -> bool {
    match b {
        [] => true,
        [b'e' | b'E', b'-' | b'+', rest @ ..] => !rest.is_empty() && rest.iter().all(|c| digit(*c)),
        _ => false,
    }
}

fn is_float(s: &[u8]) -> bool {
    let u = unsigned(s);
    if u.first().is_some_and(|c| digit(*c)) {
        let rest = &u[count(u, digit_)..];
        if let [b'.', frac @ ..] = rest
            && exponent_to_end(&frac[count(frac, digit_)..])
        {
            return true;
        }
        return matches!(sexagesimal(rest), Some([b'.', f @ ..]) if f.iter().all(|c| digit_(*c)));
    }
    if let [b'.', rest @ ..] = s
        && rest.first().is_some_and(|c| digit(*c))
        && exponent_to_end(&rest[count(rest, digit_)..])
    {
        return true;
    }
    matches!(u, b".inf" | b".Inf" | b".INF") || matches!(s, b".nan" | b".NaN" | b".NAN")
}

fn is_int(s: &[u8]) -> bool {
    let u = unsigned(s);
    let all = |b: &[u8], f: fn(u8) -> bool| !b.is_empty() && b.iter().all(|c| f(*c));
    match u {
        [b'0', b'b', rest @ ..] => all(rest, |c| matches!(c, b'0' | b'1' | b'_')),
        [b'0', b'x', rest @ ..] => all(rest, |c| c.is_ascii_hexdigit() || c == b'_'),
        [b'0', rest @ ..] => rest.iter().all(|c| matches!(c, b'0'..=b'7' | b'_')),
        [b'1'..=b'9', ..] => {
            let rest = &u[count(u, digit_)..];
            rest.is_empty() || sexagesimal(rest).is_some_and(<[u8]>::is_empty)
        }
        _ => false,
    }
}

struct Stamp<'s> {
    date: (i64, u32, u32),
    time: Option<(u32, u32, u32, &'s [u8])>,
    /// Minutes east of UTC.
    zone: Option<i64>,
}

fn stamp(s: &[u8]) -> Option<Stamp<'_>> {
    let num = |b: &[u8]| b.iter().fold(0u32, |n, c| n * 10 + u32::from(c - b'0'));
    let part = |b: &[u8], min: usize, max: usize| {
        let n = count(b, digit).min(max);
        (n >= min).then_some(n)
    };
    let year = part(s, 4, 4)?;
    let b = s[year..].strip_prefix(b"-")?;
    let m = part(b, 1, 2)?;
    let c = b[m..].strip_prefix(b"-")?;
    let d = part(c, 1, 2)?;
    let date = (i64::from(num(&s[..4])), num(&b[..m]), num(&c[..d]));
    let mut rest = &c[d..];
    if rest.is_empty() {
        return Some(Stamp {
            date,
            time: None,
            zone: None,
        });
    }
    rest = match rest {
        [b'T' | b't', r @ ..] => r,
        [b' ' | b'\t', ..] => &rest[count(rest, |c| c == b' ' || c == b'\t')..],
        _ => return None,
    };
    let h = part(rest, 1, 2)?;
    let hour = num(&rest[..h]);
    let r = rest[h..].strip_prefix(b":")?;
    part(r, 2, 2)?;
    let minute = num(&r[..2]);
    let r = r[2..].strip_prefix(b":")?;
    part(r, 2, 2)?;
    let second = num(&r[..2]);
    let mut r = &r[2..];
    let mut fraction: &[u8] = b"";
    if let [b'.', f @ ..] = r {
        let n = count(f, digit);
        fraction = &f[..n];
        r = &f[n..];
    }
    let time = Some((hour, minute, second, fraction));
    if r.is_empty() {
        return Some(Stamp {
            date,
            time,
            zone: None,
        });
    }
    r = &r[count(r, |c| c == b' ' || c == b'\t')..];
    if r == b"Z" {
        return Some(Stamp {
            date,
            time,
            zone: Some(0),
        });
    }
    let sign = match r.first()? {
        b'-' => -1,
        b'+' => 1,
        _ => return None,
    };
    let r = &r[1..];
    let h = part(r, 1, 2)?;
    let minutes = match &r[h..] {
        [] => 0,
        [b':', m @ ..] if m.len() == 2 && m.iter().all(|c| digit(*c)) => num(m),
        _ => return None,
    };
    let zone = sign * (i64::from(num(&r[..h])) * 60 + i64::from(minutes));
    Some(Stamp {
        date,
        time,
        zone: Some(zone),
    })
}

/// The tag a plain scalar resolves to. Each pattern ends in `$`, which allows a final newline.
fn resolve(value: &str) -> &'static str {
    let s = value.strip_suffix('\n').unwrap_or(value);
    let b = s.as_bytes();
    if value.is_empty() || matches!(s, "~" | "null" | "Null" | "NULL") {
        return "tag:yaml.org,2002:null";
    }
    if s.is_empty() {
        return "tag:yaml.org,2002:str";
    }
    if yaml_bool(s).is_some() {
        return "tag:yaml.org,2002:bool";
    }
    if is_float(b) {
        return "tag:yaml.org,2002:float";
    }
    if is_int(b) {
        return "tag:yaml.org,2002:int";
    }
    if s == "<<" {
        return "tag:yaml.org,2002:merge";
    }
    if stamp(b).is_some_and(|st| st.time.is_some() || b.len() == 10) {
        return "tag:yaml.org,2002:timestamp";
    }
    if s == "=" {
        return "tag:yaml.org,2002:value";
    }
    "tag:yaml.org,2002:str"
}

fn yaml_bool(s: &str) -> Option<bool> {
    const TRUE: [&str; 9] = [
        "yes", "Yes", "YES", "true", "True", "TRUE", "on", "On", "ON",
    ];
    const FALSE: [&str; 9] = [
        "no", "No", "NO", "false", "False", "FALSE", "off", "Off", "OFF",
    ];
    if TRUE.contains(&s) {
        Some(true)
    } else if FALSE.contains(&s) {
        Some(false)
    } else {
        None
    }
}

/// `yaml.safe_load(text)`.
pub fn safe_load(text: &str) -> Parsed<PyVal> {
    let (graph, root) = compose(text)?;
    let Some(root) = root else {
        return Ok(PyVal::None);
    };
    let mut c = Constructor {
        graph,
        path: Vec::new(),
        budget: 2_000_000,
    };
    c.construct(root)
}

struct Constructor {
    graph: Graph,
    /// Collections being built, to stop at a self-reference.
    path: Vec<NodeId>,
    budget: usize,
}

impl Constructor {
    fn scalar(&self, id: NodeId, depth: usize) -> Parsed<Rc<str>> {
        match &self.graph.nodes[id].value {
            NodeValue::Scalar { value, .. } => Ok(value.clone()),
            NodeValue::Mapping(items) if depth < MAX_DEPTH => items
                .iter()
                .find(|(k, _)| self.graph.nodes[*k].tag == "tag:yaml.org,2002:value")
                .map_or(Err(INVALID), |(_, v)| self.scalar(*v, depth + 1)),
            _ => Err(INVALID),
        }
    }

    /// What `id(key_node.value)` tells apart: CPython shares one object per Latin-1 character.
    fn key_identity(&self, id: NodeId) -> Result<char, NodeId> {
        if let NodeValue::Scalar { value, .. } = &self.graph.nodes[id].value {
            let mut chars = value.chars();
            match (chars.next(), chars.next()) {
                (None, _) => return Ok('\u{fffff}'),
                (Some(c), None) if (c as u32) < 256 => return Ok(c),
                _ => {}
            }
        }
        Err(id)
    }

    fn flatten(&mut self, id: NodeId, depth: usize) -> Parsed<()> {
        if depth > MAX_DEPTH {
            return Err(ParseError::Unsupported("nested YAML merges"));
        }
        let NodeValue::Mapping(items) = &self.graph.nodes[id].value else {
            return Err(INVALID);
        };
        let mut items = items.clone();
        let mut merged = Vec::new();
        let mut seen = std::collections::HashSet::new();
        let mut i = 0;
        while i < items.len() {
            let (key, value) = items[i];
            match self.graph.nodes[key].tag.strip_prefix(T) {
                Some("merge") => {
                    items.remove(i);
                    if self.path.contains(&value) {
                        return Err(ParseError::Unsupported("a YAML merge of its own parent"));
                    }
                    let sources = match &self.graph.nodes[value].value {
                        NodeValue::Mapping(_) => vec![value],
                        NodeValue::Sequence(subs) => subs.clone(),
                        NodeValue::Scalar { .. } => return Err(INVALID),
                    };
                    for source in sources {
                        self.flatten(source, depth + 1)?;
                        let NodeValue::Mapping(pairs) = &self.graph.nodes[source].value else {
                            return Err(INVALID);
                        };
                        for pair in pairs {
                            if seen.insert(self.key_identity(pair.0)) {
                                merged.push(*pair);
                            }
                        }
                    }
                }
                Some("value") => {
                    self.graph.nodes[key].tag = format!("{T}str");
                    i += 1;
                }
                _ => i += 1,
            }
        }
        merged.extend(items);
        self.graph.nodes[id].value = NodeValue::Mapping(merged);
        Ok(())
    }

    fn mapping(&mut self, id: NodeId) -> Parsed<Dict> {
        self.flatten(id, 0)?;
        let NodeValue::Mapping(items) = &self.graph.nodes[id].value else {
            return Err(INVALID);
        };
        let mut d = Dict::default();
        for (k, v) in items.clone() {
            let key = self.construct(k)?;
            if matches!(key, PyVal::List(_) | PyVal::Dict(_) | PyVal::Opaque) {
                return Err(INVALID);
            }
            let value = self.construct(v)?;
            d.insert(key, value);
        }
        Ok(d)
    }

    fn sequence(&mut self, id: NodeId) -> Parsed<Vec<PyVal>> {
        let NodeValue::Sequence(items) = &self.graph.nodes[id].value else {
            return Err(INVALID);
        };
        items
            .clone()
            .into_iter()
            .map(|i| self.construct(i))
            .collect()
    }

    fn construct(&mut self, id: NodeId) -> Parsed<PyVal> {
        self.budget = self
            .budget
            .checked_sub(1)
            .ok_or(ParseError::Unsupported("YAML that expands"))?;
        if self.path.contains(&id) {
            return Ok(PyVal::Opaque);
        }
        let tag = self.graph.nodes[id].tag.clone();
        let Some(kind) = tag.strip_prefix(T) else {
            return Err(INVALID);
        };
        self.path.push(id);
        let out = self.by_kind(id, kind);
        self.path.pop();
        out
    }

    fn by_kind(&mut self, id: NodeId, kind: &str) -> Parsed<PyVal> {
        Ok(match kind {
            "null" => {
                self.scalar(id, 0)?;
                PyVal::None
            }
            "bool" => {
                let v = self.scalar(id, 0)?.to_lowercase();
                PyVal::Bool(yaml_bool(&v).ok_or(INVALID)?)
            }
            "int" => construct_int(&self.scalar(id, 0)?)?,
            "float" => construct_float(&self.scalar(id, 0)?)?,
            "binary" => PyVal::Bytes(decode_base64(&self.scalar(id, 0)?)?),
            "timestamp" => {
                self.scalar(id, 0)?;
                let NodeValue::Scalar { value, .. } = &self.graph.nodes[id].value else {
                    return Err(INVALID);
                };
                construct_timestamp(value)?
            }
            "omap" | "pairs" => {
                let NodeValue::Sequence(items) = &self.graph.nodes[id].value else {
                    return Err(INVALID);
                };
                for item in items.clone() {
                    let NodeValue::Mapping(pairs) = &self.graph.nodes[item].value else {
                        return Err(INVALID);
                    };
                    let &[(k, v)] = pairs.as_slice() else {
                        return Err(INVALID);
                    };
                    self.construct(k)?;
                    self.construct(v)?;
                }
                PyVal::Opaque
            }
            "set" => {
                self.mapping(id)?;
                PyVal::Opaque
            }
            "str" => PyVal::Str(self.scalar(id, 0)?.to_string()),
            "seq" => PyVal::List(self.sequence(id)?),
            "map" => PyVal::Dict(self.mapping(id)?),
            _ => return Err(INVALID),
        })
    }
}

fn plain_decimal(s: &str) -> bool {
    !s.is_empty() && s.bytes().all(digit)
}

fn construct_int(raw: &str) -> Parsed<PyVal> {
    const ODD: ParseError = ParseError::Unsupported("an explicitly tagged YAML number");
    let v = raw.replace('_', "");
    let v = v.strip_suffix('\n').unwrap_or(&v);
    let negative = v.starts_with('-');
    let v = v.strip_prefix(['-', '+']).unwrap_or(v);
    let radix = |digits: &str, radix: u32| {
        if digits.is_empty() {
            return Err(INVALID);
        }
        if !digits.chars().all(|c| c.is_digit(radix)) {
            return Err(ODD);
        }
        let n = u128::from_str_radix(digits, radix)
            .map_err(|_| ParseError::Unsupported("an integer past 128 bits"))?;
        int_from_decimal(negative, &n.to_string())
    };
    if v.is_empty() {
        return Err(INVALID);
    }
    if v == "0" {
        return Ok(PyVal::Int("0".into()));
    }
    if let Some(d) = v.strip_prefix("0b") {
        return radix(d, 2);
    }
    if let Some(d) = v.strip_prefix("0x") {
        return radix(d, 16);
    }
    if v.starts_with('0') {
        return radix(v, 8);
    }
    if v.contains(':') {
        let mut n: i128 = 0;
        for part in v.split(':') {
            if !plain_decimal(part) {
                return Err(ODD);
            }
            let d: i128 = part.parse().map_err(|_| ODD)?;
            n = n
                .checked_mul(60)
                .and_then(|n| n.checked_add(d))
                .ok_or(ODD)?;
        }
        return int_from_decimal(negative, &n.to_string());
    }
    if !plain_decimal(v) {
        return Err(ODD);
    }
    int_from_decimal(negative, v)
}

fn construct_float(raw: &str) -> Parsed<PyVal> {
    const ODD: ParseError = ParseError::Unsupported("an explicitly tagged YAML number");
    let v = raw.replace('_', "").to_lowercase();
    let v = v.strip_suffix('\n').unwrap_or(&v);
    let sign = if v.starts_with('-') { -1.0 } else { 1.0 };
    let v = v.strip_prefix(['-', '+']).unwrap_or(v);
    let number = |s: &str| {
        if s == "." {
            return Err(INVALID);
        }
        if s.is_empty()
            || !s
                .bytes()
                .all(|c| digit(c) || matches!(c, b'.' | b'e' | b'-' | b'+'))
        {
            return Err(ODD);
        }
        s.parse::<f64>().map_err(|_| ODD)
    };
    Ok(PyVal::Float(match v {
        "" => return Err(INVALID),
        ".inf" => sign * f64::INFINITY,
        ".nan" => f64::NAN,
        _ if v.contains(':') => {
            let mut base = 1.0;
            let mut total = 0.0;
            for part in v.rsplit(':') {
                total += number(part)? * base;
                base *= 60.0;
            }
            sign * total
        }
        _ => sign * number(v)?,
    }))
}

fn construct_timestamp(value: &str) -> Parsed<PyVal> {
    let s = value.strip_suffix('\n').unwrap_or(value);
    let st = stamp(s.as_bytes()).ok_or(INVALID)?;
    let (y, m, d) = st.date;
    if !(1..=9999).contains(&y)
        || !(1..=12).contains(&m)
        || d < 1
        || d > crate::dates::days_in_month(y, m)
    {
        return Err(INVALID);
    }
    let mut out = format!("{y:04}-{m:02}-{d:02}");
    if let Some((hour, minute, second, fraction)) = st.time {
        if hour > 23 || minute > 59 || second > 59 {
            return Err(INVALID);
        }
        out.push_str(&format!(" {hour:02}:{minute:02}:{second:02}"));
        let micros: Vec<u8> = fraction.iter().chain(b"000000").copied().take(6).collect();
        if micros != b"000000" {
            out.push('.');
            out.extend(micros.iter().map(|b| *b as char));
        }
        if let Some(zone) = st.zone {
            if zone.abs() >= 1440 {
                return Err(INVALID);
            }
            let sign = if zone < 0 { '-' } else { '+' };
            out.push_str(&format!(
                "{sign}{:02}:{:02}",
                zone.abs() / 60,
                zone.abs() % 60
            ));
        }
    }
    Ok(PyVal::Temporal(out))
}

/// `base64.decodebytes`: characters outside the alphabet are skipped.
fn decode_base64(s: &str) -> Parsed<Vec<u8>> {
    if !s.is_ascii() {
        return Err(INVALID);
    }
    let mut out = Vec::new();
    let (mut quad, mut left, mut pads) = (0u32, 0u32, 0u32);
    for c in s.bytes() {
        let v = match c {
            b'A'..=b'Z' => c - b'A',
            b'a'..=b'z' => c - b'a' + 26,
            b'0'..=b'9' => c - b'0' + 52,
            b'+' => 62,
            b'/' => 63,
            b'=' => {
                pads += 1;
                if quad >= 2 && quad + pads >= 4 {
                    return Ok(out);
                }
                continue;
            }
            _ => continue,
        };
        let v = u32::from(v);
        pads = 0;
        match quad {
            0 => left = v,
            1 => {
                out.push((left << 2 | v >> 4) as u8);
                left = v & 15;
            }
            2 => {
                out.push((left << 4 | v >> 2) as u8);
                left = v & 3;
            }
            _ => {
                out.push((left << 6 | v) as u8);
                left = 0;
            }
        }
        quad = (quad + 1) % 4;
    }
    if quad == 0 { Ok(out) } else { Err(INVALID) }
}

//! Python's `re` for the patterns this crate runs: a backtracking matcher over code points that
//! tries alternatives in the order CPython's `sre` does, with `str` meanings for `\s`, `\w`, `\d`
//! and `sre`'s case folding. A pattern using anything else fails to compile.

use super::{decimal, is_space, is_word};

pub const IGNORECASE: u8 = 1;
pub const MULTILINE: u8 = 2;

#[derive(Debug, Clone, Default)]
struct Class {
    negated: bool,
    ascii: [u64; 2],
    ranges: Vec<(char, char)>,
    space: bool,
    not_space: bool,
    not_word: bool,
    digit: bool,
}

impl Class {
    fn add(&mut self, a: char, b: char) {
        for cp in a as u32..=(b as u32).min(127) {
            self.ascii[(cp / 64) as usize] |= 1 << (cp % 64);
        }
        if b as u32 > 127 {
            self.ranges.push((a.max('\u{80}'), b));
        }
    }

    fn has_ascii(&self, c: char) -> bool {
        self.ascii[c as usize / 64] >> (c as usize % 64) & 1 == 1
    }

    fn contains(&self, c: char) -> bool {
        let listed = if c.is_ascii() {
            self.has_ascii(c)
        } else {
            self.ranges.iter().any(|&(a, b)| a <= c && c <= b)
        };
        let hit = listed
            || (self.space && is_space(c))
            || (self.not_space && !is_space(c))
            || (self.not_word && !is_word(c))
            || (self.digit && decimal(c).is_some());
        hit != self.negated
    }

    /// `sre` folds the text with the simple lowercase mapping and then tries the characters it
    /// treats as equal. For ASCII pattern text that adds exactly these.
    fn fold(&mut self) {
        for lower in 'a'..='z' {
            let upper = lower.to_ascii_uppercase();
            if self.has_ascii(lower) || self.has_ascii(upper) {
                self.add(lower, lower);
                self.add(upper, upper);
                match lower {
                    'i' => self.ranges.extend([('\u{130}', '\u{131}')]),
                    's' => self.ranges.push(('\u{17f}', '\u{17f}')),
                    'k' => self.ranges.push(('\u{212a}', '\u{212a}')),
                    _ => {}
                }
            }
        }
    }
}

#[derive(Debug, Clone)]
enum Node {
    Set(usize),
    Start,
    LineStart,
    End,
    LineEnd,
    Seq(Vec<Node>),
    Alt(Vec<Node>),
    Group(Option<usize>, Box<Node>),
    Repeat {
        node: Box<Node>,
        min: u32,
        max: u32,
        possessive: bool,
    },
    Look {
        node: Box<Node>,
        behind: Option<usize>,
        negative: bool,
    },
}

#[derive(Debug, Clone)]
enum Op {
    Set(usize),
    /// `min..=max` characters of a class, longest first.
    Run {
        set: usize,
        min: u32,
        max: u32,
        possessive: bool,
    },
    Start,
    LineStart,
    End,
    LineEnd,
    Split(usize, usize),
    Jump(usize),
    Save(usize),
    Look {
        behind: Option<usize>,
        negative: bool,
        next: usize,
    },
    Atomic {
        next: usize,
    },
    Match,
}

#[derive(Debug, Clone)]
pub struct Regex {
    ops: Vec<Op>,
    sets: Vec<Class>,
    first: Class,
    groups: usize,
    /// Can match the empty string.
    nullable: bool,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Match {
    pub start: usize,
    pub end: usize,
    /// Spans of the capturing groups, from group 1.
    pub groups: Vec<Option<(usize, usize)>>,
}

struct Compiler<'p> {
    p: std::iter::Peekable<std::str::Chars<'p>>,
    sets: Vec<Class>,
    ignorecase: bool,
    multiline: bool,
    groups: usize,
}

type Res<T> = Result<T, String>;

impl Compiler<'_> {
    fn set(&mut self, mut class: Class) -> Node {
        if self.ignorecase {
            class.fold();
        }
        self.sets.push(class);
        Node::Set(self.sets.len() - 1)
    }

    fn literal(&mut self, c: char) -> Node {
        let mut class = Class::default();
        class.add(c, c);
        self.set(class)
    }

    fn eat(&mut self, c: char) -> bool {
        self.p.next_if_eq(&c).is_some()
    }

    fn alternation(&mut self) -> Res<Node> {
        let mut branches = vec![self.sequence()?];
        while self.eat('|') {
            branches.push(self.sequence()?);
        }
        Ok(if branches.len() == 1 {
            branches.remove(0)
        } else {
            Node::Alt(branches)
        })
    }

    fn sequence(&mut self) -> Res<Node> {
        let mut items = Vec::new();
        while let Some(&c) = self.p.peek() {
            if c == '|' || c == ')' {
                break;
            }
            self.p.next();
            let atom = self.atom(c)?;
            items.push(self.quantified(atom)?);
        }
        Ok(Node::Seq(items))
    }

    fn quantified(&mut self, atom: Node) -> Res<Node> {
        let (min, max) = match self.p.peek() {
            Some('*') => (0, u32::MAX),
            Some('+') => (1, u32::MAX),
            Some('?') => (0, 1),
            Some('{') => {
                self.p.next();
                let mut body = String::new();
                loop {
                    match self.p.next() {
                        Some('}') => break,
                        Some(c) => body.push(c),
                        None => return Err("unterminated {".into()),
                    }
                }
                let (lo, hi) = body.split_once(',').unwrap_or((&body, &body));
                let num = |s: &str| s.parse::<u32>().map_err(|_| format!("bad bound {s:?}"));
                let min = if lo.is_empty() { 0 } else { num(lo)? };
                let max = if hi.is_empty() { u32::MAX } else { num(hi)? };
                return self.repeat(atom, min, max);
            }
            _ => return Ok(atom),
        };
        self.p.next();
        self.repeat(atom, min, max)
    }

    fn repeat(&mut self, atom: Node, min: u32, max: u32) -> Res<Node> {
        if self.p.peek() == Some(&'?') {
            return Err("lazy quantifier".into());
        }
        let possessive = self.eat('+');
        if matches!(self.p.peek(), Some('*' | '{')) {
            return Err("multiple repeat".into());
        }
        if !matches!(atom, Node::Set(_)) && nullable(&atom) {
            return Err("repeat of an empty match".into());
        }
        Ok(Node::Repeat {
            node: Box::new(atom),
            min,
            max,
            possessive,
        })
    }

    fn atom(&mut self, c: char) -> Res<Node> {
        Ok(match c {
            '.' => {
                let mut class = Class {
                    negated: true,
                    ..Class::default()
                };
                class.add('\n', '\n');
                self.sets.push(class);
                Node::Set(self.sets.len() - 1)
            }
            '^' if self.multiline => Node::LineStart,
            '^' => Node::Start,
            '$' if self.multiline => Node::LineEnd,
            '$' => Node::End,
            '[' => {
                let class = self.class()?;
                self.set(class)
            }
            '(' => return self.group(),
            '\\' => {
                let mut class = Class::default();
                self.escape(&mut class)?;
                self.set(class)
            }
            '*' | '+' | '?' | '{' => return Err("nothing to repeat".into()),
            _ => self.literal(c),
        })
    }

    fn escape(&mut self, class: &mut Class) -> Res<Option<char>> {
        let c = self.p.next().ok_or("trailing backslash")?;
        let literal = match c {
            's' => {
                class.space = true;
                return Ok(None);
            }
            'd' => {
                class.digit = true;
                return Ok(None);
            }
            'W' => {
                class.not_word = true;
                return Ok(None);
            }
            'n' => '\n',
            't' => '\t',
            'r' => '\r',
            'x' => {
                let hex: String = self.p.by_ref().take(2).collect();
                u32::from_str_radix(&hex, 16)
                    .ok()
                    .and_then(char::from_u32)
                    .ok_or("bad \\x")?
            }
            c if c.is_ascii_alphanumeric() => return Err(format!("escape \\{c}")),
            c => c,
        };
        class.add(literal, literal);
        Ok(Some(literal))
    }

    fn class(&mut self) -> Res<Class> {
        let mut class = Class {
            negated: self.eat('^'),
            ..Class::default()
        };
        let mut first = true;
        loop {
            let c = self.p.next().ok_or("unterminated class")?;
            let low = match c {
                ']' if !first => return Ok(class),
                '\\' => self.escape(&mut class)?,
                c => {
                    class.add(c, c);
                    Some(c)
                }
            };
            first = false;
            let mut ahead = self.p.clone();
            if ahead.next() == Some('-') && ahead.next().is_some_and(|c| c != ']') {
                self.p.next();
                let low = low.ok_or("bad range")?;
                let high = match self.p.next().ok_or("unterminated class")? {
                    '\\' => self.escape(&mut class)?.ok_or("bad range")?,
                    c => c,
                };
                if high < low {
                    return Err("bad range".into());
                }
                class.add(low, high);
            }
        }
    }

    fn group(&mut self) -> Res<Node> {
        let mut look = None;
        let mut index = None;
        if self.eat('?') {
            match self.p.next() {
                Some(':') => {}
                Some('=') => look = Some((false, false)),
                Some('!') => look = Some((false, true)),
                Some('P') => {
                    // A named group is read by its number.
                    if self.p.next() != Some('<') || !self.p.any(|c| c == '>') {
                        return Err("named group".into());
                    }
                    self.groups += 1;
                    index = Some(self.groups);
                }
                Some('<') => match self.p.next() {
                    Some('=') => look = Some((true, false)),
                    Some('!') => look = Some((true, true)),
                    _ => return Err("named group".into()),
                },
                _ => return Err("group extension".into()),
            }
        } else {
            self.groups += 1;
            index = Some(self.groups);
        }
        let node = Box::new(self.alternation()?);
        if !self.eat(')') {
            return Err("missing )".into());
        }
        Ok(match look {
            None => Node::Group(index, node),
            Some((false, negative)) => Node::Look {
                node,
                behind: None,
                negative,
            },
            Some((true, negative)) => {
                let behind = Some(width(&node).ok_or("variable lookbehind")?);
                Node::Look {
                    node,
                    behind,
                    negative,
                }
            }
        })
    }
}

fn nullable(n: &Node) -> bool {
    match n {
        Node::Set(_) => false,
        Node::Start | Node::LineStart | Node::End | Node::LineEnd | Node::Look { .. } => true,
        Node::Seq(v) => v.iter().all(nullable),
        Node::Alt(v) => v.iter().any(nullable),
        Node::Group(_, n) => nullable(n),
        Node::Repeat { node, min, .. } => *min == 0 || nullable(node),
    }
}

fn width(n: &Node) -> Option<usize> {
    match n {
        Node::Set(_) => Some(1),
        Node::Start | Node::LineStart | Node::End | Node::LineEnd | Node::Look { .. } => Some(0),
        Node::Seq(v) => v.iter().map(width).sum(),
        Node::Alt(v) => {
            let first = width(v.first()?)?;
            v.iter().all(|n| width(n) == Some(first)).then_some(first)
        }
        Node::Group(_, n) => width(n),
        Node::Repeat { node, min, max, .. } => {
            (min == max).then_some(())?;
            Some(width(node)? * *min as usize)
        }
    }
}

fn emit(n: &Node, ops: &mut Vec<Op>) {
    match n {
        Node::Set(s) => ops.push(Op::Set(*s)),
        Node::Start => ops.push(Op::Start),
        Node::LineStart => ops.push(Op::LineStart),
        Node::End => ops.push(Op::End),
        Node::LineEnd => ops.push(Op::LineEnd),
        Node::Seq(v) => v.iter().for_each(|n| emit(n, ops)),
        Node::Alt(v) => {
            let mut jumps = Vec::new();
            for (i, n) in v.iter().enumerate() {
                if i + 1 == v.len() {
                    emit(n, ops);
                    break;
                }
                let split = ops.len();
                ops.push(Op::Match);
                emit(n, ops);
                jumps.push(ops.len());
                ops.push(Op::Match);
                ops[split] = Op::Split(split + 1, ops.len());
            }
            let end = ops.len();
            for j in jumps {
                ops[j] = Op::Jump(end);
            }
        }
        Node::Group(None, n) => emit(n, ops),
        Node::Group(Some(i), n) => {
            ops.push(Op::Save(2 * (i - 1)));
            emit(n, ops);
            ops.push(Op::Save(2 * (i - 1) + 1));
        }
        Node::Repeat {
            node,
            min,
            max,
            possessive,
        } => {
            if let Node::Set(set) = **node {
                ops.push(Op::Run {
                    set,
                    min: *min,
                    max: *max,
                    possessive: *possessive,
                });
                return;
            }
            let atomic = ops.len();
            if *possessive {
                ops.push(Op::Match);
            }
            for _ in 0..*min {
                emit(node, ops);
            }
            if *max == u32::MAX {
                let split = ops.len();
                ops.push(Op::Match);
                emit(node, ops);
                ops.push(Op::Jump(split));
                ops[split] = Op::Split(split + 1, ops.len());
            } else {
                let mut splits = Vec::new();
                for _ in *min..*max {
                    splits.push(ops.len());
                    ops.push(Op::Match);
                    emit(node, ops);
                }
                let end = ops.len();
                for s in splits {
                    ops[s] = Op::Split(s + 1, end);
                }
            }
            if *possessive {
                ops.push(Op::Match);
                ops[atomic] = Op::Atomic { next: ops.len() };
            }
        }
        Node::Look {
            node,
            behind,
            negative,
        } => {
            let at = ops.len();
            ops.push(Op::Match);
            emit(node, ops);
            ops.push(Op::Match);
            ops[at] = Op::Look {
                behind: *behind,
                negative: *negative,
                next: ops.len(),
            };
        }
    }
}

/// What a match can start with, or everything if `n` can match nothing.
fn first_set(n: &Node, sets: &[Class], into: &mut Class) -> bool {
    match n {
        Node::Set(s) => {
            let c = &sets[*s];
            for cp in 0..128u8 {
                if c.contains(cp as char) {
                    into.add(cp as char, cp as char);
                }
            }
            if c.negated || c.space || c.not_space || c.not_word || c.digit {
                into.add('\u{80}', char::MAX);
            } else {
                into.ranges.extend(&c.ranges);
            }
            true
        }
        Node::Start | Node::LineStart | Node::End | Node::LineEnd | Node::Look { .. } => false,
        Node::Seq(v) => v.iter().any(|n| first_set(n, sets, into)),
        Node::Alt(v) => {
            // Every branch adds its characters, so this must not stop early.
            let branches: Vec<bool> = v.iter().map(|n| first_set(n, sets, into)).collect();
            branches.into_iter().all(|b| b)
        }
        Node::Group(_, n) => first_set(n, sets, into),
        Node::Repeat { node, min, .. } => first_set(node, sets, into) && *min > 0,
    }
}

struct Frame {
    pc: usize,
    pos: usize,
    /// For a class run: the shortest end still to try.
    floor: usize,
    saves: usize,
}

struct Machine<'r, 't> {
    re: &'r Regex,
    text: &'t [char],
    slots: Vec<usize>,
    /// `(slot, previous value)`, undone on backtracking.
    trail: Vec<(usize, usize)>,
    stack: Vec<Frame>,
}

const UNSET: usize = usize::MAX;

impl Machine<'_, '_> {
    fn undo(&mut self, to: usize) {
        while self.trail.len() > to {
            if let Some((slot, old)) = self.trail.pop() {
                self.slots[slot] = old;
            }
        }
    }

    fn run(&mut self, mut pc: usize, mut pos: usize) -> Option<usize> {
        let base = self.stack.len();
        let re = self.re;
        loop {
            let next = match &re.ops[pc] {
                Op::Match => {
                    self.stack.truncate(base);
                    return Some(pos);
                }
                Op::Set(s) => match self.text.get(pos) {
                    Some(&c) if re.sets[*s].contains(c) => Some((pc + 1, pos + 1)),
                    _ => None,
                },
                Op::Run {
                    set,
                    min,
                    max,
                    possessive,
                } => {
                    let class = &re.sets[*set];
                    let limit = self.text.len().min(pos.saturating_add(*max as usize));
                    let mut end = pos;
                    while end < limit && class.contains(self.text[end]) {
                        end += 1;
                    }
                    let floor = pos + *min as usize;
                    if end < floor {
                        None
                    } else {
                        if end > floor && !possessive {
                            let saves = self.trail.len();
                            self.stack.push(Frame {
                                pc: pc + 1,
                                pos: end - 1,
                                floor,
                                saves,
                            });
                        }
                        Some((pc + 1, end))
                    }
                }
                Op::Start => (pos == 0).then_some((pc + 1, pos)),
                Op::LineStart => (pos == 0 || self.text[pos - 1] == '\n').then_some((pc + 1, pos)),
                Op::End => {
                    let left = self.text.len() - pos;
                    (left == 0 || (left == 1 && self.text[pos] == '\n')).then_some((pc + 1, pos))
                }
                Op::LineEnd => {
                    (self.text.get(pos).is_none_or(|&c| c == '\n')).then_some((pc + 1, pos))
                }
                Op::Split(a, b) => {
                    let saves = self.trail.len();
                    self.stack.push(Frame {
                        pc: *b,
                        pos,
                        floor: pos,
                        saves,
                    });
                    Some((*a, pos))
                }
                Op::Jump(a) => Some((*a, pos)),
                Op::Save(slot) => {
                    self.trail.push((*slot, self.slots[*slot]));
                    self.slots[*slot] = pos;
                    Some((pc + 1, pos))
                }
                Op::Look {
                    behind,
                    negative,
                    next,
                } => {
                    let from = match behind {
                        Some(w) => pos.checked_sub(*w),
                        None => Some(pos),
                    };
                    let hit = from.is_some_and(|from| self.run(pc + 1, from).is_some());
                    (hit != *negative).then_some((*next, pos))
                }
                Op::Atomic { next } => self.run(pc + 1, pos).map(|end| (*next, end)),
            };
            match next {
                Some((p, q)) => (pc, pos) = (p, q),
                None => {
                    if self.stack.len() == base {
                        return None;
                    }
                    let frame = self.stack.last_mut()?;
                    (pc, pos) = (frame.pc, frame.pos);
                    let saves = frame.saves;
                    if frame.pos > frame.floor {
                        frame.pos -= 1;
                    } else {
                        self.stack.pop();
                    }
                    self.undo(saves);
                }
            }
        }
    }
}

impl Regex {
    /// `flags` adds to a leading `(?i)`.
    pub fn new(pattern: &str, flags: u8) -> Res<Regex> {
        let (body, inline) = match pattern.strip_prefix("(?i)") {
            Some(rest) => (rest, IGNORECASE),
            None => (pattern, 0),
        };
        let flags = flags | inline;
        let mut c = Compiler {
            p: body.chars().peekable(),
            sets: Vec::new(),
            ignorecase: flags & IGNORECASE != 0,
            multiline: flags & MULTILINE != 0,
            groups: 0,
        };
        let node = c.alternation()?;
        if c.p.next().is_some() {
            return Err("unbalanced )".into());
        }
        let mut first = Class::default();
        if !first_set(&node, &c.sets, &mut first) {
            first.add('\0', char::MAX);
        }
        let mut ops = Vec::new();
        emit(&node, &mut ops);
        ops.push(Op::Match);
        Ok(Regex {
            ops,
            sets: c.sets,
            first,
            groups: c.groups,
            nullable: nullable(&node),
        })
    }

    /// The first match starting at or after `from`.
    pub fn search(&self, text: &[char], from: usize) -> Option<Match> {
        let mut m = Machine {
            re: self,
            text,
            slots: vec![UNSET; self.groups * 2],
            trail: Vec::new(),
            stack: Vec::new(),
        };
        let anchored = matches!(self.ops[0], Op::Start);
        let last = if anchored { 0 } else { text.len() };
        for start in from..=last {
            let possible = text.get(start).is_some_and(|c| self.first.contains(*c));
            if !possible && !self.nullable {
                continue;
            }
            if let Some(end) = m.run(0, start) {
                let groups = m
                    .slots
                    .chunks(2)
                    .map(|s| (s[1] != UNSET).then_some((s[0], s[1])))
                    .collect();
                return Some(Match { start, end, groups });
            }
            m.undo(0);
        }
        None
    }

    pub fn find_iter<'a>(&'a self, text: &'a [char]) -> impl Iterator<Item = Match> + 'a {
        let mut from = 0;
        std::iter::from_fn(move || {
            let m = self.search(text, from)?;
            // Patterns searched repeatedly here never match the empty string.
            from = m.end.max(m.start + 1);
            Some(m)
        })
    }
}

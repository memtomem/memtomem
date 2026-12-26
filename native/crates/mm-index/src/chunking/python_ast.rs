//! What `bounded._python_structure` takes from `ast.parse`: symbols and statement starts.

use super::bounded::{Structure, Symbol};
use super::{ChunkError, Chunked};
use crate::text::{char_prefix, source_lines};
use ruff_python_ast as ast;
use ruff_python_parser as parser;
use ruff_text_size::Ranged;

/// The language version `ast.parse` stands for: the one the Python package is measured on.
const VERSION: ast::PythonVersion = ast::PythonVersion::PY313;

/// `Ok(None)` where Python raises `SyntaxError`. `line_starts` are character offsets of the lines
/// plus the end of the text.
pub fn structure(text: &str, line_starts: &[usize]) -> Chunked<Option<Structure>> {
    if text.contains('\0') {
        return Ok(None);
    }
    let options = parser::ParseOptions::from(parser::Mode::Module).with_target_version(VERSION);
    let parsed = parser::parse_unchecked(text, options);
    let valid = parsed.has_no_syntax_errors();
    let tree = super::code::parse(mm_grammars::PYTHON.language(), text);
    let plausible = tree.is_some_and(|t| !t.root_node().has_error() && !is_python2(t.root_node()));
    if !valid {
        // Two independent parsers must agree before the file is treated as broken.
        return if plausible {
            Err(ChunkError::Unsupported(
                "Python source whose syntax is in doubt".into(),
            ))
        } else {
            Ok(None)
        };
    }
    let Some(module) = parsed.try_into_module() else {
        return Ok(None);
    };
    let lines = source_lines(text);
    let mut breaks = vec![0];
    breaks.extend(text.match_indices('\n').map(|m| m.0 + 1));
    let mut walk = Walk {
        text,
        lines,
        breaks,
        starts: line_starts,
        out: Structure::default(),
    };
    let mut level: Vec<&ast::Stmt> = module.suite().iter().collect();
    while !level.is_empty() {
        let mut next = Vec::new();
        for stmt in level {
            walk.visit(stmt, &mut next)?;
        }
        level = next;
    }
    Ok(Some(walk.out))
}

/// The tree-sitter grammar also reads Python 2's `print` and `exec` statements.
fn is_python2(root: tree_sitter::Node) -> bool {
    let mut stack = vec![root];
    while let Some(node) = stack.pop() {
        if matches!(node.kind(), "print_statement" | "exec_statement") {
            return true;
        }
        stack.extend(super::code::named_children(node));
    }
    false
}

struct Walk<'s> {
    text: &'s str,
    lines: Vec<&'s str>,
    /// Byte offsets of line starts.
    breaks: Vec<usize>,
    starts: &'s [usize],
    out: Structure,
}

impl Walk<'_> {
    /// 1-based line of a byte offset.
    fn line(&self, at: usize) -> usize {
        self.breaks.partition_point(|b| *b <= at)
    }

    fn offset(&self, line: usize) -> usize {
        self.starts
            .get(line)
            .copied()
            .unwrap_or(self.starts.last().copied().unwrap_or(0))
    }

    /// `node.lineno`: decorators are not part of the statement for CPython.
    fn lineno(&self, stmt: &ast::Stmt) -> usize {
        let mut at = stmt.range().start().to_usize();
        let decorators = match stmt {
            ast::Stmt::FunctionDef(f) => &f.decorator_list,
            ast::Stmt::ClassDef(c) => &c.decorator_list,
            _ => return self.line(at),
        };
        if let Some(last) = decorators.last() {
            // The keyword follows the last decorator, past line ends and comments.
            at = last.range().end().to_usize();
            loop {
                let rest = &self.text[at..];
                let skipped =
                    rest.trim_start_matches(|c: char| c.is_ascii_whitespace() || c == '\u{c}');
                at += rest.len() - skipped.len();
                if !skipped.starts_with('#') {
                    break;
                }
                at += skipped.find('\n').unwrap_or(skipped.len());
            }
        }
        self.line(at)
    }

    fn visit<'a>(&mut self, stmt: &'a ast::Stmt, next: &mut Vec<&'a ast::Stmt>) -> Chunked<()> {
        use ast::Stmt as S;
        let lineno = self.lineno(stmt);
        self.out.statements.push(self.offset(lineno - 1));
        match stmt {
            S::FunctionDef(f) => {
                self.symbol(stmt, lineno, &f.name, &f.decorator_list, &f.body, false)?;
                next.extend(&f.body);
            }
            S::ClassDef(c) => {
                self.symbol(stmt, lineno, &c.name, &c.decorator_list, &c.body, true)?;
                next.extend(&c.body);
            }
            S::For(s) => {
                next.extend(&s.body);
                next.extend(&s.orelse);
            }
            S::While(s) => {
                next.extend(&s.body);
                next.extend(&s.orelse);
            }
            S::If(s) => {
                next.extend(&s.body);
                for clause in &s.elif_else_clauses {
                    // CPython nests each `elif` as an `If` statement of its own.
                    if clause.test.is_some() {
                        let line = self.line(clause.range().start().to_usize());
                        self.out.statements.push(self.offset(line - 1));
                    }
                    next.extend(&clause.body);
                }
            }
            S::With(s) => next.extend(&s.body),
            S::Try(s) => {
                next.extend(&s.body);
                for h in &s.handlers {
                    let ast::ExceptHandler::ExceptHandler(h) = h;
                    next.extend(&h.body);
                }
                next.extend(&s.orelse);
                next.extend(&s.finalbody);
            }
            S::Match(s) => next.extend(s.cases.iter().flat_map(|c| &c.body)),
            _ => {}
        }
        Ok(())
    }

    fn symbol(
        &mut self,
        stmt: &ast::Stmt,
        lineno: usize,
        name: &str,
        decorators: &[ast::Decorator],
        body: &[ast::Stmt],
        class: bool,
    ) -> Chunked<()> {
        let first = decorators
            .iter()
            .map(|d| self.line(d.expression.range().start().to_usize()))
            .chain([lineno])
            .min()
            .unwrap_or(lineno);
        let last = self.line(stmt.range().end().to_usize().saturating_sub(1));
        let Some(first_stmt) = body.first() else {
            return Ok(());
        };
        let body_line = self.lineno(first_stmt);
        let to = lineno.max(body_line - 1).min(self.lines.len());
        let mut signature = self.lines[lineno - 1..to].join("\n");
        if body_line == lineno {
            signature.truncate(header_end(&signature));
        }
        let doc = match first_stmt {
            ast::Stmt::Expr(e) => match &*e.value {
                ast::Expr::StringLiteral(s) => {
                    let source =
                        &self.text[s.range().start().to_usize()..s.range().end().to_usize()];
                    if has_unported_escape(source) {
                        return Err(ChunkError::Unsupported(
                            "a docstring with a surrogate or \\N escape".into(),
                        ));
                    }
                    s.value.to_str().to_string()
                }
                _ => String::new(),
            },
            _ => String::new(),
        };
        self.out.symbols.push(Symbol {
            start: self.offset(first - 1),
            end: self.offset(last),
            name: name.to_string(),
            signature: char_prefix(&signature, 4000).to_string(),
            doc: char_prefix(&doc, 4000).to_string(),
            class,
        });
        Ok(())
    }
}

/// A `\u` or `\U` escape in the surrogate range, which `str` can hold and `String` cannot, or a
/// `\N{...}` name, whose table depends on the interpreter's Unicode version.
fn has_unported_escape(source: &str) -> bool {
    let mut chars = source.chars();
    while let Some(c) = chars.next() {
        if c != '\\' {
            continue;
        }
        let digits = match chars.next() {
            Some('N') => return true,
            Some('u') => 4,
            Some('U') => 8,
            _ => continue,
        };
        let code: String = chars.clone().take(digits).collect();
        if u32::from_str_radix(&code, 16).is_ok_and(|n| (0xd800..0xe000).contains(&n)) {
            return true;
        }
    }
    false
}

/// The end of the first `:` outside brackets and strings, or the whole line.
fn header_end(line: &str) -> usize {
    let b = line.as_bytes();
    let mut depth = 0i32;
    let mut i = 0;
    while i < b.len() {
        match b[i] {
            b'(' | b'[' | b'{' => depth += 1,
            b')' | b']' | b'}' => depth -= 1,
            b':' if depth == 0 => return i + 1,
            b'#' => return line.len(),
            q @ (b'"' | b'\'') => {
                i += 1;
                while i < b.len() && b[i] != q {
                    i += if b[i] == b'\\' { 2 } else { 1 };
                }
            }
            _ => {}
        }
        i += 1;
    }
    line.len()
}

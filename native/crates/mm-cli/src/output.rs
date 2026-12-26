//! `click.echo`: what reaches a terminal, and what is left out for a pipe.

use std::borrow::Cow;
use std::io::{IsTerminal, Write};

/// Text without the escape sequences Click removes, `\x1b\[[0-?]*[ -/]*[@-~]`.
pub fn strip_ansi(text: &str) -> Cow<'_, str> {
    if !text.contains("\x1b[") {
        return Cow::Borrowed(text);
    }
    let mut out = String::with_capacity(text.len());
    let mut rest = text;
    while let Some(at) = rest.find("\x1b[") {
        out.push_str(&rest[..at]);
        let after = &rest[at + 2..];
        let sequence = after
            .trim_start_matches(|c| ('0'..='?').contains(&c))
            .trim_start_matches(|c| (' '..='/').contains(&c));
        match sequence.chars().next() {
            Some(last) if ('@'..='~').contains(&last) => rest = &sequence[1..],
            _ => {
                out.push_str("\x1b[");
                rest = after;
            }
        }
    }
    out.push_str(rest);
    Cow::Owned(out)
}

/// `click.style(text, fg="yellow")`.
pub fn yellow(text: &str) -> String {
    format!("\x1b[33m{text}\x1b[0m")
}

fn prepared(text: &str, terminal: bool) -> Cow<'_, str> {
    let text = if terminal {
        Cow::Borrowed(text)
    } else {
        strip_ansi(text)
    };
    // Python's text streams write the platform's line ends.
    if cfg!(windows) {
        Cow::Owned(text.replace('\n', "\r\n"))
    } else {
        text
    }
}

/// What another program reads of this text through a pipe, before the line ends of its platform.
pub fn piped(text: &str) -> Cow<'_, str> {
    strip_ansi(text)
}

/// `print(text, end="")`: escape sequences are kept.
pub fn stdout_raw(text: &str) -> std::io::Result<()> {
    let mut out = std::io::stdout().lock();
    out.write_all(prepared(text, true).as_bytes())?;
    out.flush()
}

/// Writes to stdout. An error is a reader that went away.
pub fn stdout(text: &str) -> std::io::Result<()> {
    let mut out = std::io::stdout().lock();
    let terminal = out.is_terminal();
    out.write_all(prepared(text, terminal).as_bytes())?;
    out.flush()
}

/// Writes to stderr. Nobody is left to tell when that fails.
pub fn stderr(text: &str) {
    let mut out = std::io::stderr().lock();
    let terminal = out.is_terminal();
    let _ = out.write_all(prepared(text, terminal).as_bytes());
}

/// `shutil.get_terminal_size().columns`.
pub fn columns() -> usize {
    let given = std::env::var("COLUMNS").ok();
    given
        .and_then(|text| mm_core::py::int_from_str(&text).ok())
        .and_then(|columns| usize::try_from(columns).ok())
        .filter(|&columns| columns > 0)
        .or_else(terminal_columns)
        .unwrap_or(80)
}

#[cfg(unix)]
fn terminal_columns() -> Option<usize> {
    let mut size = libc::winsize {
        ws_row: 0,
        ws_col: 0,
        ws_xpixel: 0,
        ws_ypixel: 0,
    };
    // SAFETY: `size` is the `winsize` this request fills, and it outlives the call.
    let answer = unsafe { libc::ioctl(libc::STDOUT_FILENO, libc::TIOCGWINSZ, &raw mut size) };
    (answer == 0 && size.ws_col > 0).then_some(usize::from(size.ws_col))
}

#[cfg(windows)]
fn terminal_columns() -> Option<usize> {
    None
}

#[cfg(test)]
mod tests {
    use super::strip_ansi;

    #[test]
    fn only_whole_sequences_are_removed() {
        assert_eq!(strip_ansi("a\x1b[1;31mb\x1b[0mc"), "abc");
        assert_eq!(strip_ansi("\x1b[\u{1b}[0mx\x1b["), "\x1b[x\x1b[");
        assert_eq!(strip_ansi("\x1b[3 qx\x1b]0;t\x07"), "x\x1b]0;t\x07");
        assert_eq!(strip_ansi("\x1b[12é"), "\x1b[12é");
    }
}

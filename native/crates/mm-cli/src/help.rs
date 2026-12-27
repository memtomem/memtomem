//! The help page of every command, laid out as Click lays it out (`click/formatting.py`), from
//! the texts `tools/cli_surface.py` takes from the Python program.

use mm_core::py;
use mm_index::cli::args::close_matches;
use serde::Deserialize;
use std::borrow::Cow;
use std::sync::OnceLock;

#[derive(Deserialize)]
struct Command {
    /// The words after the program's name.
    path: String,
    usage: Vec<String>,
    help: String,
    summary: Option<String>,
    hidden: bool,
    options: Vec<(String, String)>,
    epilog: String,
    /// The names of a group's commands, in the order they are listed.
    commands: Option<Vec<String>>,
}

fn surface() -> &'static [Command] {
    static SURFACE: OnceLock<Vec<Command>> = OnceLock::new();
    SURFACE.get_or_init(|| {
        serde_json::from_str(include_str!("surface.json")).expect("surface.json is generated")
    })
}

fn find(path: &str) -> Option<&'static Command> {
    surface().iter().find(|command| command.path == path)
}

/// What a command line asks of Click before any command runs.
pub enum Asked {
    /// This page on stdout, exit 0.
    Page(String),
    /// A group without a command: its page on stderr, exit 2.
    Nothing(String),
    /// A word that names no command: this text on stderr, exit 2.
    Unknown(String),
}

/// Follows the commands named in `args`. `None` leaves the line to the command it names.
pub fn asked(prog: &str, args: &[String], columns: usize) -> Option<Asked> {
    let mut command = find("")?;
    for (at, arg) in args.iter().enumerate() {
        // Their parsers know whether the words after `--help` can be read at all.
        if matches!(
            &*command.path,
            "search"
                | "recall"
                | "status"
                | "config show"
                | "doctor"
                | "config set"
                | "config unset"
        ) {
            return None;
        }
        // `mm web` has options of its own and runs without a command.
        if command.commands.is_some() && command.path != "web" && arg.starts_with('-') {
            return match group_options(prog, command, &args[at..])? {
                Ok(()) => Some(Asked::Page(page(prog, command, columns))),
                Err(text) => Some(Asked::Unknown(text)),
            };
        }
        if matches!(arg.as_str(), "-h" | "--help") {
            // The command's own options are all read, and refused, before its help is shown.
            if at + 1 < args.len() {
                return None;
            }
            return Some(Asked::Page(page(prog, command, columns)));
        }
        let names = command.commands.as_ref()?;
        if arg.starts_with('-') {
            return None;
        }
        if !names.contains(arg) {
            return Some(Asked::Unknown(unknown(prog, command, arg)));
        }
        command = find(&join(&command.path, arg))?;
    }
    // `mm web` alone starts the Web UI.
    let group = command.commands.is_some() && command.path != "web";
    group.then(|| Asked::Nothing(page(prog, command, columns)))
}

/// The options of a group, which end at the first other word: `Ok` for its help, or a usage error.
/// Click reads all of them before it acts on one.
fn group_options(prog: &str, group: &Command, args: &[String]) -> Option<Result<(), String>> {
    let version = group.path.is_empty();
    // Of `--version` and `--help` the first one is acted on.
    let mut first = None;
    for arg in args {
        if arg == "--" || arg == "-" || !arg.starts_with('-') {
            break;
        }
        let name = arg.split_once('=').map_or(arg.as_str(), |(name, _)| name);
        if name == "--help" || (version && name == "--version") {
            if name.len() < arg.len() {
                let name = py::repr_str(name);
                return Some(Err(format!(
                    "Error: Option {name} does not take a value.\n"
                )));
            }
            first = first.or(Some(name == "--help"));
        } else if arg.starts_with("--") {
            let known = ["--version", "--help"].into_iter();
            let near = close_matches(name, known.skip(usize::from(!version)));
            let hint = match near.as_slice() {
                [] => String::new(),
                [one] => format!(" Did you mean '{one}'?"),
                many => format!(" (Did you mean one of: '{}'?)", many.join("', '")),
            };
            return Some(Err(no_such(prog, group, "option", name, &hint)));
        } else if let Some(letter) = arg[1..].chars().find(|c| *c != 'h') {
            return Some(Err(no_such(
                prog,
                group,
                "option",
                &format!("-{letter}"),
                "",
            )));
        } else {
            first = Some(first.unwrap_or(true));
        }
    }
    (first == Some(true)).then_some(Ok(()))
}

/// The command, with its group, that a command line runs.
pub fn named(args: &[String]) -> Option<&'static str> {
    let (mut command, mut path) = (find("")?, None);
    for arg in args {
        let Some(next) = find(&join(&command.path, arg)) else {
            break;
        };
        command = next;
        path = Some(command.path.as_str());
    }
    path
}

/// The page of the command at `path`.
pub fn command_page(prog: &str, path: &str, columns: usize) -> String {
    find(path).map_or_else(String::new, |command| page(prog, command, columns))
}

fn join<'a>(a: &'a str, b: &'a str) -> Cow<'a, str> {
    if a.is_empty() {
        Cow::Borrowed(b)
    } else {
        Cow::Owned(format!("{a} {b}"))
    }
}

fn unknown(prog: &str, command: &Command, name: &str) -> String {
    let names = command.commands.iter().flatten().map(String::as_str);
    let near = close_matches(name, names);
    let hint = match near.as_slice() {
        [] => String::new(),
        [one] => format!(" Did you mean {}?", py::repr_str(one)),
        many => format!(
            " (Did you mean one of: {}?)",
            many.iter()
                .map(|n| py::repr_str(n))
                .collect::<Vec<_>>()
                .join(", ")
        ),
    };
    no_such(prog, command, "command", name, &hint)
}

fn no_such(prog: &str, command: &Command, what: &str, name: &str, hint: &str) -> String {
    let path = join(prog, &command.path);
    let path = path.trim_end();
    format!(
        "Usage: {path} {}\nTry '{path} --help' for help.\n\nError: No such {what} {}.{hint}\n",
        command.usage.join(" "),
        py::repr_str(name)
    )
}

const INDENT: &str = "  ";

/// `Command.get_help`.
fn page(prog: &str, command: &Command, columns: usize) -> String {
    let width = columns.min(80).saturating_sub(2).max(50);
    let path = join(prog, &command.path);
    let mut out = usage(path.trim_end(), &command.usage.join(" "), width);
    let text = |out: &mut String, text: &str| {
        if !text.is_empty() {
            *out += "\n";
            *out += &paragraphs(text, width, INDENT);
            *out += "\n";
        }
    };
    text(&mut out, &command.help);
    let mut section = |title: &str, rows: &[(&str, Cow<str>)]| {
        if !rows.is_empty() {
            out += &format!("\n{title}:\n");
            out += &table(rows, width);
        }
    };
    let options: Vec<(&str, Cow<str>)> = command
        .options
        .iter()
        .map(|(name, help)| (name.as_str(), Cow::Borrowed(help.as_str())))
        .collect();
    section("Options", &options);
    let commands: Vec<(&str, &Command)> = command
        .commands
        .iter()
        .flatten()
        .filter_map(|name| Some((name.as_str(), find(&join(&command.path, name))?)))
        .filter(|(_, command)| !command.hidden)
        .collect();
    let longest = commands.iter().map(|(name, _)| len(name)).max();
    let limit = width.saturating_sub(6 + longest.unwrap_or(0));
    let rows: Vec<(&str, Cow<str>)> = commands
        .iter()
        .map(|(name, command)| {
            let short = match &command.summary {
                Some(summary) => summary.clone(),
                None => summary(&command.help, limit),
            };
            (*name, Cow::Owned(py::strip(&short).to_owned()))
        })
        .collect();
    section("Commands", &rows);
    text(&mut out, &command.epilog);
    out
}

fn len(text: &str) -> usize {
    text.chars().count()
}

/// `HelpFormatter.write_usage`.
fn usage(path: &str, args: &str, width: usize) -> String {
    let lead = format!("Usage: {path} ");
    if width >= len(&lead) + 20 {
        let indent = " ".repeat(len(&lead));
        fill(args, width, &lead, &indent) + "\n"
    } else {
        let indent = " ".repeat("Usage: ".len() + 4);
        format!("{lead}\n{}\n", fill(args, width, &indent, &indent))
    }
}

/// `HelpFormatter.write_dl`, inside a section.
fn table(rows: &[(&str, Cow<str>)], width: usize) -> String {
    const MAX_FIRST: usize = 30;
    let widest = rows.iter().map(|(name, _)| len(name)).max().unwrap_or(0);
    let first = widest.min(MAX_FIRST) + 2;
    let hanging = " ".repeat(first + INDENT.len());
    let mut out = String::new();
    for (name, text) in rows {
        out += INDENT;
        out += name;
        if text.is_empty() {
            out += "\n";
            continue;
        }
        if len(name) <= first - 2 {
            out += &" ".repeat(first - len(name));
        } else {
            out += "\n";
            out += &hanging;
        }
        let wrapped = paragraphs(text, width.saturating_sub(first + 2).max(10), "");
        for (i, line) in wrapped.lines().enumerate() {
            if i > 0 {
                out += &hanging;
            }
            out += line;
            out += "\n";
        }
    }
    out
}

/// `_make_default_short_help`.
fn summary(help: &str, limit: usize) -> String {
    let first = help.split("\n\n").next().unwrap_or_default();
    let mut words: Vec<&str> = py::split(first).collect();
    if words.first().is_some_and(|word| *word == "\u{8}") {
        words.remove(0);
    }
    let ends = |i: usize| {
        let next = words.get(i + 1).and_then(|word| word.chars().next());
        words[i].ends_with('.') && !next.is_some_and(char::is_lowercase)
    };
    if let Some(end) = (0..words.len()).find(|i| ends(*i)) {
        words.truncate(end + 1);
    }
    let text = words.join(" ");
    if len(&text) <= limit {
        return text;
    }
    // `textwrap.shorten`: the words that leave room for the dots.
    let mut kept = String::new();
    for word in words {
        let gap = usize::from(!kept.is_empty());
        if len(&kept) + gap + len(word) + 3 > limit {
            break;
        }
        kept += if gap == 1 { " " } else { "" };
        kept += word;
    }
    kept + "..."
}

/// `wrap_text(..., preserve_paragraphs=True)`.
fn paragraphs(text: &str, width: usize, indent: &str) -> String {
    let mut out: Vec<String> = Vec::new();
    let mut lines: Vec<&str> = Vec::new();
    let mut depth = None;
    let mut flush = |lines: &mut Vec<&str>, depth: usize| {
        if lines.is_empty() {
            return;
        }
        let indent = format!("{indent}{}", " ".repeat(depth));
        // A paragraph that opens with a backspace keeps its lines.
        if py::strip(lines[0]) == "\u{8}" {
            let kept: Vec<String> = lines[1..].iter().map(|l| format!("{indent}{l}")).collect();
            out.push(kept.join("\n"));
        } else {
            out.push(fill(&lines.join(" "), width, &indent, &indent));
        }
        lines.clear();
    };
    for line in text.lines() {
        if line.is_empty() {
            flush(&mut lines, depth.unwrap_or(0));
            depth = None;
            continue;
        }
        let bare = line.trim_start();
        match depth {
            Some(_) => lines.push(line),
            None => {
                depth = Some(len(line) - len(bare));
                lines.push(bare);
            }
        }
    }
    flush(&mut lines, depth.unwrap_or(0));
    out.join("\n\n")
}

/// `TextWrapper.fill`.
fn fill(text: &str, width: usize, first: &str, rest: &str) -> String {
    let mut chunks: Vec<String> = chunks(text);
    chunks.reverse();
    let is_space = |chunk: &String| py::strip(chunk).is_empty();
    let mut lines: Vec<String> = Vec::new();
    while !chunks.is_empty() {
        let indent = if lines.is_empty() { first } else { rest };
        let room = width.saturating_sub(len(indent));
        if !lines.is_empty() && chunks.last().is_some_and(is_space) {
            chunks.pop();
        }
        let mut line: Vec<String> = Vec::new();
        let mut used = 0;
        while let Some(chunk) = chunks.pop_if(|chunk| used + len(chunk) <= room) {
            used += len(&chunk);
            line.push(chunk);
        }
        if let Some(long) = chunks.last_mut().filter(|chunk| len(chunk) > room) {
            let cut = long
                .char_indices()
                .nth(room.saturating_sub(used).max(1))
                .map_or(long.len(), |(at, _)| at);
            line.push(long[..cut].to_owned());
            *long = long[cut..].to_owned();
        }
        line.pop_if(|chunk| is_space(chunk));
        if !line.is_empty() {
            lines.push(format!("{indent}{}", line.concat()));
        }
    }
    lines.join("\n")
}

/// `textwrap.TextWrapper.wordsep_re.split`: runs of space, words cut after their inner hyphens,
/// and dashes between words.
fn chunks(text: &str) -> Vec<String> {
    let text: Vec<char> = text.chars().collect();
    let at = |i: usize| text.get(i).copied();
    let is_space = |c: char| matches!(c, '\t'..='\r' | ' ');
    let is_word = |c: Option<char>| c.is_some_and(|c| c.is_alphanumeric() || c == '_');
    let is_letter = |c: Option<char>| c.is_some_and(|c| c.is_alphabetic());
    let punct = |c: Option<char>| is_word(c) || c.is_some_and(|c| "!\"'&.,?".contains(c));
    // A run of two or more dashes at `i` that a word follows: where it ends.
    let dash = |i: usize| {
        let end = (i..text.len())
            .find(|&j| text[j] != '-')
            .unwrap_or(text.len());
        (end >= i + 2 && is_word(at(end))).then_some(end)
    };
    let mut out = Vec::new();
    let mut start = 0;
    while start < text.len() {
        let end = if is_space(text[start]) {
            (start..text.len())
                .find(|&i| !is_space(text[i]))
                .unwrap_or(text.len())
        } else if let Some(end) = dash(start).filter(|_| start > 0 && punct(at(start - 1))) {
            end
        } else {
            let mut end = start + 1;
            loop {
                if end >= text.len() || is_space(text[end]) {
                    break end;
                }
                let hyphen = text[end] == '-' && end >= 2;
                let after_letters = hyphen
                    && is_letter(at(end - 1))
                    && (is_letter(at(end - 2))
                        || (end >= 3 && text[end - 2] == '-' && is_letter(at(end - 3))));
                let before_letters = is_letter(at(end + 1))
                    && (is_letter(at(end + 2))
                        || (at(end + 2) == Some('-') && is_letter(at(end + 3))));
                if after_letters && before_letters {
                    break end + 1;
                }
                if punct(at(end - 1)) && dash(end).is_some() {
                    break end;
                }
                end += 1;
            }
        };
        out.push(text[start..end].iter().collect());
        start = end;
    }
    out
}

#[cfg(test)]
mod tests {
    use super::{Asked, asked};

    #[test]
    fn a_group_alone_shows_its_page_unless_it_runs_something() {
        let ask = |word: &str| asked("mm", &[word.to_owned()], 80);
        assert!(matches!(ask("config"), Some(Asked::Nothing(_))));
        assert!(ask("web").is_none());
        assert!(matches!(ask("wbe"), Some(Asked::Unknown(_))));
    }
}

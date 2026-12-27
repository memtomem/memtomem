//! `mm hook <Event>`: the Claude Code hooks of the automation plugin, `bin/hook_dispatch.py`.
//!
//! A hook must never stop the agent it serves. Whatever happens the exit code is 0, a failure is
//! a line in `hook.log`, and work past its time limit is abandoned.

use std::ffi::OsString;
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, Instant};

use mm_core::isotime::{now_unix, utc_isoformat_seconds};
use mm_core::paths::{Env, expanduser, py_path};
use mm_core::py;
use mm_core::pyjson::{self, JsonError, Val};

use crate::search::{self, Failure};
use crate::{click, engine, handoff, index, output};

const MAX_QUERY_CHARS: usize = 500;
const MAX_CONTEXT_CHARS: usize = 10_000;
/// A prompt this long or shorter says too little to search for.
const SHORT_PROMPT_CHARS: usize = 20;
const SEARCH_TIME: Duration = Duration::from_secs(4);
const PREPARE_TIME: Duration = Duration::from_secs(3);
const INDEX_TIME: Duration = Duration::from_secs(8);
const FLUSH_TIME: Duration = Duration::from_secs(9);

const SUPPORTED_SUFFIXES: [&str; 27] = [
    ".c", ".cjs", ".cpp", ".cs", ".cts", ".go", ".h", ".hpp", ".java", ".js", ".json", ".jsx",
    ".kt", ".md", ".mjs", ".mts", ".py", ".pyi", ".rb", ".rs", ".sh", ".swift", ".toml", ".ts",
    ".tsx", ".yaml", ".yml",
];
const EXCLUDED_PARTS: [&str; 12] = [
    ".cache",
    ".git",
    ".next",
    ".nuxt",
    ".venv",
    "__pycache__",
    "build",
    "coverage",
    "dist",
    "node_modules",
    "target",
    "venv",
];

/// Set by the one that decides how the hook ends: the answer, or the time limit.
static ENDED: AtomicBool = AtomicBool::new(false);

fn data_dir() -> Option<PathBuf> {
    let path = match std::env::var_os("CLAUDE_PLUGIN_DATA").filter(|dir| !dir.is_empty()) {
        Some(dir) => expanduser(Path::new(&dir)).ok()?,
        None => expanduser(Path::new("~"))
            .ok()?
            .join(".claude")
            .join("memtomem-automation"),
    };
    std::fs::create_dir_all(&path).ok()?;
    Some(path)
}

fn log(message: &str) {
    let Some(directory) = data_dir() else {
        return;
    };
    let file = std::fs::File::options()
        .append(true)
        .create(true)
        .open(directory.join("hook.log"));
    if let Ok(mut file) = file {
        let line = format!("{} {message}\n", utc_isoformat_seconds(now_unix()));
        let _ = file.write_all(line.as_bytes());
    }
}

/// `\r\n` and `\r` as Python's text streams read them.
fn universal_newlines(text: &str) -> String {
    text.replace("\r\n", "\n").replace('\r', "\n")
}

/// Runs the hook and returns its exit code, which is always 0.
pub fn run(args: &[String]) -> i32 {
    std::panic::set_hook(Box::new(|info| {
        log(&format!("internal error: {info}"));
        std::process::exit(0);
    }));
    mm_embed::warn::set_sink(|_| {});
    let event = match args {
        [event] => event.as_str(),
        _ => "",
    };
    let mut bytes = Vec::new();
    if let Err(error) = std::io::stdin().lock().read_to_end(&mut bytes) {
        log(&format!("invalid input: {error}"));
        return 0;
    }
    let Ok(text) = String::from_utf8(bytes) else {
        log("invalid input: not UTF-8");
        return 0;
    };
    // `sys.stdin` keeps `\r\n` everywhere but on Windows.
    let text = if cfg!(windows) {
        universal_newlines(&text)
    } else {
        text
    };
    let (payload, replaced) = match pyjson::loads_replacing(&text) {
        Ok((Val::Dict(items), replaced)) => (items, replaced.is_some()),
        Ok(_) => {
            log("invalid input: top-level JSON must be an object");
            return 0;
        }
        Err(JsonError::Decode(why)) => {
            log(&format!("invalid input: {why}"));
            return 0;
        }
        Err(JsonError::Unsupported(why)) => {
            log(&format!("invalid input: {why}"));
            return 0;
        }
    };
    let field = |name: &str| pyjson::get(&payload, name);
    // Half a surrogate pair cannot be given to a program or stored, so Python stops there.
    let whole = |text: &&str| !(replaced && text.contains(pyjson::HALF_PAIR));
    if field("hook_event_name").and_then(Val::as_str) != Some(event) {
        return 0;
    }
    match event {
        "UserPromptSubmit" => {
            if let Some(prompt) = field("prompt").and_then(Val::as_str).filter(whole) {
                user_prompt(prompt);
            }
        }
        "PostToolUse" => {
            let edits = field("tool_name")
                .and_then(Val::as_str)
                .is_some_and(|tool| matches!(tool, "Write" | "Edit"));
            let path = field("tool_input")
                .and_then(Val::as_dict)
                .and_then(|input| pyjson::get(input, "file_path"))
                .and_then(Val::as_str);
            if let Some(path) = path.filter(|_| edits).filter(whole).and_then(indexed_path) {
                index_run(&["index", "--debounce-window", "5", &path], INDEX_TIME);
            }
        }
        "Stop" => index_run(&["index", "--flush"], FLUSH_TIME),
        // What Python checks here, a second program of the right version, is this one.
        "SessionStart" => {
            limit(PREPARE_TIME, "prepare");
            engine::prepare(&Env::process());
        }
        _ => {}
    }
    0
}

/// Ends the hook when `time` is over and the command has not ended it.
fn limit(time: Duration, command: &'static str) {
    std::thread::spawn(move || {
        std::thread::sleep(time);
        if ENDED.swap(true, Ordering::SeqCst) {
            // The answer won by a moment and is being written.
            std::thread::sleep(Duration::from_secs(1));
        } else {
            log(&format!("command {command} failed to run: TimeoutExpired"));
        }
        std::process::exit(0);
    });
}

/// Claims the end of the hook for the answer. When the time limit was first, its thread is about
/// to log that and exit, which returning from here could cut short.
fn end() {
    if ENDED.swap(true, Ordering::SeqCst) {
        loop {
            std::thread::park();
        }
    }
}

fn user_prompt(prompt: &str) {
    let prompt = py::strip(prompt);
    if prompt.chars().count() <= SHORT_PROMPT_CHARS {
        return;
    }
    let query = py::head(prompt, MAX_QUERY_CHARS);
    // No program can be given one.
    if query.contains('\0') {
        log("command search failed to run: the prompt has a null character");
        return;
    }
    let begun = Instant::now();
    limit(SEARCH_TIME, "search");
    // The words go through the command line's own parser: a prompt that begins with a hyphen
    // means there what it means to `mm search`.
    let args = [query, "--top-k", "3", "--format", "context"].map(str::to_owned);
    match click::parse_search("mm", &args) {
        Ok(args) => match search::find(&args, &mut Vec::new()) {
            Ok(found) => {
                emit_search(Ok(match &found.text {
                    Ok(text) => (0, output::piped(text).into_owned()),
                    Err(_) => (1, String::new()),
                }));
                // The agent waits for this process and drops its output after eight seconds.
                found.settle(Duration::from_secs(1));
            }
            Err(Failure::Command { .. }) => emit_search(Ok((1, String::new()))),
            Err(Failure::NeedsPython(_)) => search_with_python(&args_of(query), begun),
        },
        Err(click::Stop::Help) => {
            let page = crate::help::command_page("mm", "search", output::columns());
            emit_search(Ok((0, page)));
        }
        Err(click::Stop::Usage(_)) => emit_search(Ok((2, String::new()))),
        Err(click::Stop::Unsupported(_)) => search_with_python(&args_of(query), begun),
    }
}

fn args_of(query: &str) -> [&str; 6] {
    ["search", query, "--top-k", "3", "--format", "context"]
}

fn search_with_python(args: &[&str], begun: Instant) {
    let left = SEARCH_TIME.saturating_sub(begun.elapsed());
    emit_search(python(args, left));
}

/// The context to add, from the exit code and the output of a search.
fn emit_search(outcome: Result<(i32, String), String>) {
    end();
    let text = match outcome {
        Ok((0, text)) => universal_newlines(&text),
        Ok((code, _)) => return log(&format!("command search returned {code}")),
        Err(why) => return log(&format!("command search failed to run: {why}")),
    };
    let text = py::strip(&text);
    if !text.is_empty() {
        emit_context("UserPromptSubmit", py::head(text, MAX_CONTEXT_CHARS));
    }
}

fn emit_context(event: &str, context: &str) {
    let mut line = String::from("{\"hookSpecificOutput\": {\"hookEventName\": ");
    py::push_json_str(&mut line, event, false);
    line.push_str(", \"additionalContext\": ");
    py::push_json_str(&mut line, context, false);
    line.push_str("}}\n");
    let _ = output::stdout_raw(&line);
}

/// The path to index as `str(Path(raw).expanduser())`, unless its kind or place is left out.
fn indexed_path(raw: &str) -> Option<String> {
    if py::strip(raw).is_empty() || raw.contains('\0') {
        return None;
    }
    let path = expanduser(Path::new(&py_path(raw))).ok()?;
    let path = path.into_os_string().into_string().ok()?;
    let parts: Vec<&str> = path.split(std::path::is_separator).collect();
    let name = parts.last()?;
    let dot = name.rfind('.').filter(|at| 0 < *at && *at < name.len() - 1);
    let suffix = py::lower(&name[dot?..]);
    let wanted = SUPPORTED_SUFFIXES.contains(&suffix.as_str())
        && !parts.iter().any(|part| EXCLUDED_PARTS.contains(part));
    wanted.then_some(path)
}

fn index_run(args: &[&str], time: Duration) {
    let begun = Instant::now();
    limit(time, "index");
    let words: Vec<String> = args[1..].iter().map(|word| (*word).to_owned()).collect();
    let ended = match index::run("mm", &words, true) {
        Ok(code) => Ok((code, String::new())),
        Err(index::NeedsPython(_)) => python(args, time.saturating_sub(begun.elapsed())),
    };
    end();
    match ended {
        Ok((0, _)) => {}
        Ok((code, _)) => log(&format!("command index returned {code}")),
        Err(why) => log(&format!("command index failed to run: {why}")),
    }
}

fn python(args: &[&str], time: Duration) -> Result<(i32, String), String> {
    let args: Vec<OsString> = args.iter().map(OsString::from).collect();
    let (code, output) = handoff::captured(&args, time)?;
    let output = String::from_utf8(output).map_err(|_| "its output is not UTF-8".to_owned())?;
    Ok((code, output))
}

#[cfg(test)]
mod tests {
    use super::indexed_path;

    #[test]
    fn a_path_is_judged_by_its_suffix_and_its_directories() {
        for (raw, kept) in [
            ("/a/b.md", Some("/a/b.md")),
            ("/a//./b.PY", Some("/a/b.PY")),
            ("/a/b.md/", Some("/a/b.md")),
            ("/a/node_modules/b.js", None),
            ("/a/build.md", Some("/a/build.md")),
            ("/a/build", None),
            ("/a/.md", None),
            ("/a/b.", None),
            ("/a/b.txt", None),
            (" ", None),
            ("rel/x.toml", Some("rel/x.toml")),
        ] {
            let kept = kept.map(|kept| kept.replace('/', std::path::MAIN_SEPARATOR_STR));
            assert_eq!(indexed_path(raw), kept, "{raw}");
        }
    }
}

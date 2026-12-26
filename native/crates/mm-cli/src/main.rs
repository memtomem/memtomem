//! `mm`: runs the commands ported so far and hands every other one to the Python program.

mod click;
mod empty;
mod engine;
mod handoff;
mod hook;
mod index;
mod output;
mod render;
mod search;
mod server;
mod status;

use std::ffi::OsString;
use std::path::Path;
use std::process::ExitCode;

fn main() -> ExitCode {
    let mut args = std::env::args_os();
    let program = args.next().unwrap_or_default();
    let args: Vec<OsString> = args.collect();
    // `memtomem` stays what it is in the Python package, another name of `mm`.
    match prog(&program).as_str() {
        "memtomem-server" => return server::run(args),
        "memtomem-hook" => {
            let args = args.iter().map(|arg| arg.to_string_lossy().into_owned());
            std::process::exit(hook::run(&args.collect::<Vec<_>>()));
        }
        _ => {}
    }
    if args.first().is_some_and(|arg| arg == "serve-stdio") {
        return server::run(args[1..].to_vec());
    }
    std::process::exit(run(&program, &args));
}

/// `ctx.command_path` of the program: the name it was called by.
fn prog(program: &OsString) -> String {
    let name = Path::new(program)
        .file_name()
        .unwrap_or_default()
        .to_string_lossy()
        .into_owned();
    match name.strip_suffix(".exe") {
        Some(name) => name.to_owned(),
        None if name.is_empty() => "mm".into(),
        None => name,
    }
}

fn run(program: &OsString, args: &[OsString]) -> i32 {
    let hand_over = |why: &str| {
        output::stderr(&format!("Error: {}\n", handoff::run(args, why)));
        1
    };
    let mut texts = Vec::with_capacity(args.len());
    for arg in args {
        match arg.to_str() {
            Some(text) => texts.push(text.to_owned()),
            None => return hand_over("an argument is not Unicode"),
        }
    }
    let prog = prog(program);
    let completing = format!("_{}_COMPLETE", prog.replace(['-', '.'], "_").to_uppercase());
    if std::env::var_os(completing).is_some_and(|value| !value.is_empty()) {
        return hand_over("shell completion is not in the native program yet");
    }
    match texts
        .split_first()
        .map(|(first, rest)| (first.as_str(), rest))
    {
        Some(("--version", _) | ("version", [])) => {
            let version = concat!("memtomem ", env!("CARGO_PKG_VERSION"), "\n");
            i32::from(output::stdout(version).is_err())
        }
        Some((engine::RESIDENT_COMMAND, [])) => match mm_embed::resident::serve_stdin() {
            Ok(()) => 0,
            Err(error) => {
                output::stderr(&format!("{error}\n"));
                1
            }
        },
        Some(("hook", rest)) => hook::run(rest),
        Some(("index", rest)) => {
            mm_embed::warn::set_sink(|line| output::stderr(&format!("warning: {line}\n")));
            match index::run(&prog, rest, false) {
                Ok(code) => code,
                Err(index::NeedsPython(why)) => {
                    hand_over(&format!("this index run needs the Python program: {why}"))
                }
            }
        }
        Some(("search", rest)) => match click::parse_search(&prog, rest, output::columns()) {
            Ok(args) => match search::run(&args) {
                Ok(code) => code,
                Err(why) => hand_over(&format!("this search needs the Python program: {why}")),
            },
            Err(click::Stop::Help(page)) => i32::from(output::stdout(&page).is_err()),
            Err(click::Stop::Usage(message)) => {
                output::stderr(&message);
                2
            }
            Err(click::Stop::Unsupported(why)) => hand_over(why),
        },
        Some((command, _)) if !command.starts_with('-') => hand_over(&format!(
            "`{prog} {command}` is not in the native program yet"
        )),
        _ => hand_over("the command list is not in the native program yet"),
    }
}

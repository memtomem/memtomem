//! `mm`: runs the commands ported so far and hands every other one to the Python program.

// `delay_framework` in build.rs warns that systems before macOS 15 ignore it.
#![allow(linker_messages)]

mod add;
mod click;
mod config;
mod doctor;
mod empty;
mod engine;
mod handoff;
mod help;
mod hook;
mod index;
mod output;
mod render;
mod search;
mod server;
mod settings;
mod setup;
mod show;
mod status;

use std::ffi::OsString;
use std::path::Path;
use std::process::ExitCode;

fn main() -> ExitCode {
    let mut args = std::env::args_os();
    let program = args.next().unwrap_or_default();
    let args: Vec<OsString> = args.collect();
    // Before the name is looked at: the process is started as the program that needs it was, which
    // can be the hook.
    if let [command] = args.as_slice()
        && command == engine::RESIDENT_COMMAND
    {
        std::process::exit(resident());
    }
    // `memtomem` stays what it is in the Python package, another name of `mm`.
    match prog(&program).as_str() {
        "memtomem-server" => return server::run(args),
        "memtomem-hook" => std::process::exit(run_hook(&args)),
        _ => {}
    }
    // The commands Python's `mm` does not have come before what it says of an unknown one.
    if args.first().is_some_and(|arg| arg == "hook") {
        std::process::exit(run_hook(&args[1..]));
    }
    if args.first().is_some_and(|arg| arg == "serve-stdio") {
        return server::run(args[1..].to_vec());
    }
    std::process::exit(run(&program, &args));
}

fn run_hook(args: &[OsString]) -> i32 {
    let args = args.iter().map(|arg| arg.to_string_lossy().into_owned());
    hook::run(&args.collect::<Vec<_>>())
}

fn resident() -> i32 {
    match engine::serve_resident() {
        Ok(()) => 0,
        Err(error) => {
            output::stderr(&format!("{error}\n"));
            1
        }
    }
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
    // Python's `mm` has it from its next release on.
    if let Some(("setup", rest)) = texts
        .split_first()
        .map(|(first, rest)| (first.as_str(), rest))
    {
        return setup::run(&prog, rest);
    }
    match help::asked(&prog, &texts, output::columns()) {
        Some(help::Asked::Page(page)) => return i32::from(output::stdout(&page).is_err()),
        Some(help::Asked::Nothing(text) | help::Asked::Unknown(text)) => {
            output::stderr(&text);
            return 2;
        }
        None => {}
    }
    let told = |command: &str, ran: Result<Result<i32, String>, click::Stop>| match ran {
        Ok(Ok(code)) => code,
        Ok(Err(why)) => hand_over(&format!("this {command} needs the Python program: {why}")),
        Err(click::Stop::Help) => {
            let page = help::command_page(&prog, command, output::columns());
            i32::from(output::stdout(&page).is_err())
        }
        Err(click::Stop::Usage(message)) => {
            output::stderr(&message);
            2
        }
        Err(click::Stop::Unsupported(why)) => hand_over(why),
    };
    match texts
        .split_first()
        .map(|(first, rest)| (first.as_str(), rest))
    {
        Some(("--version", _) | ("version", [])) => {
            let version = concat!("memtomem ", env!("CARGO_PKG_VERSION"), "\n");
            i32::from(output::stdout(version).is_err())
        }
        Some(("index", rest)) => {
            mm_embed::warn::set_sink(|line| output::stderr(&format!("warning: {line}\n")));
            match index::run(&prog, rest, false) {
                Ok(code) => code,
                Err(index::NeedsPython(why)) => {
                    hand_over(&format!("this index run needs the Python program: {why}"))
                }
            }
        }
        Some(("add", rest)) => {
            mm_embed::warn::set_sink(|line| output::stderr(&format!("warning: {line}\n")));
            match add::run(rest) {
                Ok(code) => code,
                Err(index::NeedsPython(why)) => {
                    hand_over(&format!("this add needs the Python program: {why}"))
                }
            }
        }
        Some(("search", rest)) => {
            let parsed = click::parse_search(&prog, rest);
            told("search", parsed.map(|args| search::run(&args)))
        }
        Some(("recall", rest)) => {
            let parsed = click::parse_recall(&prog, rest);
            told("recall", parsed.map(|args| show::recall(&args)))
        }
        Some(("status", rest)) => told(
            "status",
            click::parse_shown(&prog, "status", rest).map(show::status),
        ),
        Some(("doctor", rest)) => {
            let parsed = click::parse_doctor(&prog, rest);
            told("doctor", parsed.map(|args| doctor::run(&args)))
        }
        Some(("config", rest)) if rest.first().is_some_and(|word| word == "show") => {
            let parsed = click::parse_shown(&prog, "config show", &rest[1..]);
            told("config show", parsed.map(show::config))
        }
        Some(("config", rest)) if rest.first().is_some_and(|word| word == "set") => {
            let parsed = click::parse_set(&prog, &rest[1..]);
            told("config set", parsed.map(|words| config::set(&words)))
        }
        Some(("config", rest)) if rest.first().is_some_and(|word| word == "unset") => {
            let parsed = click::parse_unset(&prog, &rest[1..]);
            told("config unset", parsed.map(|keys| config::unset(&keys)))
        }
        Some((command, _)) if !command.starts_with('-') => hand_over(&format!(
            "`{prog} {}` is not in the native program yet",
            help::named(&texts).unwrap_or(command)
        )),
        _ => hand_over("these options are not in the native program yet"),
    }
}

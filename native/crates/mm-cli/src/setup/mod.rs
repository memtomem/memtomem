//! `mm setup`: from an installed program to a memory an agent can find.
//!
//! It asks nothing: it creates the store with the wizard's defaults, indexes the memory files of
//! the coding agents (or writes one first note), connects every coding agent it finds, and shows
//! a real search. The model for semantic search is downloaded after that, so nothing waits for
//! it. Every step looks at what is there first: running it again repairs what is missing and
//! changes nothing else.

mod agents;
mod clock;
mod jsonfile;
mod process;
mod state;
mod store;
#[cfg(test)]
mod tests;

use std::io::IsTerminal;
use std::sync::Mutex;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use mm_core::paths::Env;
use mm_core::py::scrub_text;
use mm_core::pyjson::{Val, get, set};

use crate::{handoff, output};
use agents::{AGENTS, Machine, Status};
use state::Dict;

/// Why setup, or a part of it, ends.
pub enum Error {
    Told(String),
    /// The store has something that only the Python program serves.
    NeedsPython(String),
    /// A Ctrl-C.
    Stopped,
}

fn failed(error: impl std::fmt::Display) -> Error {
    Error::Told(error.to_string())
}

fn tell(line: &str) {
    let _ = output::stdout(&format!("{line}\n"));
}

fn colour(code: u8, text: &str) -> String {
    format!("\x1b[{code}m{text}\x1b[0m")
}

const RED: u8 = 31;
const GREEN: u8 = 32;
const YELLOW: u8 = 33;

#[derive(Default)]
struct Args {
    preset: Option<String>,
    memory_dir: Option<String>,
    no_agents: bool,
    undo: bool,
}

/// `None` asks for the help page.
fn parse(args: &[String]) -> Result<Option<Args>, String> {
    let mut parsed = Args::default();
    let mut args = args.iter();
    while let Some(arg) = args.next() {
        let (name, attached) = match arg.split_once('=') {
            Some((name, value)) if name.starts_with("--") => (name, Some(value.to_owned())),
            _ => (arg.as_str(), None),
        };
        match name {
            "--preset" | "--memory-dir" => {
                let value = attached.or_else(|| args.next().cloned());
                let value = value.ok_or(format!("Option '{name}' requires an argument."))?;
                if name == "--memory-dir" {
                    parsed.memory_dir = Some(value);
                } else if ["minimal", "english"].contains(&value.as_str()) {
                    parsed.preset = Some(value);
                } else {
                    return Err(format!(
                        "Invalid value for '--preset': '{value}' is not one of 'minimal', \
                         'english'."
                    ));
                }
            }
            _ if attached.is_some() => return Err(format!("No such option: {name}")),
            "--agents" => parsed.no_agents = false,
            "--no-agents" => parsed.no_agents = true,
            "--undo" => parsed.undo = true,
            "-h" | "--help" => return Ok(None),
            _ if name.starts_with('-') => return Err(format!("No such option: {name}")),
            _ => return Err(format!("Got unexpected extra argument ({name})")),
        }
    }
    if parsed.undo && (parsed.preset.is_some() || parsed.memory_dir.is_some() || parsed.no_agents) {
        return Err("--undo cannot be combined with other options.".into());
    }
    Ok(Some(parsed))
}

/// Runs the command with `args` after its name and returns its exit code.
pub fn run(prog: &str, args: &[String]) -> i32 {
    let args = match parse(args) {
        Ok(Some(args)) => args,
        Ok(None) => {
            let page = include_str!("help.txt").replace("{prog}", prog);
            return i32::from(output::stdout(&page).is_err());
        }
        Err(message) => {
            output::stderr(&format!(
                "Usage: {prog} setup [OPTIONS]\nTry '{prog} setup --help' for help.\n\n\
                 Error: {message}\n"
            ));
            return 2;
        }
    };
    let env = Env::process();
    let done = if args.undo {
        undo(&env)
    } else {
        set_up(&env, &args)
    };
    match done {
        Ok(code) => code,
        Err(Error::Told(message)) => {
            output::stderr(&format!("Error: {message}\n"));
            1
        }
        Err(Error::Stopped) => {
            output::stderr("\nStopped. Run `mm setup` again to finish.\n");
            130
        }
        Err(Error::NeedsPython(why)) => {
            output::stderr(&format!(
                "Error: this store needs the Python memtomem, which was not found: {why}\n"
            ));
            1
        }
    }
}

fn set_up(env: &Env, args: &Args) -> Result<i32, Error> {
    tell("\x1b[36m\x1b[1mmemtomem setup\x1b[0m");
    let python = handoff::python();
    let adds_model;
    if store::configured(env)? {
        let ignored = args.preset.is_some() || args.memory_dir.is_some();
        adds_model = args.preset.as_deref() == Some("english") && store::is_keyword_only(env)?;
        tell(if ignored && !adds_model {
            "Store: already set up, so --preset and --memory-dir were not applied."
        } else {
            "Store: already set up."
        });
    } else {
        adds_model = store::create(env, args.preset.as_deref(), args.memory_dir.as_deref())?;
    }
    if let Some(python) = &python {
        let python = python.to_string_lossy();
        tell(&format!(
            "Python memtomem: found at {}. It stays installed, and both use this store and these \
             settings.",
            scrub_text(&python)
        ));
    }
    // A run that was stopped between the settings and the store left the two different.
    store::follow_settings(env);
    // The Python program serves what this one cannot: the store is left to it, the agents are
    // connected here, and this server asks that one.
    let left_to_python = match store::seed(env) {
        Err(Error::NeedsPython(why)) if python.is_some() => Some(why),
        seeded => seeded.map(|()| None)?,
    };

    let mut statuses = Vec::new();
    if !args.no_agents {
        tell("Agents:");
        statuses = connect(env)?;
    }

    if let Some(why) = &left_to_python {
        tell(&format!(
            "Check: left out. The Python memtomem serves this store: {}.",
            scrub_text(why)
        ));
    } else {
        let Some([query, source, text]) = store::search(env)? else {
            tell(&colour(
                RED,
                "Check: a search found no memory in the store.",
            ));
            tell("  Run `mm status` to see the store, then `mm setup` again.");
            return Ok(1);
        };
        let query = scrub_text(&query);
        tell(&colour(
            GREEN,
            &format!("Check: searched for \"{query}\" and found:"),
        ));
        tell(&format!("  {}", scrub_text(&text)));
        tell(&format!("  ({})", scrub_text(&source)));
    }
    if statuses
        .iter()
        .any(|s| matches!(s, Status::Connected | Status::Already))
    {
        tell("Start a new session in your agent to use memtomem.");
    } else if !statuses.is_empty() && statuses.iter().all(|s| *s == Status::Missing) {
        tell("No coding agent was found. After installing one, run `mm setup` again.");
    }
    if statuses.contains(&Status::Failed) {
        tell("Agents marked failed are not connected; the store works without them.");
    }
    if adds_model {
        add_model(env)?;
    } else if left_to_python.is_none() {
        embed(env)?;
    }
    Ok(0)
}

// Agents.

/// Connects each agent, prints a line for it, and returns what became of them.
fn connect(env: &Env) -> Result<Vec<Status>, Error> {
    let mut records = state::agents(env);
    let machine = Machine {
        env: env.clone(),
        server: agents::own_server().map_err(failed)?,
        records: records.clone(),
        meanwhile: Box::new(|| {}),
    };
    let width = AGENTS
        .iter()
        .map(|agent| agent.label.len())
        .max()
        .unwrap_or(0);
    let mut statuses = Vec::new();
    for agent in &AGENTS {
        let outcome = agent.connect(&machine);
        let text = match outcome.status {
            Status::Connected => colour(GREEN, "connected"),
            Status::Already => colour(GREEN, "already connected"),
            Status::Missing => "not installed".into(),
            Status::Failed => colour(RED, "failed"),
        };
        let detail = match outcome.detail.as_str() {
            "" => String::new(),
            detail => format!(": {detail}."),
        };
        tell(&format!("  {:<width$}  {text}{detail}", agent.label));
        statuses.push(outcome.status);
        if let Some(record) = outcome.undo {
            set(&mut records, agent.key, Val::Dict(record));
            // After each agent: an interrupted run can still be undone.
            state::update(env, "agents", Some(Val::Dict(records.clone()))).map_err(failed)?;
        }
    }
    Ok(statuses)
}

fn undo(env: &Env) -> Result<i32, Error> {
    let records = state::agents(env);
    if records.is_empty() {
        tell("Nothing to undo: mm setup has no agent connection on record.");
        return Ok(0);
    }
    let mut commands = Vec::new();
    // The commands stay on record, so that running this again shows them again.
    let mut kept = Dict::new();
    let mut code = 0;
    for (key, record) in &records {
        let known = AGENTS.iter().find(|agent| agent.key == key);
        let label = known.map_or(key.as_str(), |agent| agent.label);
        let parts = record.as_dict().unwrap_or_default();
        let kind = get(parts, "kind").and_then(Val::as_str).unwrap_or("");
        if let Some(command) = agents::undo_command(kind) {
            commands.push(format!("  {label}: {command}"));
            kept.push((key.clone(), record.clone()));
            continue;
        }
        let (done, text) = if kind == "json" {
            jsonfile::undo(parts, &|| {})
        } else {
            (false, format!("unknown record {}", scrub_text(kind)))
        };
        let line = format!("  {label}: {text}.");
        tell(&if done { line } else { colour(RED, &line) });
        if !done {
            kept.push((key.clone(), record.clone()));
            code = 1;
        }
    }
    if !commands.is_empty() {
        tell("These agents keep memtomem until you run their own command (skip any you ran):");
        commands.iter().for_each(|line| tell(line));
    }
    let left = (!kept.is_empty()).then_some(Val::Dict(kept));
    state::update(env, "agents", left).map_err(failed)?;
    tell("Your memories and settings were kept: ~/.memtomem and your notes folder.");
    Ok(code)
}

// Semantic search.

const TURN_ON: &str = "mm setup --preset english";

/// Downloads the model and turns semantic search on. Until the model has loaded, the settings
/// and the store stay on keyword search, so a run that stops here has changed nothing.
fn add_model(env: &Env) -> Result<(), Error> {
    if let Err(reason) = fetch(store::MODEL) {
        tell(&colour(YELLOW, &format!("Semantic search: off, {reason}.")));
        tell(&format!(
            "  Saving and searching memories work by keywords. To try again, run: {TURN_ON}"
        ));
        return Ok(());
    }
    if !store::add_model(env)? {
        let line = "Semantic search: off. The store holds vectors of another model; see \
                    `mm status`.";
        tell(&colour(YELLOW, line));
        return Ok(());
    }
    if embed(env)? {
        tell("Semantic search: on. Restart your agents so their servers use it.");
    }
    Ok(())
}

/// Gives the chunks without a vector theirs, and says so when some are left.
fn embed(env: &Env) -> Result<bool, Error> {
    let left = store::embed(env)?;
    if left > 0 {
        let line = format!(
            "Semantic search: {left} chunks have no vector yet and are found by keywords only. \
             Run `mm setup` again to finish."
        );
        tell(&colour(YELLOW, &line));
    }
    Ok(left == 0)
}

fn fetch(model: &str) -> Result<(), String> {
    if store::is_downloaded(model) {
        return store::download(model, &|_, _, _| {});
    }
    tell(&format!(
        "Semantic search: downloading the model {model} (about 490 MB, once). Memories already \
         work, and Ctrl-C stops only this download."
    ));
    let over = AtomicBool::new(false);
    let interrupted = mm_index::cli::interrupt::watch();
    let shown = Mutex::new(0);
    let terminal = std::io::stdout().is_terminal();
    std::thread::scope(|scope| {
        // The download waits in the network, where a Ctrl-C does not reach it.
        scope.spawn(|| {
            while !over.load(Ordering::Relaxed) {
                if interrupted.load(Ordering::Relaxed) {
                    tell("\nSemantic search: off, the download was stopped.");
                    tell(&format!("  To continue it, run: {TURN_ON}"));
                    std::process::exit(0);
                }
                std::thread::sleep(Duration::from_millis(50));
            }
        });
        let progress = move |_: &str, have: u64, total: u64| {
            const MB: u64 = 1_000_000;
            if total < 10 * MB {
                return;
            }
            let percent = have * 100 / total;
            let step = if terminal { 1 } else { 25 };
            let mut shown = shown
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner());
            if percent < *shown + step && percent < 100 || *shown == 100 {
                return;
            }
            *shown = percent;
            let line = format!("  {percent:3}%  {} of {} MB", have / MB, total / MB);
            let _ = if terminal {
                output::stdout_raw(&format!(
                    "\r{line}{}",
                    if percent == 100 { "\n" } else { "" }
                ))
            } else {
                output::stdout(&format!("{line}\n"))
            };
        };
        let done = store::download(model, &progress);
        over.store(true, Ordering::Relaxed);
        done
    })
}

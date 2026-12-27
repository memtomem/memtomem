//! `mm add` (`cli/memory.py`): the arguments, the text, the JSON line and the exit code.

use super::entry::Entry;
use super::tier::{NoTier, Tiers};
use super::write::{self, Job, Surface, Target};
use super::{Adder, Failed, Halt, Sources};
use crate::cli::args::is_plain_namespace;
use crate::cli::{Components, Console, Fail, Models, write_log};
use mm_core::paths::{Env, resolve};
use mm_core::py;
use std::path::Path;

/// `mm add`'s options, as Click reads them.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct AddArgs {
    pub content: String,
    pub title: Option<String>,
    pub tags: Option<String>,
    pub file: Option<String>,
    pub force_unsafe: bool,
    pub scope: String,
    pub confirm_project_shared: bool,
    pub namespace: Option<String>,
    pub allow_namespace_mix: bool,
    pub yes: bool,
    pub json: bool,
}

/// Reads the arguments after `add`. A help page or a usage error is Python's to print: the
/// answer is then why.
pub fn parse(args: &[String]) -> Result<AddArgs, String> {
    let mut out = AddArgs {
        scope: "user".into(),
        ..AddArgs::default()
    };
    let mut content: Option<&String> = None;
    let mut rest = args.iter();
    let mut only_text = false;
    while let Some(arg) = rest.next() {
        if only_text || !arg.starts_with('-') || arg.len() == 1 {
            if content.replace(arg).is_some() {
                return Err("more than one entry on the command line".into());
            }
            continue;
        }
        if arg == "--" {
            only_text = true;
            continue;
        }
        let (name, attached) = match arg.split_once('=') {
            Some((name, value)) if name.starts_with("--") => (name, Some(value.to_owned())),
            _ => (arg.as_str(), None),
        };
        let flag = match name {
            "--force-unsafe" => Some(&mut out.force_unsafe),
            "--confirm-project-shared" => Some(&mut out.confirm_project_shared),
            "--allow-namespace-mix" => Some(&mut out.allow_namespace_mix),
            "--yes" | "-y" => Some(&mut out.yes),
            "--json" => Some(&mut out.json),
            _ => None,
        };
        if let Some(flag) = flag {
            if attached.is_some() {
                return Err(format!("{name} with a value"));
            }
            *flag = true;
            continue;
        }
        if !matches!(
            name,
            "--title" | "-t" | "--tags" | "--file" | "--scope" | "--namespace" | "-n"
        ) {
            return Err(format!("the option {name}"));
        }
        let Some(value) = attached.or_else(|| rest.next().cloned()) else {
            return Err(format!("{name} without a value"));
        };
        match name {
            "--title" | "-t" => out.title = Some(value),
            "--tags" => out.tags = Some(value),
            "--file" => out.file = Some(value),
            "--namespace" | "-n" => out.namespace = Some(value),
            _ if matches!(value.as_str(), "user" | "project_shared" | "project_local") => {
                out.scope = value;
            }
            _ => return Err(format!("the scope {value}")),
        }
    }
    out.content = content.ok_or("no entry on the command line")?.clone();
    Ok(out)
}

/// Runs the command and returns its exit code. `Err(why)`: nothing was written, and the Python
/// program has to run it.
pub fn run(
    env: &Env,
    args: &AddArgs,
    models: &dyn Models,
    sources: Sources,
    console: &mut dyn Console,
) -> Result<i32, String> {
    let mut log = Vec::new();
    let failure = match add(env, args, models, sources, console, &mut log) {
        Ok(()) => return Ok(0),
        Err(Fail::NeedsPython(why)) => return Err(why),
        Err(Fail::Queue(e)) => return Err(e.to_string()),
        Err(Fail::Told { message, handled }) => (message, handled),
    };
    write_log(console, &mut log);
    let (message, handled) = failure;
    if args.json && handled {
        let mut reason = String::new();
        py::push_json_str(&mut reason, &message, true);
        console.out(&format!("{{\"ok\": false, \"reason\": {reason}}}\n"));
    } else {
        console.err(&format!("Error: {message}\n"));
    }
    Ok(1)
}

/// A refusal as a `ClickException`: its text has no `Error: ` prefix of its own.
fn told(halt: Halt) -> Fail {
    let plain = |text: String| match text.strip_prefix("Error: ") {
        Some(rest) => Fail::told(rest),
        None => Fail::told(text),
    };
    match halt {
        Halt::Refuse { text, .. } => Fail::told(text),
        Halt::Refused(text) | Halt::Replayed(text) => plain(text),
        Halt::NeedsPython(why) => Fail::NeedsPython(why),
        Halt::Fail(Failed::NeedsPython(why)) => Fail::NeedsPython(why),
        Halt::Fail(Failed::Cancelled) => Fail::defect("cancelled"),
        Halt::Fail(Failed::Raised { class, message }) => raised(&class, message),
    }
}

/// `raise_cli_error` for what the re-index raises after the append.
fn raised(class: &str, message: String) -> Fail {
    match class {
        "StorageError" if message.contains("database is locked") => {
            Fail::hinted(message, crate::cli::LOCKED_HINT)
        }
        "StorageError" => Fail::hinted(message, crate::cli::STORAGE_HINT),
        "RetryableError" | "NamespaceResolutionError" | "SourceRelinkedError" => {
            Fail::hinted(message, crate::cli::RETRY_HINT)
        }
        "ProjectDirUnavailable"
        | "IndexingError"
        | "NamespaceMixedUnderForceError"
        | "EmbeddingPolicyChangedError" => Fail::told(message),
        _ => Fail::defect(message),
    }
}

fn add(
    env: &Env,
    args: &AddArgs,
    models: &dyn Models,
    sources: Sources,
    console: &mut dyn Console,
    log: &mut Vec<String>,
) -> Result<(), Fail> {
    if args
        .namespace
        .as_deref()
        .is_some_and(|ns| !is_plain_namespace(ns))
    {
        return Err(Fail::NeedsPython("a namespace that is refused".into()));
    }
    let tags: Vec<String> = args
        .tags
        .iter()
        .flat_map(|tags| tags.split(','))
        .map(|tag| py::strip(tag).to_owned())
        .filter(|tag| !tag.is_empty())
        .collect();
    let entry = Entry {
        content: &args.content,
        title: args.title.as_deref(),
        tags: &tags,
    };
    let scope = args.scope.as_str();
    let context = [
        ("file", args.file.as_deref().unwrap_or_default()),
        ("scope", scope),
    ];
    let bypassed =
        write::guard(Surface::Cli, entry, args.force_unsafe, scope, &context, log).map_err(told)?;

    let parts = Components::open(env, models, log)?;
    let engine = parts.engine(env)?;
    let adder = Adder {
        env,
        config: &parts.config,
        store: &parts.store,
        engine: &engine,
        tokenizer: parts.tokenizer.as_deref(),
        sources,
        cancel: None,
        bound: None,
        appended: None,
    };
    let tiers = Tiers::new(env, &parts.config.indexing);
    let project = adder.project().map_err(|e| told(e.into()))?;
    let base = if scope == "user" {
        tiers.user_base().map_err(told)?
    } else {
        let base = tiers
            .project_base(scope, project.as_deref())
            .map_err(told)?;
        tiers.require_registered(&base, scope).map_err(told)?;
        base
    };
    let date = adder.today();
    let target = match args.file.as_deref().filter(|file| !file.is_empty()) {
        Some(file) => Target::Chosen(chosen(&tiers, &base, file, scope)?),
        None => Target::DayFile { base, date },
    };
    let job = Job {
        surface: Surface::Cli,
        entries: &[entry],
        given: 1,
        scope,
        target,
        namespace: args.namespace.as_deref(),
        allow_mix: args.allow_namespace_mix,
        bypassed,
        key: None,
    };
    if scope == "project_shared" && !args.confirm_project_shared {
        // The target is refused before the consent is asked for.
        adder.first_target(&job, &tiers).map_err(told)?;
        if args.yes {
            return Err(Fail::told(
                "--scope project_shared requires --confirm-project-shared. --yes alone is not \
                 sufficient: project_shared writes go to the git-tracked memory tier and require \
                 explicit opt-in.",
            ));
        }
        return Err(Fail::NeedsPython("the confirmation prompt".into()));
    }
    let done = adder.write(&job, &tiers, log).map_err(told)?;
    write_log(console, log);
    let (added, warning) = (&done.added, done.added.notices.first());
    if args.json {
        let quoted = |text: &str| {
            let mut out = String::new();
            py::push_json_str(&mut out, text, true);
            out
        };
        let namespace = done.namespace.as_deref().map_or("null".into(), quoted);
        let warning = warning.map_or(String::new(), |w| format!(", \"warning\": {}", quoted(w)));
        console.out(&format!(
            "{{\"ok\": true, \"target\": {}, \"chunks\": {}, \"namespace\": \
             {namespace}{warning}}}\n",
            quoted(&added.target),
            added.indexed_chunks
        ));
        return Ok(());
    }
    console.out(&format!(
        "Added to {} ({} chunks indexed)\n",
        added.target, added.indexed_chunks
    ));
    if let Some(namespace) = &done.namespace {
        console.out(&format!("  Namespace: {namespace}\n"));
    }
    if let Some(warning) = warning {
        console.err(&format!("Warning: {warning}\n"));
    }
    Ok(())
}

/// `--file`: inside the scope's directory, and in no other tier.
fn chosen(tiers: &Tiers, base: &Path, file: &str, scope: &str) -> Result<std::path::PathBuf, Fail> {
    if file.starts_with(['/', '\\']) || file.contains("..") {
        return Err(Fail::told(
            "File path must be relative and must not contain '..'",
        ));
    }
    let target = resolve(&base.join(mm_core::paths::py_path(file)))?;
    if !target.starts_with(base) {
        return Err(Fail::told("File path escapes memory directory"));
    }
    let shown = target.display();
    let tier = match tiers.target_scope(&target).map_err(told)? {
        Ok(tier) => tier,
        Err(NoTier::Mismatch(why) | NoTier::Unregistered(why)) => {
            return Err(Fail::told(format!("{why} Nothing was written.")));
        }
        Err(NoTier::Unknown(why)) => {
            return Err(Fail::told(format!(
                "Could not tell which memory tier {shown} is in ({why}); nothing was written."
            )));
        }
    };
    if tier == scope {
        return Ok(target);
    }
    let confirm = if tier == "project_shared" {
        " --confirm-project-shared"
    } else {
        ""
    };
    Err(Fail::told(format!(
        "{shown} is in the {tier} memory tier, not the {scope} one; nothing was written. Choose \
         a file outside that tier, or write to it from its project with `mm add --scope \
         {tier}{confirm}`."
    )))
}

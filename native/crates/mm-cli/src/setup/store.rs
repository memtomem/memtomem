//! The settings and the store of `mm setup`: made with the wizard's defaults, filled with what is
//! there, and searched once (`cli/setup_cmd.py`, `cli/init_cmd.py`, `cli/_first_note.py`).

use std::path::{Path, PathBuf};

use mm_core::config;
use mm_core::model::Chunk;
use mm_core::paths::{Env, expanduser_in, py_path};
use mm_core::project_context::resolve_project_context_root;
use mm_core::py;
use mm_core::pyjson::{Val, get, set};
use mm_embed::cache;
use mm_embed::catalog;
use mm_index::cli::{Components, Fail};
use mm_index::engine::namespace::Request;
use mm_index::engine::{EngineError, RunOptions};
use mm_search::{ServiceRequest, run_search};
use mm_store::Filters;

use super::state::Dict;
use super::{Error, clock, failed, jsonfile, tell};
use crate::engine::{self, Engine, OpenError};
use crate::index::Local;

pub const MODEL: &str = "multilingual-e5-small";
const DIMENSION: i64 = 384;

pub fn settings_path(env: &Env) -> Result<PathBuf, Error> {
    config::override_path(env).map_err(failed)
}

/// Whether settings exist; refuses the ones a new `config.json` would replace.
pub fn configured(env: &Env) -> Result<bool, Error> {
    let file = settings_path(env)?;
    if file.exists() {
        return Ok(true);
    }
    let fragments = std::fs::read_dir(file.with_file_name("config.d"));
    let in_fragments = fragments.is_ok_and(|entries| {
        entries
            .flatten()
            .any(|entry| entry.file_name().as_encoded_bytes().ends_with(b".json"))
    });
    let names = [
        "MEMTOMEM_STORAGE",
        "MEMTOMEM_INDEXING__MEMORY_DIRS",
        "MEMTOMEM_EMBEDDING",
    ];
    let in_environment = env.0.iter().any(|(name, _)| {
        let name = name.to_string_lossy().to_uppercase();
        names.iter().any(|start| name.starts_with(start))
    });
    if in_fragments || in_environment {
        return Err(Error::Told(
            "memtomem is configured by config.d fragments or MEMTOMEM_* variables, without a \
             config.json. Writing one here would replace those settings, so nothing was changed. \
             Put the settings you want in ~/.memtomem/config.json, then run mm setup again."
                .into(),
        ));
    }
    Ok(false)
}

fn dict<const N: usize>(items: [(&str, Val); N]) -> Val {
    Val::Dict(items.into_iter().map(|(k, v)| (k.to_owned(), v)).collect())
}

fn text(value: &str) -> Val {
    Val::Str(value.into())
}

fn identity(model: &str, dimension: i64) -> [(&'static str, Val); 3] {
    let provider = if model.is_empty() { "none" } else { "onnx" };
    [
        ("provider", text(provider)),
        ("model", text(model)),
        ("dimension", Val::Int(dimension.into())),
    ]
}

/// The namespaces of the notes that coding agents write (`_proposed_rules_for_category`).
const RULES: [(&str, &str, &str); 5] = [
    (
        "memory",
        "~/.claude/projects/*/memory/**",
        "claude:{ancestor:1}",
    ),
    ("plans", "~/.claude/plans/**", "claude-plans"),
    (
        "memories",
        "~/.codex/memories/rollout_summaries/**",
        "codex:rollout_summaries",
    ),
    (
        "memories",
        "~/.codex/memories/extensions/**",
        "codex:extensions",
    ),
    ("memories", "~/.codex/memories/**", "codex:global"),
];

/// Writes the settings of a new store. Search is by keywords until the model is there. Returns
/// whether a model is to follow.
pub fn create(env: &Env, preset: Option<&str>, notes: Option<&str>) -> Result<bool, Error> {
    // Settings from the environment that nothing can run with are refused before anything is
    // written.
    config::load(env, false).config.map_err(failed)?;
    let file = settings_path(env)?;
    // An agent's server has been using the built-in defaults: its store stays as it is.
    let (mut preset, mut usual) = (preset, "~/memories");
    if file.with_file_name("memtomem.db").exists() {
        preset = preset.or(Some("minimal"));
        usual = "~/.memtomem/memories";
    }
    let english = match preset {
        None => mm_embed::has_runtime(),
        Some("english") if !mm_embed::has_runtime() => {
            return Err(Error::Told(
                "This build of mm cannot run the search model. Use --preset minimal.".into(),
            ));
        }
        Some(preset) => preset == "english",
    };
    let given = expanduser_in(env, Path::new(&py_path(notes.unwrap_or(usual)))).map_err(failed)?;
    let folder = std::path::absolute(&given).map_err(failed)?;
    std::fs::create_dir_all(&folder)
        .map_err(|error| failed(format!("{}: {error}", folder.display())))?;
    let found = config::provider_dirs(env).map_err(failed)?;
    let mut folders = vec![text(&config::portable(env, &folder).map_err(failed)?)];
    for folder in &found {
        folders.push(text(&config::portable(env, folder).map_err(failed)?));
    }
    let rules: Vec<Val> = RULES
        .iter()
        .filter(|(name, ..)| found.iter().any(|folder| folder.ends_with(name)))
        .map(|(_, glob, namespace)| {
            dict([("path_glob", text(glob)), ("namespace", text(namespace))])
        })
        .collect();
    let mut namespace = Dict::new();
    if !rules.is_empty() {
        set(&mut namespace, "rules", Val::List(rules));
    }
    set(&mut namespace, "enable_auto_ns", Val::Bool(english));
    set(&mut namespace, "default_namespace", text("default"));
    let settings = dict([
        ("embedding", dict(identity("", 0))),
        (
            "storage",
            dict([
                ("backend", text("sqlite")),
                ("sqlite_path", text("~/.memtomem/memtomem.db")),
            ]),
        ),
        (
            "indexing",
            dict([
                ("memory_dirs", Val::List(folders.clone())),
                ("auto_discover", Val::Bool(false)),
            ]),
        ),
        ("namespace", Val::Dict(namespace)),
        (
            "search",
            dict([
                ("default_top_k", Val::Int(10)),
                ("tokenizer", text("unicode61")),
            ]),
        ),
        ("decay", dict([("enabled", Val::Bool(false))])),
    ]);
    if let Some(parent) = file.parent() {
        std::fs::create_dir_all(parent)
            .map_err(|error| failed(format!("{}: {error}", parent.display())))?;
    }
    let _lock = config::lock(&file).map_err(failed)?;
    if file.exists() {
        return Err(Error::Told(
            "Another program set memtomem up at the same time. Run mm setup again.".into(),
        ));
    }
    config::write_json(&file, &settings).map_err(failed)?;
    tell("Store: created, with keyword search.");
    tell(&format!(
        "  Notes: {}",
        py::scrub_text(folders[0].as_str().unwrap_or(""))
    ));
    if !found.is_empty() {
        tell(&format!("  Agent memory folders found: {}", found.len()));
    }
    Ok(english)
}

/// What the runs over several folders did.
#[derive(Default)]
struct Indexed {
    files: usize,
    chunks: usize,
    blocked: usize,
    errors: Vec<String>,
    unsupported: Vec<(String, String)>,
}

fn open(env: &Env) -> Result<Components, Error> {
    let mut log = Vec::new();
    Components::open(env, &Local, &mut log).map_err(stopped)
}

fn stopped(fail: Fail) -> Error {
    match fail {
        Fail::NeedsPython(why) => Error::NeedsPython(why),
        Fail::Told { message, .. } => Error::Told(message),
        Fail::Queue(error) => Error::Told(error.message),
    }
}

fn index(env: &Env, parts: &Components, paths: &[PathBuf], force: bool) -> Result<Indexed, Error> {
    let engine = parts.engine(env).map_err(stopped)?;
    let mut all = Indexed::default();
    for path in paths {
        let run = RunOptions {
            request: Request {
                force,
                ..Default::default()
            },
            cancel: Some(mm_index::cli::interrupt::watch()),
            ..Default::default()
        };
        // Files that only the Python program can index are left out, not the folder.
        let stats = match engine.index_path(path, &run, &mut |_| {}) {
            Err(EngineError::Cancelled) => return Err(Error::Stopped),
            done => done.map_err(failed)?,
        };
        all.files += stats.total_files;
        all.chunks += stats.indexed_chunks;
        all.blocked += stats.blocked_paths.len();
        all.errors.extend(stats.errors);
        all.unsupported.extend(stats.unsupported);
    }
    Ok(all)
}

fn roots(env: &Env, config: &config::Config) -> Vec<PathBuf> {
    let indexing = &config.indexing;
    let folders = indexing
        .memory_dirs
        .iter()
        .chain(&indexing.project_memory_dirs)
        .chain(&indexing.read_only_memory_dirs);
    let mut roots: Vec<PathBuf> = Vec::new();
    for folder in folders {
        if let Ok(root) = expanduser_in(env, Path::new(folder))
            && root.exists()
            && !roots.contains(&root)
        {
            roots.push(root);
        }
    }
    roots
}

fn report(indexed: &Indexed) {
    if indexed.blocked > 0 {
        let count = indexed.blocked;
        tell(&format!(
            "  {count} file(s) look like they hold a secret and were not indexed."
        ));
    }
    if let Some(first) = indexed.errors.first() {
        let count = indexed.errors.len();
        let first = py::scrub_text(first);
        tell(&format!("  {count} file(s) could not be indexed: {first}"));
    }
    if let Some((path, why)) = indexed.unsupported.first() {
        let count = indexed.unsupported.len();
        let path = py::scrub_text(path);
        tell(&format!(
            "  {count} file(s) need the Python memtomem to be indexed: {path} ({why})"
        ));
    }
}

/// Indexes what is there, or one first note, when the store holds nothing.
pub fn seed(env: &Env) -> Result<(), Error> {
    let parts = open(env)?;
    let (chunks, _) = parts.store.totals().map_err(failed)?;
    if chunks > 0 {
        tell(&format!("Memories: {chunks} chunks already indexed."));
        return Ok(());
    }
    let roots = roots(env, &parts.config);
    if !roots.is_empty() {
        let indexed = index(env, &parts, &roots, false)?;
        report(&indexed);
        if indexed.chunks > 0 {
            let (files, chunks) = (indexed.files, indexed.chunks);
            tell(&format!(
                "Memories: indexed {files} files ({chunks} chunks)."
            ));
            return Ok(());
        }
    }
    let Some(first) = parts.config.indexing.memory_dirs.first() else {
        return Err(Error::Told(
            "indexing.memory_dirs names no folder, so there is nowhere to put a note.".into(),
        ));
    };
    let folder = expanduser_in(env, Path::new(&py_path(first))).map_err(failed)?;
    let note = first_note(&folder).map_err(|error| {
        let folder = folder.to_string_lossy();
        failed(format!(
            "No note could be written in {} ({error}).",
            py::scrub_text(&folder)
        ))
    })?;
    report(&index(env, &parts, std::slice::from_ref(&note), false)?);
    let note = note.to_string_lossy();
    tell(&format!(
        "Memories: none found, so a first note was written: {}",
        py::scrub_text(&note)
    ));
    Ok(())
}

/// A dated note that memtomem was installed, unless one is there. It states only what happened,
/// so an agent that finds it later is not told anything the user did not do.
fn first_note(folder: &Path) -> std::io::Result<PathBuf> {
    use std::io::Write;
    std::fs::create_dir_all(folder)?;
    let note = folder.join("memtomem-installed.md");
    let text = format!(
        "# memtomem installed\n\nmemtomem {} was installed on this computer on {}.\nIts setup \
         wrote this first note; you can delete it.\n",
        env!("CARGO_PKG_VERSION"),
        clock::today()
    );
    let mut options = std::fs::OpenOptions::new();
    match options.write(true).create_new(true).open(&note) {
        Ok(mut file) => file.write_all(text.as_bytes())?,
        Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => {}
        Err(error) => return Err(error),
    }
    Ok(note)
}

// The model.

fn catalog_model(model: &str) -> Result<&'static catalog::EmbedderSpec, String> {
    catalog::embedder(model).ok_or_else(|| format!("{model} is not a model this program runs"))
}

pub fn is_downloaded(model: &str) -> bool {
    let present = |spec: &catalog::EmbedderSpec| {
        cache::cache_dir().is_ok_and(|dir| cache::is_present(&spec.files, &dir))
    };
    catalog::embedder(model).is_some_and(present)
}

/// Downloads the model and loads it once, as the first search would. `Err` is why it cannot be
/// used, without addresses: that of a proxy can hold a password.
pub fn download(model: &str, progress: &mm_embed::Progress) -> Result<(), String> {
    let spec = catalog_model(model)?;
    let folder = cache::cache_dir()?;
    cache::snapshot(&spec.files, &folder, progress).map_err(|why| plainly(&why))?;
    let settings = mm_embed::config::EmbeddingSettings {
        model: model.into(),
        dimension: spec.dimension,
        ..mm_embed::config::EmbeddingSettings::default_model()
    };
    mm_embed::local::LocalEmbedder::new(settings, Box::new(|_, _, _| {}))
        .and_then(|embedder| embedder.load())
        .map_err(|error| plainly(&error.to_string()))
}

fn plainly(why: &str) -> String {
    let host = std::env::var("HF_ENDPOINT").unwrap_or_default();
    let host = host
        .split("://")
        .last()
        .unwrap_or("")
        .split('/')
        .next()
        .unwrap_or("");
    let host = if host.is_empty() {
        "huggingface.co"
    } else {
        host
    };
    if let Some(at) = why.find("answered HTTP ") {
        let status: String = why[at + 14..]
            .chars()
            .take_while(char::is_ascii_digit)
            .collect();
        return format!("the model host answered HTTP {status}");
    }
    let lower = why.to_lowercase();
    if ["certificate", "unknownissuer", "root cert"]
        .iter()
        .any(|word| lower.contains(word))
    {
        return format!(
            "the certificate of {host} could not be checked. Install your system's \
             ca-certificates package, or behind a company proxy the certificate of that proxy"
        );
    }
    // The file itself comes from another host than the one asked.
    if why.starts_with("could not download") {
        let detail = why.split_once(": ").map_or("", |(_, detail)| detail);
        let refused = detail.contains("No space left");
        if !refused
            && detail
                .split(": ")
                .next()
                .is_some_and(|start| start.contains('.'))
        {
            return format!("the model host {host} could not be reached");
        }
    }
    let kept = why.split(' ').map(|word| {
        if word.contains("://") || word.contains('@') {
            "<address>"
        } else {
            word
        }
    });
    let line = kept.collect::<Vec<_>>().join(" ");
    py::scrub_text(&line).chars().take(200).collect()
}

/// Names the model in `config.json` and in the store, and nothing else in either. `false` when the
/// store holds vectors of another model. The settings are written while the store holds its lock,
/// and whatever fails leaves both as they were.
pub fn add_model(env: &Env) -> Result<bool, Error> {
    let file = settings_path(env)?;
    let Some(_lock) = config::lock(&file).map_err(failed)? else {
        return Err(Error::Told(
            "Another program is writing the settings. Run mm setup again.".into(),
        ));
    };
    let unusable = |why: &str| {
        let file = file.to_string_lossy();
        failed(format!("{} cannot be used: {why}", py::scrub_text(&file)))
    };
    let (mut data, _) = jsonfile::read(&file).map_err(|why| unusable(&why))?;
    let mut section = match get(&data, "embedding") {
        Some(Val::Dict(section)) => section.clone(),
        None => Dict::new(),
        Some(_) => return Err(unusable("\"embedding\" in it is not an object")),
    };
    for (key, value) in identity(MODEL, DIMENSION) {
        set(&mut section, key, value);
    }
    set(&mut data, "embedding", Val::Dict(section));

    let data = Val::Dict(data);
    let settings = config::load_candidate(env, data.clone());
    follow(env, &settings.config.map_err(failed)?, || {
        config::write_json(&file, &data)
            .map_err(|error| mm_store::StoreError::Config(error.to_string()))
    })
}

/// Records the model of `settings` in a store that holds no vectors, and calls `save` before the
/// store is changed for good.
fn follow(
    env: &Env,
    settings: &config::Config,
    save: impl FnOnce() -> mm_store::StoreResult<()>,
) -> Result<bool, Error> {
    let policy = config::embedding_policy_fingerprint(env, &settings.embedding).map_err(failed)?;
    let store = engine::store_config(settings, policy);
    mm_store::change_empty_identity(&store, save).map_err(failed)
}

/// The same for a run that finds the two different. What this cannot settle, opening the store
/// reports.
pub fn follow_settings(env: &Env) {
    if let Ok(settings) = config::load(env, false).config {
        let _ = follow(env, &settings, || Ok(()));
    }
}

pub fn is_keyword_only(env: &Env) -> Result<bool, Error> {
    let config = engine::configuration(env, &mut Vec::new()).map_err(refused)?;
    Ok(["", "none"].contains(&config.embedding.provider.to_lowercase().as_str()))
}

/// Indexes the files with chunks that have no vector, and returns how many such chunks are left.
/// Nothing with keyword search only.
pub fn embed(env: &Env) -> Result<i64, Error> {
    if is_keyword_only(env)? {
        return Ok(0);
    }
    let parts = open(env)?;
    let missing: Vec<PathBuf> = parts
        .store
        .read(|db| {
            let mut left = db.prepare(
                "SELECT DISTINCT source_file FROM chunks \
                 WHERE rowid NOT IN (SELECT rowid FROM chunks_vec_rowids)",
            )?;
            let paths = left.query_map([], |row| Ok(PathBuf::from(row.get::<_, String>(0)?)))?;
            Ok(paths.collect::<Result<_, _>>()?)
        })
        .map_err(failed)?;
    let missing: Vec<_> = missing.into_iter().filter(|path| path.is_file()).collect();
    match index(env, &parts, &missing, true) {
        Ok(indexed) => report(&indexed),
        Err(Error::Stopped) => {}
        Err(error) => return Err(error),
    }
    let found = parts.store.report().map_err(failed)?;
    Ok(found.chunks - found.with_dense)
}

// The check.

/// Searches for the opening words of a stored memory: the query, the file and its first line.
pub fn search(env: &Env) -> Result<Option<[String; 3]>, Error> {
    let config = engine::configuration(env, &mut Vec::new()).map_err(refused)?;
    let engine = Engine::open(env.clone(), config).map_err(refused)?;
    let dirs = &engine.config.indexing.project_memory_dirs;
    let project = resolve_project_context_root(env, dirs, None).map_err(failed)?;
    let project = project.map(|root| root.to_string_lossy().into_owned());
    let filters = Filters {
        project_root: project.as_deref(),
        ..Default::default()
    };
    let chunks = engine
        .store
        .recall_chunks(&filters, None, None, 20)
        .map_err(failed)?;
    let mut found = None;
    for query in chunks.iter().filter_map(opening_words) {
        let request = ServiceRequest {
            query: query.clone(),
            top_k: 3,
            project_root: project.clone(),
            origin: "cli".into(),
            ..ServiceRequest::default()
        };
        // What a search records of itself is left out.
        let outcome = run_search(&engine.pipeline(), &request).map_err(failed)?;
        if let Some(why) = engine.refused() {
            return Err(Error::NeedsPython(why));
        }
        if let Some(top) = outcome.search.results.first() {
            let source = top.chunk.metadata.source_file.clone();
            found = Some([query, source, first_line(&top.chunk.content)]);
            break;
        }
    }
    // Closing a store with a model takes longer than ending the process.
    std::mem::forget(engine);
    Ok(found)
}

fn refused(error: OpenError) -> Error {
    match error {
        OpenError::NotConfigured => Error::Told("memtomem has no settings".into()),
        OpenError::NeedsPython(why) => Error::NeedsPython(why),
        OpenError::Core(error) => failed(error),
        OpenError::Store(mm_store::StoreError::NeedsPython(why)) => Error::NeedsPython(why),
        OpenError::Store(error) => failed(error),
    }
}

/// The lines a person wrote, without markup and, where there is more, frontmatter.
fn prose(content: &str) -> Vec<&str> {
    let lines: Vec<&str> = content
        .lines()
        .map(|line| py::strip(py::strip(line).trim_start_matches('#')))
        .filter(|line| !line.is_empty())
        .filter(|line| {
            ![">", "---", "```"]
                .iter()
                .any(|mark| line.starts_with(mark))
        })
        .collect();
    let field = |line: &str| {
        line.split_once(':').is_some_and(|(name, value)| {
            !name.is_empty()
                && name
                    .chars()
                    .all(|c| c.is_alphanumeric() || "_-".contains(c))
                && (value.is_empty() || value.starts_with(char::is_whitespace))
        })
    };
    let written: Vec<&str> = lines.iter().copied().filter(|line| !field(line)).collect();
    if written.is_empty() { lines } else { written }
}

fn opening_words(chunk: &Chunk) -> Option<String> {
    prose(&chunk.content).into_iter().find_map(|line| {
        let words: Vec<&str> = line
            .split_whitespace()
            .filter(|word| word.chars().any(char::is_alphanumeric))
            .take(5)
            .collect();
        (!words.is_empty()).then(|| words.join(" "))
    })
}

fn first_line(content: &str) -> String {
    let lines = prose(content);
    let text = if lines.is_empty() {
        py::strip(content).to_owned()
    } else {
        lines[..lines.len().min(2)].join(" ")
    };
    if text.chars().count() <= 100 {
        return text;
    }
    let short: String = text.chars().take(97).collect();
    format!("{}...", short.trim_end())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_reason_names_no_address() {
        let blocked = "could not download model.onnx for a/b: huggingface.co: io: refused";
        let reason = "the model host huggingface.co could not be reached";
        assert_eq!(plainly(blocked), reason);
        let status = "could not download x for a/b: the model server answered HTTP 403 for a/b/x";
        assert_eq!(plainly(status), "the model host answered HTTP 403");
        let proxy = "a URL such as http://u:secret@proxy:1 is wrong";
        assert_eq!(plainly(proxy), "a URL such as <address> is wrong");
    }

    #[test]
    fn the_words_of_a_memory_leave_its_markup_out() {
        let chunk = |content: &str| Chunk {
            content: content.into(),
            ..Chunk::default()
        };
        let note = "---\nname: tea\n---\n> quoted\n## We - drink green tea every day\nMore.";
        assert_eq!(
            opening_words(&chunk(note)).as_deref(),
            Some("We drink green tea every")
        );
        assert_eq!(first_line(note), "We - drink green tea every day More.");
        assert_eq!(
            opening_words(&chunk("name: tea")).as_deref(),
            Some("name: tea")
        );
        assert_eq!(opening_words(&chunk("---\n- !")), None);
        assert_eq!(
            first_line(&"x".repeat(101)),
            format!("{}...", "x".repeat(97))
        );
    }
}

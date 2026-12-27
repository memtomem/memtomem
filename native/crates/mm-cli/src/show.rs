//! `mm recall`, `mm status` and `mm config show`: commands that print what is there and change
//! nothing.

use crate::click::{Format, RecallArgs};
use crate::engine::{self, Engine};
use crate::output;
use crate::search::{Failure, write_log};
use crate::{empty, server};
use mm_core::config;
use mm_core::error::{Class, CoreError};
use mm_core::filter::{
    NamespaceFilter, ScopeFilter, SearchMetadataFilter, validate_scope_vocabulary,
};
use mm_core::isotime::civil_from_days;
use mm_core::masking::mask_secrets;
use mm_core::model::Chunk;
use mm_core::paths::{Env, py_path};
use mm_core::project_context::resolve_project_context_root;
use mm_core::py;
use mm_core::pyjson::{Val, dumps};
use mm_mcp::backend::{Backend, Failure as Refused};
use mm_mcp::dates::parse_recall_date;
use mm_mcp::json::Json;
use mm_mcp::tools::status;
use mm_store::Filters;

/// What a command prints on stdout and stderr.
/// What Python prints before it fails counts too.
type Shown = (String, String, Option<String>);

/// Prints and returns the exit code. `Err` means nothing was printed: Python has to run it.
fn finish(done: Result<Shown, Failure>, json: bool, log: &[String]) -> Result<i32, String> {
    match done {
        Ok((text, notice, failed)) => {
            write_log(log);
            if !notice.is_empty() {
                output::stderr(&notice);
            }
            let printed = output::stdout(&text);
            if let Some(message) = &failed {
                output::stderr(&format!("Error: {message}\n"));
            }
            Ok(i32::from(printed.is_err() || failed.is_some()))
        }
        Err(Failure::NeedsPython(why)) => Err(why),
        Err(Failure::Command { message, handled }) => {
            write_log(log);
            if handled && json {
                let mut line = String::from("{\"error\": ");
                py::push_json_str(&mut line, &message, true);
                let _ = output::stdout(&(line + "}\n"));
            } else {
                output::stderr(&format!("Error: {message}\n"));
            }
            Ok(1)
        }
    }
}

pub fn recall(args: &RecallArgs) -> Result<i32, String> {
    let mut log = Vec::new();
    let done = recalled(args, &mut log);
    finish(done, args.format == Format::Json, &log)
}

fn recalled(args: &RecallArgs, log: &mut Vec<String>) -> Result<Shown, Failure> {
    let bound = |text: &Option<String>, end| {
        let given = text.as_deref().filter(|text| !text.is_empty());
        let found = given.map(|text| parse_recall_date(text, end)).transpose();
        found.map_err(|text| Failure::from(CoreError::raised(Class::Value, text)))
    };
    let since = bound(&args.since, false)?;
    let until = bound(&args.until, true)?;
    let refused = |error| {
        let typed = args.scope.as_deref().unwrap_or("None");
        Failure::told(format!("invalid --scope value '{typed}': {error}"))
    };
    let scope = validate_scope_vocabulary(args.scope.as_deref()).map_err(refused)?;
    let scopes = ScopeFilter::parse(scope).map_err(refused)?;
    let env = Env::process();
    let config = engine::configuration(&env, log)?;
    let engine = Engine::open(env, config)?;
    let hidden = &engine.config.search.system_namespace_prefixes;
    let namespaces = NamespaceFilter::parse(args.namespace.as_deref(), hidden)
        .map_err(|error| Failure::defect(error.0))?;
    let dirs = &engine.config.indexing.project_memory_dirs;
    let project = resolve_project_context_root(&engine.env, dirs, scope)?
        .map(|root| root.into_os_string().into_string())
        .transpose()
        .map_err(|_| Failure::NeedsPython("the project path is not Unicode".into()))?;
    let dates = SearchMetadataFilter {
        created_from: since.map(|d| d.isoformat()),
        created_before: until.map(|d| d.isoformat()),
        ..Default::default()
    };
    let filters = Filters {
        namespace: namespaces.as_ref(),
        scope: scopes.as_ref(),
        project_root: project.as_deref(),
        metadata: Some(&dates),
        source_filter: args.source_filter.as_deref(),
    };
    let tags = args.tag_filter.as_deref();
    let store = &engine.store;
    let chunks = store.recall_chunks(&filters, tags, None, args.limit)?;
    log.extend(chunks.iter().flat_map(|c| c.warnings.iter().cloned()));
    let mut notice = String::new();
    if chunks.is_empty() && args.format != Format::Json {
        let typed = [
            ("--since", &args.since),
            ("--until", &args.until),
            ("--source-filter", &args.source_filter),
            ("--tag-filter", &args.tag_filter),
            ("--namespace", &args.namespace),
            ("--scope", &args.scope),
        ];
        let typed: Vec<_> = typed
            .iter()
            .filter_map(|(flag, value)| Some((*flag, value.as_deref()?)))
            .collect();
        let namespace = args.namespace.as_deref();
        let known = store.list_listed_namespaces()?;
        let why = empty::explain(namespace, &known, &typed, "-l");
        notice = output::yellow(&why) + "\n";
    }
    let (text, failed) = match args.format {
        Format::Json => (json(&chunks), None),
        Format::Plain => (plain(&chunks), None),
        _ => table(&chunks),
    };
    Ok((text, notice, failed))
}

fn json(chunks: &[Chunk]) -> String {
    let rows = chunks.iter().map(|c| {
        let field = |name: &str, text: &str| (name.to_owned(), Val::Str(text.to_owned()));
        Val::Dict(vec![
            field("id", &c.id),
            field("source", &py_path(&c.metadata.source_file)),
            field("content", &c.content),
            field("content_preview", py::head(&c.content, 200)),
            field("created_at", &c.created_at),
        ])
    });
    dumps(&Val::List(rows.collect()), Some(2), false) + "\n"
}

fn plain(chunks: &[Chunk]) -> String {
    let rows = chunks.iter().map(|c| {
        let source = py_path(&c.metadata.source_file);
        let content = py::head(&c.content, 200);
        format!("{source} ({})\n{content}\n\n", c.created_at)
    });
    rows.collect()
}

/// `_render_validity_window`.
fn window(from: Option<i64>, to: Option<i64>) -> Result<String, String> {
    let day = |unix: Option<i64>| match unix {
        None => Ok("∞".to_owned()),
        Some(unix) => match civil_from_days(unix.div_euclid(86_400)) {
            (y @ 1..=9999, m, d) => Ok(format!("{y:04}-{m:02}-{d:02}")),
            // Beyond the years of a C `int`, the C library fails before Python looks.
            (y, _, _) if i32::try_from(y - 1900).is_err() && cfg!(target_os = "macos") => {
                Err("[Errno 84] Value too large to be stored in data type".to_owned())
            }
            (y, _, _) if i32::try_from(y - 1900).is_err() => {
                Err("[Errno 75] Value too large for defined data type".to_owned())
            }
            (y, _, _) => Err(format!("year {y} is out of range")),
        },
    };
    Ok(format!("[{} → {}]", day(from)?, day(to)?))
}

fn table(chunks: &[Chunk]) -> (String, Option<String>) {
    let windowed = chunks.iter().any(|c| {
        let meta = &c.metadata;
        meta.valid_from_unix.is_some() || meta.valid_to_unix.is_some()
    });
    let (created, validity) = if windowed { (18, 26) } else { (25, 0) };
    let row = |source: &str, at: &str, valid: &str, content: &str| {
        let valid = py::ljust(valid, validity);
        format!(
            "{}{}{valid}{content}\n",
            py::ljust(source, 40),
            py::ljust(at, created)
        )
    };
    let title = if windowed { "Validity" } else { "" };
    let mut out = row("Source", "Created", title, "Content");
    out += &format!("{}\n", "-".repeat(if windowed { 100 } else { 80 }));
    for c in chunks {
        let mut source = py_path(&c.metadata.source_file);
        if source.chars().count() > 38 {
            source = format!("...{}", py::tail(&source, 35));
        }
        let at = py::head(&c.created_at, 16).replace('T', " ");
        let valid = if windowed {
            match window(c.metadata.valid_from_unix, c.metadata.valid_to_unix) {
                Ok(window) => window,
                Err(message) => return (out, Some(message)),
            }
        } else {
            String::new()
        };
        let content = py::head(&c.content, 40).replace('\n', " ");
        out += &row(&source, &at, &valid, &content);
    }
    let count = format!("\n{} chunk(s)\n", chunks.len());
    (out + &count, None)
}

pub fn status(json: bool) -> Result<i32, String> {
    let mut log = Vec::new();
    let done = reported(json, &mut log);
    finish(done, json, &log)
}

fn reported(json: bool, log: &mut Vec<String>) -> Result<Shown, Failure> {
    let env = Env::process();
    let config = engine::configuration(&env, log)?;
    let engine = Engine::open(env, config)?;
    let path = std::path::PathBuf::from(engine.store.path());
    let needs = |failure: Refused| match failure {
        Refused::NotServed(why) => Failure::NeedsPython(why),
        other => Failure::defect(other.reply()),
    };
    let mut report = server::opened(engine).status().map_err(needs)?;
    if let Json::Dict(items) = &mut report
        && let Some((_, Json::List(warnings))) = items.iter_mut().find(|(k, _)| k == "warnings")
    {
        warnings.extend(mm_mcp::server::concurrent_writers(&path, None));
    }
    let text = if json {
        report.dumps_indented()
    } else {
        status::render(&report, &status::home())
    };
    Ok((text + "\n", String::new(), None))
}

/// `Err` when Python would end with a traceback, which it shows better itself.
pub fn config(json: bool) -> Result<i32, String> {
    let env = Env::process();
    let load = config::load_to_show(&env);
    let loaded = load.config.map_err(|error| error.to_string())?;
    let dirs = config::check_relative_config_paths(&env, &loaded.sections);
    dirs.map_err(|error| error.to_string())?;
    // This command sets no logging up, so Python prints the lines without a mark.
    for warning in &load.warnings {
        output::stderr(&format!("{warning}\n"));
    }
    let line = |text: &str| py::scrub_text(text).into_owned();
    for d in &loaded.load_diagnostics {
        let (path, error) = (line(&d.path), line(&d.error));
        let text = match &d.section {
            None => format!(
                "warning: config file {path} could not be used — {error}; the whole file was \
                 ignored"
            ),
            Some(section) => format!(
                "warning: config section [{}] in {path} was rejected — {error}; that file's \
                 values for the section were ignored",
                line(section)
            ),
        };
        output::stderr(&format!("{}\n", output::yellow(&text)));
    }
    let shown = mask_secrets(&loaded.dumped, "");
    let text = if json {
        dumps(&spelled(&shown), Some(2), true) + "\n"
    } else {
        let mut out = String::new();
        for (section, fields) in shown.as_dict().unwrap_or_default() {
            out += &format!("\x1b[1m\n[{section}]\x1b[0m\n");
            for (name, value) in fields.as_dict().unwrap_or_default() {
                out += &format!("  {name} = {}\n", line(&value.py_str()));
            }
        }
        out
    };
    Ok(i32::from(output::stdout(&text).is_err()))
}

/// The values `json.dumps(default=str)` spells with `str`: a set.
fn spelled(value: &Val) -> Val {
    match value {
        Val::Set(_) => Val::Str(value.py_str()),
        Val::Dict(items) => {
            let items = items.iter().map(|(k, v)| (k.clone(), spelled(v)));
            Val::Dict(items.collect())
        }
        other => other.clone(),
    }
}

#[cfg(test)]
mod tests {
    use super::window;

    #[test]
    fn a_bound_past_the_years_of_python_is_an_error() {
        assert_eq!(window(None, Some(86_400)).unwrap(), "[∞ → 1970-01-02]");
        let year = |unix| window(Some(unix), None).unwrap_err();
        assert_eq!(year(1 << 40), "year 36812 is out of range");
        assert_eq!(year(-62_135_596_801), "year 0 is out of range");
    }
}

//! The parts of Click the `search` command shows: its option parser, usage errors and help page.

use mm_core::py;

/// How a command line ends before the command runs.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Stop {
    /// `--help`: this text on stdout, exit 0.
    Help(String),
    /// A usage error: this text on stderr, exit 2.
    Usage(String),
    /// Click accepts it and this program cannot; the reason.
    Unsupported(&'static str),
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SearchArgs {
    pub query: String,
    pub top_k: i64,
    pub source_filter: Option<String>,
    pub tag_filter: Option<String>,
    pub namespace: Option<String>,
    pub scope: Option<String>,
    pub as_of: Option<String>,
    pub format: Format,
    pub no_rerank: bool,
    pub translate: bool,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Format {
    Table,
    Json,
    Plain,
    Context,
    Smart,
}

const FORMATS: [(&str, Format); 5] = [
    ("table", Format::Table),
    ("json", Format::Json),
    ("plain", Format::Plain),
    ("context", Format::Context),
    ("smart", Format::Smart),
];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Param {
    TopK,
    SourceFilter,
    TagFilter,
    Namespace,
    Scope,
    AsOf,
    Format,
    Json,
    NoRerank,
    Translate,
    Help,
}

struct Opt {
    long: &'static str,
    short: Option<char>,
    takes_value: bool,
    param: Param,
}

const fn opt(long: &'static str, short: Option<char>, takes_value: bool, param: Param) -> Opt {
    Opt {
        long,
        short,
        takes_value,
        param,
    }
}

const OPTS: [Opt; 11] = [
    opt("--top-k", Some('k'), true, Param::TopK),
    opt("--source-filter", Some('s'), true, Param::SourceFilter),
    opt("--tag-filter", Some('t'), true, Param::TagFilter),
    opt("--namespace", Some('n'), true, Param::Namespace),
    opt("--scope", None, true, Param::Scope),
    opt("--as-of", None, true, Param::AsOf),
    opt("--format", None, true, Param::Format),
    opt("--json", None, false, Param::Json),
    opt("--no-rerank", None, false, Param::NoRerank),
    opt("--translate", None, true, Param::Translate),
    opt("--help", Some('h'), false, Param::Help),
];

/// Reads the arguments after `search`. `prog` is what the program was called as.
pub fn parse_search(prog: &str, args: &[String], columns: usize) -> Result<SearchArgs, Stop> {
    // Click attaches the command to these errors only, and prints the others without its usage.
    let usage = |message: String| {
        Stop::Usage(format!(
            "Usage: {prog} search [OPTIONS] QUERY\nTry '{prog} search --help' for help.\n\n\
             Error: {message}\n"
        ))
    };
    let bare = |message: String| Stop::Usage(format!("Error: {message}\n"));

    let mut given: Vec<(Param, String)> = Vec::new();
    let mut positional: Vec<&str> = Vec::new();
    let mut rest: std::collections::VecDeque<&str> = args.iter().map(String::as_str).collect();
    while let Some(arg) = rest.pop_front() {
        if arg == "--" {
            positional.extend(rest.drain(..));
            break;
        }
        if !arg.starts_with('-') || arg.len() == 1 {
            positional.push(arg);
            continue;
        }
        let (name, explicit) = match arg.split_once('=') {
            Some((name, value)) => (name, Some(value)),
            None => (arg, None),
        };
        let needs = |shown: &str| {
            bare(format!(
                "Option {} requires an argument.",
                py::repr_str(shown)
            ))
        };
        if let Some(found) = OPTS.iter().find(|o| o.long == name) {
            let value = match (found.takes_value, explicit) {
                (true, Some(value)) => value,
                (true, None) => rest.pop_front().ok_or_else(|| needs(name))?,
                (false, None) => "",
                (false, Some(_)) => {
                    return Err(bare(format!(
                        "Option {} does not take a value.",
                        py::repr_str(name)
                    )));
                }
            };
            given.push((found.param, value.to_owned()));
            continue;
        }
        if arg.starts_with("--") {
            let message = format!("No such option {}.", py::repr_str(name));
            return Err(usage(match close_matches(name).as_slice() {
                [] => message,
                [one] => format!("{message} Did you mean '{one}'?"),
                many => {
                    let many: Vec<_> = many.iter().map(|m| format!("'{m}'")).collect();
                    format!("{message} (Did you mean one of: {}?)", many.join(", "))
                }
            }));
        }
        let mut letters = arg[1..].chars();
        while let Some(letter) = letters.next() {
            let shown = format!("-{letter}");
            let Some(found) = OPTS.iter().find(|o| o.short == Some(letter)) else {
                return Err(usage(format!("No such option {}.", py::repr_str(&shown))));
            };
            if !found.takes_value {
                given.push((found.param, String::new()));
                continue;
            }
            let attached = letters.as_str();
            let value = if attached.is_empty() {
                rest.pop_front().ok_or_else(|| needs(&shown))?
            } else {
                attached
            };
            given.push((found.param, value.to_owned()));
            break;
        }
    }

    if given.iter().any(|(param, _)| *param == Param::Help) {
        return Err(Stop::Help(search_help(prog, columns)));
    }
    let mut parsed = SearchArgs {
        query: String::new(),
        top_k: 10,
        source_filter: None,
        tag_filter: None,
        namespace: None,
        scope: None,
        as_of: None,
        format: Format::Table,
        no_rerank: false,
        translate: false,
    };
    let mut as_json = false;
    // Click reads the parameters in the order they were first given, each at its last value.
    let mut read: Vec<Param> = Vec::new();
    for (param, _) in &given {
        if read.contains(param) {
            continue;
        }
        read.push(*param);
        let last = given.iter().rev().find(|(other, _)| other == param);
        let value = last.map(|(_, value)| value.clone()).unwrap_or_default();
        let invalid = |hint: &str, what: String| {
            usage(format!(
                "Invalid value for {hint}: {} {what}",
                py::repr_str(&value)
            ))
        };
        match param {
            Param::TopK => {
                parsed.top_k = match py::int_from_str(&value) {
                    Ok(k) => i64::try_from(k).map_err(|_| Stop::Unsupported(HUGE))?,
                    Err(py::IntError::TooLarge) => return Err(Stop::Unsupported(HUGE)),
                    Err(py::IntError::Invalid) => {
                        return Err(invalid(
                            "'--top-k' / '-k'",
                            "is not a valid integer.".into(),
                        ));
                    }
                };
            }
            Param::SourceFilter => parsed.source_filter = Some(value),
            Param::TagFilter => parsed.tag_filter = Some(value),
            Param::Namespace => parsed.namespace = Some(value),
            Param::Scope => parsed.scope = Some(value),
            Param::AsOf => parsed.as_of = Some(value),
            Param::Format => match FORMATS.iter().find(|(name, _)| *name == value) {
                Some((_, format)) => parsed.format = *format,
                None => {
                    let names: Vec<_> = FORMATS.iter().map(|(n, _)| format!("'{n}'")).collect();
                    return Err(invalid(
                        "'--format'",
                        format!("is not one of {}.", names.join(", ")),
                    ));
                }
            },
            Param::Json => as_json = true,
            Param::NoRerank => parsed.no_rerank = true,
            Param::Translate if value == "en" => parsed.translate = true,
            Param::Translate => return Err(invalid("'--translate'", "is not 'en'.".into())),
            Param::Help => {}
        }
    }
    let Some((query, extra)) = positional.split_first() else {
        return Err(usage("Missing argument 'QUERY'.".into()));
    };
    if !extra.is_empty() {
        let plural = if extra.len() == 1 { "" } else { "s" };
        return Err(usage(format!(
            "Got unexpected extra argument{plural} ({})",
            extra.join(" ")
        )));
    }
    parsed.query = (*query).to_owned();
    if as_json {
        parsed.format = Format::Json;
    }
    Ok(parsed)
}

const HUGE: &str = "a result count of more than 63 bits";

/// `difflib.get_close_matches(word, long_options)`, sorted.
fn close_matches(word: &str) -> Vec<&'static str> {
    let word: Vec<char> = word.chars().collect();
    let mut scored: Vec<(f64, &str)> = OPTS
        .iter()
        .map(|o| {
            let option: Vec<char> = o.long.chars().collect();
            let total = (option.len() + word.len()) as f64;
            (2.0 * matching(&option, &word) as f64 / total, o.long)
        })
        .filter(|(score, _)| *score >= 0.6)
        .collect();
    scored.sort_by(|a, b| b.0.total_cmp(&a.0).then(b.1.cmp(a.1)));
    scored.truncate(3);
    let mut names: Vec<_> = scored.into_iter().map(|(_, name)| name).collect();
    names.sort_unstable();
    names
}

/// The characters `difflib.SequenceMatcher` pairs up: the longest common block, the earliest of
/// equals, and the same again on each side of it.
fn matching(a: &[char], b: &[char]) -> usize {
    let (mut best_a, mut best_b, mut best) = (0, 0, 0);
    let mut ending = vec![0; b.len() + 1];
    for (i, x) in a.iter().enumerate() {
        let mut next = vec![0; b.len() + 1];
        for (j, y) in b.iter().enumerate() {
            if x == y {
                let length = ending[j] + 1;
                next[j + 1] = length;
                if length > best {
                    (best_a, best_b, best) = (i + 1 - length, j + 1 - length, length);
                }
            }
        }
        ending = next;
    }
    if best == 0 {
        return 0;
    }
    best + matching(&a[..best_a], &b[..best_b]) + matching(&a[best_a + best..], &b[best_b + best..])
}

/// Each option's column and its help. A soft hyphen marks where a word may also break.
const OPTIONS: &[(&str, &str)] = &[
    ("-k, --top-k INTEGER", "Number of results"),
    ("-s, --source-filter TEXT", "Source file filter"),
    (
        "-t, --tag-filter TEXT",
        "Tag filter (comma-\u{ad}separated)",
    ),
    (
        "-n, --namespace TEXT",
        "Namespace filter: single value, comma list (work,personal), or glob (proj:*) — the two spellings cannot be combined. When omitted, system namespaces (archive:*, agent-\u{ad}runtime:*) are hidden.",
    ),
    (
        "--scope TEXT",
        "Scope filter (ADR-0011): single value, comma list (``user,project_local``), or glob (``project_*``). When omitted, in-\u{ad}project searches return user + this project's tiers; out-\u{ad}of-\u{ad}project searches return user only.",
    ),
    (
        "--as-of TEXT",
        "Temporal bound (YYYY-\u{ad}MM-\u{ad}DD or YYYY-\u{ad}QN). Default = now. Filters validity windows and anchors time-\u{ad}decay scoring to that instant instead of the wall clock.",
    ),
    (
        "--format [table|json|plain|context|smart]",
        "Output format: table (aligned columns), json (machine-\u{ad}readable), plain (bare source+content lines), context (markdown 'Relevant Memories' block ready to paste into a prompt), smart (namespace-\u{ad}grouped, relevance-\u{ad}tiered truncation).  [default: table]",
    ),
    (
        "--json",
        "Output results as JSON (shorthand for --format json).",
    ),
    (
        "--no-rerank",
        "Skip cross-\u{ad}encoder reranking for this query (faster, lower precision; otherwise follows server config).",
    ),
    (
        "--translate [en]",
        "Search the original query and its English translation using the configured LLM.",
    ),
    ("-h, --help", "Show this message and exit."),
];

const EPILOG: &str = "  Examples:

    mm search \"payment timeout\"
    mm search \"onboarding flow\" --tag-filter onboarding --top-k 5
    mm search \"incident\" --scope project_shared --format context
    mm search \"캐시 무효화\" --translate en
";

/// The page `--help` prints on a terminal of this many columns.
fn search_help(prog: &str, columns: usize) -> String {
    const COLUMN: usize = 30;
    const GAP: usize = 2;
    let width = (columns.clamp(2, 80) - 2).max(50);
    let mut page = format!(
        "Usage: {prog} search [OPTIONS] QUERY\n\n  Search the knowledge base.\n\nOptions:\n"
    );
    let indent = " ".repeat(COLUMN + GAP + 2);
    for (option, help) in OPTIONS {
        page += &format!("  {option}");
        let length = option.chars().count();
        if length <= COLUMN {
            page += &" ".repeat(COLUMN + GAP - length);
        } else {
            page += &format!("\n{indent}");
        }
        page += &wrap(help, (width - COLUMN - GAP - 2).max(10)).join(&format!("\n{indent}"));
        page.push('\n');
    }
    page + "\n" + EPILOG
}

/// `textwrap.TextWrapper.wrap` for text whose break points are marked.
fn wrap(text: &str, width: usize) -> Vec<String> {
    let mut chunks: Vec<String> = Vec::new();
    for word in text.split(' ') {
        if word.is_empty() {
            // Two spaces in a row are one chunk.
            chunks.push("  ".into());
            continue;
        }
        if chunks.last().is_some_and(|last| last != "  ") {
            chunks.push(" ".into());
        }
        chunks.extend(word.split('\u{ad}').map(str::to_owned));
    }
    let mut lines = Vec::new();
    let mut line = String::new();
    let mut length = 0;
    for mut chunk in chunks {
        loop {
            let size = chunk.chars().count();
            if length + size <= width {
                break;
            }
            // A chunk no line can hold is cut where this line ends.
            if size > width {
                let head: String = chunk.chars().take(width - length).collect();
                chunk.drain(..head.len());
                line += &head;
            }
            lines.push(line.trim_end_matches(' ').to_owned());
            line.clear();
            length = 0;
        }
        if length == 0 && chunk.trim().is_empty() {
            continue;
        }
        length += chunk.chars().count();
        line += &chunk;
    }
    if !line.is_empty() {
        lines.push(line.trim_end_matches(' ').to_owned());
    }
    lines
}

//! The command line of `mm index`, read as Click reads it.

use crate::engine::namespace::is_writable;
use mm_core::filter::NamespaceFilter;
use mm_core::py;
use std::collections::VecDeque;

/// How a command line ends before the command runs.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Stop {
    /// `--help`: this text on stdout, exit 0.
    Help(String),
    /// A usage error: this text on stderr, exit 2.
    Usage(String),
}

#[derive(Debug, Clone, PartialEq)]
pub struct IndexArgs {
    /// `None` when no PATH was given: the current directory.
    pub path: Option<String>,
    pub recursive: bool,
    pub force: bool,
    pub reassign_namespaces: bool,
    pub namespace: Option<String>,
    pub debounce_window: Option<f64>,
    pub flush: bool,
    pub status: bool,
    pub json: bool,
    pub force_unsafe: bool,
}

impl Default for IndexArgs {
    fn default() -> Self {
        Self {
            path: None,
            recursive: true,
            force: false,
            reassign_namespaces: false,
            namespace: None,
            debounce_window: None,
            flush: false,
            status: false,
            json: false,
            force_unsafe: false,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Param {
    Recursive(bool),
    Force,
    Reassign,
    Namespace,
    Window,
    Flush,
    Status,
    Json,
    ForceUnsafe,
    Help,
}

const OPTS: [(&str, Option<char>, Param); 11] = [
    ("--recursive", None, Param::Recursive(true)),
    ("--no-recursive", None, Param::Recursive(false)),
    ("--force", None, Param::Force),
    ("--reassign-namespaces", None, Param::Reassign),
    ("--namespace", Some('n'), Param::Namespace),
    ("--debounce-window", None, Param::Window),
    ("--flush", None, Param::Flush),
    ("--status", None, Param::Status),
    ("--json", None, Param::Json),
    ("--force-unsafe", None, Param::ForceUnsafe),
    ("--help", Some('h'), Param::Help),
];

/// The help page as Click prints it on 80 columns or more.
const HELP: &str = include_str!("help.txt");

fn takes_value(param: Param) -> bool {
    matches!(param, Param::Namespace | Param::Window)
}

/// Click prints the usage line with most of its errors, and without it the ones of its option
/// parser about values.
struct Errors<'p>(&'p str);

impl Errors<'_> {
    fn usage(&self, message: impl std::fmt::Display) -> Stop {
        let prog = self.0;
        Stop::Usage(format!(
            "Usage: {prog} index [OPTIONS] [PATH]\nTry '{prog} index --help' for help.\n\n\
             Error: {message}\n"
        ))
    }

    fn unknown(&self, name: &str) -> Stop {
        let message = format!("No such option {}.", py::repr_str(name));
        let near = close_matches(name, OPTS.iter().map(|o| o.0));
        self.usage(match near.as_slice() {
            _ if !name.starts_with("--") => message,
            [] => message,
            [one] => format!("{message} Did you mean '{one}'?"),
            many => {
                let many: Vec<_> = many.iter().map(|m| format!("'{m}'")).collect();
                format!("{message} (Did you mean one of: {}?)", many.join(", "))
            }
        })
    }
}

/// Reads the arguments after `index`. `prog` is what the program was called as.
pub fn parse(prog: &str, args: &[String]) -> Result<IndexArgs, Stop> {
    let errors = Errors(prog);
    let mut given: Vec<(Param, String)> = Vec::new();
    let mut positional: Vec<&str> = Vec::new();
    let mut rest: VecDeque<&str> = args.iter().map(String::as_str).collect();
    let needs = |shown: &str| {
        let shown = py::repr_str(shown);
        Stop::Usage(format!("Error: Option {shown} requires an argument.\n"))
    };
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
        if let Some((_, _, param)) = OPTS.iter().find(|o| o.0 == name) {
            let value = match (takes_value(*param), explicit) {
                (true, Some(value)) => value,
                (true, None) => rest.pop_front().ok_or_else(|| needs(name))?,
                (false, None) => "",
                (false, Some(_)) => {
                    let name = py::repr_str(name);
                    return Err(Stop::Usage(format!(
                        "Error: Option {name} does not take a value.\n"
                    )));
                }
            };
            given.push((*param, value.to_owned()));
            continue;
        }
        if arg.starts_with("--") {
            return Err(errors.unknown(name));
        }
        let mut letters = arg[1..].chars();
        while let Some(letter) = letters.next() {
            let shown = format!("-{letter}");
            let Some((_, _, param)) = OPTS.iter().find(|o| o.1 == Some(letter)) else {
                return Err(errors.unknown(&shown));
            };
            if !takes_value(*param) {
                given.push((*param, String::new()));
                continue;
            }
            let attached = letters.as_str();
            let value = if attached.is_empty() {
                rest.pop_front().ok_or_else(|| needs(&shown))?
            } else {
                attached
            };
            given.push((*param, value.to_owned()));
            break;
        }
    }
    if given.iter().any(|(param, _)| *param == Param::Help) {
        return Err(Stop::Help(HELP.replace("{prog}", prog)));
    }

    let mut parsed = IndexArgs::default();
    let mut window = None;
    // Of an option given twice the last value counts, and only that one is judged.
    for (param, value) in given {
        match param {
            Param::Recursive(on) => parsed.recursive = on,
            Param::Force => parsed.force = true,
            Param::Reassign => parsed.reassign_namespaces = true,
            Param::Namespace => parsed.namespace = Some(value),
            Param::Window => window = Some(value),
            Param::Flush => parsed.flush = true,
            Param::Status => parsed.status = true,
            Param::Json => parsed.json = true,
            Param::ForceUnsafe => parsed.force_unsafe = true,
            Param::Help => {}
        }
    }
    if let Some(text) = window {
        let invalid =
            |what: String| errors.usage(format!("Invalid value for '--debounce-window': {what}"));
        let Some(seconds) = py::float_from_str(&text) else {
            let text = py::repr_str(&text);
            return Err(invalid(format!("{text} is not a valid float range.")));
        };
        if seconds < 0.0 {
            let seconds = py::repr_float(seconds);
            return Err(invalid(format!("{seconds} is not in the range x>=0.0.")));
        }
        parsed.debounce_window = Some(seconds);
    }
    if let Some((path, extra)) = positional.split_first() {
        if !extra.is_empty() {
            let plural = if extra.len() == 1 { "" } else { "s" };
            let extra = extra.join(" ");
            return Err(errors.usage(format!("Got unexpected extra argument{plural} ({extra})")));
        }
        parsed.path = Some((*path).to_owned());
    }
    combined(parsed, &errors)
}

/// The checks the command makes itself.
fn combined(mut args: IndexArgs, errors: &Errors) -> Result<IndexArgs, Stop> {
    let modes = [args.debounce_window.is_some(), args.flush, args.status];
    let any = modes.contains(&true);
    if modes.iter().filter(|on| **on).count() > 1 {
        return Err(
            errors.usage("--debounce-window, --flush, and --status are mutually exclusive.")
        );
    }
    if args.force_unsafe && any {
        return Err(errors.usage(
            "--force-unsafe only applies to direct indexing, not \
             --debounce-window / --flush / --status.",
        ));
    }
    if args.reassign_namespaces && args.namespace.is_some() {
        return Err(errors.usage(
            "--reassign-namespaces cannot be combined with --namespace: an explicit \
             namespace short-circuits the rules that reassignment exists to apply.",
        ));
    }
    if args.reassign_namespaces && any {
        return Err(errors.usage(
            "--reassign-namespaces only applies to direct indexing, not \
             --debounce-window / --flush / --status.",
        ));
    }
    args.namespace = args.namespace.filter(|ns| !ns.is_empty());
    if let Some(ns) = &args.namespace
        && (!is_writable(ns) || ns.strip_prefix("agent-runtime:").is_some_and(is_refused_id))
    {
        let why = refusal(ns);
        return Err(errors.usage(format!("Invalid value for '--namespace': {why}")));
    }
    Ok(args)
}

/// Why `validate_writable_namespace` refuses `ns`.
fn refusal(ns: &str) -> String {
    let shown = format!("invalid namespace {}", py::repr_str(ns));
    if py::strip(ns).is_empty() {
        return format!("{shown}: empty");
    }
    if let Some((head, _)) = ns.split_once('\0') {
        return format!(
            "{shown}: contains a NUL character. SQLite's LIKE reads a value only up to its first \
             NUL, so the default-search exclusion and namespace globs would compare this name as \
             {}.",
            py::repr_str(head)
        );
    }
    let segments: Vec<&str> = ns.split(':').collect();
    if segments[0] == "agent-runtime" {
        return agent_refusal(ns, &segments, &shown);
    }
    let read_as = match NamespaceFilter::parse(Some(ns), &[]) {
        Ok(filter) => filter.unwrap_or_default(),
        Err(invalid) => return format!("{shown}: {invalid}"),
    };
    let reading = if ns == "!system" {
        "the selector for every non-system namespace"
    } else if read_as.pattern.is_some() {
        "a glob pattern"
    } else if read_as.namespaces.len() > 1 {
        "a comma-separated list of namespaces"
    } else {
        "something other than this exact name"
    };
    format!(
        "{shown}: a search or recall would read it as {reading}, so nothing stored under it could \
         be found by name. Choose a name without ',' or '*' that is not '!system'."
    )
}

const SHAPE: &str =
    "must match [A-Za-z0-9._-]+ (no slash / backslash / whitespace / control chars)";

fn is_name(s: &str) -> bool {
    s.chars()
        .all(|c| c.is_ascii_alphanumeric() || "._-".contains(c))
}

/// What `validate_name` refuses of an agent id with allowed characters only.
fn is_refused_id(id: &str) -> bool {
    id.len() > 64 || id == "." || id.starts_with('-') || is_internal_artifact(id)
}

/// `validate_agent_id`, as a yes or no.
pub(crate) fn is_agent_id(id: &str) -> bool {
    !id.is_empty() && id != ".." && is_name(id) && !is_refused_id(id)
}

/// `validate_namespace`, the gate of a namespace a command writes under, as a yes or no.
pub(crate) fn is_plain_namespace(ns: &str) -> bool {
    let segments: Vec<&str> = ns.split(':').collect();
    let fits = |s: &&str| !matches!(*s, "" | "." | "..") && !s.starts_with('-') && is_name(s);
    ns.len() <= 256
        && segments.iter().all(fits)
        && (segments[0] != "agent-runtime"
            || matches!(segments.as_slice(), [_, id] if is_agent_id(id)))
}

/// `is_internal_artifact_dir`: `.<kind>-<owner>-<pid>-<hex>.tmp`.
fn is_internal_artifact(name: &str) -> bool {
    [("staging", 6), ("old", 6), ("migrate", 8)]
        .iter()
        .any(|(kind, digits)| {
            let parts = name
                .strip_prefix('.')
                .and_then(|n| n.strip_prefix(kind))
                .and_then(|n| n.strip_prefix('-'))
                .and_then(|n| n.strip_suffix(".tmp"))
                .and_then(|n| n.rsplit_once('-'))
                .and_then(|(n, hex)| Some((n.rsplit_once('-')?, hex)));
            parts.is_some_and(|((owner, pid), hex)| {
                !owner.is_empty()
                    && !pid.is_empty()
                    && pid.chars().all(|c| c.is_ascii_digit())
                    && hex.len() == *digits
                    && hex.chars().all(|c| matches!(c, '0'..='9' | 'a'..='f'))
            })
        })
}

fn agent_refusal(ns: &str, segments: &[&str], shown: &str) -> String {
    let length = ns.chars().count();
    if length > 256 {
        return format!("{shown}: length {length} exceeds 256");
    }
    for seg in segments {
        let quoted = py::repr_str(seg);
        if seg.is_empty() {
            return format!("{shown}: empty segment (leading / trailing / consecutive ':')");
        }
        if matches!(*seg, "." | "..") {
            return format!("{shown}: segment {quoted} is a reserved path token");
        }
        if seg.starts_with('-') {
            return format!("{shown}: segment {quoted} has a leading dash");
        }
        if !is_name(seg) {
            return format!("{shown}: segment {quoted} {SHAPE}");
        }
    }
    if segments.len() != 2 {
        return format!(
            "{shown}: ``agent-runtime:`` prefix requires exactly one trailing segment \
             (``agent-runtime:<agent_id>``); got {}",
            segments.len() - 1
        );
    }
    let id = segments[1];
    let quoted = py::repr_str(id);
    let why = if id.len() > 64 {
        format!("length {} exceeds 64", id.len())
    } else {
        "has the shape of an internal staging or move-aside directory, which every discovery walk \
         skips — an artifact created under it would be invisible to listing and unaddressable \
         for read or delete"
            .to_owned()
    };
    format!(
        "{shown}: agent-runtime segment {quoted} failed agent-id contract — invalid agent-id \
         {quoted}: {why}"
    )
}

/// How alike `difflib.SequenceMatcher` finds each name, those of at least `cutoff`, best first.
fn alike<'n>(word: &str, names: impl Iterator<Item = &'n str>, cutoff: f64) -> Vec<(f64, &'n str)> {
    let word: Vec<char> = word.chars().collect();
    let mut scored: Vec<(f64, &str)> = names
        .map(|name| {
            let letters: Vec<char> = name.chars().collect();
            let total = (letters.len() + word.len()) as f64;
            (2.0 * matching(&letters, &word) as f64 / total, name)
        })
        .filter(|(score, _)| *score >= cutoff)
        .collect();
    scored.sort_by(|a, b| b.0.total_cmp(&a.0).then(b.1.cmp(a.1)));
    scored
}

/// `difflib.get_close_matches(word, names)`, sorted.
pub fn close_matches<'n>(word: &str, names: impl Iterator<Item = &'n str>) -> Vec<&'n str> {
    let scored = alike(word, names, 0.6);
    let mut names: Vec<_> = scored.into_iter().take(3).map(|(_, name)| name).collect();
    names.sort_unstable();
    names
}

/// `difflib.get_close_matches(word, names, n=1, cutoff=cutoff)`.
pub fn closest<'n>(
    word: &str,
    names: impl Iterator<Item = &'n str>,
    cutoff: f64,
) -> Option<&'n str> {
    alike(word, names, cutoff).first().map(|(_, name)| *name)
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

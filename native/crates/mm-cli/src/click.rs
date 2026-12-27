//! The parts of Click the commands of this program show: its option parser and usage errors.

use mm_core::py;
use mm_index::cli::args::close_matches;

/// How a command line ends before the command runs.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Stop {
    /// `--help`: the page of the command on stdout, exit 0.
    Help,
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
    Since,
    Until,
    Limit,
    Json,
    NoRerank,
    Translate,
    ClaudeMcp,
    McpClient,
    Reconcile,
    Apply,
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

const SEARCH: [Opt; 10] = [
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
];

/// The options as they were given, and the other words.
type Given<'a> = (Vec<(Param, String)>, Vec<&'a str>);

/// How the errors of one command begin.
#[derive(Clone, Copy)]
struct Usage<'a> {
    prog: &'a str,
    command: &'a str,
    /// What follows the command in its usage line.
    takes: &'a str,
}

impl Usage<'_> {
    fn error(self, message: String) -> Stop {
        let Usage {
            prog,
            command,
            takes,
        } = self;
        Stop::Usage(format!(
            "Usage: {prog} {command} {takes}\nTry '{prog} {command} --help' for help.\n\n\
             Error: {message}\n"
        ))
    }

    fn invalid(self, hint: &str, value: &str, what: &str) -> Stop {
        let value = py::repr_str(value);
        self.error(format!("Invalid value for {hint}: {value} {what}"))
    }

    fn integer(self, hint: &str, value: &str) -> Result<i64, Stop> {
        match py::int_from_str(value) {
            Ok(k) => i64::try_from(k).map_err(|_| Stop::Unsupported(HUGE)),
            Err(py::IntError::TooLarge) => Err(Stop::Unsupported(HUGE)),
            Err(py::IntError::Invalid) => Err(self.invalid(hint, value, "is not a valid integer.")),
        }
    }

    fn format(self, value: &str, known: &[(&str, Format)]) -> Result<Format, Stop> {
        self.choice("'--format'", value, known)
    }

    fn choice<T: Copy>(self, hint: &str, value: &str, known: &[(&str, T)]) -> Result<T, Stop> {
        let found = known.iter().find(|(name, _)| *name == value);
        found.map(|(_, meant)| *meant).ok_or_else(|| {
            let names: Vec<_> = known.iter().map(|(n, _)| format!("'{n}'")).collect();
            let what = format!("is not one of {}.", names.join(", "));
            self.invalid(hint, value, &what)
        })
    }

    fn no_words(self, words: &[&str]) -> Result<(), Stop> {
        let plural = match words.len() {
            0 => return Ok(()),
            1 => "",
            _ => "s",
        };
        let words = words.join(" ");
        Err(self.error(format!("Got unexpected extra argument{plural} ({words})")))
    }
}

/// Click reads the parameters in the order they were first given, each at its last value.
fn settled(given: &[(Param, String)]) -> Vec<(Param, &str)> {
    let mut read: Vec<(Param, &str)> = Vec::new();
    for (param, value) in given {
        match read.iter_mut().find(|(known, _)| known == param) {
            Some((_, last)) => *last = value,
            None => read.push((*param, value)),
        }
    }
    read
}

fn split<'a>(usage: Usage, opts: &[Opt], args: &'a [String]) -> Result<Given<'a>, Stop> {
    // Click attaches the command to these errors only, and prints the others without its usage.
    let usage = |message| usage.error(message);
    let bare = |message: String| Stop::Usage(format!("Error: {message}\n"));

    let mut given: Vec<(Param, String)> = Vec::new();
    let mut positional: Vec<&str> = Vec::new();
    let mut help = false;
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
        let no_value = || {
            bare(format!(
                "Option {} does not take a value.",
                py::repr_str(name)
            ))
        };
        if name == "--help" {
            if explicit.is_some() {
                return Err(no_value());
            }
            help = true;
            continue;
        }
        if let Some(found) = opts.iter().find(|o| o.long == name) {
            let value = match (found.takes_value, explicit) {
                (true, Some(value)) => value,
                (true, None) => rest.pop_front().ok_or_else(|| needs(name))?,
                (false, None) => "",
                (false, Some(_)) => return Err(no_value()),
            };
            given.push((found.param, value.to_owned()));
            continue;
        }
        if arg.starts_with("--") {
            let message = format!("No such option {}.", py::repr_str(name));
            return Err(usage(
                match close_matches(name, opts.iter().map(|o| o.long).chain(["--help"])).as_slice()
                {
                    [] => message,
                    [one] => format!("{message} Did you mean '{one}'?"),
                    many => {
                        let many: Vec<_> = many.iter().map(|m| format!("'{m}'")).collect();
                        format!("{message} (Did you mean one of: {}?)", many.join(", "))
                    }
                },
            ));
        }
        let mut letters = arg[1..].chars();
        while let Some(letter) = letters.next() {
            let shown = format!("-{letter}");
            if letter == 'h' {
                help = true;
                continue;
            }
            let Some(found) = opts.iter().find(|o| o.short == Some(letter)) else {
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

    if help {
        return Err(Stop::Help);
    }
    Ok((given, positional))
}

/// Reads the arguments after `search`. `prog` is what the program was called as.
pub fn parse_search(prog: &str, args: &[String]) -> Result<SearchArgs, Stop> {
    let usage = Usage {
        prog,
        command: "search",
        takes: "[OPTIONS] QUERY",
    };
    let (given, positional) = split(usage, &SEARCH, args)?;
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
    for (param, value) in settled(&given) {
        let text = || Some(value.to_owned());
        match param {
            Param::TopK => parsed.top_k = usage.integer("'--top-k' / '-k'", value)?,
            Param::SourceFilter => parsed.source_filter = text(),
            Param::TagFilter => parsed.tag_filter = text(),
            Param::Namespace => parsed.namespace = text(),
            Param::Scope => parsed.scope = text(),
            Param::AsOf => parsed.as_of = text(),
            Param::Format => parsed.format = usage.format(value, &FORMATS)?,
            Param::Json => as_json = true,
            Param::NoRerank => parsed.no_rerank = true,
            Param::Translate if value == "en" => parsed.translate = true,
            Param::Translate => {
                return Err(usage.invalid("'--translate'", value, "is not 'en'."));
            }
            _ => {}
        }
    }
    let Some((query, extra)) = positional.split_first() else {
        return Err(usage.error("Missing argument 'QUERY'.".into()));
    };
    usage.no_words(extra)?;
    parsed.query = (*query).to_owned();
    if as_json {
        parsed.format = Format::Json;
    }
    Ok(parsed)
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct RecallArgs {
    pub since: Option<String>,
    pub until: Option<String>,
    pub limit: i64,
    pub source_filter: Option<String>,
    pub tag_filter: Option<String>,
    pub namespace: Option<String>,
    pub scope: Option<String>,
    pub format: Format,
}

const RECALL: [Opt; 9] = [
    opt("--since", None, true, Param::Since),
    opt("--until", None, true, Param::Until),
    opt("--limit", Some('l'), true, Param::Limit),
    opt("--source-filter", Some('s'), true, Param::SourceFilter),
    opt("--tag-filter", Some('t'), true, Param::TagFilter),
    opt("--namespace", Some('n'), true, Param::Namespace),
    opt("--scope", None, true, Param::Scope),
    opt("--format", None, true, Param::Format),
    opt("--json", None, false, Param::Json),
];

pub fn parse_recall(prog: &str, args: &[String]) -> Result<RecallArgs, Stop> {
    let usage = Usage {
        prog,
        command: "recall",
        takes: "[OPTIONS]",
    };
    let (given, words) = split(usage, &RECALL, args)?;
    let mut parsed = RecallArgs {
        since: None,
        until: None,
        limit: 20,
        source_filter: None,
        tag_filter: None,
        namespace: None,
        scope: None,
        format: Format::Table,
    };
    let mut as_json = false;
    for (param, value) in settled(&given) {
        let text = || Some(value.to_owned());
        match param {
            Param::Since => parsed.since = text(),
            Param::Until => parsed.until = text(),
            Param::Limit => parsed.limit = usage.integer("'--limit' / '-l'", value)?,
            Param::SourceFilter => parsed.source_filter = text(),
            Param::TagFilter => parsed.tag_filter = text(),
            Param::Namespace => parsed.namespace = text(),
            Param::Scope => parsed.scope = text(),
            Param::Format => parsed.format = usage.format(value, &FORMATS[..3])?,
            Param::Json => as_json = true,
            _ => {}
        }
    }
    usage.no_words(&words)?;
    if as_json {
        parsed.format = Format::Json;
    }
    Ok(parsed)
}

/// The arguments of a command that only chooses between a table and JSON: whether it is JSON.
pub fn parse_shown(prog: &str, command: &str, args: &[String]) -> Result<bool, Stop> {
    const SHOWN: [Opt; 2] = [
        opt("--format", None, true, Param::Format),
        opt("--json", None, false, Param::Json),
    ];
    let usage = Usage {
        prog,
        command,
        takes: "[OPTIONS]",
    };
    let (given, words) = split(usage, &SHOWN, args)?;
    let mut json = false;
    for (param, value) in settled(&given) {
        if param == Param::Format {
            json |= usage.format(value, &FORMATS[..2])? == Format::Json;
        } else {
            json = true;
        }
    }
    usage.no_words(&words)?;
    Ok(json)
}

/// The agent whose settings `doctor` looks at.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Client {
    Claude,
    Agy,
    Codex,
}

/// Which of two registrations stays.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Keep {
    Manual,
    Plugin,
}

pub struct DoctorArgs {
    pub client: Option<Client>,
    pub reconcile: Option<Keep>,
    pub apply: bool,
    pub json: bool,
}

/// Reads the arguments after `doctor`.
pub fn parse_doctor(prog: &str, args: &[String]) -> Result<DoctorArgs, Stop> {
    const DOCTOR: [Opt; 5] = [
        opt("--claude-mcp", None, false, Param::ClaudeMcp),
        opt("--mcp-client", None, true, Param::McpClient),
        opt("--reconcile", None, true, Param::Reconcile),
        opt("--apply", None, false, Param::Apply),
        opt("--json", None, false, Param::Json),
    ];
    let usage = Usage {
        prog,
        command: "doctor",
        takes: "[OPTIONS]",
    };
    let (given, words) = split(usage, &DOCTOR, args)?;
    let (mut claude, mut client, mut reconcile) = (false, None, None);
    let (mut apply, mut json) = (false, false);
    for (param, value) in settled(&given) {
        match param {
            Param::ClaudeMcp => claude = true,
            Param::McpClient => {
                let known = [
                    ("claude", Client::Claude),
                    ("agy", Client::Agy),
                    ("codex", Client::Codex),
                ];
                client = Some(usage.choice("'--mcp-client'", value, &known)?);
            }
            Param::Reconcile => {
                let known = [("keep-manual", Keep::Manual), ("keep-plugin", Keep::Plugin)];
                reconcile = Some(usage.choice("'--reconcile'", value, &known)?);
            }
            Param::Apply => apply = true,
            _ => json = true,
        }
    }
    usage.no_words(&words)?;
    let refuse = |text: &str| Err(usage.error(text.into()));
    if claude && client.is_some() {
        return refuse("Use either --claude-mcp or --mcp-client.");
    }
    let client = if claude { Some(Client::Claude) } else { client };
    if reconcile.is_some() && client.is_none() {
        return refuse("--reconcile requires --mcp-client or --claude-mcp.");
    }
    if apply && reconcile.is_none() {
        return refuse("--apply requires --reconcile.");
    }
    Ok(DoctorArgs {
        client,
        reconcile,
        apply,
        json,
    })
}

/// The words after `config set`: the key and the value.
pub fn parse_set(prog: &str, args: &[String]) -> Result<[String; 2], Stop> {
    let usage = Usage {
        prog,
        command: "config set",
        takes: "[OPTIONS] KEY VALUE",
    };
    let (_, words) = split(usage, &[], args)?;
    match words.as_slice() {
        [] => Err(usage.error("Missing argument 'KEY'.".into())),
        [_] => Err(usage.error("Missing argument 'VALUE'.".into())),
        [key, value] => Ok([(*key).to_owned(), (*value).to_owned()]),
        [_, _, more @ ..] => usage.no_words(more).map(|()| Default::default()),
    }
}

/// The keys after `config unset`.
pub fn parse_unset(prog: &str, args: &[String]) -> Result<Vec<String>, Stop> {
    let usage = Usage {
        prog,
        command: "config unset",
        takes: "[OPTIONS] KEYS...",
    };
    let (_, words) = split(usage, &[], args)?;
    if words.is_empty() {
        return Err(usage.error("Missing argument 'KEYS...'.".into()));
    }
    Ok(words.into_iter().map(str::to_owned).collect())
}

const HUGE: &str = "a result count of more than 63 bits";

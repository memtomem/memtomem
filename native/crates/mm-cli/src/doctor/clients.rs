//! `_claude_mcp.py` and `_mcp_coexistence.py`: which memtomem servers the settings of an agent
//! start, and the one edit that leaves a single one of them.
//!
//! The command of a registration is read and never run. What an agent knows of its plugins is
//! asked of its own command line, with a fixed one.

use super::report::{Report, string};
use super::{Dict, text};
use crate::click::{Client, Keep};
use crate::handoff::collected;
use mm_core::error::CoreError;
use mm_core::paths::{Env, expanduser_in, py_path, resolve};
use mm_core::py;
use mm_core::pyjson::{self, Val, dumps, get};
use mm_index::text::pyval::PyVal;
use mm_index::text::{splitlines_keepends, toml};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::time::Duration;

const SERVER: &str = "memtomem-server";
/// `_claude_plugin_contract.py`: what the published plugin starts.
const PLUGIN_ARGS: [&str; 5] = [
    "--python",
    "3.12",
    "--from",
    concat!("memtomem[onnx]==", env!("CARGO_PKG_VERSION")),
    SERVER,
];
const PLUGIN_ENV: [(&str, &str); 3] = [
    ("MEMTOMEM_TOOL_MODE", "core"),
    ("MEMTOMEM_EXTRA_TOOLS", "mem_update_coverage"),
    ("ORT_DISABLE_TELEMETRY", "1"),
];

/// An exception inside an inspection, which ends it.
struct Failed;

impl From<CoreError> for Failed {
    fn from(_: CoreError) -> Self {
        Failed
    }
}

impl From<std::io::Error> for Failed {
    fn from(_: std::io::Error) -> Self {
        Failed
    }
}

type Tried<T> = Result<T, Failed>;

/// A server's command and arguments.
type Launch = (String, Vec<String>);

pub fn examine(client: Client, keep: Option<Keep>, apply: bool) -> Result<Report, String> {
    let env = Env::process();
    let inspect = || match client {
        Client::Claude => inspect_claude(&env, false),
        _ => inspect_host(&env, client == Client::Codex),
    };
    let mut report = inspect();
    let Some(keep) = keep else {
        return Ok(report);
    };
    if reconcile(&mut report, client, keep, apply).is_err() {
        report.unknown(
            "Reconciliation refused: configuration is ambiguous, changed, or not safely writable. \
             No further edits made.",
        );
    }
    if report.has("reconcile_applied") {
        let receipt = report.findings.into_iter().filter(|finding| {
            string(finding, "code").is_some_and(|code| code.starts_with("reconcile_"))
        });
        let receipt: Vec<Dict> = receipt.collect();
        report = inspect();
        report.findings.extend(receipt);
    }
    Ok(report)
}

/// `Path.exists()`.
fn exists(path: &Path) -> bool {
    path.exists()
}

fn path(value: &str) -> PathBuf {
    PathBuf::from(py_path(value))
}

fn shown(path: &Path) -> String {
    path.to_string_lossy().into_owned()
}

/// `json.loads(raw.decode("utf-8"))` when it is an object in which no key comes twice.
fn plain_object(raw: Vec<u8>) -> Option<Dict> {
    let raw = String::from_utf8(raw).ok()?;
    match pyjson::loads_unique(&raw)? {
        Val::Dict(items) => Some(items),
        _ => None,
    }
}

/// `_object`.
fn object(path: &Path, report: &mut Report, label: &str, required: bool) -> Dict {
    match std::fs::read(path) {
        Ok(raw) => {
            report.snapshot(path, Some(raw.clone()));
            if let Some(items) = plain_object(raw) {
                return items;
            }
        }
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            report.snapshot(path, None);
            if required || path.is_symlink() {
                report.unknown(&format!("{label}: configuration is missing."));
            }
            return Dict::new();
        }
        Err(_) => {}
    }
    report.unknown(&format!(
        "{label}: configuration could not be read as a JSON object."
    ));
    Dict::new()
}

/// A TOML value as far as these checks look at it: a date and a wide number are neither text nor
/// a table.
fn plain(value: &PyVal) -> Val {
    match value {
        PyVal::None => Val::None,
        PyVal::Bool(b) => Val::Bool(*b),
        PyVal::Int(digits) => digits
            .parse()
            .map_or_else(|_| Val::Path(digits.clone()), Val::Int),
        PyVal::Float(f) => Val::Float(*f),
        PyVal::Str(text) => Val::Str(text.clone()),
        PyVal::Temporal(text) => Val::Path(text.clone()),
        PyVal::Bytes(_) | PyVal::Opaque => Val::Path(String::new()),
        PyVal::List(items) => Val::List(items.iter().map(plain).collect()),
        PyVal::Dict(items) => {
            let items = items.entries.iter().filter_map(|(key, value)| match key {
                PyVal::Str(key) => Some((key.clone(), plain(value))),
                _ => None,
            });
            Val::Dict(items.collect())
        }
    }
}

fn toml_object(text: &str) -> Option<Dict> {
    match plain(&toml::loads(text).ok()?) {
        Val::Dict(items) => Some(items),
        _ => None,
    }
}

/// `_toml`.
fn toml_file(path: &Path, report: &mut Report) -> Dict {
    match std::fs::read(path) {
        Ok(raw) => {
            report.snapshot(path, Some(raw.clone()));
            let read = String::from_utf8(raw).ok();
            if let Some(items) = read.and_then(|raw| toml_object(&raw)) {
                return items;
            }
        }
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            report.snapshot(path, None);
            if path.is_symlink() {
                report.unknown("Codex configuration is a broken symlink.");
            }
            return Dict::new();
        }
        Err(_) => {}
    }
    report.unknown("Codex configuration could not be read as TOML.");
    Dict::new()
}

/// `_mapping`.
fn mapping(data: &Dict, key: &str, report: &mut Report, label: &str) -> Dict {
    match get(data, key) {
        None => Dict::new(),
        Some(Val::Dict(items)) => items.clone(),
        Some(_) => {
            report.unknown(&format!("{label}: {key} must be an object."));
            Dict::new()
        }
    }
}

/// `_names`.
fn names(data: &Dict, key: &str, report: &mut Report) -> Vec<String> {
    let listed = match get(data, key) {
        None => return Vec::new(),
        Some(Val::List(items)) => strings(items),
        Some(_) => None,
    };
    listed.unwrap_or_else(|| {
        report.unknown(&format!(
            "Claude configuration: {key} must be a list of names."
        ));
        Vec::new()
    })
}

fn strings(items: &[Val]) -> Option<Vec<String>> {
    let text = |item: &Val| match item {
        Val::Str(text) => Some(text.clone()),
        _ => None,
    };
    items.iter().map(text).collect()
}

/// `PureWindowsPath(value).name.casefold().removesuffix(".exe")`.
fn basename(value: &str) -> String {
    let separator = |c| matches!(c, '/' | '\\');
    let mut rest = value;
    let mut chars = value.chars();
    let shared = value.len() > 2
        && value.starts_with(separator)
        && value[1..].starts_with(separator)
        && !value[2..].starts_with(separator);
    if !shared && chars.next().is_some() && chars.next() == Some(':') {
        rest = chars.as_str();
    }
    // The server and the share of a UNC path are its drive.
    let parts = rest
        .split(separator)
        .filter(|part| !part.is_empty() && *part != ".");
    let name = parts.skip(if shared { 2 } else { 0 }).last().unwrap_or("");
    let name = py::casefold(name);
    name.strip_suffix(".exe")
        .map_or(name.clone(), str::to_owned)
}

/// Whether `word` stands in `token` with none of the letters `inside` takes on either side.
fn stands_in(token: &str, word: &str, inside: impl Fn(char) -> bool) -> bool {
    token.match_indices(word).any(|(at, _)| {
        !token[..at].ends_with(&inside) && !token[at + word.len()..].starts_with(&inside)
    })
}

/// Whether an entry starts the MCP server of this executable, under any of its names.
fn starts_own(entry: &Dict) -> bool {
    let Some(command) = string(entry, "command") else {
        return false;
    };
    let serves = matches!(get(entry, "args"), Some(Val::List(args))
        if matches!(args.first(), Some(Val::Str(word)) if word == "serve-stdio"));
    let named = match basename(command).as_str() {
        SERVER => true,
        "mm" | "memtomem" => serves,
        _ => false,
    };
    if !named {
        return false;
    }
    let found = if Path::new(command).is_absolute() {
        Some(path(command))
    } else {
        which(command)
    };
    let real = |path: PathBuf| std::fs::canonicalize(path).ok();
    let (Some(found), Some(own)) = (
        found.and_then(real),
        std::env::current_exe().ok().and_then(real),
    ) else {
        return false;
    };
    // The installer copies the program where Windows makes no links.
    found == own
        || (cfg!(windows)
            && std::fs::metadata(&found).ok().map(|m| m.len())
                == std::fs::metadata(&own).ok().map(|m| m.len())
            && std::fs::read(&found).ok() == std::fs::read(&own).ok())
}

/// `_candidate`.
fn is_candidate(name: &str, entry: &Dict) -> bool {
    let names_server = |token: &Val| {
        let Val::Str(token) = token else {
            return false;
        };
        let dotted = |c| py::is_word(c) || matches!(c, '.' | '-');
        basename(token) == SERVER
            || stands_in(token, "memtomem.server", dotted)
            || stands_in(token, "memtomem.server.__main__", dotted)
            || stands_in(token, SERVER, |c| py::is_word(c) || c == '-')
    };
    name == "memtomem"
        || starts_own(entry)
        || get(entry, "command").is_some_and(names_server)
        || matches!(get(entry, "args"), Some(Val::List(args)) if args.iter().any(names_server))
}

/// `_has_tool_policy`.
fn has_tool_policy(entry: &Dict) -> bool {
    ["enabled_tools", "disabled_tools"]
        .iter()
        .any(|key| get(entry, key).is_some())
}

/// `python(?:\d+(?:\.\d+)*)?`.
fn is_python(name: &str) -> bool {
    name.strip_prefix("python").is_some_and(|version| {
        let digits = |part: &str| !part.is_empty() && part.chars().all(|c| c.is_ascii_digit());
        version.is_empty() || version.split('.').all(digits)
    })
}

/// `_launch`: the command of an entry that is known to start this server.
fn launch(entry: &Dict) -> Option<Launch> {
    let command = string(entry, "command").filter(|command| !command.is_empty())?;
    let args = match get(entry, "args") {
        None => Vec::new(),
        Some(Val::List(args)) => strings(args)?,
        Some(_) => return None,
    };
    let env = match get(entry, "env") {
        None => true,
        Some(Val::Dict(env)) => env.iter().all(|(_, value)| matches!(value, Val::Str(_))),
        Some(_) => false,
    };
    let stdio = get(entry, "type").is_none_or(|kind| matches!(kind, Val::Str(k) if k == "stdio"));
    if !env || !stdio || command.contains("${") || args.iter().any(|arg| arg.contains("${")) {
        return None;
    }
    let base = basename(command);
    let known = base == SERVER
        || (matches!(base.as_str(), "uv" | "uvx") && args.iter().any(|arg| arg == SERVER))
        || (is_python(&base)
            && args
                .windows(2)
                .any(|pair| pair == ["-m", "memtomem.server"]))
        || starts_own(entry);
    known.then(|| (command.to_owned(), args))
}

/// `coverage_warning`.
fn coverage_warning(entry: &Dict, place: &str, codex_name: Option<&str>) -> Option<String> {
    const TOOL: &str = "mem_update_coverage";
    let extra = match get(entry, "env") {
        None => "",
        Some(Val::Dict(env)) => match get(env, "MEMTOMEM_EXTRA_TOOLS") {
            None => "",
            Some(Val::Str(extra)) => extra,
            Some(_) => return None,
        },
        Some(_) => return None,
    };
    if extra.split(',').any(|name| py::strip(name) == TOOL) {
        return None;
    }
    let fix = match codex_name {
        None => format!("Add \"MEMTOMEM_EXTRA_TOOLS\": \"{TOOL}\" to this entry's env"),
        Some(name) => {
            let bare = |b: u8| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-');
            let plain = !name.is_empty() && name.bytes().all(bare);
            let name = if plain { name } else { "<server>" };
            format!("Set MEMTOMEM_EXTRA_TOOLS = \"{TOOL}\" in [mcp_servers.{name}.env]")
        }
    };
    Some(format!(
        "{place}: this entry does not explicitly list {TOOL}. {fix} or append the tool name to \
         the existing comma-separated list. Inherited settings or full tool mode may already \
         expose the tool."
    ))
}

/// `shutil.which`.
fn which(name: &str) -> Option<PathBuf> {
    let path = std::env::var_os("PATH")?;
    let names: Vec<String> = if cfg!(windows) {
        let kinds = std::env::var("PATHEXT").unwrap_or_else(|_| ".COM;.EXE;.BAT;.CMD".into());
        kinds
            .split(';')
            .map(|kind| format!("{name}{kind}"))
            .collect()
    } else {
        vec![name.to_owned()]
    };
    std::env::split_paths(&path)
        .flat_map(|dir| names.iter().map(move |name| dir.join(name)))
        .find(|path| crate::handoff::is_program(path))
}

/// The rows of `<client> plugin list --json`, and whether it said anything on stderr. `None` when
/// they cannot be had.
fn plugin_list(client: &str, cwd: &Path) -> Option<(Val, bool)> {
    let program = std::path::absolute(which(client)?).ok()?;
    let mut command = Command::new(program);
    command.args(["plugin", "list", "--json"]).current_dir(cwd);
    let (code, stdout, stderr) = collected(command, Duration::from_secs(10)).ok()?;
    if code != 0 {
        return None;
    }
    let (stdout, stderr) = (
        String::from_utf8(stdout).ok()?,
        String::from_utf8(stderr).ok()?,
    );
    let rows = pyjson::loads_replacing(&stdout).ok()?.0;
    Some((rows, !py::strip(&stderr).is_empty()))
}

fn objects(rows: &Val) -> Option<Vec<Dict>> {
    let Val::List(rows) = rows else {
        return None;
    };
    rows.iter()
        .map(|row| row.as_dict().map(<[_]>::to_vec))
        .collect()
}

fn priority(scope: &str) -> Option<usize> {
    ["user", "project", "local"]
        .iter()
        .position(|s| *s == scope)
}

/// `_effective_plugins`.
fn effective_plugins(cwd: &Path, report: &mut Report) -> Tried<Vec<Dict>> {
    let rows = plugin_list("claude", cwd).and_then(|(rows, _)| objects(&rows));
    let Some(rows) = rows else {
        report.unknown("Claude plugin inventory unavailable; check `claude plugin list --json`.");
        return Ok(Vec::new());
    };
    let mut selected: Vec<(String, usize, Dict)> = Vec::new();
    for row in rows {
        let Some(id) = string(&row, "id").map(str::to_owned) else {
            report.unknown("Claude plugin inventory has an unsupported identity format.");
            continue;
        };
        let (name, market) = id.split_once('@').unwrap_or((&id, ""));
        if name != "memtomem" {
            continue;
        }
        let known = |b: u8| b.is_ascii_alphanumeric() || matches!(b, b'.' | b'_' | b'-');
        if market.is_empty() || !market.bytes().all(known) {
            report
                .unknown("memtomem plugin identity cannot be safely used in remediation commands.");
            continue;
        }
        let scope = string(&row, "scope").and_then(priority);
        let (Some(rank), Some(Val::Bool(_))) = (scope, get(&row, "enabled")) else {
            report.unknown("memtomem plugin enablement or scope could not be resolved.");
            continue;
        };
        if rank != 0 {
            let project = string(&row, "projectPath").filter(|path| Path::new(path).is_absolute());
            let Some(project) = project else {
                report.unknown("memtomem plugin project scope has no absolute project path.");
                continue;
            };
            let project = resolve(&path(project))?;
            if project != cwd {
                if cwd.starts_with(&project) {
                    report.unknown(
                        "Parent-scoped memtomem plugin exists; run the check at its project root.",
                    );
                }
                continue;
            }
        }
        match selected.iter_mut().find(|(known, ..)| *known == id) {
            None => selected.push((id, rank, row)),
            Some((_, held, previous)) if rank > *held => (*held, *previous) = (rank, row),
            Some((_, held, previous)) => {
                if rank == *held && !Val::Dict(row).py_eq(&Val::Dict(previous.clone())) {
                    report.unknown(
                        "Conflicting install records exist for the same memtomem plugin scope.",
                    );
                }
            }
        }
    }
    Ok(selected.into_iter().map(|(.., row)| row).collect())
}

/// `_is_directory_marketplace_plugin`: whether the plugin is, or may be, one that lies in a
/// directory of the user. `markets` holds what was read before.
fn from_directory(
    row: &Dict,
    markets: &mut Option<Option<Dict>>,
    config_dir: &Path,
    report: &mut Report,
) -> bool {
    const LOCAL: &str = "memtomem plugin is read from a local directory marketplace; manage its \
                         MCP configuration manually and verify `/mcp`.";
    let told = match get(row, "readFromFolder") {
        None | Some(Val::None) => false,
        Some(Val::Str(folder)) => !py::strip(folder).is_empty(),
        Some(_) => true,
    };
    if told {
        report.unknown(LOCAL);
        return true;
    }
    let markets = markets.get_or_insert_with(|| {
        let mut part = Report::default();
        let file = config_dir.join("plugins/known_marketplaces.json");
        let data = object(&file, &mut part, "Claude marketplaces", false);
        report.take(part).then_some(data)
    });
    let Some(markets) = markets else {
        return true;
    };
    let market = string(row, "id").and_then(|id| id.split_once('@'));
    let entry = match market.and_then(|(_, market)| get(markets, market)) {
        None | Some(Val::None) => return false,
        Some(Val::Dict(entry)) => entry,
        Some(_) => {
            report.unknown("Claude marketplace metadata must be an object.");
            return true;
        }
    };
    match get(entry, "source") {
        None | Some(Val::None) => false,
        Some(Val::Dict(source)) if string(source, "source") == Some("directory") => {
            report.unknown(LOCAL);
            true
        }
        Some(Val::Dict(_)) => false,
        Some(_) => {
            report.unknown("Claude marketplace source must be an object.");
            true
        }
    }
}

/// `_plugin_servers`: `None` when the file could not be read.
fn plugin_servers(path: &Path, report: &mut Report) -> Option<Dict> {
    let mut part = Report::default();
    let config = object(path, &mut part, "Plugin MCP", false);
    let servers = mapping(&config, "mcpServers", &mut part, "Plugin MCP");
    report.take(part).then_some(servers)
}

fn managed_claude() -> [PathBuf; 2] {
    let root = if cfg!(target_os = "macos") {
        "/Library/Application Support/ClaudeCode".into()
    } else if cfg!(windows) {
        let programs = std::env::var_os("ProgramFiles");
        PathBuf::from(programs.unwrap_or_else(|| "C:/Program Files".into())).join("ClaudeCode")
    } else {
        "/etc/claude-code".into()
    };
    [
        root.join("managed-mcp.json"),
        root.join("managed-settings.json"),
    ]
}

fn inspect_claude(env: &Env, manual_only: bool) -> Report {
    let mut report = Report::default();
    if claude(env, manual_only, &mut report).is_err() {
        report = Report::default();
        report.unknown("Claude configuration paths could not be inspected safely.");
    }
    report
}

fn is_true(data: &Dict, key: &str) -> bool {
    matches!(get(data, key), Some(Val::Bool(true)))
}

/// `Path(value).expanduser()` of a variable that is set and not empty.
fn directory_variable(env: &Env, name: &str) -> Tried<Option<PathBuf>> {
    let Some(value) = env.get(name).filter(|value| !value.is_empty()) else {
        return Ok(None);
    };
    let value = path(value.to_str().ok_or(Failed)?);
    Ok(Some(expanduser_in(env, &value)?))
}

/// The directories above `path`, nearest first.
fn parents(path: &Path) -> impl Iterator<Item = &Path> {
    path.ancestors().skip(1)
}

/// `_inspect_claude_mcp`.
fn claude(env: &Env, manual_only: bool, report: &mut Report) -> Tried<()> {
    let cwd = resolve(&std::env::current_dir()?)?;
    let here = shown(&cwd);
    let home = expanduser_in(env, Path::new("~"))?;
    let (config_dir, global) = match directory_variable(env, "CLAUDE_CONFIG_DIR")? {
        Some(dir) => (dir.clone(), dir.join(".claude.json")),
        None => (home.join(".claude"), home.join(".claude.json")),
    };
    let account = object(&global, report, "Claude account", false);
    let projects = mapping(&account, "projects", report, "Claude account");
    let local = match get(&projects, &here) {
        None => Dict::new(),
        Some(Val::Dict(local)) => local.clone(),
        Some(_) => {
            report.unknown("Claude local project configuration must be an object.");
            Dict::new()
        }
    };
    if !exists(&cwd.join(".git")) {
        for parent in parents(&cwd) {
            let truthy = |data: &Dict, key| get(data, key).is_some_and(truthy);
            let known = get(&projects, &shown(parent))
                .and_then(Val::as_dict)
                .map(<[_]>::to_vec)
                .is_some_and(|data| {
                    truthy(&data, "mcpServers") || truthy(&data, "disabledMcpServers")
                });
            let settings = parent.join(".claude");
            let has_settings = resolve(&settings)? != resolve(&config_dir)?
                && (exists(&settings.join("settings.json"))
                    || exists(&settings.join("settings.local.json")));
            if exists(&parent.join(".mcp.json")) || has_settings || known {
                report.unknown(
                    "Parent project configuration exists; run the check at its project root.",
                );
                break;
            }
            if exists(&parent.join(".git")) {
                break;
            }
        }
    }
    if managed_claude().iter().any(|path| exists(path)) {
        report
            .unknown("Managed Claude policy is present; effective MCP registration needs review.");
    }
    let settings = [
        (config_dir.join("settings.json"), "Claude user settings"),
        (cwd.join(".claude/settings.json"), "Claude project settings"),
        (
            cwd.join(".claude/settings.local.json"),
            "Claude local settings",
        ),
    ];
    let settings = settings.map(|(path, label)| object(&path, report, label, false));
    for item in &settings {
        if get(item, "enableAllProjectMcpServers").is_some_and(|v| !matches!(v, Val::Bool(_))) {
            report.unknown("Claude project approval setting must be a boolean.");
        }
        let policies = [
            "allowedMcpServers",
            "deniedMcpServers",
            "allowManagedMcpServersOnly",
        ];
        if policies.iter().any(|key| get(item, key).is_some()) {
            report.unknown("Claude MCP access policy needs manual review.");
        }
    }
    let disabled = names(&local, "disabledMcpServers", report);
    let mut rejected = names(&local, "disabledMcpjsonServers", report);
    for item in &settings {
        rejected.extend(names(item, "disabledMcpjsonServers", report));
    }
    let mut approvals = names(&local, "enabledMcpjsonServers", report);
    approvals.extend(names(&settings[0], "enabledMcpjsonServers", report));
    let mut approve_all = is_true(&settings[0], "enableAllProjectMcpServers");
    // What a repository says of itself counts once its owner trusts it.
    if is_true(&local, "hasTrustDialogAccepted") {
        for item in &settings[1..] {
            approvals.extend(names(item, "enabledMcpjsonServers", report));
            approve_all |= is_true(item, "enableAllProjectMcpServers");
        }
    }
    let project_file = cwd.join(".mcp.json");
    let project = object(&project_file, report, "Claude project MCP", false);

    let mut effective: Vec<(String, (&str, Dict))> = Vec::new();
    let mut definitions: Vec<String> = Vec::new();
    let mut candidates: Vec<String> = Vec::new();
    for (scope, data) in [("user", &account), ("project", &project), ("local", &local)] {
        for (name, entry) in mapping(data, "mcpServers", report, scope) {
            definitions.push(name.clone());
            let Val::Dict(entry) = entry else {
                report.unknown(&format!("{scope} MCP entry must be an object."));
                continue;
            };
            if is_candidate(&name, &entry) {
                candidates.push(name.clone());
                let mut keys = vec!["mcpServers".to_owned(), name.clone()];
                if scope == "local" {
                    keys.splice(0..0, ["projects".to_owned(), here.clone()]);
                }
                let file = if scope == "project" {
                    &project_file
                } else {
                    &global
                };
                report.manual_sources.push((file.clone(), keys));
            }
            match effective.iter_mut().find(|(known, _)| *known == name) {
                Some((_, slot)) => *slot = (scope, entry),
                None => effective.push((name, (scope, entry))),
            }
        }
    }
    let defined = |name: &String| definitions.iter().filter(|known| *known == name).count();
    report.shadowed_manual = candidates.iter().any(|name| defined(name) > 1);
    if report.shadowed_manual {
        report.add(
            "shadowed_registration",
            "A memtomem registration overlaps another scope; reconciliation needs manual review.",
            [],
        );
    }

    let mut manual: Vec<Dict> = Vec::new();
    for (name, (scope, entry)) in effective {
        if !is_candidate(&name, &entry) {
            continue;
        }
        let bare = |b: u8| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-');
        let safe =
            (1..=128).contains(&name.len()) && name.bytes().all(bare) && !name.starts_with('-');
        if !safe {
            report.unknown("Manual memtomem registration has an unsupported server name.");
        }
        let safe_name = if safe {
            name.as_str()
        } else {
            "<invalid-name>"
        };
        let starts = launch(&entry).is_some();
        let mut state = "configured";
        if disabled.contains(&name) || (scope == "project" && rejected.contains(&name)) {
            state = "disabled";
        } else if scope == "project" && !(approve_all || approvals.contains(&name)) {
            state = "pending_approval";
        }
        if state == "configured" && !starts {
            report.unknown("Manual memtomem launch cannot be classified without executing it.");
            state = "unclassified";
        }
        if state == "configured" && has_tool_policy(&entry) {
            report.unknown("Manual memtomem tool policy needs effective-configuration review.");
            state = "unclassified";
        }
        let warning =
            if state == "configured" || (manual_only && state == "pending_approval" && starts) {
                let place = if scope == "project" {
                    ".mcp.json".to_owned()
                } else {
                    format!("Claude {scope}")
                };
                coverage_warning(&entry, &format!("{place} ({safe_name})"), None)
            } else {
                None
            };
        let remedy = if safe {
            format!("claude mcp remove {safe_name} -s {scope}")
        } else {
            "Review the invalid server name in Claude settings.".into()
        };
        report.add(
            "manual_registration",
            "Manual memtomem registration found.",
            [
                ("coverage_warning", warning.map_or(Val::None, text)),
                ("name", text(safe_name)),
                ("scope", text(scope)),
                ("state", text(state)),
                ("remediation", text(remedy)),
            ],
        );
        if state == "pending_approval" {
            report.unknown(
                "Project memtomem registration is awaiting approval; review `/mcp` first.",
            );
        }
        if state == "configured" && safe {
            manual.push(entry);
        }
    }
    if manual_only {
        return Ok(());
    }

    let mut plugins: Vec<Dict> = Vec::new();
    let (mut skills_only, mut unverified) = (false, false);
    let mut markets = None;
    for row in effective_plugins(&cwd, report)? {
        if !is_true(&row, "enabled") {
            report.add("plugin_disabled", "memtomem plugin is disabled.", []);
            continue;
        }
        if from_directory(&row, &mut markets, &config_dir, report) {
            unverified = true;
            continue;
        }
        let installed = string(&row, "installPath").filter(|p| Path::new(p).is_absolute());
        let Some(installed) = installed.map(path) else {
            report.unknown("memtomem plugin installation path unavailable.");
            unverified = true;
            continue;
        };
        let manifest_file = installed.join(".claude-plugin/plugin.json");
        let manifest = object(&manifest_file, report, "memtomem plugin manifest", true);
        if string(&manifest, "name") != Some("memtomem") {
            report.unknown("memtomem plugin manifest identity is unsupported.");
            unverified = true;
            continue;
        }
        if !names_default_servers(&manifest) {
            report.unknown("Custom memtomem plugin MCP manifest needs manual review.");
            unverified = true;
            continue;
        }
        let file = installed.join(".mcp.json");
        let Some(servers) = plugin_servers(&file, report) else {
            unverified = true;
            continue;
        };
        if servers.is_empty() {
            report.plugin_paths.push(file);
            skills_only |= says_skills_only(manual.len(), report);
            continue;
        }
        let entry = match servers.as_slice() {
            [(name, Val::Dict(entry))] if name == "memtomem" && launch(entry).is_some() => entry,
            _ => {
                report.unknown("memtomem plugin launch configuration is unsupported.");
                unverified = true;
                continue;
            }
        };
        if has_tool_policy(entry) {
            report.unknown("Plugin MCP tool policy needs effective-configuration review.");
            unverified = true;
            continue;
        }
        report.plugin_paths.push(file);
        let of = |name| string(&row, name).unwrap_or_default().to_owned();
        let (id, scope) = (of("id"), of("scope"));
        const BUNDLED: &str = "plugin:memtomem:memtomem";
        if disabled.iter().any(|name| name == BUNDLED) {
            skills_only = !manual.is_empty();
            report.add(
                "plugin_server_disabled",
                "memtomem plugin MCP server is disabled for this project; review /mcp to \
                 re-enable it.",
                [
                    ("plugin_id", text(id)),
                    ("scope", text(scope)),
                    ("server_name", text(BUNDLED)),
                    ("state", text("disabled")),
                ],
            );
            continue;
        }
        plugins.push(entry.clone());
        let uninstall = format!("claude plugin uninstall {id} -s {scope}");
        report.add(
            "plugin_enabled",
            "memtomem plugin is enabled for this project.",
            [
                ("plugin_id", text(id)),
                ("scope", text(scope)),
                ("uninstall_command", text(uninstall)),
            ],
        );
    }

    if report.plugin_paths.len() > 1 || manual.len() > 1 {
        report.current_risk = true;
        report.add(
            "multiple_registrations",
            "Multiple memtomem registrations need review; process count is not known.",
            [],
        );
    }
    let target = plugins.first().cloned().unwrap_or_else(|| {
        let args = PLUGIN_ARGS.map(text).into();
        let env = PLUGIN_ENV.map(|(name, value)| (name.to_owned(), text(value)));
        super::dict([
            ("command", text("uvx")),
            ("args", Val::List(args)),
            ("env", Val::Dict(env.into())),
        ])
    });
    for entry in &manual {
        if (skills_only || unverified) && plugins.is_empty() {
            continue;
        }
        // The published plugin starts the Python program, so advice to install it is not for
        // this one.
        if starts_own(entry) {
            if plugins.is_empty() {
                report.keep_manual();
                report.add(
                    "native_server",
                    "The registration starts the native memtomem, which needs no plugin.",
                    [],
                );
            } else {
                report.current_risk = true;
                report.add(
                    "duplicate_risk",
                    "The memtomem plugin starts the Python program and duplicates the tools of \
                     the native server. Uninstall the plugin.",
                    [],
                );
            }
            continue;
        }
        if launch(entry) == launch(&target) {
            report.add(
                "native_dedup",
                "Matching command and arguments: Claude is expected to suppress the plugin copy.",
                [],
            );
            let env = |entry| get(entry, "env").cloned().unwrap_or(Val::Dict(Dict::new()));
            if !env(entry).py_eq(&env(&target)) {
                report.add(
                    "environment_difference",
                    "Environment settings differ; the manual entry wins, including its \
                     environment.",
                    [],
                );
            }
            continue;
        }
        report.install_risk = true;
        let same = "Different launch commands can expose duplicate tools";
        if plugins.is_empty() {
            let message = format!("{same} after installing or enabling the plugin.");
            report.add("plugin_install_risk", &message, []);
        } else {
            report.current_risk = true;
            report.add("duplicate_risk", &format!("{same}."), []);
        }
    }
    settle(report, !manual.is_empty() || !plugins.is_empty());
    report.add(
        "session_boundary",
        "Configuration check only; session flags and live connections require `/mcp` \
         verification.",
        [],
    );
    Ok(())
}

fn settle(report: &mut Report, any: bool) {
    report.reusable = !report.incomplete && !report.current_risk && any;
}

fn truthy(value: &Val) -> bool {
    match value {
        Val::None => false,
        Val::Str(text) => !text.is_empty(),
        Val::List(items) => !items.is_empty(),
        Val::Dict(items) => !items.is_empty(),
        other => other.as_number() != Some(0.0),
    }
}

fn names_default_servers(manifest: &Dict) -> bool {
    get(manifest, "mcpServers").is_none_or(|v| matches!(v, Val::Str(p) if p == "./.mcp.json"))
}

/// A plugin without a server of its own is as it should be beside one registration.
fn says_skills_only(manual: usize, report: &mut Report) -> bool {
    if manual == 1 {
        let message = "Plugin MCP omitted; the manual registration supplies tools.";
        report.add("skills_only", message, []);
        return true;
    }
    report.unknown("Plugin MCP is omitted without one usable manual registration.");
    false
}

fn codex_home(env: &Env) -> Tried<PathBuf> {
    // A variable that is set and empty is the working directory.
    if env.get("CODEX_HOME").is_some_and(std::ffi::OsStr::is_empty) {
        return Ok(".".into());
    }
    match directory_variable(env, "CODEX_HOME")? {
        Some(dir) => Ok(dir),
        None => Ok(expanduser_in(env, Path::new("~/.codex"))?),
    }
}

fn kimi_home(env: &Env) -> Tried<PathBuf> {
    match directory_variable(env, "KIMI_CODE_HOME")? {
        Some(dir) => Ok(dir),
        None => Ok(expanduser_in(env, Path::new("~/.kimi-code"))?),
    }
}

/// `registration_warnings`.
pub fn registration_warnings() -> Result<Vec<String>, String> {
    let env = Env::process();
    let claude = inspect_claude(&env, true);
    let mut warnings: Vec<String> = claude
        .findings
        .iter()
        .filter_map(|finding| string(finding, "coverage_warning").map(str::to_owned))
        .collect();
    for codex in [true, false] {
        let home = if codex {
            codex_home(&env)
        } else {
            kimi_home(&env)
        };
        let Ok(home) = home else {
            continue;
        };
        let mut report = Report::default();
        let (data, key, place) = if codex {
            let data = toml_file(&home.join("config.toml"), &mut report);
            (data, "mcp_servers", "Codex config.toml")
        } else {
            let data = object(&home.join("mcp.json"), &mut report, "Kimi Code", false);
            (data, "mcpServers", "Kimi Code mcp.json")
        };
        for (name, entry) in mapping(&data, key, &mut report, "MCP") {
            let Val::Dict(entry) = entry else {
                continue;
            };
            let is = |key, wanted| {
                get(&entry, key).is_none_or(|flag| matches!(flag, Val::Bool(b) if *b == wanted))
            };
            if is_candidate(&name, &entry)
                && is("enabled", true)
                && is("disabled", false)
                && launch(&entry).is_some()
                && !has_tool_policy(&entry)
            {
                let name = codex.then_some(name.as_str());
                warnings.extend(coverage_warning(&entry, place, name));
            }
        }
    }
    Ok(warnings)
}

fn inspect_host(env: &Env, codex: bool) -> Report {
    let mut report = Report::default();
    if host(env, codex, &mut report).is_err() {
        report.unknown("Client configuration paths could not be inspected safely.");
    }
    report.add(
        "session_boundary",
        "Configuration check only; restart the client and verify /mcp.",
        [],
    );
    report
}

/// `_codex_policy_unknown`.
fn codex_policy_unknown(data: &Dict, report: &mut Report) -> bool {
    let settings = match get(data, "plugins") {
        None => return false,
        Some(Val::Dict(settings)) => settings,
        Some(_) => {
            report.unknown("Codex plugins configuration must be an object.");
            return true;
        }
    };
    let mut unknown = false;
    for (id, policy) in settings {
        if id != "memtomem" && !id.starts_with("memtomem@") {
            continue;
        }
        let plain = policy.as_dict().is_some_and(|policy| {
            let flag =
                |(key, value): &(String, Val)| key == "enabled" && matches!(value, Val::Bool(_));
            policy.iter().all(flag)
        });
        if !plain {
            report.unknown(
                "Codex memtomem plugin policy overrides need effective-configuration review.",
            );
            unknown = true;
        }
    }
    unknown
}

/// `_plugin_path`.
fn plugin_path(
    codex: bool,
    row: &Dict,
    root: &Path,
    report: &mut Report,
) -> Tried<Option<PathBuf>> {
    if codex {
        let part = |name| {
            let part = string(row, name)?;
            let known = |c| py::is_word(c) || matches!(c, '.' | '+' | '-');
            let fits = !part.is_empty() && part.chars().all(known) && !matches!(part, "." | "..");
            fits.then_some(part)
        };
        if let (Some(market), Some(name), Some(version)) =
            (part("marketplaceName"), part("name"), part("version"))
        {
            let cache = root.join("plugins/cache");
            return Ok(Some(cache.join(market).join(name).join(version)));
        }
    } else if let Some(installed) = string(row, "path").filter(|p| Path::new(p).is_absolute()) {
        let installed = path(installed);
        let own = resolve(&root.join("plugins"))?;
        let resolved = resolve(&installed)?;
        if resolved != own && resolved.starts_with(&own) {
            if resolved.ancestors().any(|dir| exists(&dir.join(".git"))) {
                report.unknown("Antigravity plugin is in a Git worktree; edit it manually.");
                return Ok(None);
            }
            return Ok(Some(installed));
        }
        report.unknown(
            "Antigravity plugin is outside the user install directory; project and shared plugin \
             files require manual review.",
        );
        return Ok(None);
    }
    report.unknown("memtomem plugin installation path cannot be resolved.");
    Ok(None)
}

/// `_inventory`.
fn inventory(client: &str, report: &mut Report) -> Vec<Dict> {
    let listed = std::env::current_dir()
        .ok()
        .and_then(|cwd| plugin_list(client, &cwd));
    let warned = listed.as_ref().is_some_and(|(_, warned)| *warned);
    if warned {
        report.unknown(&format!(
            "{client} plugin inventory reported warnings; review its CLI output."
        ));
    }
    let rows = listed.and_then(|(rows, _)| {
        if client == "codex" {
            objects(get(rows.as_dict()?, "installed")?)
        } else {
            objects(&rows)
        }
    });
    rows.unwrap_or_else(|| {
        report.unknown(&format!(
            "{client} plugin inventory unavailable; check `{client} plugin list --json`."
        ));
        Vec::new()
    })
}

/// `_inspect_host`.
fn host(env: &Env, codex: bool, report: &mut Report) -> Tried<()> {
    let client = if codex { "codex" } else { "agy" };
    let (root, file, key) = if codex {
        (codex_home(env)?, "config.toml", "mcp_servers")
    } else {
        let root = expanduser_in(env, Path::new("~/.gemini/config"))?;
        (root, "mcp_config.json", "mcpServers")
    };
    let file = root.join(file);
    let data = if codex {
        toml_file(&file, report)
    } else {
        object(&file, report, "Antigravity MCP", false)
    };
    let policy_unknown = codex && codex_policy_unknown(&data, report);
    if codex {
        let own = expanduser_in(env, Path::new("~/.codex/config.toml"))?;
        for dir in std::env::current_dir()?.ancestors() {
            let extra = dir.join(".codex/config.toml");
            if extra != file && extra != own && exists(&extra) {
                report
                    .unknown("Codex project configuration exists; review effective layers first.");
                break;
            }
            if exists(&dir.join(".git")) {
                break;
            }
        }
        let set = |key| get(&data, key).is_some_and(truthy);
        if set("profiles") || set("profile") || exists(&root.join("requirements.toml")) {
            report.unknown("Codex profile or requirements need effective-configuration review.");
        }
        let managed = ["/etc/codex/requirements.toml", "/etc/codex/config.toml"];
        if managed.iter().any(|path| exists(Path::new(path))) {
            report.unknown("Managed Codex configuration needs review.");
        }
    }
    let mut manual: Vec<String> = Vec::new();
    for (name, entry) in mapping(&data, key, report, client) {
        let Val::Dict(entry) = entry else {
            report.unknown("Manual MCP entry must be an object.");
            continue;
        };
        if !is_candidate(&name, &entry) {
            continue;
        }
        let keys = vec![key.to_owned(), name.clone()];
        report.manual_sources.push((file.clone(), keys));
        let flag = get(&entry, if codex { "enabled" } else { "disabled" });
        let state = match flag {
            Some(flag) if !matches!(flag, Val::Bool(_)) => {
                report.unknown("Manual MCP enablement must be boolean.");
                "unclassified"
            }
            Some(flag) if truthy(flag) != codex => "disabled",
            _ if launch(&entry).is_none() => {
                report.unknown("Manual memtomem launch cannot be classified without executing it.");
                "unclassified"
            }
            _ if has_tool_policy(&entry) => {
                report.unknown("Manual memtomem tool policy needs effective-configuration review.");
                "unclassified"
            }
            _ => "configured",
        };
        let warning = if codex && state == "configured" {
            coverage_warning(&entry, "Codex config.toml", Some(&name))
        } else {
            None
        };
        report.add(
            "manual_registration",
            "Manual memtomem registration found.",
            [
                ("state", text(state)),
                ("coverage_warning", warning.map_or(Val::None, text)),
            ],
        );
        if state == "configured" {
            manual.push(name);
        }
    }
    let mut plugins = 0;
    for row in inventory(client, report) {
        let Some(name) = string(&row, "name") else {
            report.unknown("Plugin inventory has an unsupported identity format.");
            continue;
        };
        if name != "memtomem" || policy_unknown {
            continue;
        }
        match get(&row, "enabled") {
            Some(Val::Bool(true)) => {}
            Some(Val::Bool(false)) => {
                report.add("plugin_disabled", "memtomem plugin is disabled.", []);
                continue;
            }
            _ => {
                report.unknown("Plugin enablement could not be resolved.");
                continue;
            }
        }
        let Some(installed) = plugin_path(codex, &row, &root, report)? else {
            continue;
        };
        let manifest_file = installed.join(if codex {
            ".codex-plugin/plugin.json"
        } else {
            "plugin.json"
        });
        let mut part = Report::default();
        let manifest = object(&manifest_file, &mut part, "Plugin manifest", true);
        if !report.take(part) {
            continue;
        }
        let named = match get(&manifest, "name") {
            Some(Val::Str(name)) => name == "memtomem",
            Some(_) => false,
            None => !codex && installed.file_name().is_some_and(|name| name == "memtomem"),
        };
        if !named {
            report.unknown("Plugin manifest identity is unsupported.");
            continue;
        }
        if codex && !names_default_servers(&manifest) {
            report.unknown("Custom plugin MCP manifest needs manual review.");
            continue;
        }
        let bundled = installed.join(if codex {
            ".mcp.json"
        } else {
            "mcp_config.json"
        });
        let Some(servers) = plugin_servers(&bundled, report) else {
            continue;
        };
        match servers.as_slice() {
            [] => {
                says_skills_only(manual.len(), report);
            }
            [(name, Val::Dict(entry))] if name == "memtomem" && launch(entry).is_some() => {
                if has_tool_policy(entry) {
                    report.unknown("Plugin MCP tool policy needs effective-configuration review.");
                    continue;
                }
                let is = |key, wanted| {
                    get(entry, key).is_none_or(|flag| matches!(flag, Val::Bool(b) if *b == wanted))
                };
                if !is("enabled", true) || !is("disabled", false) {
                    report.unknown(
                        "Plugin MCP has an enablement override; review it before reconciliation.",
                    );
                    continue;
                }
                plugins += 1;
                report.add("plugin_enabled", "memtomem plugin MCP is configured.", []);
            }
            _ => {
                report.unknown("Plugin MCP launch configuration is unsupported.");
                continue;
            }
        }
        report.plugin_paths.push(bundled);
    }
    if manual.len() > 1 || report.plugin_paths.len() > 1 {
        report.current_risk = true;
        report.add(
            "multiple_registrations",
            "Multiple memtomem registrations need manual review.",
            [],
        );
    }
    if !manual.is_empty() && plugins > 0 {
        if codex && manual == ["memtomem"] {
            report.add(
                "native_dedup",
                "Codex gives the manual memtomem name precedence over the plugin.",
                [],
            );
        } else {
            report.current_risk = true;
            report.add(
                "duplicate_risk",
                "Manual and plugin MCP registrations can both start servers.",
                [],
            );
        }
    }
    if codex && manual.is_empty() && plugins > 0 && report.manual("disabled") > 0 {
        report.unknown("A disabled manual name may suppress the plugin; review /mcp.");
    }
    settle(report, !manual.is_empty() || plugins > 0);
    Ok(())
}

/// `_remove_toml`: the file without the tables under `keys`. Refused unless what is left reads as
/// the same document without them.
fn without_table(raw: &[u8], keys: &[String]) -> Tried<Vec<u8>> {
    let [outer, inner] = keys else {
        return Err(Failed);
    };
    let raw = std::str::from_utf8(raw).map_err(|_| Failed)?;
    let mut expected = toml_object(raw).ok_or(Failed)?;
    let Some((_, Val::Dict(tables))) = expected.iter_mut().find(|(name, _)| name == outer) else {
        return Err(Failed);
    };
    tables.retain(|(name, _)| name != inner);
    let none_left = tables.is_empty();
    let is_space = |c: char| py::is_space(c);
    let mut out = String::new();
    // Comments and blank lines after a table belong to the next one.
    let mut trailing = String::new();
    let mut dropping = false;
    for line in splitlines_keepends(raw) {
        if line.trim_start_matches(is_space).starts_with('[') {
            let header = toml_object(line).unwrap_or_default();
            dropping = get(&header, outer)
                .and_then(Val::as_dict)
                .is_some_and(|section| get(section, inner).is_some());
            if !dropping {
                out += &trailing;
            }
            trailing.clear();
        }
        let bare = py::strip(line);
        if !dropping {
            out += line;
        } else if bare.is_empty() || bare.starts_with('#') {
            trailing += line;
        } else {
            trailing.clear();
        }
    }
    out += &trailing;
    let left = toml_object(&out).ok_or(Failed)?;
    // The table above goes with its last one.
    if none_left && get(&left, outer).is_none() {
        expected.retain(|(name, _)| name != outer);
    }
    if !Val::Dict(left).py_eq(&Val::Dict(expected)) {
        return Err(Failed);
    }
    Ok(out.into_bytes())
}

/// `_remove` of `keys` from a JSON file, written as Python writes it.
fn without_entry(raw: &[u8], keys: &[String]) -> Tried<Vec<u8>> {
    let raw = std::str::from_utf8(raw).map_err(|_| Failed)?;
    let mut data = pyjson::loads(raw).map_err(|_| Failed)?;
    let (last, above) = keys.split_last().ok_or(Failed)?;
    let mut at = &mut data;
    for key in above {
        let Val::Dict(items) = at else {
            return Err(Failed);
        };
        at = &mut items
            .iter_mut()
            .find(|(name, _)| name == key)
            .ok_or(Failed)?
            .1;
    }
    let Val::Dict(items) = at else {
        return Err(Failed);
    };
    let place = items.iter().position(|(name, _)| name == last);
    items.remove(place.ok_or(Failed)?);
    Ok((dumps(&data, Some(2), false) + "\n").into_bytes())
}

/// `_reconcile`.
fn reconcile(report: &mut Report, client: Client, keep: Keep, apply: bool) -> Tried<()> {
    if report.incomplete {
        report.add(
            "reconcile_refused",
            "Reconciliation skipped: inspection is incomplete.",
            [],
        );
        return Ok(());
    }
    if report.shadowed_manual || report.plugin_paths.len() != 1 || report.manual_sources.len() > 1 {
        report.unknown(
            "Reconciliation needs one enabled plugin and at most one unshadowed manual \
             registration.",
        );
        return Ok(());
    }
    let (file, keys, mut summary) = match keep {
        Keep::Manual => {
            if report.manual("configured") != 1 {
                report.unknown("keep-manual requires one usable manual registration.");
                return Ok(());
            }
            let codex_name = client == Client::Codex
                && report.manual_sources[0]
                    .1
                    .last()
                    .is_some_and(|name| name == "memtomem");
            if codex_name {
                report.add(
                    "reconcile_noop",
                    "keep-manual: Codex already gives the manual name precedence; no file changes.",
                    [],
                );
                return Ok(());
            }
            if report.has("skills_only") || report.has("plugin_server_disabled") {
                report.add(
                    "reconcile_noop",
                    "keep-manual: plugin already supplies skills only; no file changes.",
                    [],
                );
                return Ok(());
            }
            let keys = vec!["mcpServers".to_owned(), "memtomem".to_owned()];
            let summary = "Remove only the bundled MCP entry; keep manual MCP and all plugin \
                           skills. Plugin updates may restore the entry.";
            (report.plugin_paths[0].clone(), keys, summary.to_owned())
        }
        Keep::Plugin => {
            if !report.has("plugin_enabled") {
                report.unknown(
                    "keep-plugin requires a usable bundled MCP server; restore/re-enable it first.",
                );
                return Ok(());
            }
            let Some((file, keys)) = report.manual_sources.first().cloned() else {
                report.add(
                    "reconcile_noop",
                    "keep-plugin: no manual registration to remove.",
                    [],
                );
                return Ok(());
            };
            let summary = "Remove only the manual MCP entry; keep the plugin's bundled server and \
                           skills.";
            (file, keys, summary.to_owned())
        }
    };
    if client == Client::Claude {
        summary += " Close all Claude sessions before --apply to prevent stale settings restoring \
                    the entry.";
        let shared = resolve(&std::env::current_dir()?)?.join(".mcp.json");
        if keep == Keep::Plugin && file == shared {
            report.add(
                "shared_project_config",
                "This edits the project's .mcp.json, which may be tracked and shared with \
                 teammates. Use /mcp for a local-only change instead.",
                [("path", text(shown(&file)))],
            );
        }
    }
    let read = report.snapshots.iter().find(|(path, _)| *path == file);
    let raw = read.and_then(|(_, raw)| raw.clone()).ok_or(Failed)?;
    let replacement = if file.extension().is_some_and(|kind| kind == "toml") {
        without_table(&raw, &keys)?
    } else {
        without_entry(&raw, &keys)?
    };
    let choice = match keep {
        Keep::Manual => "keep-manual",
        Keep::Plugin => "keep-plugin",
    };
    let place = ("path", text(shown(&file)));
    report.add(
        "reconcile_plan",
        &summary,
        [place, ("choice", text(choice))],
    );
    if !apply {
        report.add(
            "preview",
            "Preview only. Repeat with --apply to write a private backup and apply this edit.",
            [],
        );
        return Ok(());
    }
    let backup = replace(report, &file, &raw, &replacement)?;
    report.add(
        "reconcile_applied",
        "Configuration updated. Restart the client and verify /mcp.",
        [("backup", text(shown(&backup)))],
    );
    Ok(())
}

/// `tempfile.mkstemp` beside `file`, with `content` in it.
fn write_new(file: &Path, mark: &str, content: &[u8]) -> Tried<PathBuf> {
    use std::io::Write;
    let name = file.file_name().ok_or(Failed)?.to_string_lossy();
    let mut random = [0_u8; 4];
    getrandom::fill(&mut random).map_err(|_| Failed)?;
    let random: String = random.iter().map(|b| format!("{b:02x}")).collect();
    let made = file.with_file_name(format!("{name}{mark}{random}"));
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    let mut out = options.open(&made)?;
    out.write_all(content)?;
    out.sync_all()?;
    Ok(made)
}

/// `_replace`: writes the edit over an unlinked regular file that is still what was inspected.
fn replace(report: &mut Report, file: &Path, raw: &[u8], replacement: &[u8]) -> Tried<PathBuf> {
    if file.ancestors().any(Path::is_symlink) {
        report.add(
            "reconcile_refused",
            "Symlinked targets or ancestors require manual review.",
            [("path", text(shown(file)))],
        );
        return Err(Failed);
    }
    let found = file.metadata()?;
    if !found.is_file() || mm_core::instance::link_count(file)? != 1 {
        return Err(Failed);
    }
    for (source, expected) in std::mem::take(&mut report.snapshots) {
        let actual = match std::fs::read(&source) {
            Ok(actual) => Some(actual),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => None,
            Err(_) => return Err(Failed),
        };
        if actual != expected {
            report.add(
                "reconcile_refused",
                "Configuration changed since inspection; inspect again.",
                [("path", text(shown(&source)))],
            );
            return Err(Failed);
        }
    }
    let backup = write_new(file, ".mm-backup-", raw)?;
    let mut temporary = None;
    let mut swap = || -> Tried<bool> {
        let made = &*temporary.insert(write_new(file, ".mm-", replacement)?);
        std::fs::set_permissions(made, found.permissions())?;
        if file.is_symlink() || std::fs::read(file)? != raw {
            return Ok(false);
        }
        std::fs::rename(made, file)?;
        Ok(true)
    };
    let swapped = swap();
    if let Ok(true) = swapped {
        return Ok(backup);
    }
    if let Some(made) = temporary {
        let _ = std::fs::remove_file(made);
    }
    if swapped.is_ok() {
        report.add(
            "reconcile_refused",
            "Target changed before replacement; inspect again.",
            [("path", text(shown(file)))],
        );
    }
    report.add(
        "reconcile_backup_retained",
        "Backup file retained after refused edit.",
        [("backup", text(shown(&backup)))],
    );
    Err(Failed)
}

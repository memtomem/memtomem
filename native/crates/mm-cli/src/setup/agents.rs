//! Connecting the coding agents of this machine to this program (`cli/_agent_connect.py`).
//!
//! An agent is connected with its own command where it has one, otherwise by one entry in its MCP
//! file. A registration somebody else made is left alone. One that setup made is brought up to
//! date when it is still as setup wrote it, which is how a machine moves from the Python program
//! to this one.

use std::path::{Path, PathBuf};

use mm_core::paths::{Env, expanduser_in, resolve};
use mm_core::py::scrub_text;
use mm_core::pyjson::{self, Val, get};

use super::jsonfile::{self, Unwritten};
use super::process::{CHANGE, QUESTION, Ran, command_line, run, which};
use super::state::Dict;

/// What a server is started with, as the published plugins do it.
const LAUNCH_ENV: [(&str, &str); 2] = [
    ("MEMTOMEM_TOOL_MODE", "core"),
    ("MEMTOMEM_EXTRA_TOOLS", "mem_update_coverage"),
];
/// And what the Python setup added.
const PYTHON_ENV: (&str, &str) = ("ORT_DISABLE_TELEMETRY", "1");

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Status {
    Connected,
    Already,
    Missing,
    Failed,
}

#[derive(Debug)]
pub struct Outcome {
    pub status: Status,
    /// For `Failed`, how to fix it; otherwise an optional remark.
    pub detail: String,
    pub undo: Option<Dict>,
}

impl Outcome {
    fn new(status: Status, detail: impl Into<String>) -> Self {
        Self {
            status,
            detail: detail.into(),
            undo: None,
        }
    }

    fn failed(detail: impl Into<String>) -> Self {
        Self::new(Status::Failed, detail)
    }
}

/// What connecting needs to know of the machine.
pub struct Machine {
    pub env: Env,
    /// The program that serves MCP, and its arguments.
    pub server: Vec<String>,
    /// What setup connected before, by agent.
    pub records: Dict,
    /// Called between reading a file and replacing it.
    pub meanwhile: Box<dyn Fn()>,
}

/// How agents start this program: by the server's own name when it is beside the running
/// executable, which other tools recognise.
pub fn own_server() -> std::io::Result<Vec<String>> {
    let own = std::env::current_exe()?;
    let text = |path: &Path| path.to_string_lossy().into_owned();
    let named = own.with_file_name(if cfg!(windows) {
        "memtomem-server.exe"
    } else {
        "memtomem-server"
    });
    let same = match (std::fs::canonicalize(&own), std::fs::canonicalize(&named)) {
        (Ok(own), Ok(named)) if own == named => true,
        // Windows has copies where others have links.
        (Ok(own), Ok(named)) if cfg!(windows) => std::fs::read(own)? == std::fs::read(named)?,
        _ => false,
    };
    Ok(if same {
        vec![text(&named)]
    } else {
        vec![text(&own), "serve-stdio".into()]
    })
}

fn dict(items: impl IntoIterator<Item = (&'static str, Val)>) -> Dict {
    items.into_iter().map(|(k, v)| (k.to_owned(), v)).collect()
}

fn texts(items: &[String]) -> Val {
    Val::List(items.iter().cloned().map(Val::Str).collect())
}

fn environment(more: Option<(&str, &str)>) -> Val {
    let pairs = LAUNCH_ENV.into_iter().chain(more);
    Val::Dict(pairs.map(|(k, v)| (k.into(), Val::Str(v.into()))).collect())
}

fn launch(server: &[String], env: Val) -> Val {
    Val::Dict(dict([
        ("command", Val::Str(server[0].clone())),
        ("args", texts(&server[1..])),
        ("env", env),
    ]))
}

impl Machine {
    fn path(&self, text: &str) -> PathBuf {
        expanduser_in(&self.env, Path::new(text)).unwrap_or_else(|_| text.into())
    }

    /// The directory a variable names, or the usual one.
    fn directory(&self, variable: &str, usual: &str) -> PathBuf {
        let named = self.env.get(variable).filter(|value| !value.is_empty());
        self.path(&named.map_or(usual.into(), |value| value.to_string_lossy()))
    }

    fn has(&self, program: &str) -> bool {
        which(&self.env, program).is_some()
    }

    fn ask(&self, argv: &[&str]) -> Ran {
        run(&self.env, argv, "", QUESTION)
    }

    fn entry(&self) -> Val {
        launch(&self.server, environment(None))
    }

    fn record(&self, agent: &str, kind: &str) -> Option<&[(String, Val)]> {
        let record = get(&self.records, agent)?.as_dict()?;
        (get(record, "kind")?.as_str()? == kind).then_some(record)
    }
}

// Registrations.

/// `PureWindowsPath(value).name` without its case and `.exe`.
fn basename(word: &str) -> String {
    let name = word
        .rsplit(['/', '\\'])
        .next()
        .unwrap_or(word)
        .to_lowercase();
    name.strip_suffix(".exe")
        .map_or(name.clone(), str::to_owned)
}

/// Whether `text` has `word` where neither neighbour is a letter, a digit or one of `joins`.
fn has_word(text: &str, word: &str, joins: &str) -> bool {
    let joined = |c: char| c.is_alphanumeric() || joins.contains(c);
    text.match_indices(word).any(|(at, _)| {
        !text[..at].ends_with(joined) && !text[at + word.len()..].starts_with(joined)
    })
}

/// The command line of an entry. OpenCode keeps all of it in `command`.
fn words(entry: &Val) -> Vec<String> {
    let entry = entry.as_dict().unwrap_or_default();
    ["command", "args"]
        .into_iter()
        .filter_map(|key| get(entry, key))
        .flat_map(|value| match value {
            Val::List(items) => items.clone(),
            other => vec![other.clone()],
        })
        .filter_map(|word| word.as_str().map(str::to_owned))
        .collect()
}

/// Whether a server is a memtomem server, by its name or by what it starts.
fn names_memtomem(name: &str, entry: &Val) -> bool {
    let words = words(entry);
    name == "memtomem"
        || words.iter().any(|word| {
            basename(word) == "memtomem-server"
                || has_word(word, "memtomem.server", "_.-")
                || has_word(word, "memtomem.server.__main__", "_.-")
                || has_word(word, "memtomem-server", "_-")
        })
        || (words.iter().any(|word| word == "serve-stdio")
            && ["mm", "memtomem"].contains(&basename(&words[0]).as_str()))
}

fn switched_off(entry: &Val) -> bool {
    let flag = |key: &str| match get(entry.as_dict().unwrap_or_default(), key) {
        Some(Val::Bool(flag)) => Some(*flag),
        _ => None,
    };
    flag("enabled") == Some(false) || flag("disabled") == Some(true)
}

/// The command, arguments and environment of an entry, or `None` when it holds anything more:
/// then somebody has edited it.
fn bare(entry: &Val) -> Option<Val> {
    let entry = entry.as_dict()?;
    let mut parts = dict([
        ("command", Val::None),
        ("args", Val::List(Vec::new())),
        ("env", Val::Dict(Vec::new())),
    ]);
    for (key, value) in entry {
        match (key.as_str(), value) {
            ("command" | "args" | "env", value) => pyjson::set(&mut parts, key, value.clone()),
            ("type", Val::Str(kind)) if kind == "stdio" => {}
            ("enabled", Val::Bool(true)) | (_, Val::None) => {}
            (_, Val::List(items)) if items.is_empty() => {}
            _ => return None,
        }
    }
    Some(Val::Dict(parts))
}

/// What the Python setup registered through an agent's own command.
fn is_python_setup(entry: &Val) -> bool {
    let words = words(entry);
    let words: Vec<&str> = words.iter().map(String::as_str).collect();
    let ["uvx", "--python", "3.12", "--from", from, "memtomem-server"] = words[..] else {
        return false;
    };
    let version = from.strip_prefix("memtomem[onnx]==").unwrap_or("");
    let digits = |c: char| c.is_ascii_alphanumeric() || c == '.';
    let env = get(entry.as_dict().unwrap_or_default(), "env");
    !version.is_empty()
        && version.chars().all(digits)
        && env.is_some_and(|env| env.py_eq(&environment(Some(PYTHON_ENV))))
}

/// Remark on a server that is there and starts something else.
fn starts(name: &str, entry: &Val) -> String {
    let line = command_line(&words(entry));
    let line: String = scrub_text(&line).chars().take(160).collect();
    format!(
        "its \"{}\" server starts `{line}`, which was left as it is",
        scrub_text(name)
    )
}

/// What a set of servers says of memtomem, `None` when it has none.
fn state_among(machine: &Machine, servers: &[(String, Val)]) -> Option<Outcome> {
    let ours: Vec<_> = servers
        .iter()
        .filter(|(name, entry)| names_memtomem(name, entry))
        .collect();
    let (name, entry) = ours
        .iter()
        .find(|(_, entry)| !switched_off(entry))
        .or(ours.first())?;
    if switched_off(entry) {
        let names: Vec<_> = ours.iter().map(|(name, _)| scrub_text(name)).collect();
        return Some(Outcome::failed(format!(
            "its \"{}\" server is switched off. Switch it on in the agent's settings",
            names.join(", ")
        )));
    }
    let remark = if words(entry) == machine.server {
        String::new()
    } else {
        starts(name, entry)
    };
    Some(Outcome::new(Status::Already, remark))
}

/// An agent that has the published memtomem plugin, which starts the Python program with uvx.
fn by_plugin(machine: &Machine, remove: &str) -> Outcome {
    let change = format!("To start this one instead, run: {remove}, then mm setup");
    if machine.has("uvx") {
        let detail = format!("its memtomem plugin starts the Python program. {change}");
        Outcome::new(Status::Already, detail)
    } else {
        Outcome::failed(format!(
            "its memtomem plugin starts the Python program with uvx, which is not installed. \
             {change}"
        ))
    }
}

// Agents with an MCP file.

fn json_record(path: &Path, section: &str, entry: &Val) -> Dict {
    dict([
        ("kind", Val::Str("json".into())),
        ("path", Val::Str(path.to_string_lossy().into_owned())),
        ("section", Val::Str(section.into())),
        ("entry", entry.clone()),
    ])
}

/// Adds `section.memtomem` to the JSON file at `path`, or replaces the one that setup wrote.
fn connect_file(machine: &Machine, agent: &str, path: &Path, section: &str, entry: Val) -> Outcome {
    let shown = scrub_text(&path.to_string_lossy()).into_owned();
    let unusable = |why: &str| {
        Outcome::failed(format!(
            "{shown} was not changed: {why}. Fix it, then run mm setup again"
        ))
    };
    // Through a link to the file itself: replacing the link would disconnect a file that is kept
    // elsewhere.
    let target = match resolve(path) {
        Ok(target) => target,
        Err(error) => return unusable(&error.to_string()),
    };
    let found = match jsonfile::read(&target) {
        Ok(found) => found,
        Err(why) => return unusable(&why),
    };
    let servers = match get(&found.0, section) {
        None => &[][..],
        Some(Val::Dict(servers)) => servers,
        Some(_) => return unusable(&format!("\"{section}\" in it is not an object")),
    };
    let was = get(servers, "memtomem");
    let ours = machine.record(agent, "json").is_some_and(|record| {
        let same = |key: &str, value: &str| get(record, key).and_then(Val::as_str) == Some(value);
        same("path", &path.to_string_lossy())
            && same("section", section)
            && was.is_some_and(|was| get(record, "entry").is_some_and(|entry| was.py_eq(entry)))
    });
    let before = was.map(|was| command_line(&words(was)));
    if (!ours || was.is_some_and(|was| was.py_eq(&entry)))
        && let Some(state) = state_among(machine, servers)
    {
        return state;
    }
    match jsonfile::put(&target, found, section, &entry, &machine.meanwhile) {
        Ok(backup) => {
            let mut remarks = Vec::new();
            if let Some(before) = before {
                remarks.push(format!("it started `{}` before", scrub_text(&before)));
            }
            if let Some(backup) = backup {
                let backup = backup.to_string_lossy();
                remarks.push(format!("the file from before is {}", scrub_text(&backup)));
            }
            Outcome {
                undo: Some(json_record(path, section, &entry)),
                ..Outcome::new(Status::Connected, remarks.join("; "))
            }
        }
        Err(Unwritten::Changed) => Outcome::failed(format!(
            "{shown} was not changed: another program changed it at the same time. Run mm setup \
             again"
        )),
        Err(Unwritten::Failed(error)) => Outcome::failed(format!(
            "{shown} could not be written ({error}). Check its permissions, then run mm setup again"
        )),
    }
}

fn cursor_installed(machine: &Machine) -> bool {
    let mut apps = vec![
        PathBuf::from("/Applications/Cursor.app"),
        machine.path("~/Applications/Cursor.app"),
    ];
    if let Some(local) = machine.env.get("LOCALAPPDATA") {
        apps.push(Path::new(local).join("Programs/cursor"));
    }
    machine.has("cursor")
        || machine.path("~/.cursor").is_dir()
        || apps.iter().any(|app| app.exists())
}

fn connect_cursor(machine: &Machine) -> Outcome {
    let home = machine.path("~/.cursor");
    let plugin = home.join("plugins/local/memtomem");
    if plugin.exists() {
        let remove = command_line(&["rm", "-r", &plugin.to_string_lossy()]);
        return by_plugin(machine, &remove);
    }
    let file = home.join("mcp.json");
    connect_file(machine, "cursor", &file, "mcpServers", machine.entry())
}

fn kimi_home(machine: &Machine) -> PathBuf {
    machine.directory("KIMI_CODE_HOME", "~/.kimi-code")
}

fn connect_kimi(machine: &Machine) -> Outcome {
    let file = kimi_home(machine).join("mcp.json");
    connect_file(machine, "kimi", &file, "mcpServers", machine.entry())
}

fn connect_opencode(machine: &Machine) -> Outcome {
    let home = machine
        .directory("XDG_CONFIG_HOME", "~/.config")
        .join("opencode");
    let mut servers = Dict::new();
    // OpenCode merges these files, a later one over an earlier one.
    for name in ["config.json", "opencode.json", "opencode.jsonc"] {
        let path = home.join(name);
        let data = match std::fs::read_to_string(&path) {
            Ok(text) if text.trim().is_empty() => Dict::new(),
            Ok(text) => match jsonfile::object(&jsonfile::plain(&text)) {
                Ok(data) => data,
                Err(why) => return opencode_unknown(&path, &why),
            },
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => continue,
            Err(error) => return opencode_unknown(&path, &format!("it cannot be read ({error})")),
        };
        if let Some(Val::List(plugins)) = get(&data, "plugin")
            && plugins.iter().filter_map(Val::as_str).any(|plugin| {
                plugin == "opencode-memtomem" || plugin.starts_with("opencode-memtomem@")
            })
        {
            let remove = format!(
                "take \"opencode-memtomem\" out of {}",
                scrub_text(&path.to_string_lossy())
            );
            return by_plugin(machine, &remove);
        }
        for (name, entry) in get(&data, "mcp").and_then(Val::as_dict).unwrap_or_default() {
            let merged = match (entry, get(&servers, name)) {
                (Val::Dict(over), Some(Val::Dict(under))) => {
                    let mut merged = under.clone();
                    for (key, value) in over {
                        pyjson::set(&mut merged, key, value.clone());
                    }
                    Val::Dict(merged)
                }
                _ => entry.clone(),
            };
            pyjson::set(&mut servers, name, merged);
        }
    }
    let entry = Val::Dict(dict([
        ("type", Val::Str("local".into())),
        ("command", texts(&machine.server)),
        ("enabled", Val::Bool(true)),
        ("timeout", Val::Int(60000)),
        ("environment", environment(None)),
    ]));
    let recorded = machine
        .record("opencode", "json")
        .and_then(|record| get(record, "entry"));
    let ours =
        get(&servers, "memtomem").is_some_and(|was| recorded.is_some_and(|entry| was.py_eq(entry)));
    if !ours && let Some(state) = state_among(machine, &servers) {
        return state;
    }
    connect_file(
        machine,
        "opencode",
        &home.join("opencode.json"),
        "mcp",
        entry,
    )
}

fn opencode_unknown(path: &Path, why: &str) -> Outcome {
    Outcome::failed(format!(
        "{}: {why}, so whether memtomem is registered is unknown. Fix it, then run mm setup again",
        scrub_text(&path.to_string_lossy())
    ))
}

// Agents with a command that registers servers.

/// What an agent has of memtomem.
#[derive(Default)]
struct Registered {
    /// The servers that are memtomem, outside plugins, by name.
    manual: Dict,
    /// The plugin's id, and whether it is on.
    plugin: Option<(String, bool)>,
}

struct Client {
    key: &'static str,
    registered: fn(&Machine) -> Result<Registered, String>,
    /// The words that add a server: before and after its environment, with the option for one
    /// variable between them. Its command line comes last.
    add: (
        &'static [&'static str],
        &'static str,
        &'static [&'static str],
    ),
    remove: &'static [&'static str],
    remove_plugin: &'static str,
    /// Where a person sees what is registered.
    look: &'static str,
}

impl Client {
    fn kind(&self) -> String {
        format!("{}-mcp", self.key)
    }

    fn record(&self, entry: &Val) -> Dict {
        dict([("kind", Val::Str(self.kind())), ("entry", entry.clone())])
    }

    fn is_ours(&self, machine: &Machine, name: &str, entry: &Val) -> bool {
        let Some(record) = machine.record(self.key, &self.kind()) else {
            return false;
        };
        let Some(entry) = bare(entry) else {
            return false;
        };
        name == "memtomem"
            && match get(record, "entry") {
                Some(recorded) => entry.py_eq(recorded),
                None => is_python_setup(&entry),
            }
    }

    fn connect(&self, machine: &Machine) -> Outcome {
        let unclear = |why: &str| Outcome::failed(format!("{why}. Look at `{}`", self.look));
        let found = match (self.registered)(machine) {
            Ok(found) => found,
            Err(why) => return unclear(&why),
        };
        let entry = machine.entry();
        let mut before = None;
        match (&found.manual[..], &found.plugin) {
            ([], None) => {}
            ([], Some((_, true))) => return by_plugin(machine, self.remove_plugin),
            ([], Some((_, false))) => {
                return unclear("its memtomem plugin is switched off");
            }
            ([(name, was)], plugin) => {
                if matches!(plugin, Some((_, true))) {
                    // The Python setup could leave both, and they start the same server.
                    if is_python_setup(was) {
                        return by_plugin(machine, self.remove_plugin);
                    }
                    return unclear("memtomem is registered twice, by its plugin and as a server");
                }
                let current = bare(was).is_some_and(|was| was.py_eq(&entry));
                if !self.is_ours(machine, name, was) || current {
                    return state_among(machine, &found.manual)
                        .unwrap_or_else(|| Outcome::new(Status::Already, ""));
                }
                let ran = run(&machine.env, self.remove, "", CHANGE);
                match (self.registered)(machine) {
                    Ok(now) if now.manual.is_empty() => {}
                    _ => {
                        let line = command_line(self.remove);
                        let why = reason(&ran, "the old server is still registered");
                        return Outcome::failed(format!("{why}. Run: {line}, then mm setup"));
                    }
                }
                before = Some(was.clone());
            }
            _ => return unclear("memtomem is registered more than once"),
        }
        let ran = self.add(machine, &entry);
        if self.has(machine, &entry) {
            let detail = before.map_or(String::new(), |before| {
                format!(
                    "it started `{}` before",
                    scrub_text(&command_line(&words(&before)))
                )
            });
            return Outcome {
                undo: Some(self.record(&entry)),
                ..Outcome::new(Status::Connected, detail)
            };
        }
        let mut detail = format!(
            "{}. Run: {}",
            reason(&ran, "its command registered nothing"),
            command_line(&self.adding(&entry))
        );
        if let Some(before) = before {
            let _ = self.add(machine, &before);
            if !self.has(machine, &before) {
                detail = format!("its old server was removed and the new one not added: {detail}");
            }
        }
        Outcome::failed(detail)
    }

    fn adding(&self, entry: &Val) -> Vec<String> {
        let (start, flag, end) = self.add;
        let parts = entry.as_dict().unwrap_or_default();
        let env = get(parts, "env").and_then(Val::as_dict).unwrap_or_default();
        let mut argv: Vec<String> = start.iter().map(|&word| word.into()).collect();
        for (key, value) in env {
            argv.push(flag.into());
            argv.push(format!("{key}={}", value.as_str().unwrap_or("")));
        }
        argv.extend(end.iter().map(|&word| word.into()));
        argv.extend(words(entry));
        argv
    }

    fn add(&self, machine: &Machine, entry: &Val) -> Ran {
        let argv = self.adding(entry);
        let argv: Vec<&str> = argv.iter().map(String::as_str).collect();
        run(&machine.env, &argv, "", CHANGE)
    }

    /// Asked again rather than trusted: a command that ran out of time may have finished, and one
    /// that said it succeeded may have registered nothing.
    fn has(&self, machine: &Machine, entry: &Val) -> bool {
        (self.registered)(machine).is_ok_and(|found| {
            found.manual.iter().any(|(name, now)| {
                name == "memtomem" && bare(now).is_some_and(|now| now.py_eq(entry))
            })
        })
    }
}

fn reason(ran: &Ran, otherwise: &str) -> String {
    if ran.reason.is_empty() {
        otherwise.into()
    } else {
        ran.reason.clone()
    }
}

fn memtomem_among(servers: &[(String, Val)]) -> Dict {
    let ours = servers
        .iter()
        .filter(|(name, entry)| names_memtomem(name, entry));
    ours.cloned().collect()
}

/// The rows of `<agent> plugin list --json`.
fn plugins(machine: &Machine, agent: &str) -> Result<Vec<Val>, String> {
    let unknown = || format!("`{agent} plugin list --json` did not list its plugins");
    let ran = machine.ask(&[agent, "plugin", "list", "--json"]);
    let listed = if ran.ok {
        pyjson::loads(ran.stdout.trim()).ok()
    } else {
        None
    };
    let rows = match listed {
        Some(Val::Dict(data)) => get(&data, "installed").cloned(),
        other => other,
    };
    match rows {
        Some(Val::List(rows)) => Ok(rows),
        _ => Err(unknown()),
    }
}

/// The memtomem plugin among rows that name it in `key`.
fn plugin(rows: &[Val], key: &str) -> Result<Option<(String, bool)>, String> {
    let mut found: Option<(String, bool)> = None;
    for row in rows.iter().filter_map(Val::as_dict) {
        let Some(id) = get(row, key).and_then(Val::as_str) else {
            continue;
        };
        // A plugin of one project does not reach the others.
        let elsewhere = get(row, "scope")
            .and_then(Val::as_str)
            .is_some_and(|scope| scope != "user");
        if id.split('@').next() != Some("memtomem") || elsewhere {
            continue;
        }
        let Some(Val::Bool(on)) = get(row, "enabled") else {
            return Err("whether its memtomem plugin is switched on is unknown".into());
        };
        if found.as_ref().is_none_or(|(_, before)| !before) {
            found = Some((id.to_owned(), *on));
        }
    }
    Ok(found)
}

fn claude_registered(machine: &Machine) -> Result<Registered, String> {
    let custom = machine
        .env
        .get("CLAUDE_CONFIG_DIR")
        .filter(|dir| !dir.is_empty());
    let home = machine.directory("CLAUDE_CONFIG_DIR", "~/.claude");
    let file = match custom {
        Some(_) => home.join(".claude.json"),
        None => machine.path("~/.claude.json"),
    };
    let object = |path: &Path| {
        jsonfile::read(path)
            .map(|(data, _)| data)
            .map_err(|why| format!("{}: {why}", scrub_text(&path.to_string_lossy())))
    };
    let managed = if cfg!(target_os = "macos") {
        PathBuf::from("/Library/Application Support/ClaudeCode")
    } else if cfg!(windows) {
        PathBuf::from(
            machine
                .env
                .get("ProgramFiles")
                .unwrap_or("C:/Program Files".as_ref()),
        )
        .join("ClaudeCode")
    } else {
        "/etc/claude-code".into()
    };
    let policies = ["managed-mcp.json", "managed-settings.json"];
    if policies.iter().any(|name| managed.join(name).exists()) {
        return Err("managed Claude settings decide which servers it uses".into());
    }
    let settings = object(&home.join("settings.json"))?;
    let policies = [
        "allowedMcpServers",
        "deniedMcpServers",
        "allowManagedMcpServersOnly",
    ];
    if policies.iter().any(|key| get(&settings, key).is_some()) {
        return Err("its settings limit the servers it may use".into());
    }
    let account = object(&file)?;
    let mut servers = match get(&account, "mcpServers") {
        Some(Val::Dict(servers)) => servers.clone(),
        None => Dict::new(),
        Some(_) => return Err("\"mcpServers\" in its settings is not an object".into()),
    };
    // What applies in the home directory only is not a connection, but switching off is.
    let here = resolve(&machine.path("~")).unwrap_or_else(|_| machine.path("~"));
    let project = get(&account, "projects")
        .and_then(Val::as_dict)
        .and_then(|projects| get(projects, &here.to_string_lossy()))
        .and_then(Val::as_dict)
        .unwrap_or_default();
    if let Some(Val::List(off)) = get(project, "disabledMcpServers") {
        for (name, entry) in &mut servers {
            if off.iter().any(|off| off.as_str() == Some(name))
                && let Val::Dict(entry) = entry
            {
                pyjson::set(entry, "disabled", Val::Bool(true));
            }
        }
    }
    Ok(Registered {
        manual: memtomem_among(&servers),
        plugin: plugin(&plugins(machine, "claude")?, "id")?,
    })
}

fn codex_registered(machine: &Machine) -> Result<Registered, String> {
    let ran = machine.ask(&["codex", "mcp", "list", "--json"]);
    let listed = if ran.ok {
        pyjson::loads(ran.stdout.trim()).ok()
    } else {
        None
    };
    let Some(Val::List(rows)) = listed else {
        let why = reason(&ran, "it printed no server list");
        return Err(format!("`codex mcp list --json` failed: {why}"));
    };
    let mut servers = Dict::new();
    for row in rows.iter().filter_map(Val::as_dict) {
        let (Some(name), Some(Val::Dict(transport))) = (
            get(row, "name").and_then(Val::as_str),
            get(row, "transport"),
        ) else {
            continue;
        };
        let mut entry = transport.clone();
        for key in ["enabled", "startup_timeout_sec", "tool_timeout_sec"] {
            if let Some(value) = get(row, key) {
                pyjson::set(&mut entry, key, value.clone());
            }
        }
        servers.push((name.to_owned(), Val::Dict(entry)));
    }
    let plugin = plugin(&plugins(machine, "codex")?, "name")?;
    Ok(Registered {
        manual: memtomem_among(&servers),
        plugin,
    })
}

fn agy_registered(machine: &Machine) -> Result<Registered, String> {
    let file = machine.path("~/.gemini/config/mcp_config.json");
    let (data, _) = jsonfile::read(&file)
        .map_err(|why| format!("{}: {why}", scrub_text(&file.to_string_lossy())))?;
    let servers = get(&data, "mcpServers")
        .and_then(Val::as_dict)
        .unwrap_or_default();
    Ok(Registered {
        manual: memtomem_among(servers),
        plugin: plugin(&plugins(machine, "agy")?, "name")?,
    })
}

const CLAUDE: Client = Client {
    key: "claude",
    registered: claude_registered,
    add: (
        &["claude", "mcp", "add", "memtomem", "-s", "user"],
        "-e",
        &["--"],
    ),
    remove: &["claude", "mcp", "remove", "memtomem", "-s", "user"],
    remove_plugin: "claude plugin uninstall memtomem@memtomem",
    look: "claude mcp list",
};

const CODEX: Client = Client {
    key: "codex",
    registered: codex_registered,
    add: (&["codex", "mcp", "add", "memtomem"], "--env", &["--"]),
    remove: &["codex", "mcp", "remove", "memtomem"],
    remove_plugin: "codex plugin remove memtomem@memtomem",
    look: "codex mcp list",
};

const AGY: Client = Client {
    key: "agy",
    registered: agy_registered,
    add: (&["agy", "mcp", "add"], "-e", &["memtomem", "--"]),
    remove: &["agy", "mcp", "remove", "memtomem"],
    remove_plugin: "agy plugin uninstall memtomem",
    look: "agy mcp list",
};

// Hermes Agent, OpenClaw.

/// The lines of `mcp_servers` in Hermes's settings, without comments.
fn hermes_servers(machine: &Machine) -> String {
    let file = machine
        .directory("HERMES_HOME", "~/.hermes")
        .join("config.yaml");
    let text = std::fs::read_to_string(file).unwrap_or_default();
    let mut inside = false;
    let mut lines = String::new();
    for line in text.lines() {
        let line = line.split(" #").next().unwrap_or(line);
        if line.trim().is_empty() || line.trim_start().starts_with('#') {
            continue;
        }
        if !line.starts_with([' ', '-']) {
            inside = line.starts_with("mcp_servers:");
        }
        if inside {
            lines.push_str(line);
            lines.push('\n');
        }
    }
    lines
}

fn hermes_registered(machine: &Machine) -> bool {
    let servers = hermes_servers(machine);
    has_word(&servers, "memtomem:", "_-./") || has_word(&servers, "memtomem-server", "_-")
}

fn connect_hermes(machine: &Machine) -> Outcome {
    let home = machine.directory("HERMES_HOME", "~/.hermes");
    if home.join("plugins/memtomem").exists() {
        return by_plugin(machine, "hermes plugins remove memtomem");
    }
    if hermes_registered(machine) {
        let ours = hermes_servers(machine).contains(&machine.server[0]);
        let remark = if ours {
            ""
        } else {
            "its server is not this program and was left as it is"
        };
        return Outcome::new(Status::Already, remark);
    }
    let mut argv: Vec<String> = ["hermes", "mcp", "add", "memtomem", "--env"]
        .map(Into::into)
        .into();
    argv.extend(LAUNCH_ENV.map(|(key, value)| format!("{key}={value}")));
    argv.extend(["--command".into(), machine.server[0].clone()]);
    if machine.server.len() > 1 {
        argv.push("--args".into());
        argv.extend_from_slice(&machine.server[1..]);
    }
    let words: Vec<&str> = argv.iter().map(String::as_str).collect();
    // It asks whether to use every tool, or to save a server it could not reach.
    let ran = run(&machine.env, &words, "y\ny\n", CHANGE);
    if hermes_registered(machine) {
        return Outcome {
            undo: Some(dict([("kind", Val::Str("hermes-mcp".into()))])),
            ..Outcome::new(Status::Connected, "")
        };
    }
    let why = reason(&ran, "its command registered nothing");
    Outcome::failed(format!("{why}. Run: {}", command_line(&argv)))
}

fn openclaw_servers(machine: &Machine) -> Result<Dict, String> {
    let ran = machine.ask(&["openclaw", "mcp", "list", "--json"]);
    if !ran.ok {
        return Err(format!("{}. Run: openclaw mcp doctor", ran.reason));
    }
    match pyjson::loads(ran.stdout.trim()) {
        Ok(Val::Dict(servers)) => Ok(servers),
        _ => Err(
            "`openclaw mcp list --json` printed no server list. Run: openclaw mcp doctor".into(),
        ),
    }
}

fn connect_openclaw(machine: &Machine) -> Outcome {
    if machine.path("~/.openclaw/extensions/memtomem").exists() {
        return by_plugin(machine, "openclaw plugins uninstall memtomem");
    }
    let servers = match openclaw_servers(machine) {
        Ok(servers) => servers,
        Err(why) => return Outcome::failed(why),
    };
    // Its list hides the values of the environment, so a server is ours by its command line.
    let recorded = machine
        .record("openclaw", "openclaw-mcp")
        .and_then(|record| get(record, "entry"));
    let was = get(&servers, "memtomem");
    let ours = was.is_some_and(|was| recorded.is_some_and(|entry| words(entry) == words(was)));
    if (!ours || was.is_some_and(|was| words(was) == machine.server))
        && let Some(state) = state_among(machine, &servers)
    {
        return state;
    }
    let entry = machine.entry();
    let text = pyjson::dumps(&entry, None, true);
    let ran = run(
        &machine.env,
        &["openclaw", "mcp", "set", "memtomem", &text],
        "",
        CHANGE,
    );
    let now = openclaw_servers(machine).unwrap_or_default();
    if get(&now, "memtomem").is_none_or(|now| words(now) != machine.server) {
        let why = reason(&ran, "its command registered nothing");
        return Outcome::failed(format!("{why}. Run: openclaw mcp doctor"));
    }
    Outcome {
        undo: Some(dict([
            ("kind", Val::Str("openclaw-mcp".into())),
            ("entry", entry),
        ])),
        ..Outcome::new(Status::Connected, "restart the Gateway to load it")
    }
}

// All of them.

pub struct Agent {
    pub key: &'static str,
    pub label: &'static str,
    installed: fn(&Machine) -> bool,
    connect: fn(&Machine) -> Outcome,
}

pub const AGENTS: [Agent; 8] = [
    Agent {
        key: "claude",
        label: "Claude Code",
        installed: |machine| machine.has("claude"),
        connect: |machine| CLAUDE.connect(machine),
    },
    Agent {
        key: "codex",
        label: "Codex CLI",
        installed: |machine| machine.has("codex"),
        connect: |machine| CODEX.connect(machine),
    },
    Agent {
        key: "cursor",
        label: "Cursor",
        installed: cursor_installed,
        connect: connect_cursor,
    },
    Agent {
        key: "agy",
        label: "Antigravity CLI",
        installed: |machine| machine.has("agy"),
        connect: |machine| AGY.connect(machine),
    },
    Agent {
        key: "opencode",
        label: "OpenCode",
        installed: |machine| machine.has("opencode"),
        connect: connect_opencode,
    },
    Agent {
        key: "kimi",
        label: "Kimi Code",
        installed: |machine| machine.has("kimi") || kimi_home(machine).is_dir(),
        connect: connect_kimi,
    },
    Agent {
        key: "hermes",
        label: "Hermes Agent",
        installed: |machine| machine.has("hermes"),
        connect: connect_hermes,
    },
    Agent {
        key: "openclaw",
        label: "OpenClaw",
        installed: |machine| machine.has("openclaw"),
        connect: connect_openclaw,
    },
];

impl Agent {
    pub fn connect(&self, machine: &Machine) -> Outcome {
        if (self.installed)(machine) {
            (self.connect)(machine)
        } else {
            Outcome::new(Status::Missing, "")
        }
    }
}

/// What a person runs to remove what an agent's own command set up, by the kind of the record.
pub fn undo_command(kind: &str) -> Option<&'static str> {
    Some(match kind {
        "claude-plugin" => "claude plugin uninstall memtomem@memtomem",
        "claude-mcp" => "claude mcp remove memtomem -s user",
        "codex-plugin" => "codex plugin remove memtomem@memtomem",
        "codex-mcp" => "codex mcp remove memtomem",
        "agy-plugin" => "agy plugin uninstall memtomem",
        "agy-mcp" => "agy mcp remove memtomem",
        "hermes-plugin" => "hermes plugins remove memtomem",
        "hermes-mcp" => "hermes mcp remove memtomem",
        "openclaw-mcp" => "openclaw mcp unset memtomem",
        _ => return None,
    })
}

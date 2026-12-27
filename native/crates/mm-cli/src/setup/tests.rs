//! Connecting coding agents, and taking the connection back.

use std::path::{Path, PathBuf};

use mm_core::paths::Env;
use mm_core::pyjson::{Val, dumps, get, loads, set};

use super::agents::{AGENTS, Machine, Outcome, Status, undo_command};
use super::jsonfile;
use super::state::Dict;

/// A home of its own, removed at the end.
struct Home(PathBuf);

impl Drop for Home {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

const CURSOR: &str = ".cursor/mcp.json";
const OURS: &str = "/opt/mm/memtomem-server";

impl Home {
    fn new(name: &str) -> Self {
        let path = std::env::temp_dir().join(format!("mm-setup-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&path);
        std::fs::create_dir_all(path.join("bin")).unwrap();
        Self(std::fs::canonicalize(path).unwrap())
    }

    fn path(&self, name: &str) -> PathBuf {
        self.0.join(name)
    }

    fn write(&self, name: &str, text: &str) {
        let path = self.path(name);
        std::fs::create_dir_all(path.parent().unwrap()).unwrap();
        std::fs::write(path, text).unwrap();
    }

    fn read(&self, name: &str) -> String {
        std::fs::read_to_string(self.path(name)).unwrap()
    }

    fn names(&self, folder: &str) -> Vec<String> {
        let entries = std::fs::read_dir(self.path(folder)).unwrap();
        let mut names: Vec<_> = entries
            .map(|entry| entry.unwrap().file_name().to_string_lossy().into_owned())
            .collect();
        names.sort();
        names
    }

    fn machine(&self, records: Dict) -> Machine {
        let path = format!("{}:/usr/bin:/bin", self.path("bin").display());
        Machine {
            env: Env(vec![
                ("HOME".into(), self.0.clone().into()),
                ("USERPROFILE".into(), self.0.clone().into()),
                ("PATH".into(), path.into()),
            ]),
            server: vec![OURS.into()],
            records,
            meanwhile: Box::new(|| {}),
        }
    }

    fn connect(&self, agent: &str) -> Outcome {
        connect(agent, &self.machine(Dict::new()))
    }

    /// Connects while setup has `outcome` on record.
    fn again(&self, agent: &str, outcome: Outcome, server: &str) -> Outcome {
        let record = Val::Dict(outcome.undo.unwrap());
        let mut machine = self.machine(vec![(agent.into(), record)]);
        machine.server = vec![server.into()];
        connect(agent, &machine)
    }
}

fn connect(agent: &str, machine: &Machine) -> Outcome {
    let agent = AGENTS.iter().find(|a| a.key == agent).unwrap();
    agent.connect(machine)
}

fn json(text: &str) -> Val {
    loads(text).unwrap()
}

/// `value[a][b]..`
fn at<'a>(value: &'a Val, keys: &[&str]) -> &'a Val {
    keys.iter().fold(value, |value, key| {
        get(value.as_dict().unwrap(), key).unwrap()
    })
}

fn same(a: &Val, b: &str) {
    assert!(a.py_eq(&json(b)), "{} is not {b}", dumps(a, None, false));
}

fn take_back(outcome: &Outcome) -> (bool, String) {
    jsonfile::undo(outcome.undo.as_ref().unwrap(), &|| {})
}

#[test]
fn a_new_file_starts_this_program_and_undo_keeps_it_with_an_empty_section() {
    let home = Home::new("new");
    home.write(".cursor/x", "");
    let outcome = home.connect("cursor");
    assert_eq!(outcome.status, Status::Connected);
    let entry = json(&home.read(CURSOR));
    let entry = at(&entry, &["mcpServers", "memtomem"]);
    same(at(entry, &["command"]), &format!("{OURS:?}"));
    same(at(entry, &["args"]), "[]");

    let (done, text) = take_back(&outcome);
    assert!(done && text.contains(CURSOR), "{text}");
    same(&json(&home.read(CURSOR)), r#"{"mcpServers": {}}"#);
}

#[test]
fn an_existing_file_keeps_its_content_and_setup_names_the_copy() {
    let home = Home::new("existing");
    let original = r#"{"mcpServers":{"other":{"command":"x"}},   "keep": "한글", "n": 1.50}"#;
    home.write(CURSOR, original);
    let outcome = home.connect("cursor");
    let data = json(&home.read(CURSOR));
    same(at(&data, &["mcpServers", "other"]), r#"{"command": "x"}"#);
    same(at(&data, &["keep"]), "\"한글\"");
    assert!(home.read(CURSOR).contains("한글"));
    let names = home.names(".cursor");
    let backup = names
        .iter()
        .find(|name| name.contains(".mm-backup-"))
        .unwrap();
    assert!(outcome.detail.contains(backup));
    let backup = format!(".cursor/{backup}");
    assert_eq!(home.read(&backup), original);
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = home.path(&backup).metadata().unwrap().permissions().mode();
        assert_eq!(mode & 0o777, 0o600);
    }
    // A copy that is damaged since is no concern of undo.
    home.write(&backup, "");
    assert!(take_back(&outcome).0);
    same(&json(&home.read(CURSOR)), original);
    assert_eq!(home.read(&backup), "");
}

#[test]
fn undo_leaves_what_the_user_added_or_changed() {
    let home = Home::new("edited");
    home.write(CURSOR, r#"{"mcpServers": {"other": {"command": "x"}}}"#);
    let outcome = home.connect("cursor");
    let added =
        home.read(CURSOR)
            .replacen("\"other\"", "\"later\": {\"command\": \"y\"}, \"other\"", 1);
    home.write(CURSOR, &added);
    assert!(take_back(&outcome).0);
    let left = json(&home.read(CURSOR));
    let left = at(&left, &["mcpServers"]).as_dict().unwrap();
    assert_eq!(
        left.iter().map(|(k, _)| k.as_str()).collect::<Vec<_>>(),
        ["later", "other"]
    );

    let outcome = home.connect("cursor");
    let edited = home.read(CURSOR).replace("\"core\"", "\"full\"");
    home.write(CURSOR, &edited);
    let (done, text) = take_back(&outcome);
    assert!(!done && text.contains("edited since"), "{text}");
    assert_eq!(home.read(CURSOR), edited);
}

#[test]
fn undo_of_an_entry_removed_by_hand_is_done() {
    let home = Home::new("gone");
    home.write(".cursor/x", "");
    let outcome = home.connect("cursor");
    home.write(CURSOR, "{}");
    assert!(take_back(&outcome).0);
    std::fs::remove_file(home.path(CURSOR)).unwrap();
    let (done, text) = take_back(&outcome);
    assert!(done && text.contains("nothing was changed"));
    assert!(!home.path(CURSOR).exists());
}

#[cfg(unix)]
#[test]
fn a_linked_file_is_changed_through_the_link_both_ways() {
    let home = Home::new("link");
    home.write("dotfiles.json", "{}");
    home.write(".cursor/x", "");
    std::os::unix::fs::symlink(home.path("dotfiles.json"), home.path(CURSOR)).unwrap();
    let outcome = home.connect("cursor");
    assert!(home.read("dotfiles.json").contains("memtomem"));
    assert!(take_back(&outcome).0);
    assert!(home.path(CURSOR).is_symlink());
    same(&json(&home.read("dotfiles.json")), r#"{"mcpServers": {}}"#);
}

#[test]
fn an_edit_saved_meanwhile_is_not_lost() {
    let theirs = r#"{"mcpServers": {"theirs": {"command": "y"}}}"#;
    let home = Home::new("meanwhile");
    home.write(CURSOR, "{}");
    let saved = |path: PathBuf| move || std::fs::write(&path, theirs).unwrap();
    let mut machine = home.machine(Dict::new());
    machine.meanwhile = Box::new(saved(home.path(CURSOR)));
    let outcome = connect("cursor", &machine);
    assert!(outcome.status == Status::Failed && outcome.detail.contains("at the same time"));
    assert_eq!(home.names(".cursor"), ["mcp.json"]);
    assert_eq!(home.read(CURSOR), theirs);

    let outcome = home.connect("cursor");
    let (done, text) = jsonfile::undo(outcome.undo.as_ref().unwrap(), &saved(home.path(CURSOR)));
    assert!(!done && text.contains("at the same time"));
    assert_eq!(home.read(CURSOR), theirs);
}

#[test]
fn an_unusable_file_is_reported_and_not_touched() {
    for (n, text) in ["{broken", "[]", r#"{"mcpServers": []}"#]
        .iter()
        .enumerate()
    {
        let home = Home::new(&format!("unusable{n}"));
        home.write(CURSOR, text);
        let outcome = home.connect("cursor");
        assert_eq!(outcome.status, Status::Failed);
        assert!(outcome.detail.contains("mm setup again"));
        assert_eq!(home.read(CURSOR), *text);
        assert_eq!(home.names(".cursor"), ["mcp.json"]);
    }
}

#[test]
fn a_registration_somebody_else_made_is_kept_and_shown() {
    for (n, servers) in [
        r#"{"memtomem": {"command": "memtomem-server"}}"#,
        r#"{"notes": {"command": "uvx", "args": ["--from", "memtomem", "memtomem-server"]}}"#,
        r#"{"notes": {"command": ["uvx", "--from", "memtomem", "memtomem-server"]}}"#,
        r#"{"notes": {"command": "/venv/bin/python", "args": ["-m", "memtomem.server"]}}"#,
        r#"{"notes": {"command": "/x/mm", "args": ["serve-stdio"]}}"#,
    ]
    .iter()
    .enumerate()
    {
        let home = Home::new(&format!("kept{n}"));
        let before = format!("{{\"mcpServers\": {servers}}}");
        home.write(CURSOR, &before);
        let outcome = home.connect("cursor");
        assert_eq!(outcome.status, Status::Already, "{servers}");
        assert!(
            outcome.detail.contains("left as it is"),
            "{}",
            outcome.detail
        );
        assert_eq!(home.read(CURSOR), before);
    }
    let home = Home::new("other-name");
    home.write(
        CURSOR,
        r#"{"mcpServers": {"x": {"command": "my-memtomem-server-2"}}}"#,
    );
    assert_eq!(home.connect("cursor").status, Status::Connected);
}

#[test]
fn a_registration_that_is_switched_off_is_not_a_connection() {
    for (n, off) in [r#""enabled": false"#, r#""disabled": true"#]
        .iter()
        .enumerate()
    {
        let home = Home::new(&format!("off{n}"));
        let before = format!(r#"{{"mcpServers": {{"memtomem": {{"command": "x", {off}}}}}}}"#);
        home.write(CURSOR, &before);
        let outcome = home.connect("cursor");
        assert!(outcome.status == Status::Failed && outcome.detail.contains("switched off"));
        assert_eq!(home.read(CURSOR), before);
    }
}

#[test]
fn only_the_entry_setup_wrote_is_brought_up_to_date() {
    let home = Home::new("moved");
    home.write(".cursor/x", "");
    // What the Python setup wrote, and its record of it.
    let mut machine = home.machine(Dict::new());
    machine.server = vec!["/py/python".into(), "-m".into(), "memtomem.server".into()];
    let python = connect("cursor", &machine);
    let outcome = home.again("cursor", python, OURS);
    assert_eq!(outcome.status, Status::Connected);
    assert!(outcome.detail.contains("/py/python -m memtomem.server"));
    assert!(home.read(CURSOR).contains(OURS));
    assert!(take_back(&outcome).0);

    let ours = home.connect("cursor");
    let unchanged = home.read(CURSOR);
    let outcome = home.again("cursor", ours, OURS);
    assert_eq!(
        (outcome.status, outcome.detail.as_str()),
        (Status::Already, "")
    );
    assert_eq!(home.read(CURSOR), unchanged);

    let edited = unchanged.replace("\"core\"", "\"full\"");
    home.write(CURSOR, &edited);
    let record = Outcome {
        undo: Some(vec![
            ("kind".into(), Val::Str("json".into())),
            (
                "path".into(),
                Val::Str(home.path(CURSOR).to_string_lossy().into_owned()),
            ),
            ("section".into(), Val::Str("mcpServers".into())),
            (
                "entry".into(),
                at(&json(&unchanged), &["mcpServers", "memtomem"]).clone(),
            ),
        ]),
        ..home.connect("cursor")
    };
    assert_eq!(
        home.again("cursor", record, "/new/memtomem-server").status,
        Status::Already
    );
    assert_eq!(home.read(CURSOR), edited);
}

#[cfg(unix)]
mod commands {
    use super::*;

    impl Home {
        fn program(&self, name: &str, script: &str) {
            use std::os::unix::fs::PermissionsExt;
            let path = format!("bin/{name}");
            self.write(
                &path,
                &format!("#!/bin/sh\necho \"$*\" >> $HOME/calls\n{script}\n"),
            );
            let mode = std::fs::Permissions::from_mode(0o755);
            std::fs::set_permissions(self.path(&path), mode).unwrap();
        }

        /// A `claude` that lists `plugins`, and adds and removes a server when `works`.
        fn claude(&self, plugins: &str, works: bool) {
            let entry = r#"{"type": "stdio", "command": "%s", "args": [], "env": {"MEMTOMEM_TOOL_MODE": "core", "MEMTOMEM_EXTRA_TOOLS": "mem_update_coverage"}}"#;
            let act = if works {
                format!(
                    "'mcp add') for last; do :; done; printf '{{\"mcpServers\": {{\"memtomem\": {entry}}}}}' \"$last\" > $HOME/.claude.json;;\n\
                     'mcp remove') echo '{{}}' > $HOME/.claude.json;;"
                )
            } else {
                "mcp*) echo 'no' >&2; echo 'policy says no' >&2; exit 1;;".into()
            };
            self.program(
                "claude",
                &format!("case \"$1 $2\" in\n'plugin list') echo '{plugins}';;\n{act}\nesac"),
            );
        }

        fn calls(&self) -> Vec<String> {
            let calls = std::fs::read_to_string(self.path("calls")).unwrap_or_default();
            let changes = calls.lines().filter(|line| !line.contains(" list"));
            changes.map(str::to_owned).collect()
        }
    }

    const ENV: &str = r#""env": {"MEMTOMEM_TOOL_MODE": "core", "MEMTOMEM_EXTRA_TOOLS": "mem_update_coverage", "ORT_DISABLE_TELEMETRY": "1"}"#;

    fn python_entry(env: &str) -> String {
        format!(
            r#"{{"mcpServers": {{"memtomem": {{"type": "stdio", "command": "uvx", "args": ["--python", "3.12", "--from", "memtomem[onnx]==0.7.9", "memtomem-server"], {env}}}}}}}"#
        )
    }

    fn recorded(kind: &str) -> Outcome {
        Outcome {
            status: Status::Connected,
            detail: String::new(),
            undo: Some(vec![("kind".into(), Val::Str(kind.into()))]),
        }
    }

    #[test]
    fn claude_is_connected_once_its_settings_say_so() {
        let home = Home::new("claude");
        home.claude("[]", true);
        let outcome = home.connect("claude");
        assert_eq!(outcome.status, Status::Connected, "{}", outcome.detail);
        assert_eq!(
            home.calls(),
            [format!(
                "mcp add memtomem -s user -e MEMTOMEM_TOOL_MODE=core -e \
                 MEMTOMEM_EXTRA_TOOLS=mem_update_coverage -- {OURS}"
            )]
        );
        let kind = get(outcome.undo.as_ref().unwrap(), "kind")
            .unwrap()
            .py_str();
        assert_eq!(
            undo_command(&kind),
            Some("claude mcp remove memtomem -s user")
        );
        let outcome = home.again("claude", outcome, OURS);
        assert_eq!(
            (outcome.status, outcome.detail.as_str()),
            (Status::Already, "")
        );
        assert_eq!(home.calls().len(), 1);
    }

    #[test]
    fn a_command_that_fails_is_named_with_its_reason() {
        let home = Home::new("claude-no");
        home.claude("[]", false);
        let outcome = home.connect("claude");
        assert_eq!(outcome.status, Status::Failed);
        assert!(
            outcome
                .detail
                .contains("policy says no. Run: claude mcp add memtomem")
        );
    }

    #[test]
    fn the_server_of_the_python_setup_is_replaced_only_as_it_wrote_it() {
        let home = Home::new("claude-py");
        home.claude("[]", true);
        home.write(".claude.json", &python_entry(ENV));
        // Without a record, somebody else may have written it.
        assert_eq!(home.connect("claude").status, Status::Already);
        let edited = python_entry(&ENV.replace("core", "full"));
        home.write(".claude.json", &edited);
        let outcome = home.again("claude", recorded("claude-mcp"), OURS);
        assert!(outcome.status == Status::Already && outcome.detail.contains("uvx"));
        assert!(home.calls().is_empty());

        home.write(".claude.json", &python_entry(ENV));
        let outcome = home.again("claude", recorded("claude-mcp"), OURS);
        assert_eq!(outcome.status, Status::Connected, "{}", outcome.detail);
        assert!(outcome.detail.starts_with("it started `uvx --python 3.12"));
        assert_eq!(home.calls().len(), 2);
        assert!(home.read(".claude.json").contains(OURS));
    }

    #[test]
    fn a_plugin_that_starts_the_python_program_is_left_and_explained() {
        let on = r#"[{"id": "memtomem@memtomem", "scope": "user", "enabled": true}]"#;
        let home = Home::new("claude-plugin");
        home.claude(on, true);
        let outcome = home.connect("claude");
        assert_eq!(outcome.status, Status::Failed);
        assert!(
            outcome.detail.contains("uvx, which is not installed"),
            "{}",
            outcome.detail
        );
        home.program("uvx", "");
        let outcome = home.connect("claude");
        assert_eq!(outcome.status, Status::Already);
        assert!(
            outcome
                .detail
                .contains("claude plugin uninstall memtomem@memtomem")
        );

        home.claude(&on.replace("true", "false"), true);
        assert!(home.connect("claude").detail.contains("switched off"));
        home.claude(&on.replace("user", "project"), true);
        assert_eq!(home.connect("claude").status, Status::Connected);
        home.claude(on, true);
        assert!(home.connect("claude").detail.contains("registered twice"));
        assert_eq!(home.calls().len(), 1);
    }

    #[test]
    fn a_claude_that_cannot_be_asked_is_not_changed() {
        let home = Home::new("claude-unknown");
        home.claude("no list", true);
        assert_eq!(home.connect("claude").status, Status::Failed);
        home.claude("[]", true);
        home.write(".claude.json", "{broken");
        assert_eq!(home.connect("claude").status, Status::Failed);
        home.write(".claude.json", "{}");
        home.write(".claude/settings.json", r#"{"allowedMcpServers": []}"#);
        assert_eq!(home.connect("claude").status, Status::Failed);
        assert!(home.calls().is_empty());
    }

    #[test]
    fn codex_is_asked_for_its_servers() {
        let home = Home::new("codex");
        let row = format!(
            r#"[{{"name": "memtomem", "enabled": true, "transport": {{"type": "stdio", "command": "{OURS}", "args": [], "env": {{"MEMTOMEM_TOOL_MODE": "core", "MEMTOMEM_EXTRA_TOOLS": "mem_update_coverage"}}, "env_vars": [], "cwd": null}}, "startup_timeout_sec": null}}]"#
        );
        home.write("rows", "[]");
        home.write("after", &row);
        home.program(
            "codex",
            "case \"$1 $2\" in\n'plugin list') echo '{\"installed\": [], \"available\": []}';;\n\
             'mcp list') cat $HOME/rows;;\n'mcp add') cp $HOME/after $HOME/rows;;\nesac",
        );
        assert_eq!(home.connect("codex").status, Status::Connected);
        assert_eq!(home.connect("codex").status, Status::Already);
        home.write("rows", &row.replace("true", "false"));
        assert!(home.connect("codex").detail.contains("switched off"));
        home.program("codex", "exit 3");
        assert!(home.connect("codex").detail.contains("exit code 3"));
    }

    #[test]
    fn openclaw_is_connected_once_its_own_list_says_so() {
        let home = Home::new("openclaw");
        home.write("servers", r#"{"other": {"command": "x"}}"#);
        home.program(
            "openclaw",
            "case \"$2\" in\nlist) cat $HOME/servers;;\n\
             set) printf '{\"memtomem\": %s}' \"$4\" > $HOME/servers;;\nesac",
        );
        let outcome = home.connect("openclaw");
        assert_eq!(outcome.status, Status::Connected, "{}", outcome.detail);
        assert_eq!(home.connect("openclaw").status, Status::Already);
        let outcome = home.again("openclaw", outcome, "/new/memtomem-server");
        assert_eq!(outcome.status, Status::Connected);

        home.write("servers", "[]");
        let calls = home.calls().len();
        assert_eq!(home.connect("openclaw").status, Status::Failed);
        home.write("servers", "{}");
        home.program("openclaw", "[ $2 = list ] && cat $HOME/servers");
        assert!(
            home.connect("openclaw")
                .detail
                .contains("Run: openclaw mcp doctor")
        );
        assert_eq!(home.calls().len(), calls + 1);
    }

    #[test]
    fn hermes_is_connected_once_its_settings_say_so() {
        let home = Home::new("hermes");
        let settings = ".hermes/config.yaml";
        home.write(
            settings,
            "model: x\n# memtomem-server\nother:\n  memtomem: 1\n",
        );
        home.program(
            "hermes",
            "read answer; [ \"$answer\" = y ] && \
             printf 'mcp_servers:\\n  memtomem:\\n    command: x\\n' >> $HOME/.hermes/config.yaml",
        );
        assert_eq!(home.connect("hermes").status, Status::Connected);
        assert_eq!(home.connect("hermes").status, Status::Already);
        assert_eq!(home.calls().len(), 1);
    }

    #[test]
    fn a_program_that_does_not_end_is_stopped() {
        use crate::setup::process::run;
        let home = Home::new("slow");
        home.program("slow", "sleep 30 & sleep 30");
        let begun = std::time::Instant::now();
        let time = std::time::Duration::from_millis(300);
        let ran = run(&home.machine(Dict::new()).env, &["slow"], "", time);
        assert!(!ran.ok && ran.reason.contains("did not finish"));
        assert!(begun.elapsed().as_secs() < 10);
    }
}

fn opencode(home: &Home) -> Outcome {
    home.write("bin/opencode", "");
    home.write("bin/opencode.exe", "");
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = std::fs::Permissions::from_mode(0o755);
        std::fs::set_permissions(home.path("bin/opencode"), mode).unwrap();
    }
    home.connect("opencode")
}

#[test]
fn opencode_files_are_read_together_and_with_comments() {
    let folder = ".config/opencode";
    let read = |name: &str, files: &[(&str, &str)]| {
        let home = Home::new(name);
        for (file, text) in files {
            home.write(&format!("{folder}/{file}"), text);
        }
        opencode(&home)
    };
    let commented = "{\n  // mine\n  \"mcp\": {\"memtomem\": {\"type\": \"local\"}},\n}";
    assert_eq!(
        read("oc-jsonc", &[("opencode.jsonc", commented)]).status,
        Status::Already
    );
    let on = r#"{"mcp": {"memtomem": {"command": ["memtomem-server"]}}}"#;
    let off = r#"{"mcp": {"memtomem": {"enabled": false}}}"#;
    let both = read("oc-off", &[("opencode.json", on), ("opencode.jsonc", off)]);
    assert!(both.detail.contains("switched off"));
    let plugin = read(
        "oc-plugin",
        &[("opencode.json", r#"{"plugin": ["opencode-memtomem@0.3"]}"#)],
    );
    assert!(plugin.detail.contains("opencode-memtomem"));
    for name in ["opencode-memtomem-disabled", "my-opencode-memtomem@1"] {
        let text = format!(r#"{{"plugin": ["{name}"]}}"#);
        assert_eq!(
            read("oc-other", &[("opencode.json", &text)]).status,
            Status::Connected
        );
    }
    let removed = "{\n  // \"memtomem\" was removed, and so was opencode-memtomem\n  \"theme\": \
                   \"a // b, }\", /* \"mcp\": {\"memtomem\": {}} */\n}\n";
    assert_eq!(
        read("oc-removed", &[("opencode.jsonc", removed)]).status,
        Status::Connected
    );
    let broken = read("oc-broken", &[("opencode.jsonc", r#"{"mcp": {"memtomem""#)]);
    assert!(broken.status == Status::Failed && broken.detail.contains("is unknown"));
}

#[test]
fn the_opencode_entry_has_its_own_shape() {
    let home = Home::new("oc-shape");
    let outcome = opencode(&home);
    let data = json(&home.read(".config/opencode/opencode.json"));
    let entry = at(&data, &["mcp", "memtomem"]);
    same(at(entry, &["command"]), &format!("[{OURS:?}]"));
    same(at(entry, &["type"]), "\"local\"");
    same(
        at(entry, &["environment", "MEMTOMEM_EXTRA_TOOLS"]),
        "\"mem_update_coverage\"",
    );
    assert!(take_back(&outcome).0);
}

#[test]
fn comments_and_commas_go_and_strings_stay() {
    let text = r#"{"a\"//": "/* x */, }", /* c */ "b": [1, 2, ], // d
    "c": 3, }"#;
    let mut wanted = Dict::new();
    set(&mut wanted, "a\"//", Val::Str("/* x */, }".into()));
    set(&mut wanted, "b", Val::List(vec![Val::Int(1), Val::Int(2)]));
    set(&mut wanted, "c", Val::Int(3));
    assert!(json(&jsonfile::plain(text)).py_eq(&Val::Dict(wanted)));
}

#[test]
fn every_kind_of_record_can_be_undone() {
    let source = include_str!("agents.rs");
    let kinds = source
        .split("Val::Str(\"")
        .filter_map(|rest| rest.split('"').next());
    for kind in kinds.filter(|kind| kind.ends_with("-mcp")) {
        assert!(undo_command(kind).is_some(), "{kind}");
    }
    for agent in ["claude", "codex", "agy"] {
        for kind in ["mcp", "plugin"] {
            assert!(undo_command(&format!("{agent}-{kind}")).is_some());
        }
    }
}

#[test]
fn an_absent_agent_is_not_connected() {
    let home = Home::new("absent");
    assert_eq!(home.connect("claude").status, Status::Missing);
    assert_eq!(home.connect("kimi").status, Status::Missing);
    assert!(!Path::new(&home.path(".claude.json")).exists());
}

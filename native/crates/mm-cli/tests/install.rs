//! `install/install.sh` with a release served from this machine, and `mm setup` as it runs it.

const SH: &str = include_str!("../../../install/install.sh");
const PS1: &str = include_str!("../../../install/install.ps1");

#[test]
fn both_scripts_install_this_version() {
    let version = env!("CARGO_PKG_VERSION");
    assert!(SH.contains(&format!("version=\"${{MEMTOMEM_VERSION:-{version}}}\"")));
    assert!(PS1.contains(&format!("else {{ '{version}' }}")));
}

#[cfg(unix)]
mod unix {
    use super::SH;
    use std::io::{Read, Write};
    use std::net::TcpListener;
    use std::path::{Path, PathBuf};
    use std::process::{Command, Output};

    const NAMES: [&str; 4] = ["mm", "memtomem", "memtomem-server", "memtomem-hook"];

    /// A home and a release of its own, both removed at the end.
    struct Machine {
        root: PathBuf,
        base: String,
    }

    impl Drop for Machine {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.root);
        }
    }

    fn text(output: &Output) -> String {
        let bytes = [&output.stdout[..], &output.stderr[..]].concat();
        String::from_utf8_lossy(&bytes).into_owned()
    }

    fn serve(folder: PathBuf) -> String {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let mut stream = stream.unwrap();
                let mut request = Vec::new();
                let mut byte = [0];
                while !request.ends_with(b"\r\n\r\n") && stream.read(&mut byte).unwrap_or(0) == 1 {
                    request.push(byte[0]);
                }
                let request = String::from_utf8_lossy(&request).into_owned();
                let name = request.split(' ').nth(1).unwrap_or("/")[1..].to_owned();
                let (status, body) = match std::fs::read(folder.join(name)) {
                    Ok(body) => ("200 OK", body),
                    Err(_) => ("404 Not Found", Vec::new()),
                };
                let length = body.len();
                let head = format!(
                    "HTTP/1.1 {status}\r\nContent-Length: {length}\r\nConnection: close\r\n\r\n"
                );
                let _ = stream.write_all(head.as_bytes());
                let _ = stream.write_all(&body);
            }
        });
        base
    }

    impl Machine {
        fn new(name: &str) -> Self {
            let root = Path::new(env!("CARGO_TARGET_TMPDIR")).join(format!("install-{name}"));
            let _ = std::fs::remove_dir_all(&root);
            for folder in ["home dir/work", "tmp", "release"] {
                std::fs::create_dir_all(root.join(folder)).unwrap();
            }
            let system = if cfg!(target_os = "macos") {
                "apple-darwin"
            } else {
                "unknown-linux-musl"
            };
            let version = env!("CARGO_PKG_VERSION");
            let release = format!("mm-{version}-{}-{system}", std::env::consts::ARCH);
            let base = serve(root.join("release"));
            let machine = Self { root, base };
            let script = format!(
                "mkdir {release} && cp '{}' {release}/mm && tar -czf {release}.tar.gz {release} && \
                 rm -r {release} && {{ sha256sum *.gz || shasum -a 256 *.gz; }} > SHA256SUMS",
                env!("CARGO_BIN_EXE_mm")
            );
            let made = machine
                .shell(&script)
                .current_dir(machine.root.join("release"))
                .output();
            assert!(made.unwrap().status.success());
            machine
        }

        fn home(&self, name: &str) -> PathBuf {
            let home = self.root.join("home dir");
            if name.is_empty() {
                home
            } else {
                home.join(name)
            }
        }

        fn command(&self, program: &str) -> Command {
            let mut command = Command::new(program);
            command
                .env_clear()
                .env("HOME", self.home(""))
                .env("TMPDIR", self.root.join("tmp"))
                .env("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")
                .env("SHELL", "/bin/zsh")
                .env("MEMTOMEM_BASE_URL", &self.base)
                // No model host.
                .env("HF_ENDPOINT", "http://127.0.0.1:1")
                .env("MEMTOMEM_NATIVE_IDLE_SECONDS", "1")
                .current_dir(self.home("work"));
            command
        }

        fn shell(&self, script: &str) -> Command {
            let mut command = self.command("/bin/sh");
            command.args(["-c", script]);
            command
        }

        /// What `curl … | sh -s -- <args>` does.
        fn install(&self, script: &str, args: &[&str]) -> Output {
            std::fs::write(self.root.join("script"), script).unwrap();
            let script = std::fs::File::open(self.root.join("script")).unwrap();
            self.command("/bin/sh")
                .args(["-s", "--"])
                .args(args)
                .stdin(script)
                .output()
                .unwrap()
        }

        fn mm(&self, args: &[&str]) -> Output {
            let mm = self.home(".local/bin/mm");
            self.command(mm.to_str().unwrap())
                .args(args)
                .output()
                .unwrap()
        }

        fn is_untouched(&self) -> bool {
            let entries = std::fs::read_dir(self.home("")).unwrap();
            entries.count() == 1 && std::fs::read_dir(self.root.join("tmp")).unwrap().count() == 0
        }
    }

    #[test]
    fn one_command_shows_a_memory_and_can_be_run_again_and_taken_back() {
        let machine = Machine::new("once");
        std::fs::write(machine.home(".zshenv"), "mine=1\n\n").unwrap();
        std::fs::create_dir(machine.home(".cursor")).unwrap();
        let done = machine.install(SH, &["--preset", "minimal"]);
        let shown = text(&done);
        assert!(done.status.success(), "{shown}");
        assert!(shown.contains("Cursor           connected"), "{shown}");
        assert!(shown.contains("and found:\n  memtomem "), "{shown}");
        assert!(shown.contains("Open a new terminal"), "{shown}");
        for name in NAMES {
            assert!(machine.home(".local/bin").join(name).is_file(), "{name}");
        }
        let agent = std::fs::read_to_string(machine.home(".cursor/mcp.json")).unwrap();
        assert!(
            agent.contains("home dir/.local/bin/memtomem-server\""),
            "{agent}"
        );
        let new_shell = machine
            .shell(". \"$HOME/.zshenv\" && command -v memtomem-hook")
            .output();
        assert!(new_shell.unwrap().status.success());

        let again = machine.install(SH, &[]);
        assert!(
            text(&again).contains("Cursor           already connected"),
            "{}",
            text(&again)
        );
        assert!(!text(&again).contains("downloading the model"));
        let profile = std::fs::read_to_string(machine.home(".zshenv")).unwrap();
        assert_eq!(profile.matches("memtomem installer").count(), 1);

        let removed = machine.install(SH, &["--uninstall"]);
        assert!(removed.status.success(), "{}", text(&removed));
        assert_eq!(
            std::fs::read_dir(machine.home(".local/bin"))
                .unwrap()
                .count(),
            0
        );
        assert_eq!(
            std::fs::read_to_string(machine.home(".zshenv")).unwrap(),
            "mine=1\n\n"
        );
        let agent = std::fs::read_to_string(machine.home(".cursor/mcp.json")).unwrap();
        assert!(!agent.contains("memtomem"));
        assert!(machine.home("memories/memtomem-installed.md").exists());
        assert!(machine.home(".memtomem/memtomem.db").exists());
        assert!(text(&machine.install(SH, &["--uninstall"])).contains("Nothing to remove"));
    }

    /// A program on the `PATH` of the installer, in front of nothing else.
    fn program(machine: &Machine, name: &str, script: &str) -> String {
        use std::os::unix::fs::PermissionsExt;
        let folder = machine.root.join("programs");
        std::fs::create_dir_all(&folder).unwrap();
        std::fs::write(folder.join(name), format!("#!/bin/sh\n{script}\n")).unwrap();
        let mode = std::fs::Permissions::from_mode(0o755);
        std::fs::set_permissions(folder.join(name), mode).unwrap();
        format!("{}:/usr/bin:/bin:/usr/sbin:/sbin", folder.display())
    }

    #[test]
    fn the_doctor_passes_an_install_and_names_the_plugin_that_doubles_it() {
        let machine = Machine::new("doctor");
        let rows = machine.root.join("rows");
        std::fs::write(&rows, "[]").unwrap();
        // It writes the entry that Claude Code writes.
        let script = format!(
            "case \"$1 $2\" in\n'plugin list') cat '{}';;\n'mcp add') for last; do :; done\n\
             printf '{{\"mcpServers\": {{\"memtomem\": {{\"type\": \"stdio\", \"command\": \
             \"%s\", \"args\": [], \"env\": {{\"MEMTOMEM_TOOL_MODE\": \"core\", \
             \"MEMTOMEM_EXTRA_TOOLS\": \"mem_update_coverage\"}}}}}}}}' \"$last\" \
             > \"$HOME/.claude.json\";;\nesac",
            rows.display()
        );
        let path = program(&machine, "claude", &script);
        std::fs::write(machine.root.join("install.sh"), SH).unwrap();
        let script = format!(
            "'{}' --preset minimal",
            machine.root.join("install.sh").display()
        );
        let done = machine
            .shell(&format!("sh {script}"))
            .env("PATH", &path)
            .output()
            .unwrap();
        assert!(
            text(&done).contains("Claude Code      connected"),
            "{}",
            text(&done)
        );

        let doctor = || {
            let mut mm = machine.command(machine.home(".local/bin/mm").to_str().unwrap());
            mm.args(["doctor", "--claude-mcp"])
                .env("PATH", &path)
                .output()
                .unwrap()
        };
        let fresh = doctor();
        let said = text(&fresh);
        assert_eq!(fresh.status.code(), Some(0), "{said}");
        assert!(said.starts_with("Claude MCP: pass"), "{said}");
        assert!(
            !said.contains("remove") && !said.contains("Warning"),
            "{said}"
        );

        let plugin = machine.root.join("plugin");
        std::fs::create_dir_all(plugin.join(".claude-plugin")).unwrap();
        std::fs::write(
            plugin.join(".claude-plugin/plugin.json"),
            r#"{"name": "memtomem"}"#,
        )
        .unwrap();
        let server =
            r#"{"mcpServers": {"memtomem": {"command": "uvx", "args": ["memtomem-server"]}}}"#;
        std::fs::write(plugin.join(".mcp.json"), server).unwrap();
        let row = format!(
            r#"[{{"id": "memtomem@memtomem", "scope": "user", "enabled": true, "installPath": "{}"}}]"#,
            plugin.display()
        );
        std::fs::write(&rows, row).unwrap();
        let doubled = doctor();
        let said = text(&doubled);
        assert_eq!(doubled.status.code(), Some(1), "{said}");
        assert!(
            said.contains("duplicates the tools of the native server"),
            "{said}"
        );
        assert!(
            said.contains("claude plugin uninstall memtomem@memtomem -s user"),
            "{said}"
        );
    }

    #[test]
    fn a_script_that_was_cut_off_runs_nothing() {
        let machine = Machine::new("cut");
        let last = SH.trim_end().rfind('\n').unwrap() + 1;
        let ends = SH.rfind('}').unwrap();
        for end in last..=ends {
            let done = machine.install(&SH[..end], &[]);
            assert!(machine.is_untouched(), "cut at {:?}", &SH[last..end]);
            assert!(!text(&done).contains("downloading"));
        }
    }

    #[test]
    fn a_wrong_download_is_not_used() {
        let machine = Machine::new("wrong");
        let sums = machine.root.join("release/SHA256SUMS");
        let right = std::fs::read_to_string(&sums).unwrap();
        let other = format!("{}{}", "0".repeat(64), &right[64..]);
        let elsewhere = right.replace(" mm-", " not-mm-");
        for (listed, said) in [
            (other, "does not match its checksum"),
            (elsewhere, "has no checksum"),
            (String::new(), "has no checksum"),
        ] {
            std::fs::write(&sums, listed).unwrap();
            let done = machine.install(SH, &[]);
            assert!(
                !done.status.success() && text(&done).contains(said),
                "{}",
                text(&done)
            );
            assert!(machine.is_untouched());
        }
        std::fs::remove_file(&sums).unwrap();
        let done = machine.install(SH, &[]);
        assert!(
            text(&done).contains("could not download"),
            "{}",
            text(&done)
        );
        assert!(machine.is_untouched());
    }

    #[test]
    fn only_the_links_of_a_python_memtomem_make_room_and_they_come_back() {
        let machine = Machine::new("python");
        let bin = machine.home(".local/bin");
        std::fs::create_dir_all(&bin).unwrap();
        std::fs::write(bin.join("mm"), "another program").unwrap();
        let done = machine.install(SH, &["--preset", "minimal"]);
        assert!(!done.status.success());
        assert!(
            text(&done).contains("belongs to another program"),
            "{}",
            text(&done)
        );
        assert_eq!(
            std::fs::read_to_string(bin.join("mm")).unwrap(),
            "another program"
        );

        let python = machine.home(".local/share/uv/tools/memtomem/bin");
        std::fs::create_dir_all(&python).unwrap();
        std::fs::remove_file(bin.join("mm")).unwrap();
        for name in &NAMES[..3] {
            use std::os::unix::fs::PermissionsExt;
            let script = "#!/bin/sh\necho \"python $*\"\n";
            std::fs::write(python.join(name), script).unwrap();
            let mode = std::fs::Permissions::from_mode(0o755);
            std::fs::set_permissions(python.join(name), mode).unwrap();
            std::os::unix::fs::symlink(python.join(name), bin.join(name)).unwrap();
        }
        for _ in 0..2 {
            let done = machine.install(SH, &["--preset", "minimal"]);
            assert!(done.status.success(), "{}", text(&done));
            assert!(
                text(&done).contains("Python memtomem: found at "),
                "{}",
                text(&done)
            );
        }
        // What is not here yet is still done by the Python program.
        assert_eq!(text(&machine.mm(&["warmup"])), "python warmup\n");
        let done = machine.install(SH, &["--uninstall"]);
        assert!(done.status.success(), "{}", text(&done));
        for name in &NAMES[..3] {
            assert_eq!(
                std::fs::read_link(bin.join(name)).unwrap(),
                python.join(name)
            );
        }
        assert!(!bin.join("memtomem-hook").exists());
    }

    #[test]
    fn a_blocked_model_host_leaves_keyword_search_and_a_command() {
        let machine = Machine::new("blocked");
        let done = machine.install(SH, &["--no-agents"]);
        let shown = text(&done);
        assert!(done.status.success(), "{shown}");
        let settings = machine.home(".memtomem/config.json");
        let keyword = std::fs::read_to_string(&settings).unwrap();
        if shown.contains("downloading the model") {
            assert!(
                shown.contains("the model host 127.0.0.1:1 could not be reached"),
                "{shown}"
            );
            assert!(shown.contains("run: mm setup --preset english"), "{shown}");
        }
        assert!(keyword.contains("\"provider\": \"none\""));
        assert!(!machine.home(".memtomem/setup.json").exists());
        let later = text(&machine.mm(&["setup", "--no-agents"]));
        assert!(!later.contains("Semantic search"), "{later}");

        // A switch that ended between the settings and the store is settled by the next run.
        let other = keyword
            .replace("\"none\"", "\"openai\"")
            .replace("\"model\": \"\"", "\"model\": \"m\"")
            .replace("\"dimension\": 0", "\"dimension\": 3");
        std::fs::write(&settings, other).unwrap();
        let _ = machine.mm(&["setup", "--no-agents"]);
        std::fs::write(&settings, keyword).unwrap();
        let settled = machine.mm(&["setup", "--no-agents"]);
        assert!(settled.status.success(), "{}", text(&settled));
        assert!(text(&settled).contains("and found:"));
    }
}

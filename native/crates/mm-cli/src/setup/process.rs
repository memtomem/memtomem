//! Running an agent's own command.

use std::ffi::OsString;
use std::io::{Read, Write};
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::mpsc;
use std::time::{Duration, Instant};

use mm_core::paths::Env;
use mm_core::py::scrub_text;

/// Installing a plugin or connecting to a server for the first time takes longer than a question.
pub const CHANGE: Duration = Duration::from_secs(180);
pub const QUESTION: Duration = Duration::from_secs(30);

#[derive(Debug, Default)]
pub struct Ran {
    pub ok: bool,
    /// Why not.
    pub reason: String,
    pub stdout: String,
}

impl Ran {
    fn failed(reason: String) -> Self {
        Self {
            reason,
            ..Self::default()
        }
    }
}

fn runs(path: &Path) -> bool {
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        path.metadata()
            .is_ok_and(|found| found.is_file() && found.permissions().mode() & 0o111 != 0)
    }
    #[cfg(windows)]
    path.is_file()
}

/// `shutil.which(name)`, without the current directory.
pub fn which(env: &Env, name: &str) -> Option<PathBuf> {
    let names: Vec<String> = if cfg!(windows) {
        [".exe", ".cmd", ".bat"]
            .map(|end| format!("{name}{end}"))
            .into()
    } else {
        vec![name.to_owned()]
    };
    std::env::split_paths(env.get("PATH")?)
        .filter(|directory| directory.is_absolute())
        .flat_map(|directory| names.iter().map(move |name| directory.join(name)))
        .find(|path| runs(path))
}

/// Reads to the end on another thread: a program that is killed can leave a child that keeps the
/// pipe open.
fn reader(mut pipe: impl Read + Send + 'static) -> mpsc::Receiver<Vec<u8>> {
    let (send, receive) = mpsc::channel();
    std::thread::spawn(move || {
        let mut bytes = Vec::new();
        let _ = pipe.read_to_end(&mut bytes);
        let _ = send.send(bytes);
    });
    receive
}

/// Runs `argv` in the home directory, where no project's settings apply, with `answers` as its
/// input.
pub fn run(env: &Env, argv: &[&str], answers: &str, time: Duration) -> Ran {
    let name = argv[0];
    let Some(program) = which(env, name) else {
        return Ran::failed(format!("{name} is not on PATH"));
    };
    let home = mm_core::paths::expanduser_in(env, Path::new("~"));
    let mut command = Command::new(program);
    command
        .args(argv[1..].iter().map(OsString::from))
        .env_clear()
        .envs(env.0.iter().map(|(name, value)| (name, value)))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    if let Ok(home) = home {
        command.current_dir(home);
    }
    let mut child = match command.spawn() {
        Ok(child) => child,
        Err(error) => return Ran::failed(format!("`{name}` could not be started ({error})")),
    };
    if let Some(mut input) = child.stdin.take() {
        let _ = input.write_all(answers.as_bytes());
    }
    let stdout = child.stdout.take().map(reader);
    let stderr = child.stderr.take().map(reader);
    let deadline = Instant::now() + time;
    let status = loop {
        match child.try_wait() {
            Ok(Some(status)) => break status,
            Ok(None) if Instant::now() < deadline => {
                std::thread::sleep(Duration::from_millis(10));
            }
            Ok(None) => {
                let _ = child.kill();
                let _ = child.wait();
                let seconds = time.as_secs();
                return Ran::failed(format!("`{name}` did not finish within {seconds} seconds"));
            }
            Err(error) => return Ran::failed(format!("`{name}` was lost ({error})")),
        }
    };
    let text = |pipe: Option<mpsc::Receiver<Vec<u8>>>| {
        let bytes = pipe.and_then(|pipe| pipe.recv_timeout(Duration::from_secs(5)).ok());
        String::from_utf8_lossy(&bytes.unwrap_or_default()).into_owned()
    };
    let (stdout, stderr) = (text(stdout), text(stderr));
    if status.success() {
        return Ran {
            ok: true,
            stdout,
            ..Ran::default()
        };
    }
    // The last line with text is where these programs put the error.
    let last = |text: &str| {
        let lines = text.lines().map(str::trim);
        lines.rev().find(|line| !line.is_empty()).map(str::to_owned)
    };
    let reason = match last(&stdout).or_else(|| last(&stderr)) {
        Some(line) => {
            let line = crate::output::strip_ansi(&line).into_owned();
            scrub_text(&line).chars().take(200).collect()
        }
        None => match status.code() {
            Some(code) => format!("exit code {code}"),
            None => "it was killed".into(),
        },
    };
    Ran {
        ok: false,
        reason,
        stdout,
    }
}

/// `shlex.join(argv)`.
pub fn command_line<S: AsRef<str>>(argv: &[S]) -> String {
    let quoted = argv.iter().map(|word| {
        let word = word.as_ref();
        let plain = |c: char| c.is_ascii_alphanumeric() || "@%+=:,./-_\\".contains(c);
        if !word.is_empty() && word.chars().all(plain) {
            word.to_owned()
        } else if cfg!(windows) {
            format!("\"{word}\"")
        } else {
            format!("'{}'", word.replace('\'', "'\"'\"'"))
        }
    });
    quoted.collect::<Vec<_>>().join(" ")
}

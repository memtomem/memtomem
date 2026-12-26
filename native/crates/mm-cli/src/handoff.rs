//! Running the Python program for what this one does not do.

use std::ffi::OsString;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::mpsc;
use std::time::{Duration, Instant};

/// Names the Python `mm` to use.
const CHOICE: &str = "MEMTOMEM_PYTHON_MM";
/// The native programs a hand-off already went through. Two installed copies would otherwise
/// find each other on `PATH` for ever.
const PASSED: &str = "MEMTOMEM_NATIVE_PASSED";

fn passed() -> Vec<PathBuf> {
    let mut passed: Vec<PathBuf> = std::env::var_os(PASSED)
        .map(|paths| std::env::split_paths(&paths).collect())
        .unwrap_or_default();
    if let Ok(own) = std::env::current_exe().and_then(std::fs::canonicalize)
        && !passed.contains(&own)
    {
        passed.push(own);
    }
    passed
}

fn is_program(path: &Path) -> bool {
    let Ok(found) = std::fs::metadata(path) else {
        return false;
    };
    #[cfg(unix)]
    let runs = std::os::unix::fs::PermissionsExt::mode(&found.permissions()) & 0o111 != 0;
    #[cfg(windows)]
    let runs = true;
    found.is_file() && runs
}

/// The first `mm` or `memtomem` on `PATH` that is not a native program we came through.
fn on_path(passed: &[PathBuf]) -> Option<PathBuf> {
    let names: &[&str] = if cfg!(windows) {
        &["mm.exe", "memtomem.exe"]
    } else {
        &["mm", "memtomem"]
    };
    std::env::split_paths(&std::env::var_os("PATH")?)
        .flat_map(|directory| names.iter().map(move |name| directory.join(name)))
        .filter(|path| is_program(path))
        .find(|path| std::fs::canonicalize(path).is_ok_and(|path| !passed.contains(&path)))
}

/// The command that runs the Python program with these arguments, or `None` without one.
fn command(args: &[OsString]) -> Option<Command> {
    let passed = passed();
    let program = match std::env::var_os(CHOICE).filter(|path| !path.is_empty()) {
        Some(path) => PathBuf::from(path),
        None => on_path(&passed)?,
    };
    let mut command = Command::new(program);
    command.args(args);
    if let Ok(passed) = std::env::join_paths(&passed) {
        command.env(PASSED, passed);
    }
    Some(command)
}

/// Runs the Python program with the arguments of this one and ends as it ends. Returns why it
/// could not.
pub fn run(args: &[OsString], why: &str) -> String {
    let Some(command) = command(args) else {
        return format!(
            "{why}, and no Python memtomem was found to do it. Install it with \
             `uv tool install 'memtomem[all]'`, or name its `mm` in {CHOICE}."
        );
    };
    let program = PathBuf::from(command.get_program());
    let failed = become_command(command);
    format!(
        "{why}, and the Python memtomem at {} did not start: {failed}",
        program.display()
    )
}

#[cfg(unix)]
fn become_command(mut command: Command) -> std::io::Error {
    std::os::unix::process::CommandExt::exec(&mut command)
}

#[cfg(windows)]
fn become_command(mut command: Command) -> std::io::Error {
    match command.status() {
        Ok(status) => std::process::exit(status.code().unwrap_or(1)),
        Err(error) => error,
    }
}

/// Runs the Python program and returns its exit code and its stdout, or why there is none. It is
/// killed when `time` is over.
pub fn captured(args: &[OsString], time: Duration) -> Result<(i32, Vec<u8>), String> {
    let mut command = command(args).ok_or("no Python memtomem was found to do it")?;
    let begun = Instant::now();
    let mut child = command
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|error| error.to_string())?;
    let (send, receive) = mpsc::channel();
    let mut stdout = child.stdout.take();
    std::thread::spawn(move || {
        let mut bytes = Vec::new();
        let read = stdout.as_mut().map(|out| out.read_to_end(&mut bytes));
        let _ = send.send(match read {
            Some(Err(error)) => Err(error.to_string()),
            _ => Ok(bytes),
        });
    });
    let output = receive.recv_timeout(time);
    // A closed stdout is not yet an end.
    while output.is_ok() && begun.elapsed() < time {
        match child.try_wait() {
            Ok(None) => std::thread::sleep(Duration::from_millis(1)),
            Ok(Some(status)) => {
                return Ok((
                    status.code().unwrap_or(-1),
                    output.unwrap_or(Ok(Vec::new()))?,
                ));
            }
            Err(error) => return Err(error.to_string()),
        }
    }
    let _ = child.kill();
    let _ = child.wait();
    Err("TimeoutExpired".into())
}

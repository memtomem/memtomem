//! Running the Python program for what this one does not do.

use std::ffi::OsString;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::mpsc;
use std::time::{Duration, Instant};

use mm_core::paths::Env;
use mm_core::python::{installed, is_native};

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

pub fn is_program(path: &Path) -> bool {
    let Ok(found) = std::fs::metadata(path) else {
        return false;
    };
    #[cfg(unix)]
    let runs = std::os::unix::fs::PermissionsExt::mode(&found.permissions()) & 0o111 != 0;
    #[cfg(windows)]
    let runs = true;
    found.is_file() && runs
}

/// The first `mm` or `memtomem` on `PATH` that is neither a copy of this program nor a native one
/// that we came through.
fn on_path(passed: &[PathBuf]) -> Option<PathBuf> {
    let names: &[&str] = if cfg!(windows) {
        &["mm.exe", "memtomem.exe"]
    } else {
        &["mm", "memtomem"]
    };
    std::env::split_paths(&std::env::var_os("PATH")?)
        .flat_map(|directory| names.iter().map(move |name| directory.join(name)))
        .filter(|path| is_program(path))
        .filter(|path| std::fs::canonicalize(path).is_ok_and(|path| !passed.contains(&path)))
        .find(|path| !is_native(path))
}

/// The Python `mm` of this machine.
pub fn python() -> Option<PathBuf> {
    command(&[]).map(|command| command.get_program().into())
}

/// The command that runs the Python program with these arguments, or `None` without one.
fn command(args: &[OsString]) -> Option<Command> {
    let passed = passed();
    let program = match std::env::var_os(CHOICE).filter(|path| !path.is_empty()) {
        Some(path) => PathBuf::from(path),
        None => on_path(&passed).or_else(|| installed(&Env::process(), "mm"))?,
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
    let command = command(args).ok_or("no Python memtomem was found to do it")?;
    collected(command, time).map(|(code, stdout, _)| (code, stdout))
}

/// The exit code, the stdout and the stderr of a program, which is killed when `time` is over.
pub fn collected(mut command: Command, time: Duration) -> Result<(i32, Vec<u8>, Vec<u8>), String> {
    fn read(pipe: Option<impl Read + Send + 'static>) -> mpsc::Receiver<Result<Vec<u8>, String>> {
        let (send, receive) = mpsc::channel();
        std::thread::spawn(move || {
            let mut bytes = Vec::new();
            let read = pipe.map_or(Ok(0), |mut pipe| pipe.read_to_end(&mut bytes));
            let _ = send.send(read.map(|_| bytes).map_err(|error| error.to_string()));
        });
        receive
    }
    let begun = Instant::now();
    let mut child = command
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .map_err(|error| error.to_string())?;
    let pipes = (read(child.stdout.take()), read(child.stderr.take()));
    let left = || time.saturating_sub(begun.elapsed());
    let stdout = pipes.0.recv_timeout(left());
    let stderr = pipes.1.recv_timeout(left());
    if let (Ok(stdout), Ok(stderr)) = (stdout, stderr) {
        // Closed pipes are not yet an end.
        while begun.elapsed() < time {
            match child.try_wait() {
                Ok(None) => std::thread::sleep(Duration::from_millis(1)),
                Ok(Some(status)) => return Ok((status.code().unwrap_or(-1), stdout?, stderr?)),
                Err(error) => return Err(error.to_string()),
            }
        }
    }
    let _ = child.kill();
    let _ = child.wait();
    Err("TimeoutExpired".into())
}

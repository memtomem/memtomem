//! The resident process: one per model, gone when idle, replaced when killed.
//!
//! The model cache is empty and offline, so each request ends with an error from the process.
//! That is an answer like any other, and it keeps these tests free of a download.
#![cfg(unix)]

use std::io::Read;
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::process::{Command, Output, Stdio};
use std::time::{Duration, Instant};

const SETTINGS: &str = r#"{"provider":"onnx","model":"multilingual-e5-small","dimension":384,"max_sequence_tokens":512,"threads":2,"onnx_batch_size":4}"#;

struct Bench {
    dir: PathBuf,
}

impl Bench {
    fn new(name: &str) -> Option<Self> {
        if !mm_embed::has_runtime() {
            eprintln!("SKIPPED {name}: this build has no ONNX Runtime (MM_ORT_DIR)");
            return None;
        }
        // Short, because a socket path has about 100 bytes.
        let dir = PathBuf::from(format!("/tmp/mm-embed-{}-{name}", std::process::id()));
        std::fs::create_dir(&dir).unwrap();
        std::fs::write(dir.join("in"), "\"hello\"\n").unwrap();
        Some(Self { dir })
    }

    fn runtime(&self) -> PathBuf {
        self.dir.join("run")
    }

    fn command(&self, args: &[&str]) -> Command {
        let mut command = Command::new(env!("CARGO_BIN_EXE_mm-embed"));
        command
            .args(args)
            .env("MM_EMBED_TEST_RUNTIME_DIR", self.runtime())
            .env("MEMTOMEM_FASTEMBED_CACHE", self.dir.join("cache"))
            .env("HF_HUB_OFFLINE", "1")
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        command
    }

    fn ask(&self) -> Command {
        let (input, output) = (self.dir.join("in"), self.dir.join("out"));
        self.command(&[
            "resident",
            SETTINGS,
            "query",
            input.to_str().unwrap(),
            output.to_str().unwrap(),
        ])
    }

    /// The process answered, which here means it said that the model is not there.
    fn assert_answered(&self, output: &Output) {
        let text = String::from_utf8_lossy(&output.stderr);
        assert!(text.contains("HF_HUB_OFFLINE is set"), "{text}");
        assert!(!text.contains("loaded in this process"), "{text}");
    }

    fn status(&self) -> serde_json::Value {
        let output = self.command(&["status", SETTINGS]).output().unwrap();
        serde_json::from_slice(&output.stdout).unwrap()
    }

    fn pid(&self) -> Option<i32> {
        self.status()["pid"].as_i64().map(|pid| pid as i32)
    }

    fn wait_gone(&self, pid: i32) {
        let start = Instant::now();
        while alive(pid) {
            assert!(
                start.elapsed() < Duration::from_secs(15),
                "process {pid} is still there"
            );
            std::thread::sleep(Duration::from_millis(20));
        }
    }

    /// Processes that serve this directory, whoever started them.
    fn servers(&self) -> Vec<i32> {
        let lock = self.file("lock");
        let output = Command::new("lsof")
            .args(["-t", lock.to_str().unwrap()])
            .output()
            .unwrap();
        String::from_utf8_lossy(&output.stdout)
            .lines()
            .filter_map(|l| l.parse().ok())
            .collect()
    }

    fn file(&self, suffix: &str) -> PathBuf {
        let entries = std::fs::read_dir(self.runtime())
            .unwrap()
            .flatten()
            .map(|e| e.path());
        entries
            .into_iter()
            .find(|p| p.extension().is_some_and(|e| e == suffix))
            .unwrap()
    }
}

impl Drop for Bench {
    fn drop(&mut self) {
        let _ = self.command(&["stop", SETTINGS]).output();
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

fn alive(pid: i32) -> bool {
    // SAFETY: signal 0 only asks whether the process exists.
    unsafe { libc::kill(pid, 0) == 0 }
}

fn kill(pid: i32) {
    // SAFETY: a process this test started.
    unsafe { libc::kill(pid, libc::SIGKILL) };
}

#[test]
fn twenty_callers_start_one_process() {
    let Some(bench) = Bench::new("twenty") else {
        return;
    };
    let callers: Vec<_> = (0..20).map(|_| bench.ask().spawn().unwrap()).collect();
    for caller in callers {
        bench.assert_answered(&caller.wait_with_output().unwrap());
    }
    let status = bench.status();
    assert_eq!(status["requests"], 20, "{status}");
    assert!(
        status["resident_bytes"].as_u64().unwrap() > 1 << 20,
        "{status}"
    );
    // One process counted all 20 requests; where lsof is there, it also finds no idle second one.
    if Command::new("lsof")
        .arg("-v")
        .output()
        .is_ok_and(|o| o.status.success())
    {
        assert_eq!(bench.servers(), [bench.pid().unwrap()]);
    }
}

#[test]
fn a_killed_process_is_replaced() {
    let Some(bench) = Bench::new("killed") else {
        return;
    };
    bench.assert_answered(&bench.ask().output().unwrap());
    let first = bench.pid().unwrap();
    kill(first);
    bench.wait_gone(first);
    // Its socket is still there and nobody listens.
    assert!(bench.file("sock").exists());
    assert_eq!(bench.pid(), None);
    bench.assert_answered(&bench.ask().output().unwrap());
    assert_ne!(bench.pid().unwrap(), first);
}

#[test]
fn a_file_in_the_sockets_place_does_not_stop_a_start() {
    let Some(bench) = Bench::new("stale") else {
        return;
    };
    bench.assert_answered(&bench.ask().output().unwrap());
    let pid = bench.pid().unwrap();
    let socket = bench.file("sock");
    kill(pid);
    bench.wait_gone(pid);
    std::fs::remove_file(&socket).unwrap();
    std::fs::write(&socket, "").unwrap();
    bench.assert_answered(&bench.ask().output().unwrap());
    assert!(bench.pid().is_some());
}

#[test]
fn an_idle_process_exits_and_leaves_no_socket() {
    let Some(bench) = Bench::new("idle") else {
        return;
    };
    bench.assert_answered(&bench.ask().env("MM_EMBED_TEST_IDLE", "1").output().unwrap());
    let pid = bench.pid().unwrap();
    let socket = bench.file("sock");
    bench.wait_gone(pid);
    assert!(!socket.exists());
}

#[test]
fn a_process_whose_socket_was_cleaned_away_exits() {
    let Some(bench) = Bench::new("cleaned") else {
        return;
    };
    bench.assert_answered(&bench.ask().output().unwrap());
    let pid = bench.pid().unwrap();
    std::fs::remove_file(bench.file("sock")).unwrap();
    bench.wait_gone(pid);
    bench.assert_answered(&bench.ask().output().unwrap());
}

#[test]
fn a_process_outlives_its_caller_and_holds_none_of_its_files() {
    let Some(bench) = Bench::new("outlives") else {
        return;
    };
    let mut caller = bench.ask().spawn().unwrap();
    let mut errors = String::new();
    let start = Instant::now();
    // Reading to the end returns only when nobody holds the pipe.
    caller
        .stderr
        .take()
        .unwrap()
        .read_to_string(&mut errors)
        .unwrap();
    caller.wait().unwrap();
    assert!(start.elapsed() < Duration::from_secs(20));
    assert!(alive(bench.pid().unwrap()));
}

#[test]
fn all_processes_can_be_listed_and_stopped() {
    let Some(bench) = Bench::new("all") else {
        return;
    };
    let threads = SETTINGS.replace("\"threads\":2", "\"threads\":1");
    let (input, output) = (bench.dir.join("in"), bench.dir.join("out"));
    let files = [input.to_str().unwrap(), output.to_str().unwrap()];
    bench
        .command(&["resident", &threads, "query", files[0], files[1]])
        .output()
        .unwrap();
    bench.ask().output().unwrap();
    let listed = bench.command(&["running"]).output().unwrap();
    let listed: Vec<serde_json::Value> = serde_json::from_slice(&listed.stdout).unwrap();
    assert_eq!(listed.len(), 2, "{listed:?}");
    let stopped = bench.command(&["stop-all"]).output().unwrap();
    assert_eq!(String::from_utf8_lossy(&stopped.stdout).trim(), "2");
    for status in listed {
        bench.wait_gone(status["pid"].as_i64().unwrap() as i32);
    }
}

#[test]
fn only_the_owner_can_reach_the_files() {
    let Some(bench) = Bench::new("modes") else {
        return;
    };
    bench.assert_answered(&bench.ask().output().unwrap());
    let mode = |path: PathBuf| std::fs::metadata(path).unwrap().permissions().mode() & 0o777;
    assert_eq!(mode(bench.runtime()), 0o700);
    for suffix in ["sock", "lock", "start", "log"] {
        assert_eq!(mode(bench.file(suffix)), 0o600, "{suffix}");
    }
}

#[test]
fn an_unsafe_directory_is_not_used() {
    let Some(bench) = Bench::new("unsafe") else {
        return;
    };
    let elsewhere = bench.dir.join("elsewhere");
    std::fs::create_dir(&elsewhere).unwrap();
    std::os::unix::fs::symlink(&elsewhere, bench.runtime()).unwrap();
    let text = String::from_utf8(bench.ask().output().unwrap().stderr).unwrap();
    assert!(text.contains("is not a directory"), "{text}");
    assert_eq!(std::fs::read_dir(&elsewhere).unwrap().count(), 0);

    std::fs::remove_file(bench.runtime()).unwrap();
    std::fs::create_dir(bench.runtime()).unwrap();
    std::fs::set_permissions(bench.runtime(), std::fs::Permissions::from_mode(0o755)).unwrap();
    let text = String::from_utf8(bench.ask().output().unwrap().stderr).unwrap();
    assert!(text.contains("is open to other users"), "{text}");
}

//! What must hold for every entry, without the Python program beside it. tests/parity-add
//! compares the rest.

use mm_core::config::Config;
use mm_core::embed::Embedder;
use mm_core::paths::Env;
use mm_index::add::{AddRequest, Added, Adder, Failed, Outcome, Sources};
use mm_index::cli::{Components, Models};
use std::path::PathBuf;
use std::sync::atomic::AtomicBool;

struct NoModels;

impl Models for NoModels {
    fn embedder(&self, _: &Env, _: &Config, _: &str) -> Result<Box<dyn Embedder>, String> {
        Err("no model here".into())
    }
    fn tokenizer(&self, _: &Env, _: &str) -> Result<PathBuf, String> {
        Err("no model here".into())
    }
}

struct Home {
    root: PathBuf,
    env: Env,
}

impl Home {
    fn new(name: &str) -> Self {
        let root = std::env::temp_dir().join(format!("mm-add-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        for dir in [".memtomem", "mem", "p/.memtomem/memories"] {
            std::fs::create_dir_all(root.join(dir)).unwrap();
        }
        let root = std::fs::canonicalize(root).unwrap();
        let at = |path: &str| root.join(path).to_string_lossy().into_owned();
        let config = serde_json::json!({
            "storage": {"sqlite_path": at("store.db")},
            "indexing": {
                "memory_dirs": [at("mem")],
                "project_memory_dirs": [at("p/.memtomem/memories")],
                "auto_discover": false,
            },
        });
        std::fs::write(root.join(".memtomem/config.json"), config.to_string()).unwrap();
        let env = Env(vec![("HOME".into(), root.clone().into())]);
        Self { root, env }
    }

    fn open(&self) -> Components {
        Components::open(&self.env, &NoModels, &mut Vec::new()).unwrap()
    }

    fn text(&self, path: &str) -> String {
        std::fs::read_to_string(self.root.join(path)).unwrap_or_default()
    }

    fn add(&self, parts: &Components, request: &AddRequest) -> Result<Outcome, Failed> {
        self.add_unless(parts, request, false)
    }

    fn add_unless(
        &self,
        parts: &Components,
        request: &AddRequest,
        cancelled: bool,
    ) -> Result<Outcome, Failed> {
        let engine = parts.engine(&self.env).unwrap();
        let adder = Adder {
            env: &self.env,
            config: &parts.config,
            store: &parts.store,
            engine: &engine,
            tokenizer: None,
            sources: Sources::default(),
            cancel: Some(&AtomicBool::new(cancelled)),
            bound: None,
            appended: None,
        };
        adder.add(request, &mut Vec::new())
    }
}

impl Drop for Home {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

fn entry(content: &str) -> AddRequest {
    AddRequest {
        content: content.into(),
        file: Some("n.md".into()),
        scope: "user".into(),
        ..AddRequest::default()
    }
}

fn added(outcome: Result<Outcome, Failed>) -> Added {
    match outcome {
        Ok(Outcome::Added(added)) => added,
        other => panic!("{other:?}"),
    }
}

fn refused(outcome: Result<Outcome, Failed>, with: &str) {
    match outcome {
        Ok(Outcome::Refused(text)) if text.contains(with) => {}
        other => panic!("{other:?}"),
    }
}

/// Put together here, so that no such text is in the source.
fn secret() -> String {
    format!("pass{}: hunter2hunter2", "word")
}

#[test]
fn secrets_stay_out() {
    let home = Home::new("secrets");
    let parts = home.open();
    let clean = entry("clean");
    let flagged = [
        entry(&secret()),
        AddRequest {
            title: Some(secret()),
            ..clean.clone()
        },
        AddRequest {
            tags: vec![secret()],
            ..clean.clone()
        },
        AddRequest {
            title: Some(secret()),
            template: Some("adr".into()),
            ..clean
        },
    ];
    for request in &flagged {
        refused(home.add(&parts, request), "privacy pattern(s)");
    }
    assert_eq!(home.text("mem/n.md"), "");

    // The tier that git keeps takes no forced write, however it is reached.
    let shared = home.root.join("p/.memtomem/memories/n.md");
    let mut forced = entry(&secret());
    forced.force_unsafe = true;
    let mut to_shared = forced.clone();
    to_shared.file = Some(shared.to_string_lossy().into_owned());
    refused(home.add(&parts, &to_shared), "confirm_project_shared");
    to_shared.confirm_project_shared = true;
    refused(home.add(&parts, &to_shared), "not permitted");
    assert!(!shared.exists());

    // The valve covers one write, not a file that already holds something flagged.
    assert_eq!(added(home.add(&parts, &forced)).indexed_chunks, 1);
    refused(home.add(&parts, &forced), "privacy pattern(s)");
    assert_eq!(home.text("mem/n.md").matches(&secret()).count(), 1);
}

#[test]
fn a_key_writes_once() {
    let home = Home::new("key");
    let parts = home.open();
    let mut keyed = entry("only once");
    keyed.idempotency_key = Some("k".into());
    let stopped = home.add_unless(&parts, &keyed, true);
    assert_eq!(stopped, Err(Failed::Cancelled));
    assert_eq!(home.text("mem/n.md"), "");
    let first = added(home.add(&parts, &keyed));
    let again = home.add(&parts, &keyed);
    assert_eq!(again, Ok(Outcome::Replayed(first.base_reply())));
    assert_eq!(home.text("mem/n.md").matches("only once").count(), 1);
}

#[test]
fn threads_of_one_process_take_turns() {
    let home = Home::new("threads");
    let parts = home.open();
    std::thread::scope(|scope| {
        for t in 0..4 {
            let (home, parts) = (&home, &parts);
            scope.spawn(move || {
                for i in 0..5 {
                    added(home.add(parts, &entry(&format!("entry {t}-{i}."))));
                }
            });
        }
    });
    let text = home.text("mem/n.md");
    for (t, i) in (0..4).flat_map(|t| (0..5).map(move |i| (t, i))) {
        assert_eq!(text.matches(&format!("entry {t}-{i}.\n")).count(), 1);
    }
}

#[cfg(unix)]
#[test]
fn links_are_not_followed() {
    let home = Home::new("links");
    let parts = home.open();
    let outside = home.root.join("outside.md");
    std::fs::write(&outside, "outside\n").unwrap();
    std::os::unix::fs::symlink(&outside, home.root.join("mem/link.md")).unwrap();
    std::fs::hard_link(&outside, home.root.join("mem/hard.md")).unwrap();
    for (name, why) in [("link.md", "symbolic link"), ("hard.md", "hard-linked")] {
        let mut through = entry("text");
        through.file = Some(name.into());
        refused(home.add(&parts, &through), why);
    }
    assert_eq!(home.text("outside.md"), "outside\n");
}

/// Python asks of each entry whether it is a file, and of a file's directory whether it is one;
/// neither answer is taken for "no" when it cannot be had.
#[cfg(unix)]
#[test]
fn what_cannot_be_checked_is_an_error_and_not_an_absence() {
    use std::os::unix::fs::{PermissionsExt, symlink};
    let home = Home::new("shut");
    let shut = home.root.join("shut");
    std::fs::create_dir_all(shut.join("in")).unwrap();
    std::fs::write(shut.join("in/n.md"), "# n\n").unwrap();
    std::fs::create_dir_all(home.root.join("mem/node_modules/p")).unwrap();
    // Neither the name nor the place of the link is one that is indexed.
    let link = home.root.join("mem/node_modules/p/link");
    symlink(shut.join("in"), &link).unwrap();
    let parts = home.open();
    let engine = parts.engine(&home.env).unwrap();
    let mode = |mode| std::fs::set_permissions(&shut, PermissionsExt::from_mode(mode)).unwrap();
    let walk = || engine.needs_python(&home.root.join("mem"), true);
    walk().unwrap();
    mode(0);
    let is_root = std::fs::metadata(shut.join("in")).is_ok();
    let walked = walk().map_err(|e| e.to_string());
    let file = shut.join("in/n.md");
    let queued = engine.index_queued(&file.to_string_lossy(), None, false);
    mode(0o700);
    if is_root {
        return;
    }
    let want = format!("[Errno 13] Permission denied: '{}'", link.display());
    assert_eq!(walked.unwrap_err(), want);
    let failure = queued.expect_err("a failure");
    assert_eq!(failure.message, "PermissionError(13, 'Permission denied')");
    assert!(failure.retryable);
}

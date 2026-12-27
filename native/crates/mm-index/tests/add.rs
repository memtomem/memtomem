//! What must hold for every entry, without the Python program beside it. tests/parity-add
//! compares the rest.

use mm_core::config::Config;
use mm_core::embed::Embedder;
use mm_core::paths::Env;
use mm_index::add::rewrite::Edit;
use mm_index::add::{AddRequest, Added, Adder, BatchRequest, Failed, Item, Outcome, Sources};
use mm_index::cli::{Components, Models};
use mm_store::Filters;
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
        let root = mm_core::paths::resolve(&root).unwrap();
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
        let home = |name: &str| (name.into(), root.clone().into());
        let env = Env(vec![home("HOME"), home("USERPROFILE")]);
        Self { root, env }
    }

    /// The key a file of this home is stored under.
    fn key(&self, path: &str) -> String {
        mm_core::sources::norm_path(&self.root.join(path).to_string_lossy())
    }

    fn open(&self) -> Components {
        Components::open(&self.env, &NoModels, &mut Vec::new()).unwrap()
    }

    /// As a text-mode read gives it.
    fn text(&self, path: &str) -> String {
        let text = std::fs::read_to_string(self.root.join(path)).unwrap_or_default();
        text.replace("\r\n", "\n")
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
        self.with(parts, cancelled, |adder| {
            adder.add(request, &mut Vec::new())
        })
    }

    fn with<T>(&self, parts: &Components, cancelled: bool, f: impl FnOnce(&Adder) -> T) -> T {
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
        f(&adder)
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
fn an_entry_is_changed_and_removed_where_it_was_written() {
    let home = Home::new("changes");
    let parts = home.open();
    let first = added(home.add(&parts, &entry("The first entry.")));
    let item = |content: &str| Item {
        content: content.into(),
        ..Item::default()
    };
    let batch = BatchRequest {
        items: vec![item("The second entry."), item("The third entry, 한글.")],
        file: Some("n.md".into()),
        scope: "user".into(),
        ..BatchRequest::default()
    };
    let more = home.with(&parts, false, |a| a.add_batch(&batch, &mut Vec::new()));
    assert_eq!(added(more).entry_chunk_ids.len(), 2);

    // A text-mode write ends its lines as the system does.
    let raw = std::fs::read(home.root.join("mem/n.md")).unwrap();
    let count = |end: &[u8]| raw.windows(end.len()).filter(|w| *w == end).count();
    let ends = if cfg!(windows) { count(b"\n") } else { 0 };
    assert!(count(b"\n") > 6);
    assert_eq!(count(b"\r\n"), ends);

    let id = first.entry_chunk_ids[0].clone();
    let change = |id: &str| {
        let edit = Edit {
            content: "The first entry, changed.",
            base_hash: None,
            force_unsafe: false,
        };
        home.with(&parts, false, |a| {
            a.edit(id, id, &edit, false, &mut Vec::new())
        })
    };
    let said = change(&id).unwrap();
    assert!(said.contains("n.md"), "{said}");
    let text = home.text("mem/n.md");
    assert!(text.contains("The first entry, changed.\n") && text.contains("The second entry.\n"));
    let raw = std::fs::read(home.root.join("mem/n.md")).unwrap();
    let bare = raw
        .windows(2)
        .filter(|w| w[1] == b'\n' && w[0] != b'\r')
        .count();
    assert_eq!(bare == 0, cfg!(windows));

    let stored = parts
        .store
        .recall_chunks(&Filters::default(), None, None, 50)
        .unwrap();
    assert_eq!(stored.len(), 3);
    let third = stored.iter().find(|c| c.content.contains("third")).unwrap();
    let id = third.id.clone();
    home.with(&parts, false, |a| {
        a.delete_chunk(&id, &id, false, &mut Vec::new())
    })
    .unwrap();
    let text = home.text("mem/n.md");
    assert!(!text.contains("third") && text.contains("second"));
    let key = home.key("mem/n.md");
    let said = home.with(&parts, false, |a| {
        a.delete_source(&key, false, &mut Vec::new())
    });
    assert_eq!(said, Ok(format!("Removed 2 chunks from index for {key}")));
    assert_eq!(home.text("mem/n.md"), text);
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

#[cfg(windows)]
mod windows {
    use super::{Home, added, entry, refused};
    use std::fs::{File, OpenOptions};
    use std::os::windows::fs::OpenOptionsExt;
    use std::os::windows::io::AsRawHandle;

    #[link(name = "kernel32")]
    unsafe extern "system" {
        fn LockFile(
            file: *mut std::ffi::c_void,
            at: u32,
            at_high: u32,
            len: u32,
            len_high: u32,
        ) -> i32;
    }

    /// What `msvcrt.locking(fd, LK_NBLCK, 0x10000)` takes, as portalocker calls it.
    fn python_lock(path: &std::path::Path) -> File {
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .create(true)
            .truncate(false)
            .open(path)
            .unwrap();
        // SAFETY: the handle is open for the call.
        assert_ne!(
            unsafe { LockFile(file.as_raw_handle(), 0, 0, 0x1_0000, 0) },
            0
        );
        file
    }

    #[test]
    fn a_python_writer_is_waited_for() {
        let home = Home::new("locked");
        let parts = home.open();
        added(home.add(&parts, &entry("first")));
        let beside = home.root.join("mem/.n.md.lock");
        let held = python_lock(&beside);
        refused(home.add(&parts, &entry("second")), "another process");
        assert!(!home.text("mem/n.md").contains("second"));
        let release = std::thread::spawn(move || {
            std::thread::sleep(std::time::Duration::from_millis(300));
            drop(held);
        });
        added(home.add(&parts, &entry("third")));
        release.join().unwrap();
        // And the other way round: nothing is left held.
        drop(python_lock(&beside));
    }

    #[test]
    fn a_reader_keeps_nobody_from_writing() {
        let home = Home::new("shared");
        let parts = home.open();
        added(home.add(&parts, &entry("first")));
        let at = home.root.join("mem/n.md");
        // `open()` shares reading and writing, not deleting.
        let reader = OpenOptions::new()
            .read(true)
            .share_mode(1 | 2)
            .open(&at)
            .unwrap();
        added(home.add(&parts, &entry("second")));
        drop(reader);
        // A program that shares nothing, or a file that is read-only: Python raises, and says so.
        let alone = OpenOptions::new()
            .read(true)
            .share_mode(0)
            .open(&at)
            .unwrap();
        let refused = home.add(&parts, &entry("third"));
        assert!(refused.is_err(), "{refused:?}");
        drop(alone);
        let mut mode = std::fs::metadata(&at).unwrap().permissions();
        mode.set_readonly(true);
        std::fs::set_permissions(&at, mode.clone()).unwrap();
        let refused = home.add(&parts, &entry("third"));
        assert!(refused.is_err(), "{refused:?}");
        #[expect(clippy::permissions_set_readonly_false)]
        mode.set_readonly(false);
        std::fs::set_permissions(&at, mode).unwrap();
        added(home.add(&parts, &entry("third")));
        assert_eq!(home.text("mem/n.md").matches("third").count(), 1);
    }

    fn at(name: &str) -> mm_index::add::AddRequest {
        let mut request = entry("text");
        request.file = Some(name.into());
        request
    }

    #[test]
    fn names_that_are_not_files_take_no_entry() {
        let home = Home::new("names");
        let parts = home.open();
        std::fs::write(home.root.join("outside.md"), "outside\n").unwrap();
        std::fs::hard_link(home.root.join("outside.md"), home.root.join("mem/hard.md")).unwrap();
        refused(home.add(&parts, &at("hard.md")), "hard-linked");
        for name in [
            "nul",
            "sub/nul",
            "con.md",
            "a:b.md",
            "c:b.md",
            "a?.md",
            "ends. ",
            "/n.md",
            "x.md.",
            "X/../n.md",
        ] {
            // A name is refused, or its text is in a file: none is lost to a device or a stream.
            if let Ok(mm_index::add::Outcome::Added(done)) = home.add(&parts, &at(name)) {
                let kept = std::fs::read_to_string(&done.target).unwrap_or_default();
                assert!(kept.contains("text"), "{name}: {done:?}");
            }
        }
        std::fs::create_dir(home.root.join("elsewhere")).unwrap();
        let made = std::process::Command::new("cmd")
            .args(["/c", "mklink", "/J"])
            .arg(home.root.join(r"mem\door"))
            .arg(home.root.join("elsewhere"))
            .output()
            .unwrap();
        assert!(made.status.success(), "{made:?}");
        refused(home.add(&parts, &at("door/n.md")), "junction");
        assert_eq!(home.text("outside.md"), "outside\n");
        assert_eq!(
            std::fs::read_dir(home.root.join("elsewhere"))
                .unwrap()
                .count(),
            0
        );
    }

    #[test]
    fn a_path_can_be_longer_than_the_old_limit() {
        let home = Home::new("long");
        let parts = home.open();
        let name = format!(
            "{}/{}/{}.md",
            "d".repeat(100),
            "e".repeat(100),
            "f".repeat(60)
        );
        let done = added(home.add(&parts, &at(&name)));
        assert_eq!(done.indexed_chunks, 1);
        assert!(home.text(&format!("mem/{name}")).contains("text\n"));
        added(home.add(&parts, &at(&name)));
    }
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

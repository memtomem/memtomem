//! Whole sessions against a store held in memory, and against stand-ins for the Python server.

use crate::backend::*;
use crate::json::{Json, Reader};
use crate::protocol::serve;
use crate::server::Server;
use crate::surface::Exposure;
use mm_core::model::{Chunk, ChunkMetadata, SearchResult};
use std::fs::File;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex};

/// A store of one note. `refuse` makes every read answer `NotServed`.
#[derive(Default)]
struct Fake {
    refuse: bool,
    opened: AtomicUsize,
    mismatch: Option<Mismatch>,
    added: Mutex<Vec<AddRequest>>,
    undone: Option<Vec<Undone>>,
}

const ID: &str = "0b0e0f1a-0000-4000-8000-000000000001";

fn note() -> Chunk {
    Chunk {
        id: ID.into(),
        content: "blue pipeline".into(),
        created_at: "2026-01-02T03:04:05+00:00".into(),
        updated_at: "2026-01-02T03:04:05+00:00".into(),
        metadata: ChunkMetadata {
            source_file: "/notes/a.md".into(),
            namespace: "default".into(),
            scope: "user".into(),
            start_line: 1,
            end_line: 2,
            ..ChunkMetadata::default()
        },
        ..Chunk::default()
    }
}

impl Fake {
    fn answer<T>(&self, value: T) -> Answer<T> {
        match self.refuse {
            true => Err(Failure::NotServed(
                "this store needs the kiwipiepy tokenizer".into(),
            )),
            false => Ok(value),
        }
    }
}

impl Backend for Fake {
    fn store_path(&self) -> Option<PathBuf> {
        None
    }
    fn open(&self) -> Answer<()> {
        self.opened.fetch_add(1, Ordering::SeqCst);
        self.answer(())
    }
    fn open_path(&self) -> Option<PathBuf> {
        None
    }
    fn duties(&self) -> Duties {
        Duties {
            policy: true,
            ..Duties::default()
        }
    }
    fn undone(&self) -> Option<Vec<Undone>> {
        self.undone.clone()
    }
    fn search(&self, request: &SearchRequest, _: &Cancel) -> Answer<SearchOutcome> {
        if request.query == "boom" {
            return Err(Failure::Internal("RuntimeError".into(), "no".into()));
        }
        let hit = SearchResult {
            chunk: note(),
            score: 0.5,
            rank: 1,
            source: "bm25",
            context: None,
            via_session_summary: false,
        };
        self.answer(SearchOutcome {
            results: vec![hit],
            ..SearchOutcome::default()
        })
    }
    fn check_search(&self, request: &SearchRequest) -> Answer<()> {
        match request.as_of {
            Some(_) => Err(Failure::Known("bad as_of".into())),
            None => Ok(()),
        }
    }
    fn recall(&self, _: &RecallRequest) -> Answer<RecallOutcome> {
        self.answer(RecallOutcome {
            chunks: vec![note()],
            hidden_hint: None,
        })
    }
    fn check_scope(&self, _: Option<&str>) -> Answer<()> {
        Ok(())
    }
    fn source_page(&self, _: &SourcePageRequest) -> Answer<SourcePage> {
        self.answer(SourcePage::default())
    }
    fn read_chunk(&self, id: &str) -> Answer<Option<Chunk>> {
        self.answer((id == ID).then(note))
    }
    fn totals(&self) -> Answer<Totals> {
        self.answer(Totals {
            chunks: 1,
            sources: 1,
            backend: "sqlite".into(),
        })
    }
    fn mismatch(&self) -> Answer<Option<Mismatch>> {
        self.answer(self.mismatch.clone())
    }
    fn status(&self) -> Answer<Json> {
        self.answer(Json::dict([("warnings", Json::List(Vec::new()))]))
    }
    fn directory_project(&self, _: &str) -> Answer<DirectoryProject> {
        Err(Failure::Known("not a directory".into()))
    }
    fn namespaces(&self) -> Answer<Vec<(String, i64)>> {
        self.answer(vec![("default".into(), 1)])
    }
    fn tags(&self) -> Answer<Vec<(String, i64)>> {
        self.answer(Vec::new())
    }
    fn writable_namespace(&self, namespace: Option<&str>) -> Answer<Option<String>> {
        self.answer(namespace.map(str::to_owned))
    }
    fn index(&self, _: &IndexRequest, _: &Cancel) -> Answer<IndexOutcome> {
        self.answer(IndexOutcome::default())
    }
    fn add(&self, request: &AddRequest, _: &Cancel) -> Answer<AddOutcome> {
        self.added.lock().unwrap().push(request.clone());
        self.answer(AddOutcome::Added(Added {
            target: "/notes/b.md".into(),
            ..Added::default()
        }))
    }
}

fn scratch(name: &str) -> PathBuf {
    static NEXT: AtomicUsize = AtomicUsize::new(0);
    let serial = NEXT.fetch_add(1, Ordering::SeqCst);
    std::env::temp_dir().join(format!("mm-mcp-{}-{serial}-{name}", std::process::id()))
}

/// Input that arrives one frame at a time, each after the reply to the one before it.
struct Paced {
    frames: std::vec::IntoIter<String>,
    current: std::io::Cursor<Vec<u8>>,
    output: PathBuf,
    owed: usize,
}

impl std::io::Read for Paced {
    fn read(&mut self, buffer: &mut [u8]) -> std::io::Result<usize> {
        if self.current.position() == self.current.get_ref().len() as u64 {
            let replies = || std::fs::read_to_string(&self.output).map_or(0, |t| t.lines().count());
            for _ in 0..4000 {
                if replies() >= self.owed {
                    break;
                }
                std::thread::sleep(std::time::Duration::from_millis(5));
            }
            let Some(frame) = self.frames.next() else {
                return Ok(0);
            };
            if frame == PAUSE {
                std::thread::sleep(std::time::Duration::from_secs(1));
            }
            self.owed += usize::from(frame.contains("\"id\""));
            self.current = std::io::Cursor::new(format!("{frame}\n").into_bytes());
        }
        self.current.read(buffer)
    }
}

/// A blank frame, sent after a second in which an ended process is noticed.
const PAUSE: &str = " ";

/// Run a session over the given frames and return the reply lines.
fn session(backend: Arc<Fake>, python: Option<&Path>, frames: &[String]) -> Vec<Json> {
    let output = scratch("out");
    let file = File::create(&output).unwrap();
    let hello = r#"{"jsonrpc":"2.0","method":"notifications/initialized"}"#.to_owned();
    let all: Vec<String> = std::iter::once(hello)
        .chain(frames.iter().cloned())
        .collect();
    let input = Paced {
        frames: all.into_iter(),
        current: std::io::Cursor::default(),
        output: output.clone(),
        owed: 0,
    };
    let exposure = Exposure::new(None, None);
    let server = Server::new(backend, exposure, python.map(Path::to_owned));
    serve(server, std::io::BufReader::new(input), file);
    let text = std::fs::read_to_string(&output).unwrap();
    std::fs::remove_file(output).unwrap();
    text.lines()
        .map(|l| Reader::WIRE.parse(l).unwrap())
        .collect()
}

fn call(id: i64, tool: &str, arguments: &str) -> String {
    format!(
        r#"{{"jsonrpc":"2.0","id":{id},"method":"tools/call","params":{{"name":"{tool}","arguments":{arguments}}}}}"#
    )
}

fn text(reply: &Json) -> String {
    let Some(Json::List(blocks)) = reply.get("result").and_then(|r| r.get("content")) else {
        return format!("no content: {}", reply.compact());
    };
    blocks[0].get("text").unwrap().py_str()
}

#[test]
fn tools_answer_from_the_backend() {
    let backend = Arc::new(Fake::default());
    let replies = session(
        Arc::clone(&backend),
        None,
        &[
            call(1, "mem_search", r#"{"query":"blue"}"#),
            call(2, "mem_search", r#"{"query":"blue","as_of":"x"}"#),
            call(3, "mem_search", r#"{"query":"boom"}"#),
            call(4, "mem_read", &format!(r#"{{"chunk_id":"{{{ID}}}"}}"#)),
            call(
                5,
                "mem_read",
                r#"{"chunk_id":"0b0e0f1a-0000-4000-8000-000000000002"}"#,
            ),
            call(6, "mem_status", "{}"),
        ],
    );
    let texts: Vec<String> = replies.iter().map(text).collect();
    assert_eq!(
        texts[0],
        "Found 1 results:\n\n[1] 0.50 | a.md\nblue pipeline"
    );
    assert_eq!(texts[1], "Error: bad as_of");
    assert_eq!(texts[2], "Error: internal error (RuntimeError: no)");
    assert!(texts[3].starts_with(&format!("## Chunk {ID}\n- Source: /notes/a.md\n")));
    assert_eq!(
        texts[4],
        "Chunk 0b0e0f1a-0000-4000-8000-000000000002 not found."
    );
    // What the server leaves undone is said, not dropped.
    assert!(texts[5].contains("native_no_watcher") && texts[5].contains("native_no_policy"));
}

#[test]
fn a_backend_that_watches_files_words_its_own_warnings() {
    let backend = Arc::new(Fake {
        undone: Some(vec![Undone {
            kind: "native_refused_files",
            detail: "one file".into(),
            fix: "change it".into(),
        }]),
        ..Fake::default()
    });
    let status = text(&session(backend, None, &[call(1, "mem_status", "{}")])[0]);
    assert!(status.contains("native_refused_files") && status.contains("change it"));
    assert!(!status.contains("native_no_watcher") && !status.contains("native_no_policy"));
}

#[test]
fn the_mismatch_notice_is_given_once() {
    let mismatch = Some(Mismatch::default());
    let backend = Arc::new(Fake {
        mismatch,
        ..Fake::default()
    });
    let ask = r#"{"query":"blue"}"#;
    let frames = [
        call(1, "mem_search", ask),
        call(2, "mem_search", ask),
        call(3, "mem_index", "{}"),
    ];
    let texts: Vec<String> = session(backend, None, &frames).iter().map(text).collect();
    assert!(texts[0].contains("Note: embedding dimension mismatch"));
    assert!(!texts[1].contains("mismatch"));
    assert!(texts[2].starts_with("Embedding mismatch detected — indexing blocked."));
}

#[test]
fn a_store_that_is_not_served_is_refused_with_its_reason() {
    let backend = Arc::new(Fake {
        refuse: true,
        ..Fake::default()
    });
    let frames = [
        call(1, "mem_search", r#"{"query":"blue"}"#),
        call(2, "mem_do", r#"{"action":"tag_list"}"#),
        r#"{"jsonrpc":"2.0","id":3,"method":"resources/read","params":{"uri":"memtomem://stats"}}"#
            .into(),
    ];
    let replies = session(backend, None, &frames);
    let said = text(&replies[0]);
    assert!(
        said.contains("kiwipiepy") && said.contains("MEMTOMEM_PYTHON_SERVER"),
        "{said}"
    );
    let said = text(&replies[1]);
    assert!(
        said.starts_with("Error: action 'tag_list' is not built into"),
        "{said}"
    );
    assert!(
        replies[2]
            .get("error")
            .unwrap()
            .compact()
            .contains("kiwipiepy")
    );
}

/// A stand-in for the Python server: it answers `count` requests with `there` and ends.
#[cfg(unix)]
fn stand_in(count: usize) -> PathBuf {
    use std::io::Write;
    use std::os::unix::fs::OpenOptionsExt;
    let path = scratch("python");
    let mut file = std::fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .mode(0o755)
        .open(&path)
        .unwrap();
    write!(
        file,
        r#"#!/bin/sh
n=0
while read -r line; do
  case "$line" in *tools/call*)
    n=$((n+1))
    printf '{{"jsonrpc":"2.0","id":%d,"result":{{"content":[{{"text":"there","type":"text"}}],"isError":false}}}}\n' $n
    [ $n -ge {count} ] && exit 3;;
  esac
done
"#
    )
    .unwrap();
    path
}

#[cfg(unix)]
#[test]
fn a_session_moves_to_python_and_its_loss_is_not_silent() {
    let python = stand_in(2);
    let backend = Arc::new(Fake::default());
    let frames = [
        call(1, "mem_add", r#"{"content":"before"}"#),
        call(2, "mem_do", r#"{"action":"session_start"}"#),
        call(3, "mem_add", r#"{"content":"inside"}"#),
        // The stand-in is gone: a note may not fall back into the default namespace.
        PAUSE.into(),
        call(5, "mem_add", r#"{"content":"after"}"#),
        call(6, "mem_do", r#"{"action":"ns_get"}"#),
        call(7, "mem_do", r#"{"action":"session_end"}"#),
        call(8, "mem_add", r#"{"content":"later"}"#),
    ];
    let texts: Vec<String> = session(Arc::clone(&backend), Some(&python), &frames)
        .iter()
        .filter(|r| r.get("result").and_then(|r| r.get("content")).is_some())
        .map(text)
        .collect();
    std::fs::remove_file(python).unwrap();
    assert!(texts[0].starts_with("Memory added to /notes/b.md"));
    assert_eq!((texts[1].as_str(), texts[2].as_str()), ("there", "there"));
    for lost in &texts[3..5] {
        assert!(lost.starts_with("Error: the Python server that held this session ended"));
    }
    assert_eq!((texts[5].as_str(), texts[6].as_str()), ("there", "there"));
    let added = backend.added.lock().unwrap();
    assert_eq!(
        added.iter().map(|a| a.content.as_str()).collect::<Vec<_>>(),
        ["before"]
    );
}

#[cfg(unix)]
#[test]
fn a_call_that_is_not_served_goes_to_python() {
    let python = stand_in(9);
    let backend = Arc::new(Fake {
        refuse: true,
        ..Fake::default()
    });
    let frames = [
        call(1, "mem_search", r#"{"query":"blue"}"#),
        call(2, "mem_list", "{}"),
    ];
    let texts: Vec<String> = session(backend, Some(&python), &frames)
        .iter()
        .map(text)
        .collect();
    std::fs::remove_file(python).unwrap();
    assert_eq!(texts, ["there", "there"]);
}

#[test]
fn a_python_server_that_cannot_start_is_reported() {
    let frames = [
        call(1, "mem_do", r#"{"action":"session_start"}"#),
        call(2, "mem_search", r#"{"query":"blue"}"#),
    ];
    let missing = Path::new("/nowhere/memtomem-server");
    let replies = session(Arc::new(Fake::default()), Some(missing), &frames);
    assert!(text(&replies[0]).contains("/nowhere/memtomem-server did not start"));
    // No session began, so there is none to protect.
    assert!(text(&replies[1]).starts_with("Found 1 results"));
}

#[test]
fn a_bad_argument_does_not_open_the_store() {
    let backend = Arc::new(Fake::default());
    let frames = [
        call(1, "mem_search", "{}"),
        call(2, "mem_search", r#"{"query":" "}"#),
    ];
    let replies = session(Arc::clone(&backend), None, &frames);
    assert!(text(&replies[0]).contains("query\n  Field required [type=missing"));
    assert_eq!(text(&replies[1]), "Error: query cannot be empty.");
    assert_eq!(backend.opened.load(Ordering::SeqCst), 0);
}

/// The surface test runs where the Python package's interpreter is named; elsewhere it says so.
#[test]
fn the_embedded_surface_is_the_python_servers() {
    let Some(python) = std::env::var_os("MM_REFERENCE_PYTHON") else {
        eprintln!("skipped: MM_REFERENCE_PYTHON names no interpreter");
        return;
    };
    let script = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../tools/mcp_surface.py");
    let done = std::process::Command::new(python)
        .arg(script)
        .arg("--check")
        .status()
        .unwrap();
    assert!(done.success());
}

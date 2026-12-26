//! Model downloads against a small stand-in for the Hugging Face Hub.

use sha2::{Digest, Sha256};
use std::io::{BufRead, BufReader, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::process::Command;
use std::sync::{Arc, Mutex};

const COMMIT: &str = "0123456789abcdef0123456789abcdef01234567";
const SETTINGS: &str = r#"{"provider":"onnx","model":"bge-small-en-v1.5","dimension":384}"#;

fn weights() -> Vec<u8> {
    (0..300_000u32).flat_map(u32::to_le_bytes).collect()
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

struct Hub {
    url: String,
    log: Arc<Mutex<Vec<String>>>,
}

impl Hub {
    /// `cut` is how many bytes of the weights the first transfer delivers before it breaks.
    /// `corrupt` serves other bytes than the ones it names.
    fn start(cut: usize, corrupt: bool) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let url = format!("http://{}", listener.local_addr().unwrap());
        let log = Arc::new(Mutex::new(Vec::new()));
        let (seen, origin) = (log.clone(), url.clone());
        std::thread::spawn(move || {
            let mut broken = false;
            for stream in listener.incoming().flatten() {
                answer(stream, &origin, cut, corrupt, &mut broken, &seen);
            }
        });
        Self { url, log }
    }

    fn requests(&self, what: &str) -> usize {
        self.log
            .lock()
            .unwrap()
            .iter()
            .filter(|line| line.contains(what))
            .count()
    }
}

fn answer(
    stream: TcpStream,
    origin: &str,
    cut: usize,
    corrupt: bool,
    broken: &mut bool,
    log: &Mutex<Vec<String>>,
) {
    let mut reader = BufReader::new(stream);
    let mut head = Vec::new();
    loop {
        let mut line = String::new();
        if reader.read_line(&mut line).unwrap_or(0) == 0 || line.trim().is_empty() {
            break;
        }
        head.push(line.trim().to_owned());
    }
    let Some(first) = head.first().cloned() else {
        return;
    };
    let from = head
        .iter()
        .find_map(|l| {
            l.to_lowercase()
                .strip_prefix("range: bytes=")?
                .trim_end_matches('-')
                .parse()
                .ok()
        })
        .unwrap_or(0usize);
    log.lock().unwrap().push(format!("{first} from {from}"));
    let mut words = first.split(' ');
    let (method, path) = (words.next().unwrap(), words.next().unwrap());
    let name = path.rsplit('/').next().unwrap();
    let mut out = reader.into_inner();
    let mut body = match name {
        "model_optimized.onnx" => weights(),
        "special_tokens_map.json" => {
            let _ = write!(
                out,
                "HTTP/1.1 404 X\r\ncontent-length: 0\r\nconnection: close\r\n\r\n"
            );
            return;
        }
        _ => b"{}".to_vec(),
    };
    if name == "model_optimized.onnx" && path.contains("/resolve/") {
        let _ = write!(
            out,
            "HTTP/1.1 302 X\r\nlocation: {}/storage/model_optimized.onnx\r\nx-repo-commit: {COMMIT}\r\n\
             x-linked-etag: \"{}\"\r\nx-linked-size: {}\r\ncontent-length: 0\r\nconnection: close\r\n\r\n",
            // Another name for the same machine, so the redirect leaves the Hub.
            origin.replace("127.0.0.1", "localhost"),
            hex(&Sha256::digest(&body)),
            body.len()
        );
        return;
    }
    if corrupt {
        body[0] ^= 1;
    }
    let status = if from > 0 { 206 } else { 200 };
    let rest = &body[from.min(body.len())..];
    let _ = write!(
        out,
        "HTTP/1.1 {status} X\r\ncontent-length: {}\r\netag: \"e{}\"\r\nx-repo-commit: {COMMIT}\r\n\
         connection: close\r\n\r\n",
        rest.len(),
        name.len()
    );
    if method == "GET" {
        let end = if name == "model_optimized.onnx" && cut > 0 && !*broken {
            cut
        } else {
            rest.len()
        };
        *broken |= end < rest.len();
        let _ = out.write_all(&rest[..end]);
    }
}

fn fetch(name: &str, hub: &Hub) -> (PathBuf, String) {
    let dir = std::env::temp_dir().join(format!("mm-download-{}-{name}", std::process::id()));
    std::fs::create_dir_all(&dir).unwrap();
    std::fs::write(dir.join("in"), "\"hello\"\n").unwrap();
    let path = |name: &str| dir.join(name).to_string_lossy().into_owned();
    let output = Command::new(env!("CARGO_BIN_EXE_mm-embed"))
        .args(["embed", SETTINGS, "query", &path("in"), &path("out")])
        .env("MEMTOMEM_FASTEMBED_CACHE", dir.join("cache"))
        .env("HF_ENDPOINT", &hub.url)
        .env("NO_PROXY", "*")
        .env_remove("HF_HUB_OFFLINE")
        .output()
        .unwrap();
    // The files are not a model, so loading them fails after the download.
    assert!(!output.status.success());
    (dir, String::from_utf8_lossy(&output.stderr).into_owned())
}

fn repo(dir: &Path) -> PathBuf {
    dir.join("cache/models--Qdrant--bge-small-en-v1.5-onnx-Q")
}

#[test]
fn a_broken_transfer_goes_on_where_it_stopped() {
    if !mm_embed::has_runtime() {
        eprintln!("SKIPPED: this build has no ONNX Runtime (MM_ORT_DIR)");
        return;
    }
    let hub = Hub::start(700_000, false);
    let (dir, text) = fetch("resume", &hub);
    assert!(!text.contains("could not download"), "{text}");
    let repo = repo(&dir);
    let snapshot = repo.join("snapshots").join(COMMIT);
    assert_eq!(
        std::fs::read(snapshot.join("model_optimized.onnx")).unwrap(),
        weights()
    );
    assert_eq!(
        std::fs::read_to_string(repo.join("refs/main")).unwrap(),
        COMMIT
    );
    assert!(!snapshot.join("special_tokens_map.json").exists());
    assert_eq!(hub.requests("GET /storage/model_optimized.onnx"), 2);
    // What had arrived was kept: the second request asks for the rest only.
    assert_eq!(
        hub.requests("GET /storage/model_optimized.onnx HTTP/1.1 from 0"),
        1
    );
    std::fs::remove_dir_all(dir).unwrap();
}

#[test]
fn bytes_that_do_not_match_their_digest_are_not_kept() {
    if !mm_embed::has_runtime() {
        eprintln!("SKIPPED: this build has no ONNX Runtime (MM_ORT_DIR)");
        return;
    }
    let hub = Hub::start(0, true);
    let (dir, text) = fetch("corrupt", &hub);
    assert!(text.contains("checksum mismatch"), "{text}");
    assert!(
        !repo(&dir)
            .join("snapshots")
            .join(COMMIT)
            .join("model_optimized.onnx")
            .exists()
    );
    assert!(!repo(&dir).join("refs/main").exists());
    std::fs::remove_dir_all(dir).unwrap();
}

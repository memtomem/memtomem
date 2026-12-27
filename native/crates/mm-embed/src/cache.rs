//! Where model files live. The layout is huggingface_hub's, so a download made by the Python
//! package is used as it is and the other way round.
//!
//! ```text
//! <cache>/models--<org>--<name>/{blobs/<etag>, refs/main, snapshots/<commit>/<file>}
//! ```

use crate::catalog::{ModelFiles, is_optional};
use crate::download::{self, Progress};
use sha2::{Digest, Sha256};
use std::fs;
use std::io::{self, Read};
use std::path::{Path, PathBuf};

/// `os.path.expanduser` for `~` and `~/`. `~user` needs the account database, which Python
/// reads; it is refused here rather than taken as a directory name.
pub fn expand_user(raw: &str) -> Result<PathBuf, String> {
    let rest = match raw.strip_prefix('~') {
        None => return Ok(PathBuf::from(raw)),
        Some(rest) => rest,
    };
    let is_separator = |c: char| c == '/' || (cfg!(windows) && c == '\\');
    if !(rest.is_empty() || rest.starts_with(is_separator)) {
        return Err(format!(
            "{raw}: ~user is not supported here; write the path in full"
        ));
    }
    let home = std::env::home_dir()
        .filter(|h| !h.as_os_str().is_empty())
        .ok_or_else(|| "Could not determine home directory.".to_owned())?;
    let rest = rest.trim_start_matches(is_separator);
    Ok(if rest.is_empty() {
        home
    } else {
        home.join(rest)
    })
}

/// `resolve_fastembed_cache_dir`: the two variables, then `~/.memtomem/cache/fastembed`.
pub fn cache_dir() -> Result<PathBuf, String> {
    for name in ["MEMTOMEM_FASTEMBED_CACHE", "FASTEMBED_CACHE_PATH"] {
        let Some(raw) = std::env::var_os(name).filter(|v| !v.is_empty()) else {
            continue;
        };
        return match raw.to_str() {
            Some(text) => expand_user(text)
                .map_err(|e| format!("fastembed cache path {text:?} could not be expanded: {e}")),
            None => Ok(PathBuf::from(raw)),
        };
    }
    expand_user("~/.memtomem/cache/fastembed").map_err(|e| {
        format!("the model cache directory could not be found: {e} Set MEMTOMEM_FASTEMBED_CACHE to an absolute path.")
    })
}

/// Creates the cache directory, owner-only when it is the default one.
pub fn create_cache_dir(dir: &Path) -> io::Result<()> {
    if dir.is_dir() {
        return Ok(());
    }
    if let Some(parent) = dir.parent() {
        fs::create_dir_all(parent)?;
    }
    #[cfg_attr(not(unix), expect(unused_mut))]
    let mut builder = fs::DirBuilder::new();
    #[cfg(unix)]
    {
        use std::os::unix::fs::DirBuilderExt;
        let chosen = ["MEMTOMEM_FASTEMBED_CACHE", "FASTEMBED_CACHE_PATH"]
            .iter()
            .any(|n| std::env::var_os(n).is_some_and(|v| !v.is_empty()));
        builder.mode(if chosen { 0o777 } else { 0o700 });
    }
    match builder.create(dir) {
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => Ok(()),
        other => other,
    }
}

/// `HF_HUB_OFFLINE`, or transformers' equivalent that huggingface_hub honours too.
pub fn offline() -> bool {
    ["HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"]
        .iter()
        .any(|name| {
            std::env::var(name).is_ok_and(|raw| {
                matches!(
                    mm_core::py::strip(&raw).to_uppercase().as_str(),
                    "1" | "TRUE" | "YES" | "ON"
                )
            })
        })
}

pub fn repo_dir(cache: &Path, repo: &str) -> PathBuf {
    cache.join(format!("models--{}", repo.replace('/', "--")))
}

/// The repository directories to look in: the exact name, then one that differs only in case,
/// which older FastEmbed releases wrote.
fn candidates(cache: &Path, repo: &str) -> Vec<PathBuf> {
    let exact = repo_dir(cache, repo);
    let mut found = vec![exact.clone()];
    let name = exact
        .file_name()
        .map(|n| n.to_string_lossy().into_owned())
        .unwrap_or_default();
    for entry in fs::read_dir(cache).into_iter().flatten().flatten() {
        let other = entry.file_name().to_string_lossy().into_owned();
        if other != name && other.to_lowercase() == name.to_lowercase() && entry.path().is_dir() {
            found.push(entry.path());
        }
    }
    found
}

fn complete(snapshot: &Path, files: &ModelFiles) -> bool {
    files
        .files
        .iter()
        .all(|(name, sha)| snapshot.join(name).is_file() || (sha.is_none() && is_optional(name)))
}

/// FastEmbed's recorded sizes, which catch a weight file cut short by a full disk.
fn sizes_match(repo: &Path, files: &ModelFiles) -> bool {
    let Ok(text) = fs::read_to_string(repo.join("files_metadata.json")) else {
        return true;
    };
    let Ok(serde_json::Value::Object(recorded)) = serde_json::from_str(&text) else {
        return true;
    };
    recorded.iter().all(|(path, meta)| {
        let name = path.replace('\\', "/");
        let mut parts = name.splitn(3, '/');
        let inside = (parts.next() == Some("snapshots"))
            .then(|| parts.nth(1))
            .flatten();
        let ours = inside.is_some_and(|n| n == files.graph || Some(n) == files.external);
        let size = meta.get("size").and_then(serde_json::Value::as_u64);
        !ours || fs::metadata(repo.join(&name)).map_or(true, |m| Some(m.len()) == size)
    })
}

/// A commit id read from a file or a header becomes a directory name.
pub fn is_commit(text: &str) -> bool {
    text.len() == 40 && text.bytes().all(|b| b.is_ascii_hexdigit())
}

/// A complete snapshot already on disk.
fn cached(cache: &Path, files: &ModelFiles) -> Option<PathBuf> {
    if let Some(revision) = files.revision {
        let snapshot = repo_dir(cache, files.repo).join("snapshots").join(revision);
        return complete(&snapshot, files).then_some(snapshot);
    }
    candidates(cache, files.repo).into_iter().find_map(|repo| {
        let commit = fs::read_to_string(repo.join("refs/main")).ok()?;
        let snapshot = repo
            .join("snapshots")
            .join(Some(commit.trim()).filter(|c| is_commit(c))?);
        (complete(&snapshot, files) && sizes_match(&repo, files)).then_some(snapshot)
    })
}

pub fn sha256_file(path: &Path) -> io::Result<String> {
    let mut file = fs::File::open(path)?;
    let mut hasher = Sha256::new();
    let mut buffer = vec![0u8; 1 << 20];
    loop {
        match file.read(&mut buffer)? {
            0 => return Ok(hex(&hasher.finalize())),
            n => hasher.update(&buffer[..n]),
        }
    }
}

pub fn hex(bytes: &[u8]) -> String {
    use std::fmt::Write;
    bytes
        .iter()
        .fold(String::with_capacity(bytes.len() * 2), |mut out, b| {
            let _ = write!(out, "{b:02x}");
            out
        })
}

/// Checks every pinned file: a commit cannot change on the Hub, but a cached copy can. One that
/// nothing has written to since it was last read is not read again.
fn verify(snapshot: &Path, files: &ModelFiles) -> Result<(), String> {
    let known = mm_tokens::cache::directory();
    for (name, sha) in files.files {
        let Some(expected) = sha else { continue };
        let path = snapshot.join(name);
        let actual = mm_tokens::cache::digest(&path, known.as_deref())
            .map_err(|e| format!("{}: {e}", path.display()))?;
        if actual != *expected {
            return Err(format!(
                "Pinned model artifact checksum mismatch: {}",
                path.display()
            ));
        }
    }
    Ok(())
}

/// The snapshot to load, downloading what is missing.
pub fn snapshot(files: &ModelFiles, cache: &Path, progress: &Progress) -> Result<PathBuf, String> {
    let snapshot = match cached(cache, files) {
        Some(found) => found,
        None if offline() => {
            return Err(format!(
                "{} is not in the model cache {} and HF_HUB_OFFLINE is set",
                files.repo,
                cache.display()
            ));
        }
        None => {
            create_cache_dir(cache).map_err(|e| format!("{}: {e}", cache.display()))?;
            download::fetch(files, cache, progress)?
        }
    };
    verify(&snapshot, files)?;
    Ok(snapshot)
}

/// Whether the next load needs no download (`readiness.model_snapshot_present`).
pub fn is_present(files: &ModelFiles, cache: &Path) -> bool {
    cached(cache, files).is_some()
}

/// `fastembed.common.onnx_external_data.link_external_data`: ONNX Runtime refuses weights that
/// resolve outside the graph's own directory, which a shared blob store causes. The graph and
/// its weights are then hardlinked side by side in `onnx_snapshots/<commit>/`.
pub fn loadable_graph(snapshot: &Path, files: &ModelFiles) -> Result<PathBuf, String> {
    let graph = snapshot.join(files.graph);
    let Some(external) = files.external else {
        return Ok(graph);
    };
    let weights = snapshot.join(external);
    let link = || -> io::Result<Option<PathBuf>> {
        let (Some(snapshots), Some(parent)) = (snapshot.parent(), graph.parent()) else {
            return Ok(None);
        };
        let (Some(repo), Some(commit)) = (snapshots.parent(), snapshot.file_name()) else {
            return Ok(None);
        };
        let real_graph = fs::canonicalize(&graph)?;
        let real_weights = fs::canonicalize(&weights)?;
        let accepted = [
            Some(fs::canonicalize(parent)?),
            real_graph.parent().map(Path::to_owned),
        ];
        if accepted
            .iter()
            .flatten()
            .any(|dir| real_weights.starts_with(dir))
        {
            return Ok(None);
        }
        let links = repo.join("onnx_snapshots").join(commit);
        for (name, target) in [(files.graph, &real_graph), (external, &real_weights)] {
            link_file(target, &links.join(name))?;
        }
        Ok(Some(links.join(files.graph)))
    };
    match link() {
        Ok(linked) => Ok(linked.unwrap_or(graph)),
        Err(e) => Err(format!(
            "could not link the weights of {}: {e}",
            graph.display()
        )),
    }
}

fn link_file(target: &Path, link: &Path) -> io::Result<()> {
    if fs::symlink_metadata(link).is_ok() {
        if same_file(target, link)? {
            return Ok(());
        }
        fs::remove_file(link)?;
    }
    if let Some(parent) = link.parent() {
        fs::create_dir_all(parent)?;
    }
    match fs::hard_link(target, link) {
        // Another process loading the model just made it.
        Err(e) if e.kind() == io::ErrorKind::AlreadyExists => Ok(()),
        other => other,
    }
}

#[cfg(unix)]
fn same_file(a: &Path, b: &Path) -> io::Result<bool> {
    use std::os::unix::fs::MetadataExt;
    let (a, b) = (fs::metadata(a)?, fs::metadata(b)?);
    Ok((a.dev(), a.ino()) == (b.dev(), b.ino()))
}

/// Without a file id, equal sizes stand for the same blob: a replaced blob changes the graph too.
#[cfg(not(unix))]
fn same_file(a: &Path, b: &Path) -> io::Result<bool> {
    Ok(fs::metadata(a)?.len() == fs::metadata(b)?.len())
}

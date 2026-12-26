//! Downloads model files into a huggingface_hub cache, resuming what an earlier run left.

use crate::cache::{hex, is_commit, repo_dir};
use crate::catalog::{ModelFiles, is_optional};
use crate::http;
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::path::{Path, PathBuf};
use std::time::Duration;
use ureq::Agent;
use ureq::http::{HeaderMap, Response, Uri};

/// Called with `(file, bytes on disk, total bytes)` as a download advances.
pub type Progress = dyn Fn(&str, u64, u64) + Send + Sync;

const TIMEOUTS: http::Timeouts = http::Timeouts {
    connect: Duration::from_secs(10),
    read: Duration::from_secs(60),
};
const ATTEMPTS: u32 = 5;
const MAX_REDIRECTS: usize = 5;

/// What the Hub says about one file.
struct Remote {
    url: Uri,
    etag: String,
    commit: String,
    size: Option<u64>,
}

enum Failure {
    /// The Hub has no such file.
    Missing,
    /// No server was reached, or it refused: trying again now will not help.
    Final(String),
    /// The transfer broke; the next attempt resumes it.
    Broken(String),
}

fn endpoint() -> String {
    let raw = std::env::var("HF_ENDPOINT").unwrap_or_default();
    let raw = raw.trim_end_matches('/');
    if raw.is_empty() {
        "https://huggingface.co".into()
    } else {
        raw.into()
    }
}

fn agent_for(url: &Uri) -> Result<Agent, Failure> {
    let host = url
        .host()
        .ok_or_else(|| Failure::Final("the model URL has no host".into()))?;
    http::agent(url.scheme_str().unwrap_or("https"), host, &TIMEOUTS).map_err(Failure::Final)
}

fn header(headers: &HeaderMap, name: &str) -> Option<String> {
    headers.get(name)?.to_str().ok().map(str::to_owned)
}

fn transport(url: &Uri, error: &ureq::Error) -> Failure {
    let text = format!("{}: {error}", url.host().unwrap_or("the model server"));
    if http::is_connect_error(error) {
        Failure::Final(text)
    } else {
        Failure::Broken(text)
    }
}

/// The blob's file name, which the Hub chooses: letters and digits only.
fn blob_name(etag: &str) -> Option<String> {
    let name = etag.trim_start_matches("W/").trim_matches('"');
    let safe =
        !name.is_empty() && name.len() <= 128 && name.bytes().all(|b| b.is_ascii_alphanumeric());
    safe.then(|| name.to_owned())
}

fn redirect(from: &Uri, headers: &HeaderMap) -> Option<Uri> {
    let location = header(headers, "location")?;
    if !location.starts_with('/') {
        return location.parse().ok();
    }
    format!("{}://{}{location}", from.scheme_str()?, from.authority()?)
        .parse()
        .ok()
}

/// Follows redirects that stay on the Hub, and stops at the one that leaves it for storage.
fn resolve(repo: &str, revision: &str, file: &str) -> Result<Remote, Failure> {
    let parse = |text: &str| {
        text.parse::<Uri>()
            .map_err(|e| Failure::Final(format!("HF_ENDPOINT: {e}")))
    };
    let mut url = parse(&format!("{}/{repo}/resolve/{revision}/{file}", endpoint()))?;
    let hub = url.authority().cloned();
    let token = std::env::var("HF_TOKEN")
        .ok()
        .map(|t| t.trim().to_owned())
        .filter(|t| !t.is_empty());
    let (mut etag, mut commit, mut size) = (None, None, None);
    for _ in 0..MAX_REDIRECTS {
        let mut request = agent_for(&url)?
            .head(url.clone())
            .header("accept-encoding", "identity");
        if let Some(token) = &token {
            request = request.header("authorization", format!("Bearer {token}"));
        }
        let response = request.call().map_err(|e| transport(&url, &e))?;
        let headers = response.headers();
        let status = response.status().as_u16();
        etag = etag.or_else(|| header(headers, "x-linked-etag"));
        size = size.or_else(|| header(headers, "x-linked-size").and_then(|v| v.parse().ok()));
        commit = commit.or_else(|| header(headers, "x-repo-commit"));
        match status {
            300..=399 => {
                let next = redirect(&url, headers).ok_or_else(|| {
                    Failure::Broken("the model server sent an unusable redirect".into())
                })?;
                let leaves = next.authority() != hub.as_ref();
                url = next;
                if !leaves {
                    continue;
                }
            }
            200..=299 => {
                etag = etag.or_else(|| header(headers, "etag"));
                size =
                    size.or_else(|| header(headers, "content-length").and_then(|v| v.parse().ok()));
            }
            404 => return Err(Failure::Missing),
            429 | 500..=599 => {
                return Err(Failure::Broken(format!(
                    "the model server answered HTTP {status}"
                )));
            }
            _ => {
                return Err(Failure::Final(format!(
                    "the model server answered HTTP {status} for {repo}/{file}"
                )));
            }
        }
        let etag = etag.as_deref().and_then(blob_name);
        let commit = commit.filter(|c| is_commit(c));
        return match (etag, commit) {
            (Some(etag), Some(commit)) => Ok(Remote {
                url,
                etag,
                commit,
                size,
            }),
            _ => Err(Failure::Final(format!(
                "{} does not describe {repo}/{file} the way the Hugging Face Hub does",
                endpoint()
            ))),
        };
    }
    Err(Failure::Final(
        "the model server redirects without end".into(),
    ))
}

/// The digest a finished blob must have: memtomem's pin, else a large file's etag.
fn expected_sha<'a>(pinned: Option<&'a str>, etag: &'a str) -> Option<&'a str> {
    pinned.or_else(|| {
        (etag.len() == 64 && etag.bytes().all(|b| b.is_ascii_hexdigit())).then_some(etag)
    })
}

fn local(path: &Path) -> impl Fn(io::Error) -> Failure + '_ {
    move |e| Failure::Final(format!("{}: {e}", path.display()))
}

/// Appends to `part` until it holds the whole blob, then checks it.
fn transfer(
    remote: &Remote,
    part: &Path,
    sha: Option<&str>,
    name: &str,
    progress: &Progress,
) -> Result<(), Failure> {
    let mut hasher = Sha256::new();
    let mut have = 0u64;
    let mut buffer = vec![0u8; 256 * 1024];
    if let Ok(mut file) = File::open(part) {
        loop {
            match file.read(&mut buffer).map_err(local(part))? {
                0 => break,
                n => {
                    hasher.update(&buffer[..n]);
                    have += n as u64;
                }
            }
        }
    }
    if remote.size.is_some_and(|size| have > size) {
        fs::remove_file(part).map_err(local(part))?;
        return Err(Failure::Broken(format!(
            "{name} was larger than the server says; starting again"
        )));
    }
    if remote.size.is_none_or(|size| have < size) {
        let mut request = agent_for(&remote.url)?
            .get(remote.url.clone())
            .header("accept-encoding", "identity");
        if have > 0 {
            request = request.header("range", format!("bytes={have}-"));
        }
        let response: Response<ureq::Body> =
            request.call().map_err(|e| transport(&remote.url, &e))?;
        match response.status().as_u16() {
            206 if have > 0 => {}
            200 => {
                hasher = Sha256::new();
                have = 0;
            }
            416 => {
                fs::remove_file(part).map_err(local(part))?;
                return Err(Failure::Broken(format!(
                    "{name} could not be resumed; starting again"
                )));
            }
            status => {
                return Err(Failure::Broken(format!(
                    "the model server answered HTTP {status} for {name}"
                )));
            }
        }
        let mut file = OpenOptions::new()
            .create(true)
            .write(true)
            .append(have > 0)
            .truncate(have == 0)
            .open(part)
            .map_err(local(part))?;
        let mut body = response.into_body().into_reader();
        loop {
            let n = match body.read(&mut buffer) {
                Ok(0) => break,
                Ok(n) => n,
                Err(e) if e.kind() == io::ErrorKind::Interrupted => continue,
                Err(e) => return Err(Failure::Broken(format!("{name}: {e}"))),
            };
            file.write_all(&buffer[..n]).map_err(local(part))?;
            hasher.update(&buffer[..n]);
            have += n as u64;
            progress(name, have, remote.size.unwrap_or(have));
        }
        file.sync_all().map_err(local(part))?;
    }
    if remote.size.is_some_and(|size| have != size) {
        return Err(Failure::Broken(format!("{name} ended after {have} bytes")));
    }
    if let Some(expected) = sha
        && hex(&hasher.finalize()) != expected
    {
        fs::remove_file(part).map_err(local(part))?;
        return Err(Failure::Final(format!(
            "Pinned model artifact checksum mismatch: {name}"
        )));
    }
    Ok(())
}

/// Points `snapshots/<commit>/<file>` at the blob. Where symlinks are not allowed the blob
/// itself moves there, as huggingface_hub does on Windows.
fn point(blob: &Path, pointer: &Path, depth: usize) -> io::Result<()> {
    if fs::symlink_metadata(pointer).is_ok() {
        if pointer.exists() {
            return Ok(());
        }
        fs::remove_file(pointer)?;
    }
    if let Some(parent) = pointer.parent() {
        fs::create_dir_all(parent)?;
    }
    let mut target = PathBuf::new();
    (0..depth + 2).for_each(|_| target.push(".."));
    target.push("blobs");
    target.push(blob.file_name().unwrap_or_default());
    #[cfg(unix)]
    let linked = std::os::unix::fs::symlink(&target, pointer);
    #[cfg(windows)]
    let linked = std::os::windows::fs::symlink_file(&target, pointer);
    match linked {
        Err(_) if pointer.exists() => Ok(()),
        Err(_) => fs::rename(blob, pointer),
        Ok(()) => Ok(()),
    }
}

/// huggingface_hub's lock for one blob. It is best effort there as well: some network file
/// systems have no locks, and the checksum decides in the end.
fn lock_blob(cache: &Path, repo: &str, etag: &str) -> Option<File> {
    let dir = cache.join(".locks").join(repo_dir(Path::new(""), repo));
    fs::create_dir_all(&dir).ok()?;
    let file = OpenOptions::new()
        .create(true)
        .truncate(false)
        .write(true)
        .open(dir.join(format!("{etag}.lock")))
        .ok()?;
    file.lock().ok()?;
    Some(file)
}

fn fetch_file(
    files: &ModelFiles,
    revision: &str,
    name: &str,
    sha: Option<&str>,
    cache: &Path,
    progress: &Progress,
) -> Result<String, Failure> {
    let repo = repo_dir(cache, files.repo);
    let blobs = repo.join("blobs");
    fs::create_dir_all(&blobs).map_err(local(&blobs))?;
    for attempt in 0.. {
        let outcome = resolve(files.repo, revision, name).and_then(|remote| {
            let pointer = repo.join("snapshots").join(&remote.commit).join(name);
            let blob = blobs.join(&remote.etag);
            let _lock = lock_blob(cache, files.repo, &remote.etag);
            if !pointer.exists() {
                if !blob.exists() {
                    let part = blobs.join(format!("{}.mm-incomplete", remote.etag));
                    transfer(
                        &remote,
                        &part,
                        expected_sha(sha, &remote.etag),
                        name,
                        progress,
                    )?;
                    fs::rename(&part, &blob).map_err(local(&blob))?;
                }
                point(&blob, &pointer, name.matches('/').count()).map_err(local(&pointer))?;
            }
            Ok(remote.commit)
        });
        match outcome {
            Err(Failure::Broken(_)) if attempt + 1 < ATTEMPTS => {
                std::thread::sleep(Duration::from_secs(1 << attempt));
            }
            other => return other,
        }
    }
    unreachable!("the loop returns on its last attempt")
}

/// Saves the commit's file listing the way huggingface_hub does. Without it the Python program
/// asks the Hub for the listing even when every file is here, and so fails when offline.
fn save_listing(files: &ModelFiles, commit: &str, repo: &Path) -> Option<()> {
    let path = repo.join("trees").join(format!("{commit}.json"));
    if path.exists() {
        return None;
    }
    let name = files.repo;
    let url: Uri = format!(
        "{}/api/models/{name}/tree/{commit}?recursive=true&expand=false",
        endpoint()
    )
    .parse()
    .ok()?;
    let hub = url.authority().cloned();
    let mut response = agent_for(&url).ok()?.get(&url).call().ok()?;
    // A repository spelled in another case answers with its own spelling.
    if response.status().is_redirection() {
        let next =
            redirect(&url, response.headers()).filter(|next| next.authority() == hub.as_ref())?;
        response = agent_for(&next).ok()?.get(next).call().ok()?;
    }
    // A `Link` header means that the listing has more pages; part of one would mislead.
    if !response.status().is_success() || response.headers().contains_key("link") {
        return None;
    }
    let listing: Value = serde_json::from_slice(&response.body_mut().read_to_vec().ok()?).ok()?;
    let mut entries = serde_json::Map::new();
    for item in listing
        .as_array()?
        .iter()
        .filter(|item| item["type"] == "file")
    {
        let mut entry = json!({"size": item["size"].as_u64()?, "blob_id": item["oid"].as_str()?});
        if let Some(lfs) = item.get("lfs") {
            entry["lfs_sha256"] = lfs["oid"].as_str()?.into();
            entry["lfs_size"] = lfs["size"].as_u64()?.into();
        }
        if let Some(hash) = item.get("xetHash").and_then(Value::as_str) {
            entry["xet_hash"] = hash.into();
        }
        entries.insert(item["path"].as_str()?.to_owned(), entry);
    }
    fs::create_dir_all(path.parent()?).ok()?;
    let part = path.with_extension(format!("{}.tmp", std::process::id()));
    fs::write(
        &part,
        json!({"format_version": 1, "files": entries}).to_string(),
    )
    .ok()?;
    fs::rename(&part, &path).ok()
}

/// Files kept beside the weights for their licence, fetched when the repository has them.
fn notices(repo: &str) -> &'static [&'static str] {
    if repo.starts_with("onnx-community/") {
        &["README.md", "LICENSE", "NOTICE"]
    } else {
        &[]
    }
}

/// Downloads what `files` lists and returns the snapshot directory.
pub fn fetch(files: &ModelFiles, cache: &Path, progress: &Progress) -> Result<PathBuf, String> {
    let mut revision = files.revision.unwrap_or("main").to_owned();
    let repo = repo_dir(cache, files.repo);
    for (name, sha) in files.files {
        match fetch_file(files, &revision, name, *sha, cache, progress) {
            // The first answer names the commit, and every other file comes from it.
            Ok(commit) => revision = commit,
            Err(Failure::Missing) if sha.is_none() && is_optional(name) => {}
            Err(Failure::Missing) => return Err(format!("{} has no {name}", files.repo)),
            Err(Failure::Final(e) | Failure::Broken(e)) => {
                return Err(format!(
                    "could not download {} for {}: {e}",
                    name, files.repo
                ));
            }
        }
    }
    for name in notices(files.repo) {
        let _ = fetch_file(files, &revision, name, None, cache, progress);
    }
    save_listing(files, &revision, &repo);
    if files.revision.is_none() {
        let refs = repo.join("refs");
        fs::create_dir_all(&refs)
            .and_then(|()| fs::write(refs.join("main"), &revision))
            .map_err(|e| format!("{}: {e}", refs.display()))?;
        // It describes the files of an earlier download.
        let _ = fs::remove_file(repo.join("files_metadata.json"));
    }
    Ok(repo.join("snapshots").join(revision))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_blob_name_cannot_leave_its_directory() {
        assert_eq!(blob_name("\"abc123\"").as_deref(), Some("abc123"));
        assert_eq!(blob_name("W/\"abc\"").as_deref(), Some("abc"));
        assert_eq!(blob_name("\"../../x\""), None);
        assert_eq!(blob_name("\"\""), None);
    }
}

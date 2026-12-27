//! How the processes that use one store see each other: `_runtime_paths.py`, `_pid_lock.py`,
//! `_process_birth.py` and `_instance_registry.py`.
//!
//! Python processes read what is written here and the other way round, so the directory, the file
//! names, the digests and the lock protocol are a shared format.

#[cfg_attr(unix, path = "unix.rs")]
#[cfg_attr(windows, path = "windows.rs")]
pub(crate) mod platform;
pub mod report;

use crate::py;
use crate::pyjson;
use sha2::{Digest, Sha256};
use std::collections::BTreeMap;
use std::fs::File;
use std::io::{self, Seek, Write};
use std::path::{Path, PathBuf};
use std::sync::{Mutex, OnceLock, PoisonError};
use std::thread::sleep;
use std::time::{Duration, Instant, SystemTime};

pub use platform::{claim_stdout, install_signal_handlers};

const POLL: Duration = Duration::from_millis(50);
const LOCK_BUDGET: Duration = Duration::from_secs(2);
const PRESENCE_BUDGET: Duration = Duration::from_millis(500);
const PID_LOCK_BUDGET: Duration = Duration::from_millis(500);
const REGISTRATION_ATTEMPTS: usize = 3;
/// An unlocked entry younger than this may be between its creation and its lock.
const STALE_GRACE: Duration = Duration::from_secs(60);
const UNKNOWN_STORE: &str = "0000000000000000";

fn digest16(bytes: &[u8]) -> String {
    let full = Sha256::digest(bytes);
    full[..8].iter().map(|b| format!("{b:02x}")).collect()
}

fn random_hex4() -> io::Result<String> {
    let mut bytes = [0; 4];
    getrandom::fill(&mut bytes).map_err(|e| io::Error::other(e.to_string()))?;
    Ok(bytes.iter().map(|b| format!("{b:02x}")).collect())
}

/// This process's random identity in its registry entries.
fn procid() -> &'static str {
    static ID: OnceLock<String> = OnceLock::new();
    ID.get_or_init(|| random_hex4().unwrap_or_else(|_| format!("{:08x}", std::process::id())))
}

/// `_test_runtime_dir_override`: another place for tests, which counts only under pytest's marker.
fn test_runtime_dir() -> Option<PathBuf> {
    let dir = std::env::var_os("_MEMTOMEM_TEST_RUNTIME_DIR").filter(|dir| !dir.is_empty())?;
    std::env::var_os("PYTEST_CURRENT_TEST").map(|_| dir.into())
}

/// The directory every memtomem process of this user meets in.
pub fn runtime_dir() -> io::Result<PathBuf> {
    test_runtime_dir().map_or_else(platform::runtime_dir, Ok)
}

fn legacy_runtime_dirs() -> Vec<PathBuf> {
    test_runtime_dir().map_or_else(platform::legacy_runtime_dirs, |_| Vec::new())
}

/// `validate_runtime_dir`: whether `path` exists; an error when it is not ours alone.
fn validate_dir(path: &Path) -> io::Result<bool> {
    let found = match path.symlink_metadata() {
        Ok(found) => found,
        Err(e) if e.kind() == io::ErrorKind::NotFound => return Ok(false),
        Err(e) => return Err(e),
    };
    let (target, quoted) = (
        py::scrub_text(&path.to_string_lossy()).into_owned(),
        quoted(path),
    );
    let refuse = |text| Err(io::Error::new(io::ErrorKind::PermissionDenied, text));
    if found.is_symlink() {
        return refuse(format!(
            "runtime dir {target} is a symlink; refusing to follow. Remove it: rm -f -- {quoted}"
        ));
    }
    if platform::is_redirect(&found, path) {
        return refuse(format!(
            "runtime dir {target} is a junction; refusing to follow. Remove it: rmdir -- {quoted}"
        ));
    }
    if !found.is_dir() {
        return refuse(format!(
            "runtime dir {target} exists but is not a directory. Remove it: rm -f -- {quoted}"
        ));
    }
    platform::check_private(path, &found).map(|()| true)
}

/// `shlex.quote`.
fn quoted(path: &Path) -> String {
    let path = path.to_string_lossy();
    let plain = |c: char| c.is_ascii_alphanumeric() || "@%+=:,./-_".contains(c);
    if !path.is_empty() && path.chars().all(plain) {
        return path.into_owned();
    }
    format!("'{}'", path.replace('\'', "'\"'\"'"))
}

/// The number of names a file has.
pub fn link_count(path: &Path) -> io::Result<u64> {
    platform::link_count(path)
}

/// `path` as a directory of this user alone, created when missing.
pub fn ensure_dir(path: &Path) -> io::Result<()> {
    if validate_dir(path)? {
        return Ok(());
    }
    match platform::create_private_dir(path) {
        Err(e) if e.kind() != io::ErrorKind::AlreadyExists => return Err(e),
        _ => {}
    }
    match validate_dir(path)? {
        true => Ok(()),
        false => Err(io::Error::other(
            "the runtime directory disappeared after creation",
        )),
    }
}

/// [`runtime_dir`], created when missing.
pub fn ensure_runtime_dir() -> io::Result<PathBuf> {
    let dir = runtime_dir()?;
    ensure_dir(&dir)?;
    Ok(dir)
}

/// `store_pid_digest` over a path the caller has resolved; `None` for a store without a file.
fn path_digest(resolved: Option<&Path>) -> Option<String> {
    let text = resolved?.to_str()?;
    if cfg!(windows) {
        // `ntpath.normcase`.
        return Some(digest16(text.replace('/', "\\").to_lowercase().as_bytes()));
    }
    let folded = if cfg!(target_os = "macos") {
        text.to_lowercase()
    } else {
        text.to_owned()
    };
    Some(digest16(folded.as_bytes()))
}

/// `store_digest_for`: the store file's identity, `None` when it is not a regular file.
pub fn store_digest(db: &Path) -> Option<String> {
    if !db.metadata().ok()?.is_file() {
        return None;
    }
    let (dev, ino) = platform::identity(db, true).ok()?;
    Some(digest16(format!("{dev}:{ino}").as_bytes()))
}

/// `lstat` for the device and the file number, `None` where the volume gives no number.
pub fn file_id(path: &Path) -> io::Result<Option<(u64, u128)>> {
    Ok(Some(platform::identity(path, false)?).filter(|(_, file)| *file != 0))
}

/// Take a lock, polling until `deadline`. `Ok(false)` is contention.
fn lock_until(file: &File, shared: bool, deadline: Instant) -> io::Result<bool> {
    loop {
        if platform::try_lock(file, shared)? {
            return Ok(true);
        }
        if Instant::now() >= deadline {
            return Ok(false);
        }
        sleep(POLL);
    }
}

/// The registry's mutation lock: this process's threads first, then other processes.
struct Mutation {
    _file: File,
    _threads: std::sync::MutexGuard<'static, ()>,
}

static MUTATION: Mutex<()> = Mutex::new(());

fn lock_registry(root: &Path, deadline: Instant) -> io::Result<Option<Mutation>> {
    let threads = loop {
        if let Ok(guard) = MUTATION.try_lock() {
            break guard;
        }
        if Instant::now() >= deadline {
            return Ok(None);
        }
        sleep(Duration::from_millis(5));
    };
    ensure_dir(root)?;
    let file = platform::open_lock_file(&root.join("instances.registry.lock"), true)?;
    Ok(lock_until(&file, false, deadline)?.then_some(Mutation {
        _file: file,
        _threads: threads,
    }))
}

/// A held entry of the registry. Dropping it removes the file.
pub struct Registered {
    path: PathBuf,
    file: Option<File>,
}

impl Drop for Registered {
    fn drop(&mut self) {
        let Some(file) = self.file.take() else { return };
        own_entries().remove(&self.path);
        let root = self.path.parent().and_then(Path::parent);
        let held = root.and_then(|r| {
            lock_registry(r, Instant::now() + LOCK_BUDGET)
                .ok()
                .flatten()
        });
        // Without the mutation lock the entry stays; it is unlocked now, and ages out.
        if held.is_some() {
            platform::keep_on_signal(&self.path);
            remove_locked(&self.path, file);
        }
    }
}

fn remove_locked(path: &Path, file: File) {
    if platform::UNLINK_WHILE_OPEN {
        let _ = std::fs::remove_file(path);
        drop(file);
    } else {
        drop(file);
        let _ = std::fs::remove_file(path);
    }
}

fn own_entries() -> std::sync::MutexGuard<'static, BTreeMap<PathBuf, ()>> {
    static OWN: Mutex<BTreeMap<PathBuf, ()>> = Mutex::new(BTreeMap::new());
    OWN.lock().unwrap_or_else(PoisonError::into_inner)
}

/// Create and lock one entry. `Ok(None)` when the registry stayed busy or the directory is not
/// a plain one.
fn register(
    root: &Path,
    kind: &str,
    digest: &str,
    budget: Duration,
    sweep: bool,
) -> io::Result<Option<Registered>> {
    let deadline = Instant::now() + budget;
    let Some(_held) = lock_registry(root, deadline)? else {
        return Ok(None);
    };
    let dir = root.join(kind);
    match platform::create_private_dir(&dir) {
        Err(e) if e.kind() != io::ErrorKind::AlreadyExists => return Err(e),
        _ => {}
    }
    if dir_state(&dir) != DirState::Dir {
        return Ok(None);
    }
    if sweep {
        for entry in std::fs::read_dir(&dir)?.flatten() {
            if Instant::now() >= deadline {
                break;
            }
            let path = entry.path();
            if parse_entry(&path).is_some() && !own_entries().contains_key(&path) {
                collect_if_stale(&path, probe(&path));
            }
        }
    }
    let pid = std::process::id();
    let name = format!(
        "{pid}-{}-{digest}-{}-{}.lock",
        platform::parent_pid(),
        procid(),
        random_hex4()?
    );
    let path = dir.join(name);
    platform::unlink_on_signal(&path);
    let file = platform::open_lock_file(&path, true)?;
    if !platform::try_lock(&file, false)? {
        return Ok(None);
    }
    own_entries().insert(path.clone(), ());
    Ok(Some(Registered {
        path,
        file: Some(file),
    }))
}

/// `register_server_presence`: this process is a server, whatever store it opens later.
pub fn register_presence(store: Option<&Path>) -> Option<Registered> {
    let digest = path_digest(store).unwrap_or_else(|| UNKNOWN_STORE.into());
    let root = runtime_dir().ok()?;
    register(&root, "presence", &digest, PRESENCE_BUDGET, true)
        .ok()
        .flatten()
}

/// `register_instance`: this process has the store at `db` open.
pub fn register_store(db: &Path) -> Option<Registered> {
    let digest = store_digest(db)?;
    let root = runtime_dir().ok()?;
    for _ in 0..REGISTRATION_ATTEMPTS {
        match register(&root, "instances", &digest, LOCK_BUDGET, false) {
            Ok(None) => {}
            Ok(found) => return found,
            Err(_) => return None,
        }
    }
    None
}

/// A shared hold on the lifecycle barrier. `mm uninstall` and `mm reset` take it exclusively, so
/// it must be held before the store opens and until it has closed.
pub struct Barrier(#[allow(dead_code)] File);

pub fn acquire_barrier() -> io::Result<Barrier> {
    let path = ensure_runtime_dir()?.join("lifecycle.lock");
    let file = platform::open_lock_file(&path, true)?;
    if lock_until(&file, true, Instant::now() + LOCK_BUDGET)? {
        return Ok(Barrier(file));
    }
    Err(io::Error::new(
        io::ErrorKind::WouldBlock,
        "lifecycle barrier busy after 2.0s",
    ))
}

/// The store's `server-<digest>.pid`, locked by the first server that opens the store.
pub struct PidFile {
    path: PathBuf,
    file: Option<File>,
}

impl Drop for PidFile {
    fn drop(&mut self) {
        if let Some(file) = self.file.take() {
            platform::keep_on_signal(&self.path);
            remove_locked(&self.path, file);
        }
    }
}

pub enum PidClaim {
    Held(PidFile),
    /// Another server writes to this store.
    Taken(PathBuf),
}

pub fn claim_pid_file(store: Option<&Path>, started: &str) -> io::Result<PidClaim> {
    let name = path_digest(store).map_or("server.pid".into(), |d| format!("server-{d}.pid"));
    let path = ensure_runtime_dir()?.join(name);
    let deadline = Instant::now() + PID_LOCK_BUDGET;
    for _ in 0..=5 {
        let mut file = platform::open_lock_file(&path, true)?;
        if !lock_until(&file, false, deadline)? {
            return Ok(PidClaim::Taken(path));
        }
        // The path can have been removed or replaced between the open and the lock.
        if platform::UNLINK_WHILE_OPEN
            && platform::identity(&path, false).ok() != platform::file_identity(&file).ok()
        {
            continue;
        }
        platform::unlink_on_signal(&path);
        let birth = platform::process_birth(std::process::id()).unwrap_or_default();
        file.set_len(0)?;
        file.rewind()?;
        // Line 2 is where the Web UI keeps its port.
        write!(file, "{}\n\n{}\n{birth}\n", std::process::id(), started)?;
        file.flush()?;
        return Ok(PidClaim::Held(PidFile {
            path,
            file: Some(file),
        }));
    }
    Err(io::Error::other(format!(
        "server pid file {} kept being replaced",
        path.display()
    )))
}

#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord)]
pub struct Entry {
    pub pid: u64,
    pub procid: String,
    pub ppid: u64,
    pub digest: String,
}

fn parse_entry(path: &Path) -> Option<Entry> {
    let stem = path.file_name()?.to_str()?.strip_suffix(".lock")?;
    let parts: Vec<&str> = stem.split('-').collect();
    let [pid, ppid, digest, procid, nonce] = parts[..] else {
        return None;
    };
    let hex = |s: &str, n: usize| {
        s.len() == n && s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
    };
    if !hex(digest, 16) || !hex(procid, 8) || !hex(nonce, 8) {
        return None;
    }
    Some(Entry {
        pid: pid.parse().ok()?,
        ppid: ppid.parse().ok()?,
        digest: digest.into(),
        procid: procid.into(),
    })
}

#[derive(Debug, PartialEq, Eq)]
enum DirState {
    Dir,
    Missing,
    Untrusted,
}

fn dir_state(path: &Path) -> DirState {
    match path.symlink_metadata() {
        Ok(found) if found.is_dir() && !platform::is_redirect(&found, path) => DirState::Dir,
        Err(e) if e.kind() == io::ErrorKind::NotFound => DirState::Missing,
        _ => DirState::Untrusted,
    }
}

#[derive(Debug, PartialEq, Eq)]
enum Probe {
    Live,
    Stale,
    Gone,
    Unknown,
}

/// Whether an entry's owner is alive, which its lock says and its pid does not.
fn probe(path: &Path) -> Probe {
    let gone = |e: &io::Error| e.kind() == io::ErrorKind::NotFound;
    match path.symlink_metadata() {
        Ok(found) if found.is_file() => {}
        Err(e) if gone(&e) => return Probe::Gone,
        _ => return Probe::Unknown,
    }
    let file = match platform::open_lock_file(path, false) {
        Ok(file) => file,
        Err(e) if gone(&e) => return Probe::Gone,
        Err(_) => return Probe::Unknown,
    };
    match (
        platform::file_identity(&file),
        platform::identity(path, false),
    ) {
        (Ok(opened), Ok(named)) if opened == named => {}
        _ => return Probe::Unknown,
    }
    match platform::try_lock(&file, false) {
        Ok(true) => Probe::Stale,
        Ok(false) => Probe::Live,
        Err(_) => Probe::Unknown,
    }
}

fn collect_if_stale(path: &Path, state: Probe) {
    let aged = |path: &Path| {
        let written = path.metadata().and_then(|m| m.modified()).ok()?;
        Some(SystemTime::now().duration_since(written).ok()? > STALE_GRACE)
    };
    if state != Probe::Stale || aged(path) != Some(true) {
        return;
    }
    // Locked again for the removal: an entry that came alive since the probe is left.
    if let Ok(file) = platform::open_lock_file(path, false)
        && let Ok(true) = platform::try_lock(&file, false)
    {
        remove_locked(path, file);
    }
}

fn live_at(
    root: &Path,
    digest: &str,
    deadline: Instant,
    found: &mut Vec<Entry>,
) -> io::Result<bool> {
    let Some(_held) = lock_registry(root, deadline)? else {
        return Ok(false);
    };
    let dir = root.join("instances");
    let own: Vec<PathBuf> = own_entries()
        .keys()
        .filter(|p| p.parent() == Some(dir.as_path()))
        .cloned()
        .collect();
    found.extend(
        own.iter()
            .filter_map(|p| parse_entry(p))
            .filter(|e| e.digest == digest),
    );
    match dir_state(&dir) {
        DirState::Missing => return Ok(true),
        DirState::Untrusted => return Ok(false),
        DirState::Dir => {}
    }
    let mut complete = true;
    for path in std::fs::read_dir(&dir)?.flatten().map(|e| e.path()) {
        if own.contains(&path) {
            continue;
        }
        if Instant::now() >= deadline {
            return Ok(false);
        }
        match probe(&path) {
            Probe::Live => found.extend(parse_entry(&path).filter(|e| e.digest == digest)),
            Probe::Unknown => complete = false,
            Probe::Gone => {}
            Probe::Stale => collect_if_stale(&path, Probe::Stale),
        }
    }
    Ok(complete)
}

/// `enumerate_live_instances`: the processes seen to have the store open, this one included, and
/// whether that is all of them.
fn enumerate(digest: &str) -> (Vec<Entry>, bool) {
    let deadline = Instant::now() + LOCK_BUDGET;
    let Ok(canonical) = runtime_dir() else {
        return (Vec::new(), false);
    };
    let mut complete = true;
    let mut roots = vec![canonical];
    for dir in legacy_runtime_dirs() {
        if !roots.contains(&dir) {
            match validate_dir(&dir) {
                Ok(true) => roots.push(dir),
                Ok(false) => {}
                Err(_) => complete = false,
            }
        }
    }
    let mut found = Vec::new();
    for root in roots {
        complete &= live_at(&root, digest, deadline, &mut found).unwrap_or(false);
    }
    found.sort();
    (found, complete)
}

/// Every process that has the store open, this one included, or `None` when the answer would be
/// a guess.
pub fn live_instances(store: &Path) -> Option<Vec<Entry>> {
    let (found, complete) = enumerate(&store_digest(store)?);
    complete.then_some(found)
}

/// The pids of the other processes seen to have the store open, and whether that is all of them.
/// `None` for a store without a file.
pub fn live_peers(store: &Path) -> Option<(Vec<u64>, bool)> {
    let (found, complete) = enumerate(&store_digest(store)?);
    let mut pids: Vec<u64> = found
        .into_iter()
        .filter(|e| e.procid != procid())
        .map(|e| e.pid)
        .collect();
    pids.dedup();
    Some((pids, complete))
}

/// `_web_ui_identity`: the running Web UI's `(pid, procid)`. Its held `web.pid` proves that it
/// runs, and `web.json` beside it names it.
pub fn web_ui() -> Option<(u64, String)> {
    let dir = runtime_dir().ok()?;
    let pid_path = dir.join("web.pid");
    let file = platform::open_lock_file(&pid_path, false).ok()?;
    if platform::try_lock(&file, false).ok()? {
        return None;
    }
    let text = std::fs::read_to_string(dir.join("web.json")).ok()?;
    let record = pyjson::loads(&text).ok()?;
    let record = record.as_dict()?;
    let pyjson::Val::Int(pid) = pyjson::get(record, "pid")? else {
        return None;
    };
    let pid = u64::try_from(*pid).ok()?;
    // Windows cannot read a file another process has locked; the record then stands alone.
    if let Ok(held) = std::fs::read_to_string(&pid_path)
        && held.lines().next().and_then(|l| l.trim().parse().ok()) != Some(pid)
    {
        return None;
    }
    Some((pid, pyjson::get(record, "procid")?.as_str()?.to_owned()))
}

/// Everything a serving process holds from before its store opens until it has closed.
pub struct Claims {
    _presence: Option<Registered>,
    _pid_file: Option<PidFile>,
}

/// The startup claims of `_claim_store_pid_file`, with the warnings it logs.
pub fn claim_store(store: Option<&Path>, started: &str) -> io::Result<Claims> {
    let _held = platform::hold_signals();
    install_signal_handlers();
    let presence = register_presence(store);
    if presence.is_none() {
        eprintln!("memtomem: could not record this server; `mm doctor` may under-report servers");
    }
    let pid_file = match claim_pid_file(store, started) {
        Ok(PidClaim::Held(file)) => Some(file),
        Ok(PidClaim::Taken(path)) => {
            eprintln!(
                "memtomem: another memtomem-server is already writing to this store (pid file: {}). \
                 Concurrent writes may be slow.",
                path.display()
            );
            None
        }
        Err(e) if platform::is_link_refusal(&e) => {
            let text = "server pid file is a symbolic link; refusing to follow it";
            return Err(io::Error::new(e.kind(), text));
        }
        Err(e) => return Err(e),
    };
    Ok(Claims {
        _presence: presence,
        _pid_file: pid_file,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn scratch(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("mm-mcp-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        platform::create_private_dir(&dir).unwrap();
        dir
    }

    #[test]
    fn an_entry_is_live_until_its_owner_drops_it() {
        let root = scratch("live");
        let entry = register(&root, "instances", "00112233445566aa", LOCK_BUDGET, false)
            .unwrap()
            .unwrap();
        let path = entry.path.clone();
        assert_eq!(probe(&path), Probe::Live);
        let parsed = parse_entry(&path).unwrap();
        assert_eq!(
            (parsed.pid, parsed.digest.as_str()),
            (u64::from(std::process::id()), "00112233445566aa")
        );
        drop(entry);
        assert_eq!(probe(&path), Probe::Gone);
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn only_an_aged_unlocked_entry_is_collected() {
        let root = scratch("stale");
        let dir = root.join("presence");
        platform::create_private_dir(&dir).unwrap();
        let name = |n: u32| dir.join(format!("1-1-00112233445566aa-0011223{n}-00112233.lock"));
        let (young, old) = (name(0), name(1));
        File::create(&young).unwrap();
        let aged = File::create(&old).unwrap();
        aged.set_modified(SystemTime::now() - STALE_GRACE * 2)
            .unwrap();
        drop(aged);
        drop(
            register(&root, "presence", UNKNOWN_STORE, LOCK_BUDGET, true)
                .unwrap()
                .unwrap(),
        );
        assert!(young.exists() && !old.exists());
        std::fs::remove_dir_all(root).unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn a_linked_directory_is_refused() {
        let root = scratch("link");
        let target = root.join("target");
        platform::create_private_dir(&target).unwrap();
        std::os::unix::fs::symlink(&target, root.join("instances")).unwrap();
        assert!(
            register(&root, "instances", UNKNOWN_STORE, LOCK_BUDGET, false)
                .unwrap()
                .is_none()
        );
        assert!(validate_dir(&root.join("instances")).is_err());
        std::fs::remove_dir_all(root).unwrap();
    }

    #[test]
    fn this_process_has_a_birth() {
        assert!(platform::process_birth(std::process::id()).is_some());
    }
}

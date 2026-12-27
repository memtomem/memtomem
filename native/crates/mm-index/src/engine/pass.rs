//! One file: `_locked_index`, `_index_file_locked` and `_index_file`.

use super::differ::{self, Outcome};
use super::locks::{self, LockError, Sidecar};
use super::namespace::{Decision as NsDecision, Reason, Request, is_consolidation_summary};
use super::roots::{
    Roots, key_of, protected_by, resolve_path, resolves_under, retains, tier_is_relinked, unicode,
};
use super::written::{self, Attribution, NotOpened, Placed, Written};
use super::{Engine, EngineError, RunOptions, root_paths};
use crate::chunking::{ChunkError, Draft, chunk_content, is_markdown, is_registered, refusal};
use crate::privacy::{enforce_write_guard, exemption};
use crate::text::{FileName, char_prefix, indexer_text, nfc_forms, sha256_hex};
use crate::{dates, entities};
use mm_core::error::{Class, CoreError, os_class_of};
use mm_core::labels::Labels;
use mm_core::model::{Chunk, ChunkMetadata};
use mm_core::paths::{means_absent, norm_path};
use mm_core::project_context::{classify_scope, resolve_project_memory_dirs};
use mm_core::pyjson::{Val, dumps};
use mm_store::write::{ChunkWrite, EntityRow, HoldReason, WriteError, Writer, utc_stamp};
use std::fs::{File, Metadata};
use std::io::{self, Read};
use std::path::{Path, PathBuf};
use std::time::Instant;

pub(super) const MAX_FILE_BYTES: u64 = 10 * 1024 * 1024;

/// What became of one file.
#[derive(Debug, Clone, Default)]
pub struct FileOutcome {
    pub total: usize,
    pub indexed: usize,
    pub skipped: usize,
    pub deleted: usize,
    pub errors: Vec<String>,
    /// The errors are worth retrying.
    pub retryable: bool,
    pub excluded: bool,
    pub exempted: bool,
    /// The stored chunks describe the content this pass read.
    pub current: bool,
    pub mutated: bool,
    pub scope_held: bool,
    pub new_chunk_ids: Vec<String>,
    pub unchanged_ids: Vec<String>,
    pub decision: Option<NsDecision>,
    pub namespace_written: bool,
    /// The namespace a committed write stamped.
    pub applied_namespace: Option<Option<String>>,
    pub warnings: Vec<String>,
    /// The path no longer leads to the written file, whose chunks are hidden instead.
    pub relinked: bool,
    pub appended: (Vec<String>, Attribution),
    /// `write_contexts`: [`chunk_context`] of every chunk above that was written.
    pub contexts: Vec<(String, String)>,
}

/// `session_provenance.chunk_context`: the body's hash bound to its full heading path.
pub fn chunk_context(content_hash: &str, hierarchy: &Labels) -> String {
    let hierarchy = Val::List(hierarchy.values().unwrap_or_default());
    let parts = Val::List(vec![Val::Str(content_hash.to_owned()), hierarchy]);
    let text = dumps(&parts, None, true);
    crate::text::sha256_hex(text.as_bytes())
}

#[derive(Debug, Clone, PartialEq)]
pub enum FileError {
    /// Python has an answer for this file; nothing was written.
    Unsupported(String),
    /// Python raises `class`.
    Failed {
        class: &'static str,
        message: String,
        /// What a bulk run lists among its retryable errors.
        retryable: bool,
    },
    /// The redaction gate refused the file.
    Blocked {
        hits: usize,
        scope: &'static str,
        decision: &'static str,
        /// Its older chunks are hidden.
        held: bool,
        warnings: Vec<String>,
    },
}

type Pass<T> = Result<T, FileError>;

fn failed(class: &'static str, message: impl Into<String>) -> FileError {
    FileError::Failed {
        class,
        message: message.into(),
        retryable: false,
    }
}

/// `Path.is_dir()`, which raises where it is not told.
fn is_dir(path: &Path) -> Pass<bool> {
    match std::fs::metadata(path) {
        Ok(found) => Ok(found.is_dir()),
        Err(e) if means_absent(&e) => Ok(false),
        Err(e) => Err(CoreError::os(&e, path).into()),
    }
}

fn retry(class: &'static str, message: impl Into<String>) -> FileError {
    FileError::Failed {
        class,
        message: message.into(),
        retryable: true,
    }
}

const TIMEOUT: &str = "TimeoutError";
const RELINKED: &str = "SourceRelinkedError";
/// The one refusal here a queue gives up on at once.
pub(super) const MIXED: &str = "NamespaceMixedUnderForceError";
const RETRYABLE: &str = "RetryableError";

impl From<WriteError> for FileError {
    fn from(e: WriteError) -> Self {
        let class = match e {
            WriteError::NeedsPython(why) => return FileError::Unsupported(why),
            WriteError::Raised(class, _) => class,
            WriteError::StampChanged(_) => "EmbeddingPolicyChangedError",
            _ => "StorageError",
        };
        failed(class, e.to_string())
    }
}

impl From<CoreError> for FileError {
    fn from(e: CoreError) -> Self {
        match e {
            CoreError::Unsupported(reason) => FileError::Unsupported(reason),
            CoreError::Raised { class, message } => match class {
                Class::ProjectDirUnavailable => retry("ProjectDirUnavailable", message),
                Class::ProjectContextUnresolved => failed("ProjectContextUnresolved", message),
                Class::Config => failed("ConfigError", message),
                Class::Os => failed(os_class_of(&message), message),
                Class::Runtime => failed("RuntimeError", message),
                Class::Value => failed("ValueError", message),
            },
        }
    }
}

impl From<LockError> for FileError {
    fn from(e: LockError) -> Self {
        match e {
            LockError::Timeout(message) => retry(TIMEOUT, message),
            LockError::Io(message) => failed(os_class_of(&message), message),
        }
    }
}

impl From<ChunkError> for FileError {
    fn from(e: ChunkError) -> Self {
        match e {
            ChunkError::Unsupported(reason) => FileError::Unsupported(reason),
            ChunkError::Failed(message) => failed("ValueError", message),
        }
    }
}

fn new_id() -> Result<String, FileError> {
    let mut b = [0u8; 16];
    getrandom::fill(&mut b).map_err(|e| failed("OSError", format!("no random source: {e}")))?;
    b[6] = b[6] & 0x0f | 0x40;
    b[8] = b[8] & 0x3f | 0x80;
    let hex: String = b.iter().map(|b| format!("{b:02x}")).collect();
    let part = |a: usize, z: usize| &hex[a..z];
    Ok([
        part(0, 8),
        part(8, 12),
        part(12, 16),
        part(16, 20),
        part(20, 32),
    ]
    .join("-"))
}

fn is_missing(e: &io::Error) -> bool {
    matches!(
        e.kind(),
        io::ErrorKind::NotFound | io::ErrorKind::NotADirectory
    )
}

/// `exc.errno` as the hold reasons spell it.
fn errno(e: &io::Error) -> String {
    e.raw_os_error()
        .map_or_else(|| "None".into(), |n| n.to_string())
}

fn same_file(a: &Metadata, b: &Metadata) -> bool {
    #[cfg(unix)]
    {
        use std::os::unix::fs::MetadataExt;
        (a.dev(), a.ino()) == (b.dev(), b.ino())
    }
    #[cfg(windows)]
    {
        use std::os::windows::fs::MetadataExt;
        (a.creation_time(), a.file_size()) == (b.creation_time(), b.file_size())
    }
}

enum Read_ {
    Bytes(Vec<u8>),
    NotRegular,
    TooLarge(u64),
    Relinked,
}

/// `_read_source_bytes`: never waits on a pipe, and reads at most a byte past the limit.
fn read_source(path: &Path, expected: Option<&Metadata>) -> io::Result<Read_> {
    let mut options = std::fs::OpenOptions::new();
    options.read(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::custom_flags(&mut options, libc::O_NONBLOCK);
    let file: File = options.open(path)?;
    let info = file.metadata()?;
    if !info.is_file() {
        return Ok(Read_::NotRegular);
    }
    if expected.is_some_and(|e| !same_file(e, &info)) {
        return Ok(Read_::Relinked);
    }
    if info.len() > MAX_FILE_BYTES {
        return Ok(Read_::TooLarge(info.len()));
    }
    let mut data = Vec::with_capacity(info.len() as usize);
    file.take(MAX_FILE_BYTES + 1).read_to_end(&mut data)?;
    if data.len() as u64 > MAX_FILE_BYTES {
        return Ok(Read_::TooLarge(data.len() as u64));
    }
    Ok(Read_::Bytes(data))
}

fn too_large(name: &str, size: u64) -> FileOutcome {
    FileOutcome {
        errors: vec![format!(
            "{name}: file too large ({}MB, max 10MB)",
            size / 1024 / 1024
        )],
        ..FileOutcome::default()
    }
}

/// A project scope a rewrite would replace (`scope_guard.scope_change`).
fn lost_scope(
    rows: &[(String, String, Option<String>, Option<String>)],
    scope: &str,
    root: Option<&str>,
) -> Option<String> {
    let fold = |r: &str| mm_core::paths::fold_path_form(r).into_owned();
    let new_root = root.map(fold);
    rows.iter()
        .find(|(_, stored, stored_root, _)| {
            if !matches!(stored.as_str(), "project_shared" | "project_local") {
                return false;
            }
            let old_root = stored_root.as_deref().map(fold);
            if stored == scope && old_root == new_root {
                return false;
            }
            // A shared tier nested in the same project's local tier may take its rows over.
            let nested = stored == "project_local"
                && scope == "project_shared"
                && match (&old_root, &new_root) {
                    (Some(old), Some(new)) => {
                        let slashed = |p: &str| p.replace('\\', "/");
                        new == old
                            || Path::new(&slashed(new))
                                .strip_prefix(slashed(old))
                                .is_ok_and(|rel| rel.starts_with(".memtomem/memories.local"))
                    }
                    _ => false,
                };
            !nested
        })
        .map(|(_, stored, ..)| stored.clone())
}

fn scope_detail(name: &str, stored: &str, scope: &str) -> String {
    if stored == scope {
        return format!(
            "{name} holds {stored} memory of one project, but re-indexing it would store it as \
             another project's. Move the file back to the project it was indexed in, then retry."
        );
    }
    format!(
        "{name} holds {stored} memory, but its tier is no longer registered, so re-indexing it \
         would store it as {scope} memory. Register the project's {stored} tier again, then retry."
    )
}

/// What one pass over a file works with.
struct Job<'j> {
    path: &'j Path,
    /// The stored key taken before the file is looked at.
    hold_key: String,
    leaf_key: String,
    roots: &'j Roots<'j>,
    /// `run.request` with `reassign` counted as `force`.
    request: &'j Request,
    run: &'j RunOptions,
    walk_root: Option<&'j Path>,
    /// Entered without the lock beside the source: only its absence may be acted on.
    missing_only: bool,
    /// The caller wrote the file, holds its locks, and names it.
    /// `ingress_guarded`: the pass belongs to a memory tool's own write, which gets no receipt.
    guarded: bool,
    written: Option<&'j Written>,
}

impl<'j> Job<'j> {
    fn new(
        path: &'j Path,
        roots: &'j Roots<'j>,
        request: &'j Request,
        run: &'j RunOptions,
    ) -> Pass<Self> {
        unicode(path)?;
        let parent = path.parent().unwrap_or(path);
        let leaf = resolve_path(parent)?.join(path.file_name().unwrap_or_default());
        Ok(Self {
            path,
            hold_key: norm_path(path)?,
            leaf_key: key_of(&leaf),
            roots,
            request,
            run,
            walk_root: None,
            missing_only: false,
            guarded: false,
            written: None,
        })
    }
}

impl Engine<'_> {
    pub(super) fn preview_namespace(
        &self,
        decided: &Path,
        roots: &Roots,
        request: &Request,
    ) -> Result<Option<String>, EngineError> {
        Ok(self
            .decide_namespace(decided, &key_of(decided), roots, request)?
            .target)
    }

    pub(super) fn decide_namespace(
        &self,
        decided: &Path,
        key: &str,
        roots: &Roots,
        request: &Request,
    ) -> Result<NsDecision, EngineError> {
        let stored = self
            .store
            .with_writer(|w| w.namespaces(key))
            .map_err(|e: WriteError| {
                EngineError::Retryable(format!(
                    "could not read the stored namespace for {}: {e}",
                    decided.display()
                ))
            })?;
        let root_list = if self.resolver.wants_roots() {
            root_paths(roots)?
        } else {
            Vec::new()
        };
        Ok(self.resolver.decide(decided, &root_list, stored, request))
    }

    /// `can_create_source_sidecar`: the directory is one memtomem writes in.
    pub(super) fn may_create_sidecar(&self, dir: &Path) -> Result<bool, FileError> {
        let o = &self.options;
        if protected_by(self.env, dir, &o.read_only_memory_dirs)? {
            return Ok(false);
        }
        let mut managed = o.memory_dirs.clone();
        managed.push("~/.memtomem/uploads".to_string());
        for tier in &o.project_memory_dirs {
            if !tier_is_relinked(self.env, tier)? {
                managed.push(tier.clone());
            }
        }
        Ok(resolves_under(self.env, dir, &managed)?)
    }

    /// Takes the file's locks in the shared order, then runs the pass.
    pub(super) fn index_one(
        &self,
        path: &Path,
        roots: &Roots,
        request: &Request,
        run: &RunOptions,
        walk_root: Option<&Path>,
    ) -> Pass<FileOutcome> {
        let source = resolve_path(path)?;
        let mut job = Job::new(path, roots, request, run)?;
        job.walk_root = walk_root;
        let deadline = Instant::now() + locks::BUDGET;
        let _runtime = locks::detached(&source, deadline)?;
        let dir = source.parent().unwrap_or(&source).to_owned();
        if !is_dir(&dir)? {
            job.missing_only = true;
            return self.released(&job);
        }
        let lock_path = locks::sidecar_path(&source);
        let beside = if self.may_create_sidecar(&dir)? {
            locks::sidecar(&lock_path, deadline)?
        } else {
            locks::existing_sidecar(&lock_path, deadline)?
        };
        if matches!(beside, Sidecar::NoDirectory) {
            if is_dir(&dir)? {
                return Err(retry(
                    TIMEOUT,
                    format!(
                        "could not acquire {}: its directory was removed and recreated while the \
                     lock was being taken",
                        lock_path.display()
                    ),
                ));
            }
            job.missing_only = true;
        }
        self.released(&job)
    }

    /// `_index_file_locked`: [`Self::index_one`] for a caller that holds the file's locks.
    pub(super) fn index_held(
        &self,
        path: &Path,
        roots: &Roots,
        request: &Request,
        run: &RunOptions,
    ) -> Pass<FileOutcome> {
        let mut job = Job::new(path, roots, request, run)?;
        job.guarded = true;
        self.released(&job)
    }

    /// `_index_file_locked` with `written_source`: the caller holds the locks.
    pub(super) fn index_written_file(
        &self,
        w: &Written,
        roots: &Roots,
        request: &Request,
        run: &RunOptions,
    ) -> Pass<FileOutcome> {
        unicode(&w.source_path)?;
        let key = key_of(&w.source_path);
        let job = Job {
            path: &w.source_path,
            hold_key: key.clone(),
            leaf_key: key.clone(),
            roots,
            request,
            run,
            walk_root: None,
            missing_only: false,
            guarded: true,
            written: Some(w),
        };
        match self.released(&job) {
            Err(FileError::Failed {
                class: RELINKED, ..
            }) => {
                let held = self.hold(&key, HoldReason::Relinked)?;
                Ok(FileOutcome {
                    relinked: true,
                    ..held
                })
            }
            done => done,
        }
    }

    /// The pass, then the release of a hold it made obsolete.
    fn released(&self, job: &Job) -> Pass<FileOutcome> {
        let generation = self.store.with_writer(|w| w.hold_snapshot(&job.hold_key))?;
        let mut outcome = self.pass(job)?;
        if let Some(generation) = generation
            && outcome.current
            && (job.written.is_some() || norm_path(job.path)? == job.hold_key)
        {
            let released = self
                .store
                .transaction(|w| w.release_hold(&job.hold_key, generation))
                .or_else(|e| match e {
                    // The chunks are stored; the next pass lifts the hold.
                    WriteError::Busy(_) => Ok(false),
                    e => Err(e),
                })?;
            outcome.mutated |= released;
        }
        Ok(outcome)
    }

    fn hold(&self, key: &str, reason: HoldReason) -> Pass<FileOutcome> {
        let mutated = self.store.transaction(|w| w.hold(key, &reason))?;
        Ok(FileOutcome {
            mutated,
            ..FileOutcome::default()
        })
    }

    fn unreadable(&self, job: &Job, what: &str, e: &io::Error) -> Pass<FileOutcome> {
        let reason = HoldReason::Unreadable(format!("{what}:{}", errno(e)));
        self.hold(&job.hold_key, reason)
    }

    /// The path the file is judged and stored under.
    fn decide(&self, job: &Job) -> Pass<PathBuf> {
        Ok(match job.written {
            Some(w) => w.source_path.clone(),
            None => resolve_path(job.path)?,
        })
    }

    /// `_delete_missing_source`: absence hides the chunks, unless a retain directory keeps them.
    fn missing(&self, job: &Job, absent: bool) -> Pass<FileOutcome> {
        let key = &job.hold_key;
        let retain = &self.options.retain_missing_dirs;
        if absent
            && !retain.is_empty()
            && !std::fs::symlink_metadata(key).is_ok_and(|m| m.is_symlink())
            && retains(self.env, key, retain, &self.options.index_roots())?
        {
            let mutated = self.store.transaction(|w| w.release_absence_hold(key))?;
            return Ok(FileOutcome {
                mutated,
                ..FileOutcome::default()
            });
        }
        self.hold(key, HoldReason::Missing)
    }

    fn pass(&self, job: &Job) -> Pass<FileOutcome> {
        let path = job.path;
        let name = path
            .file_name()
            .map(|n| n.to_string_lossy())
            .unwrap_or_default();
        let opened = match job.written.map(written::open) {
            None => None,
            Some(Ok(file)) => Some(file),
            Some(Err(NotOpened::Replaced)) => {
                return Err(retry(RELINKED, "Source path names another file"));
            }
            Some(Err(NotOpened::Removed)) => return self.missing(job, true),
            Some(Err(NotOpened::Io(e))) => return self.unreadable(job, "read_error", &e),
        };
        let found = match opened
            .as_ref()
            .map_or_else(|| std::fs::metadata(path), File::metadata)
        {
            Ok(found) => found,
            Err(e) if is_missing(&e) => return self.missing(job, true),
            Err(_) if job.missing_only => {
                return Err(retry(
                    TIMEOUT,
                    format!(
                        "Source could not be verified missing without file lock: {}",
                        path.display()
                    ),
                ));
            }
            Err(e) => return self.unreadable(job, "stat_error", &e),
        };
        if job.missing_only {
            return Err(retry(
                TIMEOUT,
                format!(
                    "Source became present while indexing without file lock; retry: {}",
                    path.display()
                ),
            ));
        }
        if self.store.embedding_mismatch().is_some() {
            return Err(FileError::Unsupported(
                "the store's embedding settings differ from the configured ones".into(),
            ));
        }
        if !found.is_file() {
            let deleted = self
                .store
                .transaction(|w| w.delete_by_source(&job.leaf_key))?;
            return Ok(FileOutcome {
                deleted,
                mutated: deleted > 0,
                ..FileOutcome::default()
            });
        }
        let decided = self.decide(job)?;
        let relinked = || retry(RELINKED, "Source path changed after exclusion check; retry");
        if job.roots.excludes(path, &decided, job.walk_root)? {
            self.require_same_source(path, &key_of(&decided))?;
            return Ok(FileOutcome {
                excluded: true,
                ..FileOutcome::default()
            });
        }
        if found.len() > MAX_FILE_BYTES {
            return Ok(too_large(&name, found.len()));
        }
        let bytes = match &opened {
            None => read_source(path, Some(&found)),
            Some(file) => written::read(file).map(|data| match data.len() as u64 {
                size if size > MAX_FILE_BYTES => Read_::TooLarge(size),
                _ => Read_::Bytes(data),
            }),
        };
        drop(opened);
        let data = match bytes {
            Ok(Read_::Bytes(data)) => data,
            Ok(Read_::TooLarge(size)) => return Ok(too_large(&name, size)),
            Ok(Read_::NotRegular) => return self.missing(job, false),
            Ok(Read_::Relinked) => {
                return Err(retry(
                    RELINKED,
                    "Source changed between stat and open; retry",
                ));
            }
            Err(e) if is_missing(&e) => return self.missing(job, true),
            Err(e) => return self.unreadable(job, "read_error", &e),
        };
        let content = indexer_text(&data);
        if self.decide(job)? != decided {
            return Err(relinked());
        }
        if char_prefix(&content, 8192).contains('\0') {
            return Ok(FileOutcome {
                errors: vec![format!("{name}: binary file detected, skipping")],
                ..FileOutcome::default()
            });
        }
        let decided_name = FileName::of(unicode(&decided)?);
        if !is_registered(&decided_name.suffix, &self.options.chunks) {
            return Ok(FileOutcome::default());
        }
        self.store_content(job, &decided, &content)
    }

    fn store_content(&self, job: &Job, decided: &Path, content: &str) -> Pass<FileOutcome> {
        let key = key_of(decided);
        let shown = unicode(decided)?;
        let decided_name = FileName::of(shown);
        // The registered directories, a looping one of which is an error, are looked at only for a
        // path that has the shape of a project's.
        let (scope, project_root) = match classify_scope(self.env, shown, None, true)? {
            user @ ("user", _) => user,
            _ => {
                let dirs = &self.options.project_memory_dirs;
                let registered = resolve_project_memory_dirs(self.env, dirs)?;
                classify_scope(self.env, shown, Some(&registered), true)?
            }
        };

        // The security boundary: nothing below runs on content the gate refuses.
        let declared = exemption::declares(&decided_name.suffix_lower(), content)
            .map_err(|e| FileError::from(ChunkError::from(e)))?;
        let path_text = job.path.to_string_lossy();
        let mut warnings = Vec::new();
        let force_unsafe = job.run.force_unsafe
            && match job.written.map(|w| w.valve_text.as_deref()) {
                None => true,
                Some(granted) => {
                    let bound = granted.is_some_and(|text| read_view(text) == content);
                    if !bound {
                        warnings.push(format!(
                            "force_unsafe dropped for {}: {}",
                            decided_name.name,
                            match granted {
                                None => "no valve_text to bind it",
                                Some(_) => "the file changed after the caller guarded it",
                            }
                        ));
                    }
                    bound
                }
            };
        let verdict = enforce_write_guard(
            content,
            "index",
            force_unsafe,
            scope,
            declared,
            &[("path", &path_text)],
        );
        warnings.extend(verdict.audit);
        if verdict.decision.refuses() {
            let held = self
                .store
                .transaction(|w| w.hold(&key, &HoldReason::RedactionBlocked));
            return Err(FileError::Blocked {
                hits: verdict.hits.len(),
                scope,
                decision: verdict.decision.as_str(),
                held: held.is_ok_and(|_: bool| true),
                warnings,
            });
        }
        let exempted = verdict.decision == crate::privacy::Decision::Exempted;

        let decision = self
            .decide_namespace(decided, &key, job.roots, job.request)
            .map_err(|e| match e {
                EngineError::NeedsPython(reason) => FileError::Unsupported(reason),
                EngineError::Retryable(message) => retry("NamespaceResolutionError", message),
                EngineError::ProjectDir(message) => retry("ProjectDirUnavailable", message),
                EngineError::Failed(message) => failed("RuntimeError", message),
                EngineError::Cancelled => failed("CancelledError", "cancelled"),
            })?;
        self.require_same_source(job.path, &key)?;
        let spellings = nfc_forms(&key);
        let spellings: Vec<&str> = spellings.iter().map(String::as_str).collect();
        let scopes = self.store.with_writer(|w| w.scope_rows(&spellings))?;
        let held_scope = scopes.iter().any(|r| r.3.as_deref() == Some("scope_lost"));

        let source_hash = sha256_hex(content.as_bytes());
        let request = job.request;
        let plain = !request.force
            && !force_unsafe
            && !job.guarded
            && request.explicit.is_none()
            && request.new_source.is_none()
            && !held_scope;
        let policy = plain.then(|| self.receipt_policy(&decision, scope, project_root.as_deref()));
        let base = FileOutcome {
            exempted,
            current: true,
            decision: Some(decision.clone()),
            warnings,
            ..FileOutcome::default()
        };
        if let Some(policy) = &policy {
            let (count, ids) = self.store.with_writer(|w| -> Result<_, WriteError> {
                let count = w.reusable(&key, &source_hash, policy)?;
                Ok((
                    count,
                    if count.is_some() {
                        w.chunk_ids(&key)?
                    } else {
                        Vec::new()
                    },
                ))
            })?;
            if let Some(count) = count {
                if !still_holds(job.path, content) {
                    return Err(retry(
                        RETRYABLE,
                        "Source changed during receipt validation; retry latest generation",
                    ));
                }
                self.require_same_source(job.path, &key)?;
                let unchanged_ids = if self.embedder.is_some() {
                    ids
                } else {
                    Vec::new()
                };
                return Ok(FileOutcome {
                    total: count,
                    skipped: count,
                    unchanged_ids,
                    ..base
                });
            }
        }

        let drafts = self.chunks(job.path, decided, content)?;
        if drafts.is_empty() {
            let deleted = self.store.transaction(|w| w.delete_by_source(&key))?;
            return Ok(FileOutcome {
                deleted,
                mutated: deleted > 0,
                exempted: false,
                decision: None,
                ..base
            });
        }
        if decision.reason == Reason::MixedForceRefused {
            return Err(failed(MIXED, mixed_refusal(&decision.stored)));
        }

        let state = self.store.with_writer(|w| w.index_state(&key))?;
        let mut diff = differ::compute(&state, &drafts)?;
        let unchanged_ids: Vec<String> = diff
            .chunks
            .iter()
            .filter(|(_, o)| *o != Outcome::Upsert)
            .filter_map(|(id, _)| id.clone())
            .collect();
        let fresh: Vec<bool> = diff
            .chunks
            .iter()
            .map(|(_, o)| *o == Outcome::Upsert)
            .collect();
        let compared: Vec<Outcome> = diff.chunks.iter().map(|c| c.1).collect();
        if request.force {
            diff.chunks.iter_mut().for_each(|c| c.1 = Outcome::Upsert);
        }
        let any_upsert = diff.chunks.iter().any(|c| c.1 == Outcome::Upsert);
        if let Some(stored) = lost_scope(&scopes, scope, project_root.as_deref())
            && (any_upsert || held_scope)
        {
            let mutated = self
                .store
                .transaction(|w| w.hold(&key, &HoldReason::ScopeLost))?;
            let name = job
                .path
                .file_name()
                .map(|n| n.to_string_lossy())
                .unwrap_or_default();
            return Ok(FileOutcome {
                errors: vec![scope_detail(&name, &stored, scope)],
                scope_held: !scopes.is_empty() && scopes.iter().all(|r| r.0 == key),
                mutated,
                warnings: base.warnings,
                ..FileOutcome::default()
            });
        }

        let target = decision.target.clone();
        let namespace = target
            .clone()
            .unwrap_or_else(|| super::namespace::UNTAGGED.to_string());
        let now = dates::now_micros();
        let mut made: Vec<u64> = drafts.iter().map(|draft| draft.made.0).collect();
        made.sort_unstable();
        let mut writes = Vec::with_capacity(drafts.len());
        for (draft, (id, _)) in drafts.iter().zip(&diff.chunks) {
            let id = match id {
                Some(id) => id.clone(),
                None => new_id()?,
            };
            let root = project_root.as_deref();
            let place = made.partition_point(|other| *other < draft.made.0) as i64;
            let made_at = now + place;
            writes.push(chunk_row(draft, id, &key, &namespace, scope, root, made_at));
        }

        // Entity ids follow this order: the changed chunks, and then those `force` adds.
        let mut upserts: Vec<usize> = (0..writes.len())
            .filter(|&i| diff.chunks[i].1 == Outcome::Upsert)
            .collect();
        upserts.sort_by_key(|&i| compared[i]);
        let mut rows: Vec<ChunkWrite> = upserts
            .iter()
            .map(|&i| ChunkWrite {
                chunk: writes[i].clone(),
                embedding: Vec::new(),
            })
            .collect();
        if let (Some(embedder), false) = (self.embedder, rows.is_empty()) {
            let texts: Vec<String> = upserts
                .iter()
                .map(|&i| drafts[i].retrieval_content())
                .collect();
            let vectors = embedder.embed_documents(&texts).and_then(|vectors| {
                anyhow::ensure!(
                    vectors.len() == texts.len(),
                    "Embedder returned {} vectors for {} chunks in {}; refusing to index a \
                     truncated result.",
                    vectors.len(),
                    texts.len(),
                    job.path.display()
                );
                Ok(vectors)
            });
            match vectors {
                Ok(vectors) => {
                    for (row, vector) in rows.iter_mut().zip(vectors) {
                        row.embedding = vector;
                    }
                }
                // Nothing was written, so the next run tries the file again.
                Err(e) => {
                    return Ok(FileOutcome {
                        total: drafts.len(),
                        skipped: drafts.len(),
                        errors: vec![format!("Embedding failed: {e}")],
                        unchanged_ids,
                        exempted: false,
                        current: false,
                        ..base
                    });
                }
            }
        }
        let entity_rows = self.entity_rows(&rows)?;
        if job.run.cancelled() {
            return Err(failed("CancelledError", "cancelled"));
        }

        let same: Vec<&Chunk> = (0..writes.len())
            .filter(|&i| diff.chunks[i].1 != Outcome::Upsert)
            .map(|i| &writes[i])
            .collect();
        let tagged: Vec<&Chunk> = (0..writes.len())
            .filter(|&i| diff.chunks[i].1 == Outcome::MetadataOnly)
            .map(|i| &writes[i])
            .collect();
        let deleted: Vec<&str> = diff.deleted.iter().map(String::as_str).collect();
        let order: Vec<&str> = writes.iter().map(|w| w.id.as_str()).collect();
        let (stored, moved) = self.store.transaction(|w| -> Pass<_> {
            self.require_same_source(job.path, &key)?;
            let covered = summary_sources(w, decided, &state, &key, &deleted)?;
            if !deleted.is_empty() {
                if w.any_linked(&deleted)? {
                    return Err(failed(
                        "ValueError",
                        "Reindex would remove linked chunk identities; explicit link migration \
                         is required",
                    ));
                }
                w.delete_chunks(&deleted)?;
            }
            let mut moved = w.update_line_ranges(&same)?;
            moved += w.update_metadata(&tagged)?;
            let stored = w.upsert_chunks(&rows)?;
            if self.options.extract_entities {
                let rows: Vec<_> = entity_rows
                    .iter()
                    .filter(|r| stored.contains(r.0))
                    .cloned()
                    .collect();
                w.replace_entities(&rows)?;
            } else if !stored.is_empty() {
                w.mark_entities_stale()?;
            }
            if !covered.is_empty() {
                let kept = |id: &&str| same.iter().any(|c| c.id == **id) || stored.contains(*id);
                if let Some(target) = order.iter().copied().find(kept) {
                    let sources: Vec<String> =
                        covered.into_iter().filter(|s| s != target).collect();
                    w.carry_consolidation(&sources, target)?;
                }
            }
            self.require_same_source(job.path, &key)?;
            if let Some(policy) = &policy {
                // A writer that does not take these locks may have replaced the file meanwhile.
                if !still_holds(job.path, content) {
                    return Err(retry(
                        RETRYABLE,
                        "Source changed while indexing; retry latest generation",
                    ));
                }
                if stored.len() == rows.len() {
                    w.record_receipt(&key, &source_hash, policy)?;
                }
            }
            Ok((stored, moved))
        })?;

        let placed = |i: usize| Placed {
            id: &writes[i].id,
            start_line: drafts[i].start_line,
            end_line: drafts[i].end_line,
            overlaps: drafts[i].overlap_before != 0 || drafts[i].overlap_after != 0,
            committed: diff.chunks[i].1 != Outcome::Upsert || stored.contains(&writes[i].id),
        };
        let appended = match job.written.and_then(|w| w.append_region.as_ref()) {
            Some(region) if is_markdown(&decided_name.suffix) => {
                let placed: Vec<Placed> = (0..writes.len()).map(placed).collect();
                written::attribute(content, region, &placed)
            }
            _ => Default::default(),
        };
        let new_chunk_ids: Vec<String> = (0..writes.len())
            .filter(|&i| fresh[i] && stored.contains(&writes[i].id))
            .map(|i| writes[i].id.clone())
            .collect();
        let contexts = (0..writes.len())
            .filter(|&i| {
                let id = &writes[i].id;
                (fresh[i] && stored.contains(id)) || appended.0.contains(id)
            })
            .map(|i| {
                let (hash, meta) = (&writes[i].content_hash, &writes[i].metadata);
                (
                    writes[i].id.clone(),
                    chunk_context(hash, &meta.heading_hierarchy),
                )
            })
            .collect();
        Ok(FileOutcome {
            total: writes.len(),
            indexed: stored.len(),
            skipped: same.len(),
            deleted: deleted.len(),
            mutated: !deleted.is_empty() || !stored.is_empty() || moved > 0,
            new_chunk_ids,
            unchanged_ids: if self.embedder.is_some() {
                unchanged_ids
            } else {
                Vec::new()
            },
            namespace_written: !stored.is_empty(),
            appended,
            contexts,
            applied_namespace: (!stored.is_empty()).then_some(target),
            ..base
        })
    }

    fn entity_rows<'r>(&self, rows: &'r [ChunkWrite]) -> Pass<Vec<(&'r str, Vec<EntityRow>)>> {
        if !self.options.extract_entities {
            return Ok(Vec::new());
        }
        rows.iter()
            .map(|r| {
                let found = entities::extract(&r.chunk.content).map_err(FileError::Unsupported)?;
                let found = found.into_iter().map(crate::backfill::row).collect();
                Ok((r.chunk.id.as_str(), found))
            })
            .collect()
    }

    /// `_require_same_source`: the path still names the source that was read.
    fn require_same_source(&self, path: &Path, key: &str) -> Pass<()> {
        if norm_path(path)? == key {
            return Ok(());
        }
        Err(retry(
            RELINKED,
            "Source path now names another file than the one read; retry",
        ))
    }

    /// Everything besides the file's text that decides its stored rows. Python writes its own
    /// policy, so a receipt never carries over between the two programs.
    fn receipt_policy(
        &self,
        decision: &NsDecision,
        scope: &str,
        project_root: Option<&str>,
    ) -> String {
        let identity = self.embedder.map(|e| e.identity().clone());
        let tokenizer = self.budget.as_ref().map(|b| b.fingerprint.as_str());
        let facts = format!(
            "native {} {} {:?} {:?} {:?} {:?} {scope} {project_root:?} {identity:?} {tokenizer:?}",
            env!("CARGO_PKG_VERSION"),
            env!("MM_INDEX_SOURCE"),
            self.options,
            self.resolver.wants_roots(),
            decision.target,
            self.store.dense_enabled(),
        );
        format!("{NATIVE_POLICY}{}", sha256_hex(facts.as_bytes()))
    }

    /// Why this file needs the Python program, if it does. Nothing is written, and the chunks are
    /// kept for the pass that follows.
    pub(super) fn file_needs_python(
        &self,
        path: &Path,
        roots: &Roots,
        walk_root: Option<&Path>,
    ) -> Option<String> {
        let excluded = |decided: &Path| roots.excludes(path, decided, walk_root);
        match self.try_chunks(path, excluded) {
            Err(FileError::Unsupported(reason)) => Some(reason),
            // The pass meets any other failure again and reports it.
            _ => None,
        }
    }

    /// Whether the content of a file, excluded or not, is of a kind that only Python indexes.
    pub(super) fn content_needs_python(&self, path: &Path) -> bool {
        match self.unknown_content(path, |_| Ok(false)) {
            Ok(Some((_, content, _))) => {
                let file = FileName::of(&path.to_string_lossy());
                refusal(&file, &content, &self.options.chunks, self.budget.as_ref()).is_some()
            }
            Ok(None) => false,
            Err(e) => matches!(e, FileError::Unsupported(_)),
        }
    }

    /// The resolution, text and content hash of a file this program has to chunk and never has.
    fn unknown_content(
        &self,
        path: &Path,
        excluded: impl FnOnce(&Path) -> Result<bool, CoreError>,
    ) -> Pass<Option<(PathBuf, String, String)>> {
        let Ok(Read_::Bytes(data)) = read_source(path, None) else {
            return Ok(None);
        };
        let decided = resolve_path(path)?;
        let name = FileName::of(unicode(&decided)?);
        if excluded(&decided)? || !is_registered(&name.suffix, &self.options.chunks) {
            return Ok(None);
        }
        let content = indexer_text(&data);
        if char_prefix(&content, 8192).contains('\0') {
            return Ok(None);
        }
        let hash = sha256_hex(content.as_bytes());
        let receipt = self.store.with_writer(|w| w.receipt(&key_of(&decided)))?;
        if receipt.is_some_and(|(of, policy)| of == hash && policy.starts_with(NATIVE_POLICY)) {
            return Ok(None);
        }
        exemption::declares(&name.suffix_lower(), &content)
            .map_err(|e| FileError::from(ChunkError::from(e)))?;
        Ok(Some((decided, content, hash)))
    }

    fn try_chunks(
        &self,
        path: &Path,
        excluded: impl FnOnce(&Path) -> Result<bool, CoreError>,
    ) -> Pass<()> {
        let Some((decided, content, hash)) = self.unknown_content(path, excluded)? else {
            return Ok(());
        };
        let drafts = self.chunks(path, &decided, &content)?;
        if self.options.extract_entities {
            for draft in &drafts {
                entities::extract(&draft.content).map_err(FileError::Unsupported)?;
            }
        }
        self.chunked
            .borrow_mut()
            .insert(path.to_owned(), (hash, drafts));
        Ok(())
    }

    fn chunks(&self, path: &Path, decided: &Path, content: &str) -> Pass<Vec<Draft>> {
        let kept = self.chunked.borrow_mut().remove(path);
        if let Some((hash, drafts)) = kept
            && hash == sha256_hex(content.as_bytes())
        {
            return Ok(drafts);
        }
        let file = FileName::of(&path.to_string_lossy());
        let read_only = protected_by(self.env, decided, &self.options.read_only_memory_dirs)?
            || protected_by(self.env, path, &self.options.read_only_memory_dirs)?;
        let options = &self.options.chunks;
        Ok(chunk_content(
            &file,
            content,
            options,
            self.budget.as_ref(),
            read_only,
        )?)
    }
}

/// How the policy of a receipt this program wrote starts: its content was chunked here before.
const NATIVE_POLICY: &str = "native:";

/// `_read_text_view`.
fn read_view(text: &str) -> String {
    text.replace("\r\n", "\n").replace('\r', "\n")
}

/// `_source_still_holds`.
fn still_holds(path: &Path, content: &str) -> bool {
    matches!(read_source(path, None), Ok(Read_::Bytes(data)) if indexer_text(&data) == content)
}

/// `_summary_coverage_to_carry`: the originals an edited agent summary keeps covering.
fn summary_sources(
    w: &Writer,
    decided: &Path,
    state: &mm_store::write::IndexState,
    key: &str,
    deleted: &[&str],
) -> Pass<Vec<String>> {
    let name = decided
        .file_name()
        .map(|n| n.to_string_lossy())
        .unwrap_or_default();
    let [only] = state.as_slice() else {
        return Ok(Vec::new());
    };
    if !is_consolidation_summary(&name) || !deleted.contains(&only.id.as_str()) {
        return Ok(Vec::new());
    }
    let now = w.index_state(key)?;
    if now.len() != 1 || now[0].id != only.id {
        return Ok(Vec::new());
    }
    let mut sources = w.consolidation_sources(&only.id)?;
    sources.retain(|s| !deleted.contains(&s.as_str()));
    Ok(sources)
}

fn chunk_row(
    d: &Draft,
    id: String,
    key: &str,
    namespace: &str,
    scope: &str,
    project_root: Option<&str>,
    made_at: i64,
) -> Chunk {
    Chunk {
        id,
        content: d.content.clone(),
        content_hash: d.content_hash.clone(),
        metadata: ChunkMetadata {
            source_file: key.to_string(),
            heading_hierarchy: d.heading_hierarchy.clone().into(),
            chunk_type: d.chunk_type.to_string(),
            start_line: d.start_line,
            end_line: d.end_line,
            language: d.language.clone(),
            tags: d.tags.clone().into(),
            namespace: namespace.to_string(),
            overlap_before: d.overlap_before,
            overlap_after: d.overlap_after,
            parent_context: d.parent_context.clone(),
            file_context: d.file_context.clone(),
            valid_from_unix: d.valid_from_unix,
            valid_to_unix: d.valid_to_unix,
            scope: scope.to_string(),
            project_root: project_root.map(str::to_string),
            origin: None,
            source_span_hash: d.source_span_hash.clone(),
            retrieval_context: d.retrieval_context.clone(),
            redaction_count: 0,
            source_read_only: d.source_read_only,
        },
        // Dated by the entry's `> created:` line where it has one.
        created_at: utc_stamp(d.entry_created_at.unwrap_or(made_at)),
        updated_at: utc_stamp(made_at),
        warnings: Vec::new(),
    }
}

fn mixed_refusal(stored: &[String]) -> String {
    format!(
        "chunks span several namespaces ({}) and a forced re-index would put every current chunk \
         in one namespace, so this file was skipped. To do that on purpose, run `mm index --force \
         --namespace <name> <file>`, or `mm index --reassign-namespaces <file>` to use the \
         namespace the current rules give. With embeddings enabled, a successful run of either \
         command also re-embeds the file. A forced re-index that keeps the namespaces apart needs \
         a separate file for each. A plain `mm index <file>` does not restore missing vectors for \
         chunks it reports as unchanged.",
        stored.join(", ")
    )
}

//! The locked part of an add: judge the file, claim the key, append, index, record.

use super::entry::{Entry, day_file_name};
use super::file::{self, AppendError, Judged, LockFailure, ReadError, Restored};
use super::tier::Tiers;
use super::{Added, Adder, Failed, Halt};
use crate::chunking::bounded::TokenBudget;
use crate::chunking::markdown::{resolve_wikilinks, unclosed_fence_opener};
use crate::chunking::{ChunkError, ChunkOptions, chunk_content, is_registered};
use crate::cli::args::is_agent_id;
use crate::engine::namespace::{Request, day_file_declaration, stored_spelling};
use crate::engine::roots::unicode;
use crate::engine::{Attribution, EngineOptions, RunOptions, RunStats, Written};
use crate::entities;
use crate::privacy::{self, Decision, enforce_write_guard, exemption};
use crate::text::{FileName, char_prefix, indexer_text};
use mm_core::paths::{expanduser_in, fold_path_form, norm_path, resolve};
use mm_core::py;
use mm_store::Claim;
use mm_store::write::{HoldReason, WriteError};
use std::path::{Path, PathBuf};
use std::sync::atomic::Ordering;

/// `NS_RETARGET_ATTEMPTS`.
const ATTEMPTS: usize = 3;

/// Whose words a refusal uses.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Surface {
    Mcp,
    /// `mem_batch_add`: several entries in one append.
    Batch,
    Cli,
}

impl Surface {
    /// The tool that owns this write's keys in the ledger.
    pub fn ledger(self) -> &'static str {
        match self {
            Self::Batch => "mem_batch_add",
            Self::Mcp | Self::Cli => "mem_add",
        }
    }

    pub fn op(self) -> &'static str {
        match self {
            Self::Mcp => "mem_add",
            Self::Batch => "mem_batch_add",
            Self::Cli => "mm add",
        }
    }

    fn allow_mix(self) -> &'static str {
        match self {
            Self::Mcp | Self::Batch => "allow_namespace_mix=true",
            Self::Cli => "--allow-namespace-mix",
        }
    }
}

pub enum Target {
    /// The caller named the file.
    Chosen(PathBuf),
    /// The day file of the namespace the write turns out to have.
    DayFile { base: PathBuf, date: String },
}

/// A write that passed the gates on its arguments.
pub struct Job<'a> {
    pub surface: Surface,
    /// Empty for a batch of which every entry is empty: it is indexed, and nothing appended.
    pub entries: &'a [Entry<'a>],
    /// How many entries a batch was given.
    pub given: usize,
    pub scope: &'a str,
    pub target: Target,
    pub namespace: Option<&'a str>,
    pub allow_mix: bool,
    /// `force_unsafe` let a flagged entry through.
    pub bypassed: bool,
    pub key: Option<&'a str>,
}

pub struct Done {
    pub added: Added,
    /// What the write asked the indexer for, `None` for its own rules.
    pub namespace: Option<String>,
}

/// The gates on the entry's text: an open fence, then secrets. Answers whether a forced write
/// needs its valve.
pub fn guard(
    surface: Surface,
    entry: Entry,
    force_unsafe: bool,
    scope: &str,
    context: &[(&str, &str)],
    log: &mut Vec<String>,
) -> Result<bool, Halt> {
    if let Some(refusal) = entry.open_fence() {
        return Err(Halt::refuse(refusal));
    }
    let name = match surface {
        Surface::Mcp | Surface::Batch => surface.op(),
        Surface::Cli => "cli_mm_add",
    };
    let text = entry.guard_text();
    let verdict = enforce_write_guard(&text, name, force_unsafe, scope, false, context);
    log.extend(verdict.audit);
    let hits = verdict.hits.len();
    let refusal = match (verdict.decision, surface) {
        (Decision::Pass | Decision::Exempted, _) => return Ok(false),
        (Decision::Bypassed, _) => return Ok(true),
        (Decision::Blocked, Surface::Mcp | Surface::Batch) => format!(
            "content matches {hits} privacy pattern(s); write rejected. Retry with \
             force_unsafe=True to bypass (audit-logged)."
        ),
        (Decision::BlockedProjectShared, Surface::Mcp | Surface::Batch) => format!(
            "content matches {hits} privacy pattern(s) and force_unsafe=True is not permitted on \
             scope='project_shared' (git history is forever). Retry with scope='project_local' \
             or scope='user' to bypass; manually edit the canonical file if a project_shared \
             write is required."
        ),
        (Decision::Blocked, Surface::Cli) => format!(
            "Content matches {hits} privacy pattern(s); write rejected. Retry with \
             --force-unsafe to bypass (audit-logged)."
        ),
        (Decision::BlockedProjectShared, Surface::Cli) => format!(
            "Content matches {hits} privacy pattern(s) and --force-unsafe is not permitted on \
             --scope project_shared (git history is forever). Retry with --scope project_local \
             or --scope user to bypass; manually edit the canonical file if a project_shared \
             write is required."
        ),
    };
    Err(Halt::refuse(refusal))
}

/// `shlex.quote`, with the bytes of unprintable characters spelled out (`_hint_quote`).
pub(super) fn shell_quote(text: &str) -> String {
    let safe = |c: char| c.is_ascii_alphanumeric() || "_@%+=:,./-".contains(c);
    if !text.is_empty() && text.chars().all(safe) {
        return text.to_owned();
    }
    if text.chars().all(py::is_printable) {
        return format!("'{}'", text.replace('\'', "'\"'\"'"));
    }
    let mut out = String::from("$'");
    for c in text.chars() {
        match c {
            '\\' => out.push_str("\\\\"),
            '\'' => out.push_str("\\'"),
            c if py::is_printable(c) => out.push(c),
            c => {
                for byte in c.encode_utf8(&mut [0; 4]).bytes() {
                    out.push_str(&format!("\\x{byte:02x}"));
                }
            }
        }
    }
    out.push('\'');
    out
}

/// `PrivacyRejection` as `mutation_detail` words it, without the `Error: ` prefix.
pub(super) struct Rejected<'a> {
    pub path: &'a Path,
    pub hits: usize,
    pub shared: bool,
    /// Whether the chunks the file already had are hidden.
    pub held: bool,
}

/// `MutationOutcome`: what became of the refused write.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) enum Fate {
    NotWritten,
    Appended,
    /// A rewrite, and what putting the old content back did.
    Undone(Restored),
}

impl Rejected<'_> {
    pub fn text(&self, surface: Surface, op: &str, fate: Fate) -> String {
        let name = file_name(self.path);
        let subject = match fate {
            Fate::NotWritten => format!("{name} holds content"),
            Fate::Appended => format!("the result holds content in {name}"),
            Fate::Undone(_) => format!("the result would hold content in {name}"),
        };
        let result = match fate {
            Fate::NotWritten => "nothing was written",
            Fate::Appended => "the entry was appended to the file but NOT indexed",
            Fate::Undone(Restored::Yes) => "the change was rolled back",
            Fate::Undone(Restored::Unverified) => {
                "the pre-image was restored, but file identity was unavailable so which file was \
                 restored could not be verified"
            }
            Fate::Undone(Restored::Failed) => {
                "the rollback failed, so the file may still hold the change"
            }
            Fate::Undone(Restored::Removed | Restored::Replaced) => {
                "another process removed or replaced the file while the change ran, so nothing \
                 was written back over it"
            }
        };
        let held = if self.held {
            "Its indexed chunks are held until the file indexes cleanly."
        } else {
            "Also: could not hide the indexed chunks of this blocked file; retry."
        };
        let path = self.path.to_string_lossy();
        let quoted = shell_quote(&path);
        let (reindex, force) = match surface {
            Surface::Mcp | Surface::Batch => {
                let mut arg = String::new();
                py::push_json_str(&mut arg, &path, true);
                (
                    format!("call `mem_index(path={arg})`"),
                    format!("authorize it from the CLI with `mm index --force-unsafe {quoted}`"),
                )
            }
            Surface::Cli => (
                format!("run `mm index {quoted}`"),
                format!("authorize it with `mm index --force-unsafe {quoted}`"),
            ),
        };
        let remedy = if self.shared {
            format!("Remove that content, then {reindex}.")
        } else {
            format!("Remove that content and {reindex}, or {force}.")
        };
        format!(
            "{op} refused: {subject} matching {} privacy pattern(s) that the current policy does \
             not allow to be indexed; {result}. {held} {remedy}",
            self.hits
        )
    }
}

pub(super) fn file_name(path: &Path) -> String {
    path.file_name()
        .unwrap_or_default()
        .to_string_lossy()
        .into_owned()
}

const READ_ONLY: &str = "read_only_target: this destination is under a read-only index root \
    (indexing.read_only_memory_dirs), so memtomem will not write it. Nothing was written. Write \
    to a different memory directory, or remove the root from read_only_memory_dirs.";
const EXCLUDED: &str = "source_excluded: indexing skips this file (an exclude pattern, a built-in \
    rule, or a nested git worktree), so new content written to it would not be indexed. Nothing \
    was written. Remove the matching pattern, register a nested worktree as its own memory \
    directory, or write to a different file.";
const EXCLUDED_SINCE: &str = "The new entry is on disk, but indexing started skipping this file \
    (an exclude pattern, a built-in rule, or a nested git worktree) while it was written, so the \
    entry was not indexed. If an exclude pattern or a nested worktree matched, remove the pattern \
    or register the worktree as its own memory directory, then re-index the file; a file a \
    built-in rule skips stays unindexed.";
const RELINKED_SINCE: &str = "was written, but the file was replaced at its path (by a \
    symbolic link or another file) before it was re-indexed, so what the path holds now was not \
    indexed in its place and the file's chunks are held (hidden from search). Put a regular file \
    back at the path and re-index it to lift the hold.";
const NOT_REGULAR: &str = "source_not_regular: the source's path holds something other than a \
    regular file (a named pipe or a device), so it was neither read nor written. Put a regular \
    file at that path (the original, if there was one), then retry.";
const EXHAUSTED: &str = "the active session's namespace kept changing while acquiring the write \
    lock; nothing was written. Retry, or pass an explicit namespace to pin the target.";

/// `preexisting_open_fence_notice`.
fn open_fence_notice(judged: &Judged) -> Option<String> {
    let shown = judged.source_path.to_string_lossy();
    if !matches!(FileName::of(&shown).suffix.as_str(), ".md" | ".markdown") {
        return None;
    }
    let view = indexer_text(&judged.data);
    let (run, line) = unclosed_fence_opener(&resolve_wikilinks(&view))?;
    let kind = if run.starts_with('`') {
        "backtick"
    } else {
        "tilde"
    };
    Some(format!(
        "{}: before this write, the Markdown index read the file as ending inside a {}-{kind} \
         code fence opened at line {line}, so what this write added may be read as code inside \
         that fence. The entry was written; check line {line} of the file.",
        py::scrub_text(&shown),
        run.chars().count()
    ))
}

/// `MutationPreflight`.
pub(super) struct Standing<'t> {
    /// The path leads elsewhere now, so a write would reach a file nobody judged.
    pub relinked: bool,
    /// The stored key of the file that was read.
    pub key: String,
    pub rejected: Option<Rejected<'t>>,
    /// Nothing in the file is flagged, so a forced write covers only its own text.
    pub clean: bool,
}

pub(super) fn relinked_since(name: &str) -> String {
    format!(
        "{name} now resolves to a different location than when it was read; nothing was written. \
         Try again."
    )
}

pub(super) fn valve_refusal(name: &str) -> String {
    format!(
        "force_unsafe covers only a file that holds nothing flagged or masked, and {name} does; \
         nothing was written. Write the forced content to a file of its own."
    )
}

enum Attempt {
    Done(Box<Done>),
    /// The namespace changed while the lock was awaited: the entry belongs in this file.
    Moved(PathBuf),
}

impl Adder<'_> {
    /// `resolve_session_write_namespace` for the CLI. A server without a session has none.
    fn write_namespace(&self, job: &Job) -> Result<Option<String>, Halt> {
        if let Some(pinned) = job.namespace {
            return Ok(Some(pinned.to_owned()));
        }
        if job.surface != Surface::Cli {
            return Ok(None);
        }
        let state = expanduser_in(self.env, Path::new("~/.memtomem/.current_session"))?;
        let Ok(text) = std::fs::read_to_string(state) else {
            return Ok(None);
        };
        let session = py::strip(&text);
        if session.is_empty() {
            return Ok(None);
        }
        let agent = self.store.open_session_agent(session)?;
        Ok(agent
            .filter(|agent| agent != "default" && is_agent_id(agent))
            .map(|agent| format!("agent-runtime:{agent}")))
    }

    fn day_file(
        &self,
        tiers: &Tiers,
        scope: &str,
        base: &Path,
        date: &str,
        namespace: Option<&str>,
    ) -> Result<PathBuf, Halt> {
        let default = &self.config.namespace.default_namespace;
        tiers.scope_target(base, &day_file_name(namespace, default, date), scope)
    }

    /// Where the entry will go, unless the session changes while the lock is awaited.
    pub(super) fn first_target(&self, job: &Job, tiers: &Tiers) -> Result<PathBuf, Halt> {
        match &job.target {
            Target::Chosen(path) => Ok(path.clone()),
            Target::DayFile { base, date } => {
                let namespace = self.write_namespace(job)?;
                self.day_file(tiers, job.scope, base, date, namespace.as_deref())
            }
        }
    }

    pub(super) fn write(
        &self,
        job: &Job,
        tiers: &Tiers,
        log: &mut Vec<String>,
    ) -> Result<Done, Halt> {
        let mut target = self.first_target(job, tiers)?;
        for _ in 0..ATTEMPTS {
            if self.read_only(&target)? {
                return Err(Halt::refuse(READ_ONLY));
            }
            let attempt = file::lock(&target, |held| {
                self.settled(
                    job.surface,
                    job.key,
                    self.locked(job, tiers, &target, held, log),
                )
            });
            match attempt {
                Ok(attempt) => match attempt? {
                    Attempt::Done(done) => return Ok(*done),
                    Attempt::Moved(to) => target = to,
                },
                Err(LockFailure::Refused(why)) => return Err(Halt::refuse(why)),
                Err(LockFailure::Other(why)) => return Err(Halt::NeedsPython(why)),
                Err(LockFailure::Timeout) => {
                    let target = target.display();
                    return Err(Halt::end(match job.surface {
                        Surface::Mcp | Surface::Batch => format!(
                            "{target} is locked by another process (migration in flight?); retry."
                        ),
                        Surface::Cli => format!(
                            "{target} is locked by another process (another server or migrate in \
                             flight); retry."
                        ),
                    }));
                }
            }
        }
        Err(Halt::refuse(EXHAUSTED))
    }

    /// `_refusal_unless_key_held`: a refusal must not hide that the key is in use elsewhere.
    pub(super) fn settled<T>(
        &self,
        surface: Surface,
        key: Option<&str>,
        ended: Result<T, Halt>,
    ) -> Result<T, Halt> {
        let Err(Halt::Refuse { text, effect }) = ended else {
            return ended;
        };
        let refusal = format!("Error: {text}");
        let claim = match key.map(|key| self.store.ledger_peek(surface.ledger(), key)) {
            None => None,
            Some(Ok(claim)) => claim,
            Some(Err(e)) => return Err(e.into()),
        };
        let also = if effect {
            format!("\n\nAlso: {refusal}")
        } else {
            String::new()
        };
        Err(match claim {
            Some(Claim::Completed(stored)) => Halt::Replayed(stored + &also),
            Some(Claim::Pending) => Halt::Refused(in_progress(key.unwrap_or_default()) + &also),
            Some(Claim::Won) | None => Halt::Refused(refusal),
        })
    }

    pub(super) fn read_only(&self, target: &Path) -> Result<bool, Halt> {
        self.engine
            .is_read_only_source(target)
            .map_err(|e| Halt::NeedsPython(e.to_string()))
    }

    fn locked(
        &self,
        job: &Job,
        tiers: &Tiers,
        target: &Path,
        _held: &file::Locked,
        log: &mut Vec<String>,
    ) -> Result<Attempt, Halt> {
        let namespace = self.write_namespace(job)?;
        let ns = namespace.as_deref();
        if let Target::DayFile { base, date } = &job.target {
            let wanted = self.day_file(tiers, job.scope, base, date, ns)?;
            if wanted != target {
                return Ok(Attempt::Moved(wanted));
            }
        }
        let excluded = self.engine.is_excluded(target);
        if excluded.map_err(|e| Halt::NeedsPython(e.to_string()))? {
            return Err(Halt::refuse(EXCLUDED));
        }
        if self.read_only(target)? {
            return Err(Halt::refuse(READ_ONLY));
        }
        if !job.allow_mix {
            self.refuse_mix(target, ns, job.surface)?;
        }
        fault("locked");
        let judged = self.preflight(job, tiers, target, log)?;
        let existing = judged.data.len() as u64;
        // The CLI meets the size at the append, in the same words.
        if !job.entries.is_empty()
            && let Some(refusal) = file::size_refusal(existing, 0)
        {
            return Err(Halt::refuse(refusal));
        }

        let mut block = String::new();
        for entry in job.entries {
            let unique = (self.sources.unique)().map_err(Halt::NeedsPython)?;
            block += &entry.block((self.sources.now_us)(), &unique);
        }
        let mut after = judged.data.clone();
        after.extend(file::on_disk(&block));
        let expected = indexer_text(&after);
        self.check_indexable(target, &expected)?;
        if self.cancel.is_some_and(|c| c.load(Ordering::Relaxed)) {
            return Err(Halt::Fail(Failed::Cancelled));
        }

        if let Some(key) = job.key {
            match self.store.ledger_claim(job.surface.ledger(), key)? {
                Claim::Won => {}
                Claim::Completed(stored) => return Err(Halt::Replayed(stored)),
                Claim::Pending => return Err(Halt::Refused(in_progress(key))),
            }
        }
        fault("claimed");
        let identity = if job.entries.is_empty() {
            judged.identity
        } else {
            match file::append(target, &block, &judged) {
                Ok(identity) => identity,
                Err(e) => return Err(self.not_appended(job, target, &judged, e, log)),
            }
        };
        if let Some(appended) = self.appended {
            appended.store(true, Ordering::SeqCst);
        }
        fault("appended");

        let start = indexer_text(&judged.data).chars().count();
        let written = Written {
            source_path: judged.source_path.clone(),
            identity,
            append_region: Some((expected.clone(), start)),
            valve_text: job.bypassed.then_some(expected),
        };
        let run = RunOptions {
            request: Request {
                explicit: namespace.clone(),
                ..Request::default()
            },
            force_unsafe: job.bypassed,
            ..RunOptions::default()
        };
        let raised = |class: &str, message: String| {
            Halt::Fail(Failed::Raised {
                class: class.to_owned(),
                message,
            })
        };
        let stats = self
            .engine
            .index_written(&written, &run)
            .map_err(|e| raised("IndexingError", unindexed(job, target, &e.to_string())))?;
        log.extend(stats.warnings.iter().cloned());
        self.check_indexed(job, target, &stats)?;
        fault("indexed");

        let mut added = Added {
            target: target.to_string_lossy().into_owned(),
            batch: (job.surface == Surface::Batch).then_some((job.given, job.entries.len())),
            namespace: self.shown_namespace(target, ns, &stats),
            indexed_chunks: stats.indexed_chunks,
            indexed: stats.current_files > 0,
            entry_chunk_ids: stats.appended_chunk_ids,
            attribution: stats.appended_attribution,
            notices: Vec::new(),
            similar: Vec::new(),
            new_chunk_ids: stats.new_chunk_ids,
            contexts: stats.write_contexts,
            imprecise: stats.appended_attribution == Attribution::Merged
                || stats.deleted_chunks > 0
                || !stats.errors.is_empty()
                || !job.entries.is_empty()
                    && (stats.excluded_files > 0 || stats.relinked_files > 0),
        };
        let what = match job.surface {
            Surface::Batch => "batch",
            Surface::Mcp | Surface::Cli => "entry",
        };
        let excluded = (stats.excluded_files > 0).then(|| EXCLUDED_SINCE.to_owned());
        let relinked = (stats.relinked_files > 0).then(|| format!("The {what} {RELINKED_SINCE}"));
        added.notices = excluded.into_iter().chain(relinked).collect();
        if job.entries.is_empty() {
            added.notices.clear();
        } else if added.notices.is_empty() {
            added.notices.extend(open_fence_notice(&judged));
        }
        if let Some(key) = job.key
            && let Err(e) =
                self.store
                    .ledger_complete(job.surface.ledger(), key, &added.base_reply())
        {
            // The claim stays, so a retry is told to wait instead of appending again.
            log.push(format!(
                "idempotency ledger complete failed; mem_add key left pending: {e}"
            ));
        }
        fault("completed");
        Ok(Attempt::Done(Box::new(Done { added, namespace })))
    }

    /// `namespace_mix_refusal`: indexing gives every chunk of a file one namespace.
    fn refuse_mix(&self, target: &Path, ns: Option<&str>, surface: Surface) -> Result<(), Halt> {
        let hint = surface.allow_mix();
        let has_content = match std::fs::metadata(target) {
            Ok(found) => found.is_file() && found.len() > 0,
            Err(e)
                if matches!(
                    e.kind(),
                    std::io::ErrorKind::NotFound | std::io::ErrorKind::NotADirectory
                ) =>
            {
                false
            }
            Err(e) => return Err(Halt::NeedsPython(e.to_string())),
        };
        let shown = target.display();
        let resolved = || self.engine.effective_namespace_for(target, ns);
        let name = file_name(target);
        if let (Some(declared), _) = day_file_declaration(&name)
            && ns != Some(declared.as_str())
        {
            let Ok(resolved) = resolved() else {
                return Err(Halt::refuse(format!(
                    "could not determine which namespace a write to {shown} resolves to (the \
                     chunk store did not answer). Retry, or pass {hint} to append anyway."
                )));
            };
            let resolved = stored_spelling(resolved.as_deref());
            if resolved != declared {
                return Err(Halt::refuse(format!(
                    "{name} is named as the day file of namespace '{declared}'; this write \
                     resolves to namespace '{resolved}'. A rebuilt index restores a day file's \
                     namespace from its name, so this entry would move to '{declared}' then.\n\
                     Either write under that namespace, omit the explicit file so the write \
                     lands in its own namespace's day file, or pass {hint} to write anyway."
                )));
            }
        }
        if !has_content {
            return Ok(());
        }
        let Ok(resolved) = resolved() else {
            return Err(Halt::refuse(format!(
                "could not determine which namespace {shown} already holds (the chunk store did \
                 not answer). Appending could silently move its existing entries into another \
                 namespace (issue #2005). Retry, or pass {hint} to append anyway."
            )));
        };
        let resolved = stored_spelling(resolved.as_deref());
        let key = norm_path(target)?;
        let mut others = self.store.with_writer(|w| w.namespaces(&key))?;
        others.retain(|other| other != resolved);
        others.sort();
        others.dedup();
        let Some(first) = others.first() else {
            return Ok(());
        };
        let listed: Vec<String> = others.iter().map(|other| format!("'{other}'")).collect();
        Err(Halt::refuse(format!(
            "{shown} already holds namespace(s) {}; this write resolves to namespace \
             '{resolved}'. Appending would re-chunk the file and can silently move the existing \
             '{first}' content into '{resolved}' (issue #2005).\nEither write under the \
             namespace the file already uses, omit the explicit file so the write lands in that \
             namespace's own day file, or pass {hint} to mix namespaces anyway.",
            listed.join(", ")
        )))
    }

    /// Hides a source's chunks. Answers whether that changed anything, `None` if it failed.
    pub(super) fn hold(
        &self,
        key: &str,
        reason: HoldReason,
        log: &mut Vec<String>,
    ) -> Option<bool> {
        let held = self
            .store
            .transaction(|w| -> Result<bool, WriteError> { w.hold(key, &reason) });
        if let Err(e) = &held {
            log.push(format!("Could not hold the chunks of a source: {e}"));
        }
        held.ok()
    }

    /// `preflight_refusal`: reads the file as it stands and judges it as the index would.
    fn preflight(
        &self,
        job: &Job,
        tiers: &Tiers,
        target: &Path,
        log: &mut Vec<String>,
    ) -> Result<Judged, Halt> {
        let op = job.surface.op();
        let name = file_name(target);
        let refuse = |text: String| Err(Halt::Refuse { text, effect: true });
        let judged = match file::read(target) {
            Ok(judged) => judged,
            Err(ReadError::NotRegular) => return refuse(NOT_REGULAR.into()),
            Err(ReadError::Changed) => {
                return refuse(format!(
                    "{op} refused: {name} changed on its path after it was checked, so it could \
                     not be verified for reading; nothing was written."
                ));
            }
            Err(ReadError::Other(e)) => return Err(Halt::NeedsPython(e.to_string())),
        };
        let seen = self.judge(tiers, target, &judged, log)?;
        if let Some(rejected) = seen.rejected {
            return refuse(rejected.text(job.surface, op, Fate::NotWritten));
        }
        if seen.relinked {
            self.hold(&seen.key, HoldReason::Relinked, log);
            return refuse(format!("{op} refused: {}", relinked_since(&name)));
        }
        if job.bypassed && !seen.clean {
            return refuse(format!("{op} refused: {}", valve_refusal(&name)));
        }
        Ok(judged)
    }

    /// `preflight_mutation` and `refuse_mutation`: whether the file as it stands may be indexed.
    /// A file that may not be is hidden.
    pub(super) fn judge<'t>(
        &self,
        tiers: &Tiers,
        target: &'t Path,
        judged: &Judged,
        log: &mut Vec<String>,
    ) -> Result<Standing<'t>, Halt> {
        let source = unicode(&judged.source_path)?;
        let key = fold_path_form(source).into_owned();
        let relinked = !resolve(target)
            .is_ok_and(|now| now.to_str().is_some_and(|now| fold_path_form(now) == key));
        let mut standing = Standing {
            relinked,
            key,
            rejected: None,
            clean: true,
        };
        let suffix = FileName::of(source);
        if judged.data.is_empty() || !is_registered(&suffix.suffix, &self.engine_options().chunks) {
            return Ok(standing);
        }
        let text = indexer_text(&judged.data);
        let (scope, _) = tiers.classify(&judged.source_path)?;
        let declared = exemption::declares(&suffix.suffix_lower(), &text)
            .map_err(|_| Halt::NeedsPython("frontmatter only Python reads".into()))?;
        let shown = target.to_string_lossy();
        let context = [("path", &*shown)];
        let verdict = enforce_write_guard(&text, "index", false, scope, declared, &context);
        if verdict.decision.refuses() {
            log.extend(verdict.audit);
            standing.rejected = Some(Rejected {
                path: target,
                hits: verdict.hits.len(),
                shared: scope == "project_shared",
                held: self
                    .hold(&standing.key, HoldReason::RedactionBlocked, log)
                    .is_some(),
            });
        }
        standing.clean = privacy::scan(&text).is_empty();
        Ok(standing)
    }

    fn engine_options(&self) -> EngineOptions {
        EngineOptions::from_config(self.config)
    }

    /// Asked before the append: afterwards it is too late to leave the file to Python.
    pub(super) fn check_indexable(&self, target: &Path, text: &str) -> Result<(), Halt> {
        let options = self.engine_options();
        let chunks: &ChunkOptions = &options.chunks;
        let name = FileName::of(unicode(target)?);
        if !is_registered(&name.suffix, chunks) || char_prefix(text, 8192).contains('\0') {
            return Ok(());
        }
        let python = |why: &str| Halt::NeedsPython(format!("{}: {why}", target.display()));
        exemption::declares(&name.suffix_lower(), text)
            .map_err(|_| python("frontmatter only Python reads"))?;
        let budget = match (chunks.hard_max_chunk_tokens, self.tokenizer) {
            (0, _) => None,
            (_, None) => return Err(python("a chunk budget without a tokenizer")),
            (_, Some(path)) => {
                let budget = TokenBudget::load(path, chunks);
                Some(budget.map_err(|e| python(&e.to_string()))?)
            }
        };
        let drafts = match chunk_content(&name, text, chunks, budget.as_ref(), false) {
            Ok(drafts) => drafts,
            Err(ChunkError::Unsupported(why)) => return Err(python(&why)),
            // Python appends the entry and then fails to index it, and so does this program.
            Err(ChunkError::Failed(_)) => return Ok(()),
        };
        if options.extract_entities {
            for draft in &drafts {
                entities::extract(&draft.content).map_err(|why| python(&why))?;
            }
        }
        Ok(())
    }

    /// An append that wrote nothing, or not all of the entry.
    fn not_appended(
        &self,
        job: &Job,
        target: &Path,
        judged: &Judged,
        error: AppendError,
        log: &mut Vec<String>,
    ) -> Halt {
        if let Some(key) = job.key
            && let Err(e) = self.store.ledger_release(job.surface.ledger(), key)
        {
            log.push(format!("idempotency claim release failed for mem_add: {e}"));
        }
        match error {
            AppendError::Changed => {
                let key = fold_path_form(&judged.source_path.to_string_lossy()).into_owned();
                self.hold(&key, HoldReason::Relinked, log);
                Halt::end(format!(
                    "{} refused: {} was replaced after it was read; nothing was written. Try \
                     again.",
                    job.surface.op(),
                    file_name(target)
                ))
            }
            AppendError::Refused(text) => Halt::end(text),
            AppendError::Open(e) => Halt::NeedsPython(e.to_string()),
            AppendError::Write(e) => Halt::Fail(Failed::Raised {
                class: "OSError".into(),
                message: mm_core::error::io_error_text(&e),
            }),
        }
    }

    /// What Python raises from the re-index of a file that already holds the entry.
    fn check_indexed(&self, job: &Job, target: &Path, stats: &RunStats) -> Result<(), Halt> {
        let raise = |class: &str, message: String| {
            Err(Halt::Fail(Failed::Raised {
                class: class.to_owned(),
                message,
            }))
        };
        if let Some((_, why)) = stats.unsupported.first() {
            return raise("IndexingError", unindexed(job, target, why));
        }
        let Some(failure) = &stats.raised else {
            return Ok(());
        };
        let (class, shown) = failure
            .message
            .split_once('(')
            .unwrap_or((failure.message.as_str(), ""));
        if class == "PrivacyRejection" {
            let hits = shown.split_once("(hits=").map_or("", |(_, rest)| rest);
            let hits = hits.split(',').next().unwrap_or_default();
            let rejected = Rejected {
                path: target,
                hits: hits.parse().unwrap_or(1),
                shared: stats.blocked_project_shared > 0,
                held: !failure.retryable,
            };
            return Err(Halt::end(rejected.text(
                job.surface,
                job.surface.op(),
                Fate::Appended,
            )));
        }
        if class == "TimeoutError" {
            return raise(
                "IndexingError",
                format!(
                    "{}: the entry was appended to {}, but the write timed out after that, so it \
                     may not be indexed. Do not repeat this write.",
                    job.surface.op(),
                    target.display()
                ),
            );
        }
        let lead = format!("{}: ", file_name(target));
        let text = stats.errors.first().map_or("", String::as_str);
        raise(class, text.strip_prefix(&lead).unwrap_or(text).to_owned())
    }

    /// `_written_namespace_label`.
    fn shown_namespace(&self, target: &Path, ns: Option<&str>, stats: &RunStats) -> String {
        if let [applied] = stats.applied_namespaces.as_slice() {
            return stored_spelling(applied.as_deref()).to_owned();
        }
        match self.engine.effective_namespace_for(target, ns) {
            Ok(found) => stored_spelling(found.as_deref()).to_owned(),
            Err(_) => "unknown (the chunk store did not answer)".into(),
        }
    }
}

fn in_progress(key: &str) -> String {
    format!(
        "Error: a memory write with idempotency_key '{key}' is already in progress; retry shortly."
    )
}

fn unindexed(job: &Job, target: &Path, why: &str) -> String {
    format!(
        "{}: the entry was appended to {}, but it was not indexed ({why}). Do not repeat this \
         write; run `mm index` on the file.",
        job.surface.op(),
        target.display()
    )
}

/// Tests end or pause the process at a named step, to show what a crash or another program's
/// change there leaves behind. Not in a release build.
pub(super) fn fault(step: &str) {
    if !cfg!(debug_assertions) {
        return;
    }
    let named = |name: &str| std::env::var_os(name).is_some_and(|at| at == step);
    if named("_MM_ADD_DIE_AT") {
        std::process::abort();
    }
    #[cfg(unix)]
    if named("_MM_ADD_PAUSE_AT") {
        // SAFETY: stops this process until it is continued; no memory is involved.
        unsafe { libc::raise(libc::SIGSTOP) };
    }
    // There is no such signal: this waits for as long as the file it makes is there.
    #[cfg(windows)]
    if named("_MM_ADD_PAUSE_AT")
        && let Some(at) = std::env::var_os("_MM_ADD_PAUSE_FILE")
    {
        let _ = std::fs::write(&at, "");
        while Path::new(&at).exists() {
            std::thread::sleep(std::time::Duration::from_millis(10));
        }
    }
}

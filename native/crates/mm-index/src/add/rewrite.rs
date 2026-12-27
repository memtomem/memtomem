//! Changing one stored entry in its file (`mem_edit`, `mem_delete`).
//!
//! The file is rewritten in place under its locks, then indexed. A failure after the write puts
//! the old content back, so the file and the index agree again. Everything that can refuse, and
//! everything only Python can index, is found before the first byte is written.

use super::file::{self, Judged, Present, ReadError, Restored, RewriteError};
use super::tier::Tiers;
use super::write::{
    Fate, Rejected, Surface, fault, file_name, relinked_since, shell_quote, valve_refusal,
};
use super::{Adder, Failed, Halt};
use crate::chunking::markdown::{fences_after_edit, resolve_wikilinks};
use crate::engine::roots::{resolves_under, tier_is_relinked, unicode};
use crate::engine::{RunOptions, RunStats, Written};
use crate::privacy::{Decision, enforce_write_guard};
use crate::text::{FileName, indexer_text, is_blank, nfc_forms, sha256_hex};
use mm_core::model::Chunk;
use mm_core::paths::{expanduser_in, fold_path_form, norm_path, py_path, resolve};
use mm_core::py;
use mm_store::write::{HoldReason, WriteError, Writer};
use std::path::{Path, PathBuf};
use std::sync::atomic::Ordering;

/// `_CHUNK_LOCK_MOVE_RETRIES`.
const MOVES: usize = 3;

const READ_ONLY: &str = "source_read_only: this chunk's source cannot be rewritten from here — it \
    is a source fragment or projection, or it lives under a read-only index root. Edit the \
    original source file and reindex it.";
const UNMANAGED: &str = "source_unmanaged: this chunk's source file is not under a directory \
    memtomem manages, so memtomem will not rewrite it. Nothing was written. Either it was indexed \
    from an explicit path or its directory is no longer registered (edit the file itself, or \
    register its directory as a memory directory to edit it here), or its project memory \
    directory is a symbolic link or junction (replace the link with a real directory).";
const EXCLUDED: &str = "source_excluded: indexing now skips this source (an exclude pattern, a \
    built-in rule, or a nested git worktree), so an edit would not reach the index. Nothing was \
    written. Register a nested worktree as its own memory directory or remove the matching \
    pattern to edit it here, or run `mm purge --matching-excluded` to remove its stored chunks.";
const MISSING: &str = "source_missing: the chunk's source file is gone from disk, so there is \
    nothing to rewrite. Nothing was written. Restore the file to change it here; under \
    indexing.retain_missing_dirs its chunks stay searchable as an archive.";
const NOT_REGULAR: &str = "source_not_regular: the source's path holds something other than a \
    regular file (a named pipe or a device), so it was neither read nor written. Put a regular \
    file at that path (the original, if there was one), then retry.";
const STALE: &str = "Chunk source-line provenance is stale; reindex the source and retry.";
const BUSY: &str = "the store's writer is busy; nothing was changed. Retry.";

/// What `mem_edit` puts in a chunk's place. The arguments have been checked.
pub struct Edit<'a> {
    pub content: &'a str,
    /// Of the source text a refused edit was shown.
    pub base_hash: Option<&'a str>,
    pub force_unsafe: bool,
}

enum Change<'a> {
    Edit(&'a Edit<'a>, bool),
    Delete,
}

impl Change<'_> {
    fn name(&self) -> &'static str {
        match self {
            Self::Edit(..) => "edit",
            Self::Delete => "delete",
        }
    }
}

fn refused(text: impl std::fmt::Display) -> Halt {
    Halt::end(text)
}

fn retryable(message: impl Into<String>) -> Halt {
    Halt::Fail(Failed::Raised {
        class: "RetryableError".into(),
        message: message.into(),
    })
}

/// A store that is busy before anything was written.
pub(super) fn unchanged(e: WriteError) -> Halt {
    match e {
        WriteError::Busy(_) => retryable(BUSY),
        e => e.into(),
    }
}

/// `chunk.metadata.scope or "user"`.
fn scope_of(chunk: &Chunk) -> &str {
    match chunk.metadata.scope.as_str() {
        "" => "user",
        scope => scope,
    }
}

impl Adder<'_> {
    /// `mem_edit` past its argument checks. `shown` is the id as it was given.
    pub fn edit(
        &self,
        id: &str,
        shown: &str,
        edit: &Edit,
        confirm_shared: bool,
        log: &mut Vec<String>,
    ) -> Result<String, Failed> {
        ended(self.with_chunk(id, shown, true, |chunk, held| {
            if !held {
                return Err(degraded(shown));
            }
            let meta = &chunk.metadata;
            if meta.redaction_count != 0 {
                return Err(refused(
                    "masked_projection_read_only. Edit the original source and reindex this \
                     masked projection.",
                ));
            }
            let scope = scope_of(chunk);
            if scope == "project_shared" {
                if !confirm_shared {
                    return Err(refused(
                        "editing scope='project_shared' chunks requires \
                         confirm_project_shared=True. The chunk lives in the git-tracked memory \
                         tier; the replacement is what the project commits and everyone who pulls \
                         it reads.",
                    ));
                }
                log.push(consent("mem_edit", "edit", shown));
            }
            let context = [("chunk_id", shown), ("scope", scope)];
            let verdict = enforce_write_guard(
                edit.content,
                "mem_edit",
                edit.force_unsafe,
                scope,
                false,
                &context,
            );
            log.extend(verdict.audit);
            let hits = verdict.hits.len();
            match verdict.decision {
                Decision::Blocked => {
                    return Err(refused(format!(
                        "new_content matches {hits} privacy pattern(s); edit rejected. Retry with \
                         force_unsafe=True to bypass (audit-logged)."
                    )));
                }
                Decision::BlockedProjectShared => {
                    return Err(refused(format!(
                        "new_content matches {hits} privacy pattern(s) and force_unsafe=True is \
                         not permitted on scope='project_shared' chunks (git history is forever). \
                         Move the chunk to a different scope first, or hand-edit the canonical \
                         file with explicit review."
                    )));
                }
                _ => {}
            }
            let bypassed = verdict.decision == Decision::Bypassed;
            let stats = self.change(chunk, &Change::Edit(edit, bypassed), log)?;
            Ok(format!(
                "Memory updated in {}\n- Lines {}-{} replaced\n- Re-indexed: {} chunks{}",
                meta.source_file,
                meta.start_line,
                meta.end_line,
                stats.indexed_chunks,
                notices("edit", &stats, &meta.source_file)
            ))
        }))
    }

    /// `_delete_chunk` as `mem_delete` calls it: a chunk whose file is gone leaves the index
    /// alone.
    pub fn delete_chunk(
        &self,
        id: &str,
        shown: &str,
        confirm_shared: bool,
        log: &mut Vec<String>,
    ) -> Result<String, Failed> {
        ended(self.with_chunk(id, shown, false, |chunk, held| {
            let source = Path::new(&chunk.metadata.source_file);
            if self.gone_for_delete(source, shown, held)? {
                return self.delete_row(chunk, shown, confirm_shared, log);
            }
            if let Some(why) = self.rewrite_refusal(source, shown)? {
                return Err(refused(why));
            }
            let meta = &chunk.metadata;
            if meta.redaction_count != 0 {
                return Err(refused(READ_ONLY));
            }
            consent_to_delete(chunk, shown, confirm_shared, log)?;
            let stats = self.change(chunk, &Change::Delete, log)?;
            Ok(format!(
                "Memory deleted from {}\n- Lines {}-{} removed\n- Re-indexed: {} chunks{}",
                meta.source_file,
                meta.start_line,
                meta.end_line,
                stats.indexed_chunks,
                notices("delete", &stats, &meta.source_file)
            ))
        }))
    }

    fn caller(&self) -> Result<Option<String>, Halt> {
        Ok(match self.project()? {
            Some(root) => Some(unicode(&root)?.to_owned()),
            None => None,
        })
    }

    /// `is_managed_source`: whether the file lies where memtomem keeps memory files.
    fn managed(&self, source: &Path, chunk: &Chunk) -> Result<bool, Halt> {
        let config = &self.config.indexing;
        let mut roots = config.memory_dirs.clone();
        roots.extend(config.read_only_memory_dirs.iter().cloned());
        roots.push("~/.memtomem/uploads".into());
        let mut tiers = config.project_memory_dirs.clone();
        let leaf = match chunk.metadata.scope.as_str() {
            "project_shared" => Some("memories"),
            "project_local" => Some("memories.local"),
            _ => None,
        };
        if let (Some(leaf), Some(root)) = (leaf, chunk.metadata.project_root.as_deref())
            && !root.is_empty()
        {
            let tier = Path::new(root).join(".memtomem").join(leaf);
            tiers.push(tier.to_string_lossy().into_owned());
        }
        for tier in tiers {
            if !tier_is_relinked(self.env, &tier)? {
                roots.push(tier);
            }
        }
        Ok(resolves_under(self.env, source, &roots)?)
    }

    /// `_locked_chunk`: the chunk as it is under the locks of its file. `f` is told whether the
    /// lock that other processes see is held.
    fn with_chunk(
        &self,
        id: &str,
        shown: &str,
        rewrites: bool,
        mut f: impl FnMut(&Chunk, bool) -> Result<String, Halt>,
    ) -> Result<String, Halt> {
        let missing = || refused(format!("chunk {shown} not found."));
        let fetch = || -> Result<Chunk, Halt> {
            let project = self.caller()?;
            let found = self.store.visible_chunk(id, project.as_deref());
            let found = found.map_err(|e| Halt::NeedsPython(e.to_string()))?;
            found.ok_or_else(missing)
        };
        let mut chunk = fetch()?;
        for _ in 0..MOVES {
            let source = PathBuf::from(&chunk.metadata.source_file);
            if self.read_only(&source)? {
                return Err(refused(READ_ONLY));
            }
            if !self.managed(&source, &chunk)? {
                return Err(refused(UNMANAGED));
            }
            let ran = file::lock_present(&source, |held| {
                let fresh = fetch()?;
                if fresh.metadata.source_file != chunk.metadata.source_file {
                    return Ok(Err(fresh));
                }
                if rewrites && let Some(why) = self.rewrite_refusal(&source, shown)? {
                    return Err(refused(why));
                }
                f(&fresh, held).map(Ok)
            });
            match ran {
                Present::Done(Ok(Ok(reply))) => return Ok(reply),
                Present::Done(Ok(Err(moved))) => chunk = moved,
                Present::Done(Err(halt)) => return Err(halt),
                Present::Other(why) => return Err(Halt::NeedsPython(why)),
                Present::Busy => {
                    return Err(refused(format!(
                        "chunk {shown} source file is locked by another process (migration in \
                         flight?); retry."
                    )));
                }
            }
        }
        Err(refused(format!(
            "chunk {shown} source file is being moved concurrently; retry."
        )))
    }

    /// `rewrite_refusal`: why the stored rows of this file must not be replaced by what its
    /// path leads to now.
    fn rewrite_refusal(&self, source: &Path, shown: &str) -> Result<Option<String>, Halt> {
        let key = unicode(source)?;
        let op = format!("chunk {shown} rewrite");
        let name = file_name(source);
        let spellings = nfc_forms(key);
        let spellings: Vec<&str> = spellings.iter().map(String::as_str).collect();
        let (rows, keys) = self
            .store
            .with_writer(|w| -> Result<_, WriteError> {
                Ok((w.scope_rows(&spellings)?, w.source_keys()?))
            })
            .map_err(unchanged)?;
        if key_moved(key)? {
            return Ok(Some(format!(
                "{op} refused: {name} now resolves to another file (it became a symlink after it \
                 was indexed), so rewriting it would change that file instead; nothing was \
                 written."
            )));
        }
        if let Some(twin) = twin_of(key, keys) {
            return Ok(Some(format!(
                "{op} refused: the store holds {name} under two spellings of its path, {key} and \
                 {twin}; removing lines through one would leave the other's rows serving them, \
                 and nothing was written. If the Sources tab of the web UI (mm web) lists either \
                 spelling, delete the stale one's rows there, which removes index rows only and \
                 does not change the file, then retry; if it lists neither, edit the file \
                 directly instead."
            )));
        }
        if rows.is_empty() {
            return Ok(None);
        }
        let tiers = Tiers::new(self.env, &self.config.indexing);
        let decided = resolve(source)?;
        let (scope, root) = tiers.classify(&decided)?;
        let owner = match tiers.owner(&decided)? {
            Ok(owner) => owner,
            Err(unknown) => {
                return Ok(Some(format!(
                    "{op} refused: {} Nothing was written.",
                    unknown.text()
                )));
            }
        };
        let strength = |scope: &str| match scope {
            "project_shared" => 2,
            "project_local" => 1,
            _ => 0,
        };
        if let Some(owner) = owner
            && let Some(row) = rows.iter().find(|row| strength(&row.1) < strength(owner))
        {
            let lead = format!(
                "{op} refused: {name} is stored as {}, which is weaker than its directory's \
                 {owner} tier; nothing was written.",
                row.1
            );
            return Ok(Some(if scope == owner {
                format!(
                    "{lead} Re-index the file (mm index --force {}) so its rows carry {owner}, \
                     then retry.",
                    shell_quote(key)
                )
            } else {
                format!(
                    "{lead} Re-indexing at this spelling cannot change its tier; remove the stale \
                     rows from the Sources tab of the web UI (mm web) and re-index at the \
                     registered spelling, or edit the file directly instead."
                )
            }));
        }
        let fold = |root: &str| fold_path_form(root).into_owned();
        let new_root = root.as_deref().map(fold);
        let lost = rows.iter().find(|(_, stored, stored_root, _)| {
            strength(stored) > 0
                && (stored != scope || stored_root.as_deref().map(fold) != new_root)
        });
        Ok(lost.map(|(_, stored, stored_root, _)| {
            if stored == scope {
                let root = stored_root.as_deref().unwrap_or("None");
                return format!(
                    "{op} refused: {name} holds {stored} memory of one project, but re-indexing \
                     it would store it as another project's; nothing was written. Move the file \
                     back to {root}, then retry."
                );
            }
            let root = stored_root.as_deref().filter(|root| !root.is_empty());
            format!(
                "{op} refused: {name} holds {stored} memory, but its tier is no longer \
                 registered, so re-indexing it would store it as {scope} memory; nothing was \
                 written. Register the tier again (cd {} && mm mem init --scope {stored}), or \
                 move the file out of it on purpose with mm context memory-migrate {} --from \
                 {stored} --to user --apply.",
                shell_quote(root.unwrap_or("<project root>")),
                shell_quote(key)
            )
        }))
    }

    /// `_source_missing_for_delete`.
    fn gone_for_delete(&self, source: &Path, shown: &str, held: bool) -> Result<bool, Halt> {
        if !held {
            return Ok(true);
        }
        match std::fs::metadata(source) {
            Ok(found) if found.is_file() => Ok(false),
            Ok(_) => Err(refused(format!(
                "chunk {shown}'s source is not a regular file; nothing was deleted. Repair or \
                 reindex the source and retry."
            ))),
            Err(e)
                if matches!(
                    e.kind(),
                    std::io::ErrorKind::NotFound | std::io::ErrorKind::NotADirectory
                ) =>
            {
                Ok(true)
            }
            Err(_) => Err(refused(format!(
                "could not access chunk {shown}'s source file; nothing was deleted. Retry once it \
                 is accessible."
            ))),
        }
    }

    /// `_delete_row_of_missing_source`: the gates are asked again on the row the transaction
    /// removes.
    fn delete_row(
        &self,
        chunk: &Chunk,
        shown: &str,
        confirm_shared: bool,
        log: &mut Vec<String>,
    ) -> Result<String, Halt> {
        let source = &chunk.metadata.source_file;
        let path = Path::new(source);
        let project = self.caller()?;
        self.gated(|w| {
            let fresh = w.visible_chunk(&chunk.id, project.as_deref())?;
            let Some(fresh) = fresh else {
                return Err(refused(format!("chunk {shown} not found.")));
            };
            if fresh.metadata.source_file != *source {
                return Err(retryable(format!(
                    "chunk {shown} moved to another source file while it was deleted; nothing was \
                     deleted. Retry."
                )));
            }
            if self.read_only(path)? {
                return Err(refused(READ_ONLY));
            }
            if !self.managed(path, &fresh)? {
                return Err(refused(UNMANAGED));
            }
            consent_to_delete(&fresh, shown, confirm_shared, log)?;
            if w.delete_chunks_for_good(&[&chunk.id])? == 0 {
                return Err(refused(format!("chunk {shown} not found.")));
            }
            Ok(())
        })?;
        self.touch();
        Ok(format!(
            "Memory deleted from the index: chunk {shown}\n- Source file {source} was missing and \
             was left untouched"
        ))
    }

    /// `_gated_delete_transaction`: the checks of a delete see the rows it removes.
    pub(super) fn gated<T>(&self, f: impl FnOnce(&Writer) -> Result<T, Halt>) -> Result<T, Halt> {
        let mut inside = None;
        let ran = self.store.transaction(|w| match f(w) {
            Ok(done) => Ok(done),
            Err(halt) => {
                inside = Some(halt);
                Err(WriteError::Storage(String::new()))
            }
        });
        ran.map_err(|e| inside.unwrap_or_else(|| unchanged(e)))
    }

    /// The session's record no longer describes its chunks (`flag_untracked_write`).
    pub(super) fn touch(&self) {
        if let Some(touched) = self.appended {
            touched.store(true, Ordering::SeqCst);
        }
    }

    /// `_mutate_file_and_reindex`, under the file's locks.
    fn change(
        &self,
        chunk: &Chunk,
        change: &Change,
        log: &mut Vec<String>,
    ) -> Result<RunStats, Halt> {
        let meta = &chunk.metadata;
        let source = Path::new(&meta.source_file);
        let op = format!("mem_{}", change.name());
        let name = file_name(source);
        let excluded = self.engine.is_excluded(source);
        if excluded.map_err(|e| Halt::NeedsPython(e.to_string()))? {
            return Err(refused(EXCLUDED));
        }
        if self.read_only(source)? {
            return Err(refused(READ_ONLY));
        }
        if !self.managed(source, chunk)? {
            return Err(refused(UNMANAGED));
        }
        fault("locked");
        let judged = match read_bound(source) {
            Ok(judged) => judged,
            Err(Unread::Missing) => return Err(refused(MISSING)),
            Err(Unread::Changed) => {
                return Err(refused(format!(
                    "{op} refused: could not verify that the path still names the indexed source \
                     {name} (a link or another file may stand on it now); nothing was written."
                )));
            }
            Err(_) if meta.source_read_only => return Err(refused(READ_ONLY)),
            Err(Unread::Unsupported(why)) => return Err(refused(why)),
            Err(Unread::Failed(why)) => return Err(Halt::NeedsPython(why)),
        };
        if self.store.embedding_mismatch().is_some() {
            return Err(Halt::NeedsPython(
                "the store's embedding settings differ from the configured ones".into(),
            ));
        }
        let tiers = Tiers::new(self.env, &self.config.indexing);
        let seen = self.judge(&tiers, source, &judged, log)?;
        if let Some(rejected) = seen.rejected {
            if rejected.held {
                self.touch();
            }
            return Err(refused(rejected.text(Surface::Mcp, &op, Fate::NotWritten)));
        }
        if seen.relinked {
            if self.hold(&seen.key, HoldReason::Relinked, log) == Some(true) {
                self.touch();
            }
            return Err(refused(format!("{op} refused: {}", relinked_since(&name))));
        }
        let bypassed = matches!(change, Change::Edit(_, true));
        if bypassed && !seen.clean {
            return Err(refused(format!("{op} refused: {}", valve_refusal(&name))));
        }
        if meta.source_read_only {
            let why = other_line_break(&indexer_text(&judged.data));
            return Err(refused(why.unwrap_or_else(|| READ_ONLY.into())));
        }
        if self.cancel.is_some_and(|c| c.load(Ordering::Relaxed)) {
            return Err(Halt::Fail(Failed::Cancelled));
        }

        fault("preflighted");
        let rewritten = file::rewrite(source, judged.identity, |text| {
            let result = splice(source, text, chunk, change).map_err(refused)?;
            self.check_indexable(source, &result)?;
            fault("judged");
            Ok::<_, Halt>(result)
        });
        let rewritten = match rewritten {
            Ok(rewritten) => rewritten,
            Err(RewriteError::Edit(halt)) => return Err(halt),
            Err(RewriteError::Refused(why)) => return Err(refused(why)),
            Err(RewriteError::NotUtf8) => return Err(refused(STALE)),
            Err(RewriteError::Open(e)) => return Err(Halt::NeedsPython(e.to_string())),
            Err(RewriteError::Removed(why)) => {
                let broken = Broken::raised("SourceRemovedError", why);
                return Err(self.undone(change, source, &judged, broken, Restored::Removed));
            }
            Err(RewriteError::Replaced(why)) => {
                let broken = Broken::raised("SourceReplacedError", why);
                return Err(self.undone(change, source, &judged, broken, Restored::Replaced));
            }
            Err(RewriteError::Write(e)) => {
                let broken = Broken::raised("OSError", os_text(&e));
                let outcome = file::restore(source, &judged);
                return Err(self.undone(change, source, &judged, broken, outcome));
            }
        };
        self.touch();
        fault("written");
        // The valve covers the judged file and this change, and nothing written in between.
        let same = rewritten.base == indexer_text(&judged.data);
        let valve = (bypassed && same).then_some(rewritten.result);
        let written = Written {
            source_path: judged.source_path.clone(),
            identity: judged.identity,
            append_region: None,
            valve_text: valve.clone(),
        };
        let run = RunOptions {
            force_unsafe: valve.is_some(),
            ..RunOptions::default()
        };
        let broken = match self.engine.index_written(&written, &run) {
            Err(e) => Broken::raised("IndexingError", e.to_string()),
            Ok(stats) => {
                log.extend(stats.warnings.iter().cloned());
                match broken(&stats) {
                    None => {
                        if stats.excluded_files > 0 {
                            self.store
                                .transaction(|w| w.delete_by_source(&seen.key))
                                .map_err(|e| {
                                    raised(&Broken::raised("StorageError", e.to_string()))
                                })?;
                        }
                        fault("indexed");
                        return Ok(stats);
                    }
                    Some(broken) => broken,
                }
            }
        };
        let outcome = file::restore(source, &judged);
        fault("restored");
        Err(self.undone(change, source, &judged, broken, outcome))
    }

    /// The answer to a change that did not go through, once the index again describes what the
    /// path holds.
    fn undone(
        &self,
        change: &Change,
        source: &Path,
        judged: &Judged,
        broken: Broken,
        outcome: Restored,
    ) -> Halt {
        self.touch();
        let op = change.name();
        if let Some((hits, shared, held)) = broken.blocked {
            let rejected = Rejected {
                path: source,
                hits,
                shared,
                held,
            };
            let text = rejected.text(Surface::Mcp, &format!("mem_{op}"), Fate::Undone(outcome));
            return refused(text);
        }
        let stats = self.engine.index_file_held(source, &RunOptions::default());
        let mut reconciled = stats.is_ok_and(|stats| {
            stats.errors.is_empty() && stats.raised.is_none() && stats.unsupported.is_empty()
        });
        let mut hidden = false;
        if outcome == Restored::Removed && reconciled {
            let key = fold_path_form(&judged.source_path.to_string_lossy()).into_owned();
            let left = self.store.with_writer(|w| -> Result<_, WriteError> {
                Ok(w.has_source(&key)?
                    .then_some(w.hold_snapshot(&key)?.is_some()))
            });
            match left {
                Ok(None) => {}
                Ok(Some(held)) => (hidden, reconciled) = (held, held),
                Err(_) => reconciled = false,
            }
        }
        if outcome == Restored::Yes && broken.retryable() {
            return raised(&broken);
        }
        refused(rollback_text(
            op,
            source,
            &broken.text,
            outcome,
            reconciled,
            hidden,
        ))
    }
}

/// The reply, or why there is none.
pub(super) fn ended(done: Result<String, Halt>) -> Result<String, Failed> {
    match done {
        Ok(reply) | Err(Halt::Refused(reply) | Halt::Replayed(reply)) => Ok(reply),
        Err(Halt::Refuse { text, .. }) => Ok(format!("Error: {text}")),
        Err(Halt::Fail(failed)) => Err(failed),
        Err(Halt::NeedsPython(why)) => Err(Failed::NeedsPython(why)),
    }
}

fn degraded(shown: &str) -> Halt {
    refused(format!(
        "chunk {shown} source directory has been removed, so its file could not be locked; \
         nothing was changed. Restore the directory (or reindex) and retry."
    ))
}

/// `emit_project_shared_confirmation`.
pub(super) fn consent(surface: &str, action: &str, what: &str) -> String {
    format!("project_shared confirmation: surface={surface} mechanism=param action={action} {what}")
}

/// `_gate_b_refusal`.
fn consent_to_delete(
    chunk: &Chunk,
    shown: &str,
    confirm_shared: bool,
    log: &mut Vec<String>,
) -> Result<(), Halt> {
    if scope_of(chunk) != "project_shared" {
        return Ok(());
    }
    if !confirm_shared {
        return Err(refused(
            "deleting scope='project_shared' chunks requires confirm_project_shared=True.",
        ));
    }
    log.push(consent("mem_delete", "delete", shown));
    Ok(())
}

/// `stored_key_moved`.
pub(super) fn key_moved(key: &str) -> Result<bool, Halt> {
    Ok(norm_path(Path::new(key))? != fold_path_form(key))
}

/// `source_twins`: another stored key that names the same file.
fn twin_of(key: &str, stored: Vec<String>) -> Option<String> {
    use unicode_normalization::UnicodeNormalization;
    let slashed = |key: &str| match cfg!(windows) {
        true => key.replace('\\', "/"),
        false => key.to_owned(),
    };
    let decomposed = |text: &str| text.nfd().collect::<String>();
    let caseless = |key: &str| decomposed(&py::casefold(&decomposed(&slashed(key))));
    let upper = |key: &str| decomposed(&slashed(key)).to_uppercase();
    let (own_caseless, own_upper) = (caseless(key), upper(key));
    let mut alike: Vec<String> = stored
        .into_iter()
        .filter(|k| k != key && (caseless(k) == own_caseless || upper(k) == own_upper))
        .collect();
    if alike.is_empty() {
        return None;
    }
    alike.sort();
    let own = entry_identity(key)?;
    alike.into_iter().find(|k| entry_identity(k) == Some(own))
}

#[cfg(unix)]
fn entry_identity(key: &str) -> Option<file::Identity> {
    use std::os::unix::fs::MetadataExt;
    let found = std::fs::symlink_metadata(key).ok()?;
    (found.ino() != 0).then(|| (found.dev(), found.ino()))
}

/// A source is not rewritten there, so nothing asks.
#[cfg(not(unix))]
fn entry_identity(_: &str) -> Option<file::Identity> {
    None
}

enum Unread {
    Missing,
    Changed,
    Unsupported(String),
    Failed(String),
}

/// `read_bound_pre_image`.
fn read_bound(key: &Path) -> Result<Judged, Unread> {
    let mut judged = file::read(key).map_err(|e| match e {
        ReadError::Changed => Unread::Changed,
        ReadError::NotRegular => Unread::Unsupported(NOT_REGULAR.into()),
        ReadError::Other(e) => Unread::Failed(e.to_string()),
    })?;
    if !judged.existed {
        return Err(Unread::Missing);
    }
    if judged.data.len() as u64 > file::MAX_BYTES {
        return Err(Unread::Unsupported(file::too_large_to_rewrite()));
    }
    if let Ok(now) = resolve(key) {
        let fold = |p: &Path| fold_path_form(&p.to_string_lossy()).into_owned();
        if fold(&now) != fold(key) {
            return Err(Unread::Changed);
        }
        judged.source_path = now;
    }
    Ok(judged)
}

/// `require_lf_line_breaks`: the refusal for a text whose lines the index counts differently.
fn other_line_break(text: &str) -> Option<String> {
    const BREAKS: [char; 9] = [
        '\r', '\u{b}', '\u{c}', '\u{1c}', '\u{1d}', '\u{1e}', '\u{85}', '\u{2028}', '\u{2029}',
    ];
    let mut found: Vec<(usize, char)> = BREAKS
        .iter()
        .filter_map(|c| Some((text.find(*c)?, *c)))
        .collect();
    found.sort_unstable();
    let &(first, c) = found.first()?;
    let listed: Vec<String> = found
        .iter()
        .map(|(_, c)| format!("U+{:04X}", u32::from(*c)))
        .collect();
    let line = text[..first].matches('\n').count() + 1;
    Some(format!(
        "The source file holds {} (first on line {line}), characters the index does not count as \
         line breaks, so its entries can no longer be changed by line. Nothing was written. \
         Replace every one of them in the file: with an ordinary line break where it ends a line, \
         or with the format's escape where it is part of a value (in a JSON string, \\u{:04x}). \
         Then reindex the file, find the entry again and retry.",
        listed.join(", "),
        u32::from(c)
    ))
}

/// The file's text after the change, or the refusal of it.
fn splice(source: &Path, text: &str, chunk: &Chunk, change: &Change) -> Result<String, String> {
    let meta = &chunk.metadata;
    let lines = py::splitlines(text);
    if let Some(why) = other_line_break(text) {
        return Err(why);
    }
    let ends = usize::try_from(meta.start_line)
        .ok()
        .zip(usize::try_from(meta.end_line).ok())
        .filter(|(start, end)| 1 <= *start && start <= end && *end <= lines.len());
    let Some((start, end)) = ends else {
        return Err(STALE.into());
    };
    let span = &lines[start - 1..end];
    let hash = sha256_hex(span.join("\n").as_bytes());
    if meta.source_span_hash.as_deref() != Some(hash.as_str()) {
        return Err(STALE.into());
    }
    let replacement = match change {
        Change::Delete => Vec::new(),
        Change::Edit(edit, _) => {
            let kept = region_end(span);
            let shown = span[..kept].join("\n");
            let shown_hash = sha256_hex(shown.as_bytes());
            let mismatch = || {
                format!(
                    "edit_base_mismatch. This chunk's text is not its source text (resolved \
                     wikilinks, merged sections or frontmatter differ), or the source changed \
                     since it was read; editing it would rewrite lines it does not show. Edit the \
                     source text below and call mem_edit again with base_hash={shown_hash}; \
                     new_content then replaces it as given.\n\n--- source text ---\n{shown}"
                )
            };
            match edit.base_hash {
                Some(base) if base != shown_hash => return Err(mismatch()),
                Some(_) => [&py::splitlines(edit.content), &span[kept..]].concat(),
                None => {
                    let from = certified(span, &chunk.content, edit.content);
                    replaced(span, edit.content, from.ok_or_else(mismatch)?)
                }
            }
        }
    };
    let all = [&lines[..start - 1], &replacement, &lines[end..]].concat();
    let mut result = all.join("\n");
    let ends_open = matches!(change, Change::Delete) && all.is_empty();
    if text.ends_with('\n') && !ends_open {
        result.push('\n');
    }
    let suffix = FileName::of(&source.to_string_lossy()).suffix;
    if matches!(suffix.as_str(), ".md" | ".markdown") {
        let (before, after) = (resolve_wikilinks(text), resolve_wikilinks(&result));
        if let Some(run) = fences_after_edit(&before, &after, lines.len() - end) {
            return Err(match change {
                Change::Edit(..) => format!(
                    "The edit leaves a {run} code fence open over the text after it, so the \
                     entries there would be indexed inside the fence (or the next entry appended \
                     to the file would be). Close the fence and retry; nothing was written."
                ),
                Change::Delete => format!(
                    "Deleting this entry would leave a {run} code fence open over the text after \
                     it, so the entries there would be indexed inside the fence (or the next \
                     entry appended to the file would be). Fix the fence in the file and retry; \
                     nothing was written."
                ),
            });
        }
    }
    Ok(result)
}

/// `_source_region_end`: past the last line that is not blank.
fn region_end(span: &[&str]) -> usize {
    span.iter().rposition(|l| !is_blank(l)).map_or(0, |i| i + 1)
}

/// `_find_body_start_index`.
fn body_start(lines: &[&str]) -> usize {
    let begins = |i: usize, mark: char| {
        lines
            .get(i)
            .is_some_and(|l| py::lstrip(l).starts_with(mark))
    };
    let after_blanks = |mut i: usize| {
        while lines.get(i).is_some_and(|l| is_blank(l)) {
            i += 1;
        }
        i
    };
    let mut i = after_blanks(usize::from(begins(0, '#')));
    if begins(i, '>') {
        // A line after a quoted one continues the quote without a mark of its own.
        while lines.get(i).is_some_and(|l| !is_blank(l)) {
            i += 1;
        }
        i = after_blanks(i);
    }
    i
}

/// `_quote_group_start`.
fn quote_start(lines: &[&str]) -> Option<usize> {
    let heading = lines
        .first()
        .is_some_and(|l| py::lstrip(l).starts_with('#'));
    let from = usize::from(heading);
    let at = from + lines[from..].iter().position(|l| !is_blank(l))?;
    py::lstrip(lines[at]).starts_with('>').then_some(at)
}

/// `_is_header_override`.
fn overrides(content: &str) -> bool {
    py::lstrip(content).starts_with("## ")
}

/// `_certified_region`: the line from which the indexed content is exactly the span's text.
fn certified(span: &[&str], content: &str, new: &str) -> Option<usize> {
    if overrides(content) {
        return None;
    }
    let region = &span[..region_end(span)];
    let shown = py::splitlines(content.trim_start_matches('\n'));
    let body = body_start(region);
    if region[body..] == shown {
        return Some(body);
    }
    let quote = quote_start(region)?;
    if region[quote..] != shown {
        return None;
    }
    // Python slices, so a body that begins before the quote leaves no group.
    let group = region.get(quote..body).unwrap_or_default();
    let group: Vec<&str> = group.iter().copied().filter(|l| !is_blank(l)).collect();
    let edited = py::splitlines(new.trim_start_matches('\n'));
    if edited.starts_with(&group) {
        return Some(quote);
    }
    let quoted = edited
        .first()
        .is_some_and(|l| py::lstrip(l).starts_with('>'));
    (!quoted && !group.iter().any(|l| edited.contains(l))).then_some(body)
}

/// `_indexed_replacement`.
fn replaced<'t>(span: &[&'t str], new: &'t str, start: usize) -> Vec<&'t str> {
    let tail = &span[region_end(span)..];
    if overrides(new) {
        return [&py::splitlines(new), tail].concat();
    }
    let body = py::splitlines(new.trim_start_matches('\n'));
    [&span[..start], &body, tail].concat()
}

/// An exception of the write or of the index pass after it.
struct Broken {
    class: String,
    text: String,
    /// Hits, whether the file is project_shared, and whether its chunks are hidden.
    blocked: Option<(usize, bool, bool)>,
}

impl Broken {
    fn raised(class: &str, text: String) -> Self {
        Self {
            class: class.into(),
            text,
            blocked: None,
        }
    }

    fn retryable(&self) -> bool {
        matches!(
            self.class.as_str(),
            "RetryableError"
                | "NamespaceMutationBusyError"
                | "NamespaceResolutionError"
                | "RetryableEmbeddingError"
                | "SourceRelinkedError"
        )
    }
}

fn raised(broken: &Broken) -> Halt {
    Halt::Fail(Failed::Raised {
        class: broken.class.clone(),
        message: broken.text.clone(),
    })
}

/// What Python raises from the re-index, if it raises.
fn broken(stats: &RunStats) -> Option<Broken> {
    if let Some((_, why)) = stats.unsupported.first() {
        return Some(Broken::raised("IndexingError", why.clone()));
    }
    let failure = stats.raised.as_ref()?;
    let (class, shown) = failure
        .message
        .split_once('(')
        .unwrap_or((failure.message.as_str(), ""));
    let text = stats.errors.first().map_or("", String::as_str);
    let text = text.split_once(": ").map_or(text, |(_, rest)| rest);
    let mut broken = Broken::raised(class, text.to_owned());
    if class == "PrivacyRejection" {
        let hits = shown.split_once("(hits=").map_or("", |(_, rest)| rest);
        let hits = hits.split(',').next().unwrap_or_default();
        broken.blocked = Some((
            hits.parse().unwrap_or(1),
            stats.blocked_project_shared > 0,
            !failure.retryable,
        ));
    }
    Some(broken)
}

/// `str(OSError)`.
fn os_text(e: &std::io::Error) -> String {
    match e.raw_os_error() {
        Some(n) => format!("[Errno {n}] {}", mm_core::error::strerror(e)),
        None => e.to_string(),
    }
}

/// `_rollback_error`, without its prefix.
fn rollback_text(
    op: &str,
    source: &Path,
    why: &str,
    outcome: Restored,
    reconciled: bool,
    hidden: bool,
) -> String {
    let source = source.display();
    match outcome {
        Restored::Yes => format!("{op} failed and rolled back: {why}"),
        Restored::Removed => {
            let rows = if hidden {
                "its indexed chunks were retained but hidden from search"
            } else if reconciled {
                "its index rows were removed too"
            } else {
                "its index rows may still be searchable (see the server log); run mem_index"
            };
            format!(
                "{op} failed, and {source} was removed by another process while it ran; nothing \
                 was recreated and {rows}: {why}"
            )
        }
        Restored::Replaced => {
            let rows = if reconciled {
                "re-indexed in place"
            } else {
                "left un-reindexed (see the server log); run mem_index"
            };
            format!(
                "{op} failed, and {source} was replaced by another process while it ran; the \
                 replacement was left exactly as found and {rows}: {why}"
            )
        }
        Restored::Failed => format!(
            "{op} failed and the rollback failed too; {source} may still hold the partial {op} \
             (see the server log): {why}"
        ),
        Restored::Unverified => format!(
            "{op} failed and wrote the pre-image back to {source}, but file identity was \
             unavailable so which file was restored could not be verified (if another process \
             replaced it, the moved file may still hold the partial {op}): {why}"
        ),
    }
}

/// `_rewrite_notices`.
fn notices(op: &str, stats: &RunStats, source: &str) -> String {
    let mut out = String::new();
    if stats.relinked_files > 0 {
        out += &format!(
            "\n- The {op} was written, but the file was replaced at its path (by a symbolic link \
             or another file) before it was re-indexed, so what the path holds now was not \
             indexed in its place"
        );
        out += if source == fold_path_form(source) {
            " and the file's chunks are held (hidden from search). Put a regular file back at the \
             path and re-index it to lift the hold."
        } else {
            ". The file's earlier chunks could not be hidden: they are stored under a path \
             spelling from before Unicode normalization, which the hold does not match, so they \
             stay searchable."
        };
    }
    if stats.scope_held {
        out += &format!(
            "\n- The {op} is on disk, but the file's project tier stopped being registered while \
             it ran, so the file's memory is held (hidden from search) instead of re-indexed as \
             another scope. Register the tier again to lift the hold."
        );
    }
    if stats.excluded_files > 0 {
        out += &format!(
            "\n- The {op} is on disk, but indexing started skipping this source (an exclude \
             pattern, a built-in rule, or a nested git worktree) while it ran, so the file's \
             stored chunks were removed instead of re-indexed. If an exclude pattern or a nested \
             worktree matched, remove the pattern or register the worktree as its own memory \
             directory, then re-index the file; a file a built-in rule skips stays unindexed."
        );
    }
    out
}

impl Adder<'_> {
    /// `mem_delete(source_file=...)`: a stored source's rows, never the file.
    pub fn delete_source(
        &self,
        given: &str,
        confirm_shared: bool,
        log: &mut Vec<String>,
    ) -> Result<String, Failed> {
        ended(self.delete_source_or_halt(given, confirm_shared, log))
    }

    fn delete_source_or_halt(
        &self,
        given: &str,
        confirm_shared: bool,
        log: &mut Vec<String>,
    ) -> Result<String, Halt> {
        let raw = expanduser_in(self.env, Path::new(&py_path(given)))?;
        let dirs = &self.config.indexing;
        let expanded = |dir: &String| expanduser_in(self.env, Path::new(&py_path(dir)));
        let mut stored = None;
        if raw.is_absolute() {
            stored = self.source_key(unicode(&raw)?)?;
        } else if let Some(first) = dirs.memory_dirs.first() {
            let configured = expanded(first)?;
            stored = self.source_key(unicode(&configured.join(&raw))?)?;
            if stored.is_none() {
                let base = PathBuf::from(norm_path(&configured)?);
                stored = self.source_key(unicode(&base.join(&raw))?)?;
            }
        }
        if let Some(key) = &stored
            && key_moved(key)?
        {
            return Err(refused(format!(
                "{given} now resolves to another file (it became a symlink after it was indexed), \
                 so its rows cannot be deleted by path here. Delete it from the Sources tab of \
                 the web UI (mm web)."
            )));
        }
        let mut bases = Vec::new();
        for dir in dirs.memory_dirs.iter().chain(&dirs.project_memory_dirs) {
            bases.push(resolve(&expanded(dir)?)?);
        }
        let spelled = match (&stored, raw.is_absolute()) {
            (Some(key), _) => PathBuf::from(key),
            (None, true) => raw,
            (None, false) if dirs.memory_dirs.is_empty() => {
                return Err(refused(super::tier::EMPTY));
            }
            (None, false) => bases[0].join(raw),
        };
        let target = resolve(&spelled)?;
        if !bases.iter().any(|base| target.starts_with(base)) {
            return Err(refused("path is outside configured memory directories."));
        }
        let Some(key) = stored else {
            return Err(refused(format!(
                "{given} is not an indexed source file. Pass the path mem_list shows; other \
                 spellings of it are not resolved."
            )));
        };
        let ran = file::lock_present(&target, |_| {
            self.gated(|w| {
                let shared = w.source_scopes(&key)?.iter().any(|s| s == "project_shared");
                if shared && !confirm_shared {
                    return Err(refused(
                        "source_file delete would remove scope='project_shared' chunks; pass \
                         confirm_project_shared=True to proceed. Bulk source deletes are \
                         all-or-nothing; use chunk_id for per-chunk control.",
                    ));
                }
                if shared {
                    log.push(consent("mem_delete", "delete", &file_name(&target)));
                }
                Ok(w.delete_by_source(&key)?)
            })
        });
        let deleted = match ran {
            Present::Done(deleted) => deleted?,
            Present::Other(why) => return Err(Halt::NeedsPython(why)),
            Present::Busy => {
                return Err(refused(format!(
                    "{given} is locked by another process (migration in flight?); retry."
                )));
            }
        };
        if deleted > 0 {
            self.touch();
        }
        Ok(format!("Removed {deleted} chunks from index for {given}"))
    }

    /// `find_source_key`: the stored key a path names, by its text alone.
    fn source_key(&self, spelling: &str) -> Result<Option<String>, Halt> {
        let lexical = py_path(spelling);
        let mut candidates = vec![lexical.clone()];
        if cfg!(target_os = "macos") && lexical.starts_with("/tmp/") {
            candidates.push(format!("/private{lexical}"));
        }
        self.store
            .with_writer(|w| -> Result<_, WriteError> {
                for candidate in &candidates {
                    if w.has_source(candidate)? {
                        return Ok(Some(candidate.clone()));
                    }
                }
                if !mm_core::paths::FOLDS_UNICODE_FORMS {
                    return Ok(None);
                }
                let forms: Vec<_> = candidates.iter().map(|c| fold_path_form(c)).collect();
                let mut alike = w.source_keys()?;
                alike.retain(|key| forms.contains(&fold_path_form(key)));
                Ok((alike.len() == 1).then(|| alike.remove(0)))
            })
            .map_err(Halt::from)
    }

    /// `mem_delete(namespace=...)`.
    pub fn delete_namespace(
        &self,
        namespace: &str,
        confirm_shared: bool,
        log: &mut Vec<String>,
    ) -> Result<String, Failed> {
        // An edit under way on one of the files would store its chunks again after this.
        let sources = self.store.with_writer(|w| w.namespace_sources(namespace));
        let sources = match sources {
            Ok(sources) => sources.into_iter().map(PathBuf::from).collect(),
            Err(error) => return ended(Err(Halt::from(error))),
        };
        let gate = |w: &Writer| {
            let scopes = w.namespace_scopes(namespace)?;
            let shared = scopes.iter().any(|scope| scope == "project_shared");
            if shared && !confirm_shared {
                return Err(refused(format!(
                    "namespace='{namespace}' delete would remove scope='project_shared' chunks; \
                     pass confirm_project_shared=True to proceed. Bulk namespace deletes are \
                     all-or-nothing; use chunk_id for per-chunk control."
                )));
            }
            if shared {
                log.push(consent(
                    "mem_delete",
                    "delete",
                    &format!("namespace={namespace}"),
                ));
            }
            Ok(w.delete_by_namespace(namespace)?)
        };
        let deleted = file::in_turn(&sources, || self.gated(gate));
        ended(deleted.map(|deleted| {
            if deleted > 0 {
                self.touch();
            }
            format!("Removed {deleted} chunks from namespace '{namespace}'")
        }))
    }
}

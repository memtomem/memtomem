//! Several entries in one append (`mem_batch_add`).

use super::entry::Entry;
use super::tier::Tiers;
use super::write::{Job, Surface, Target};
use super::{Added, Adder, Failed, Halt, Outcome};
use crate::privacy::{Decision, enforce_write_guard};

/// One item of a batch. An item without content is counted and not written.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Item {
    pub title: Option<String>,
    pub content: String,
    pub tags: Vec<String>,
}

impl Item {
    fn entry(&self) -> Entry<'_> {
        Entry {
            content: &self.content,
            title: self.title.as_deref(),
            tags: &self.tags,
        }
    }
}

/// The arguments of `mem_batch_add` past their own checks.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct BatchRequest {
    pub items: Vec<Item>,
    pub file: Option<String>,
    pub namespace: Option<String>,
    pub force_unsafe: bool,
    /// `user`, `project_shared` or `project_local`.
    pub scope: String,
    pub confirm_project_shared: bool,
    pub idempotency_key: Option<String>,
    pub allow_namespace_mix: bool,
}

impl Adder<'_> {
    pub fn add_batch(
        &self,
        request: &BatchRequest,
        log: &mut Vec<String>,
    ) -> Result<Outcome, Failed> {
        let key = request.idempotency_key.as_deref();
        let done = self.batch_or_halt(request, log);
        super::outcome(self.settled(Surface::Batch, key, done))
    }

    fn batch_or_halt(&self, request: &BatchRequest, log: &mut Vec<String>) -> Result<Added, Halt> {
        let key = request.idempotency_key.as_deref();
        if let Some(key) = key
            && let Some(stored) = self.store.ledger_result(Surface::Batch.ledger(), key)?
        {
            return Err(Halt::Replayed(stored));
        }
        if self.store.embedding_mismatch().is_some() {
            return Err(Halt::NeedsPython(
                "the store's embedding settings differ from the configured ones".into(),
            ));
        }
        let tiers = Tiers::new(self.env, &self.config.indexing);
        let today = self.today();
        let asked = request.scope.as_str();
        let explicit = self.explicit(&tiers, request.file.as_deref(), asked)?;
        let scope = explicit.as_ref().map_or(asked, |(_, (scope, _))| scope);
        let inferred = scope != asked;
        if scope == "project_shared" && !request.confirm_project_shared {
            let hint = if inferred {
                " (scope inferred from file= path; the target directory is a registered \
                 project_shared tier)"
            } else {
                ""
            };
            return Err(Halt::refuse(format!(
                "scope='project_shared' writes to a git-tracked directory. Pass \
                 confirm_project_shared=True to proceed.{hint}"
            )));
        }
        let written = || {
            let items = request.items.iter().enumerate();
            items.filter(|(_, item)| !item.content.is_empty())
        };
        let open: Vec<usize> = written()
            .filter(|(_, item)| item.entry().open_fence().is_some())
            .map(|(i, _)| i)
            .collect();
        if !open.is_empty() {
            return Err(Halt::refuse(format!(
                "items at indices {open:?} leave a code fence open, so every entry written to the \
                 file after them would be indexed inside that fence. Whole batch rejected; close \
                 the fences and retry."
            )));
        }
        let mut audit = Vec::new();
        let mut decided = Vec::new();
        for (i, item) in written() {
            let index = i.to_string();
            let context = [
                (
                    "namespace",
                    request.namespace.as_deref().unwrap_or_default(),
                ),
                ("file", request.file.as_deref().unwrap_or_default()),
                ("item_idx", &index),
                ("scope", scope),
            ];
            let verdict = enforce_write_guard(
                &item.entry().guard_text(),
                Surface::Batch.op(),
                request.force_unsafe,
                scope,
                false,
                &context,
            );
            audit.extend(verdict.audit);
            decided.push((i, verdict.decision));
        }
        log.extend(audit);
        let with = |wanted: Decision| -> Vec<usize> {
            let found = decided.iter().filter(|(_, d)| *d == wanted);
            found.map(|(i, _)| *i).collect()
        };
        let shared = with(Decision::BlockedProjectShared);
        if !shared.is_empty() {
            return Err(Halt::refuse(format!(
                "items at indices {shared:?} match privacy patterns and force_unsafe=True is not \
                 permitted on scope='project_shared' (git history is forever). Whole batch \
                 rejected. Move flagged items to scope='project_local' or scope='user' to bypass."
            )));
        }
        let blocked = with(Decision::Blocked);
        if !blocked.is_empty() {
            return Err(Halt::refuse(format!(
                "items at indices {blocked:?} match privacy patterns; whole batch rejected. \
                 Resubmit with hit items removed, or pass force_unsafe=True to bypass \
                 (audit-logged)."
            )));
        }
        let target: Target = match explicit {
            Some((path, _)) => Target::Chosen(path),
            None => Target::DayFile {
                base: self.day_base(&tiers, scope)?.0,
                date: today,
            },
        };
        let entries: Vec<Entry> = written().map(|(_, item)| item.entry()).collect();
        let job = Job {
            surface: Surface::Batch,
            entries: &entries,
            given: request.items.len(),
            scope,
            target,
            namespace: request.namespace.as_deref().filter(|ns| !ns.is_empty()),
            allow_mix: request.allow_namespace_mix,
            bypassed: !with(Decision::Bypassed).is_empty(),
            key,
        };
        Ok(self.write(&job, &tiers, log)?.added)
    }
}

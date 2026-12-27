//! `mem_add`.

use super::{Context, format, mismatch_block, writable_namespace};
use crate::args::Args;
use crate::backend::{AddOutcome, AddRequest, Added, Answer, Attribution};
use crate::state::Written;
use crate::text::head;
use mm_core::py;
use std::sync::atomic::{AtomicBool, Ordering};

const MAX_CONTENT_LENGTH: usize = 100_000;
const MAX_KEY_LENGTH: usize = 256;
pub const REPLAYED: &str =
    "\n\n[idempotent replay] Result returned from ledger; no new write was performed.";

/// `_validate_idempotency_key`.
pub fn check_key(key: &str) -> Option<String> {
    if py::strip(key).is_empty() {
        return Some("Error: idempotency_key must be non-empty.".into());
    }
    let count = format::over(key, MAX_KEY_LENGTH)?;
    Some(format!(
        "Error: idempotency_key too long (max {MAX_KEY_LENGTH} chars, got {count})."
    ))
}

pub fn add(args: &Args, cx: &Context) -> Answer<String> {
    let namespace = writable_namespace(args)?;
    let namespace = namespace.or_else(|| cx.ambient.write_namespace());
    let request = AddRequest {
        content: args.string("content"),
        title: args.optional("title"),
        tags: args.strings("tags"),
        file: args.optional("file"),
        namespace,
        template: args.optional("template"),
        force_unsafe: args.flag("force_unsafe"),
        scope: args.string("scope"),
        confirm_project_shared: args.flag("confirm_project_shared"),
        idempotency_key: args.optional("idempotency_key"),
        allow_namespace_mix: args.flag("allow_namespace_mix"),
    };
    if let Some(refusal) = request.idempotency_key.as_deref().and_then(check_key) {
        return Ok(refusal);
    }
    if py::strip(&request.content).is_empty() {
        return Ok("Error: content cannot be empty.".into());
    }
    if format::over(&request.content, MAX_CONTENT_LENGTH).is_some() {
        return Ok("Error: content too large (max 100,000 characters).".into());
    }
    (cx.open)()?;
    // A keyed call may have an answer in the ledger, which comes before this refusal.
    if request.idempotency_key.is_none()
        && let Some(mismatch) = cx.backend.mismatch()?
    {
        return Ok(mismatch_block(&mismatch));
    }
    let appended = AtomicBool::new(false);
    let done = cx.backend.add(&request, cx.cancel, &appended);
    let landed = matches!(done, Ok(AddOutcome::Added(_)));
    if let (false, true, Some(session)) = (
        landed,
        appended.load(Ordering::SeqCst),
        cx.ambient.session_id(),
    ) {
        cx.state.mark_incomplete(cx.backend.store()?, session);
    }
    let done = match done? {
        AddOutcome::Refused(text) => return Ok(text),
        AddOutcome::Replayed(stored) => return Ok(stored + REPLAYED),
        AddOutcome::Added(done) => done,
    };
    if cx.ambient.session.is_some() {
        let written = Written {
            kind: "add",
            chunk_ids: &done.recorded_ids,
            contexts: &done.contexts,
            imprecise: done.imprecise,
        };
        cx.state.record(cx.backend.store()?, cx.ambient, &written);
    }
    let mut out = base_reply(&done);
    if !done.similar.is_empty() {
        out += "\n\n⚠ Similar memories found:";
        for (score, content) in &done.similar {
            let preview = head(content, 80).replace('\n', " ");
            out += &format!("\n  - (dense {score:.2}) {preview}...");
        }
    }
    if let Some(note) = cx.announce_mismatch()? {
        out += &format!("\n\n{note}");
    }
    Ok(out)
}

/// The part of the reply that is a fact of the write, which the ledger keeps for a replay.
pub fn base_reply(done: &Added) -> String {
    let chunks = match (done.indexed, done.attribution) {
        (false, _) => "unknown (this write did not index the file)".to_owned(),
        (true, Attribution::Exact) => done.entry_chunks.to_string(),
        (true, Attribution::Merged) => {
            format!(
                "{} (shares its first chunk with text before the entry)",
                done.entry_chunks
            )
        }
        (true, Attribution::Unverified) => "unknown".to_owned(),
    };
    let mut out = format!(
        "Memory added to {}\n- Namespace: {}\n- Chunks indexed: {}\n- Entry chunks: {chunks}\n\
         - File: {}",
        done.target, done.namespace, done.indexed_chunks, done.target
    );
    for notice in &done.notices {
        out += &format!("\n- {notice}");
    }
    out
}

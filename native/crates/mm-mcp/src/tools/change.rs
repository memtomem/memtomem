//! `mem_edit`, `mem_delete` and `mem_batch_add`.

use super::add::{REPLAYED, check_key};
use super::read::uuid;
use super::{Context, mismatch_block, writable_namespace};
use crate::args::Args;
use crate::backend::{Answer, BatchItem, BatchOutcome, BatchRequest, Change, Failure};
use crate::json::Json;
use crate::state::Written;
use mm_core::py;
use std::sync::atomic::{AtomicBool, Ordering};

const MAX_ENTRIES: usize = 500;

/// Runs a change of stored chunks. The session's record names some of them, so a change that
/// went through leaves it incomplete.
fn change(cx: &Context, change: &Change) -> Answer<String> {
    let store = cx.backend.store()?;
    let session = cx.state.begin_untracked();
    let touched = AtomicBool::new(false);
    let done = cx.backend.change(change, cx.cancel, &touched);
    let touched = touched.load(Ordering::SeqCst);
    if let Some(session) = session {
        if touched {
            cx.state.mark_incomplete(store, &session);
        }
        cx.state.end_untracked(&session);
    }
    if touched {
        cx.backend.invalidate();
    }
    done
}

pub fn edit(args: &Args, cx: &Context) -> Answer<String> {
    let content = args.string("new_content");
    if py::strip(&content).is_empty() {
        return Ok("Error: new_content cannot be empty.".into());
    }
    let base_hash = args.optional("base_hash");
    let is_hash = |hash: &String| {
        hash.len() == 64
            && hash
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    };
    if base_hash.as_ref().is_some_and(|hash| !is_hash(hash)) {
        return Ok(
            "Error: base_hash must be the 64-character hex hash an edit_base_mismatch returned."
                .into(),
        );
    }
    (cx.open)()?;
    if let Some(found) = cx.backend.mismatch()? {
        return Ok(mismatch_block(&found));
    }
    let shown = args.string("chunk_id");
    let Some(id) = uuid(&shown) else {
        return Ok(format!("Error: invalid chunk ID format: {shown}"));
    };
    let edit = Change::Edit {
        id,
        shown,
        content,
        base_hash,
        force_unsafe: args.flag("force_unsafe"),
        confirm_project_shared: args.flag("confirm_project_shared"),
    };
    change(cx, &edit)
}

pub fn delete(args: &Args, cx: &Context) -> Answer<String> {
    (cx.open)()?;
    let confirm_project_shared = args.flag("confirm_project_shared");
    let given = |name: &str| args.optional(name).filter(|value| !value.is_empty());
    let what = if let Some(shown) = given("chunk_id") {
        let Some(id) = uuid(&shown) else {
            return Ok(format!("Error: invalid chunk ID format: {shown}"));
        };
        Change::DeleteChunk {
            id,
            shown,
            confirm_project_shared,
        }
    } else if let Some(path) = given("source_file") {
        Change::DeleteSource {
            path,
            confirm_project_shared,
        }
    } else if let Some(namespace) = given("namespace") {
        Change::DeleteNamespace {
            namespace,
            confirm_project_shared,
        }
    } else {
        return Ok("Provide chunk_id, source_file, or namespace.".into());
    };
    change(cx, &what)
}

/// The fields of one entry. `None` when one has a type that Python would use as it is.
fn item(fields: &[(String, Json)]) -> Option<BatchItem> {
    let field = |name: &str| fields.iter().find(|(k, _)| k == name).map(|(_, v)| v);
    // `entry.get(name) or entry.get(other, "")`, for text.
    let either = |name: &str, other: &str| -> Option<String> {
        for name in [name, other] {
            match field(name) {
                None | Some(Json::Null) => {}
                Some(Json::Str(text)) if text.is_empty() => {}
                Some(Json::Str(text)) => return Some(text.clone()),
                Some(_) => return None,
            }
        }
        Some(String::new())
    };
    let tags = match field("tags") {
        None | Some(Json::Null) => Vec::new(),
        Some(Json::List(tags)) => {
            let text = |tag: &Json| tag.as_str().map(str::to_owned);
            tags.iter().map(text).collect::<Option<_>>()?
        }
        Some(_) => return None,
    };
    Some(BatchItem {
        title: Some(either("key", "title")?).filter(|title| !title.is_empty()),
        content: either("value", "content")?,
        tags,
    })
}

pub fn batch_add(args: &Args, cx: &Context) -> Answer<String> {
    let namespace = writable_namespace(args)?;
    let namespace = namespace.or_else(|| cx.ambient.write_namespace());
    let entries = args.dicts("entries");
    if entries.len() > MAX_ENTRIES {
        return Ok(format!(
            "Error: batch too large (max {MAX_ENTRIES} entries, got {}).",
            entries.len()
        ));
    }
    let idempotency_key = args.optional("idempotency_key");
    if let Some(refusal) = idempotency_key.as_deref().and_then(check_key) {
        return Ok(refusal);
    }
    let scope = args.string("scope");
    if !["user", "project_shared", "project_local"].contains(&scope.as_str()) {
        return Err(Failure::NotServed(format!("the scope {scope}")));
    }
    let items: Option<Vec<BatchItem>> = entries.into_iter().map(item).collect();
    let Some(items) = items else {
        return Err(Failure::NotServed(
            "an entry with a value that is not text".into(),
        ));
    };
    (cx.open)()?;
    if let Some(found) = cx.backend.mismatch()? {
        return Ok(mismatch_block(&found));
    }
    let request = BatchRequest {
        items,
        file: args.optional("file"),
        namespace,
        force_unsafe: args.flag("force_unsafe"),
        scope,
        confirm_project_shared: args.flag("confirm_project_shared"),
        idempotency_key,
        allow_namespace_mix: args.flag("allow_namespace_mix"),
    };
    let appended = AtomicBool::new(false);
    let done = cx.backend.batch_add(&request, cx.cancel, &appended);
    let landed = matches!(done, Ok(BatchOutcome::Added(_)));
    if appended.load(Ordering::SeqCst)
        && !landed
        && let Some(session) = cx.ambient.session_id()
    {
        cx.state.mark_incomplete(cx.backend.store()?, session);
    }
    let done = match done? {
        BatchOutcome::Refused(text) => return Ok(text),
        BatchOutcome::Replayed(stored) => return Ok(stored + REPLAYED),
        BatchOutcome::Added(done) => done,
    };
    cx.backend.invalidate();
    if cx.ambient.session.is_some() {
        let written = Written {
            kind: "batch_add",
            chunk_ids: if done.wrote { &done.recorded_ids } else { &[] },
            contexts: &done.contexts,
            imprecise: done.imprecise,
        };
        cx.state.record(cx.backend.store()?, cx.ambient, &written);
    }
    Ok(done.reply)
}

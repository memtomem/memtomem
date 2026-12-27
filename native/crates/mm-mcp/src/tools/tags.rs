//! `mem_tag_rename`, `mem_tag_delete` and `mem_tag_merge`.

use super::Context;
use crate::args::Args;
use crate::backend::{Answer, Failure};
use crate::text::str_repr;
use mm_core::model::Chunk;
use mm_core::py;
use mm_store::write::WriteError;
use mm_store::write::tags::TagChange;
use std::collections::BTreeSet;

const APPLY: &str = "\nNo changes written. Pass dry_run=false to apply.";
const PREVIEW: usize = 200;

fn samples(chunks: &[Chunk]) -> String {
    if chunks.is_empty() {
        return String::new();
    }
    let mut out = String::from("\nSample affected chunks:");
    for chunk in chunks {
        let shown = py::head(&chunk.content, PREVIEW);
        let more = if shown.len() < chunk.content.len() {
            "…"
        } else {
            ""
        };
        out += &format!(
            "\n  {} ({})\n    {shown}{more}",
            chunk.id, chunk.metadata.source_file
        );
    }
    out
}

/// The count of a change that was made, or the whole reply of a preview. Nothing is written when
/// a stored list cannot be read.
fn run(
    cx: &Context,
    change: &TagChange,
    dry_run: bool,
    head: impl FnOnce(i64) -> String,
) -> Answer<Result<usize, String>> {
    let store = cx.backend.store()?;
    let failed = |e: WriteError| Failure::NotServed(e.to_string());
    if dry_run {
        let seen = store.with_writer(|w| w.preview_tags(change));
        let (count, chunks) = seen.map_err(failed)?;
        return Ok(Err(head(count) + &samples(&chunks) + APPLY));
    }
    let written = store
        .transaction(|w| w.change_tags(change))
        .map_err(failed)?;
    if written > 0 {
        cx.backend.invalidate();
    }
    Ok(Ok(written))
}

pub fn rename(args: &Args, cx: &Context) -> Answer<String> {
    let (old, new) = (args.string("old_tag"), args.string("new_tag"));
    let change = TagChange::Rename {
        old: py::strip(&old),
        new: py::strip(&new),
    };
    if py::strip(&old).is_empty() || py::strip(&new).is_empty() {
        return Ok("Error: both old_tag and new_tag must be non-empty.".into());
    }
    (cx.open)()?;
    if py::strip(&old) == py::strip(&new) {
        return Err(Failure::Known(
            "rename_tag old and new tag names are identical".into(),
        ));
    }
    let head = |n| format!("DRY RUN: rename '{old}' → '{new}' would affect {n} chunks.");
    Ok(match run(cx, &change, args.flag("dry_run"), head)? {
        Ok(n) => format!("Renamed tag '{old}' → '{new}' in {n} chunks."),
        Err(preview) => preview,
    })
}

pub fn delete(args: &Args, cx: &Context) -> Answer<String> {
    let tag = args.string("tag");
    let change = TagChange::Delete {
        tag: py::strip(&tag),
    };
    if py::strip(&tag).is_empty() {
        return Ok("Error: tag must be non-empty.".into());
    }
    (cx.open)()?;
    let head = |n| format!("DRY RUN: delete '{tag}' would affect {n} chunks.");
    Ok(match run(cx, &change, args.flag("dry_run"), head)? {
        Ok(n) => format!("Removed tag '{tag}' from {n} chunks."),
        Err(preview) => preview,
    })
}

pub fn merge(args: &Args, cx: &Context) -> Answer<String> {
    let target = args.string("target");
    if py::strip(&target).is_empty() {
        return Ok("Error: target must be non-empty.".into());
    }
    let given = args.strings("sources").unwrap_or_default();
    let cleaned: Vec<&str> = given
        .iter()
        .map(|source| py::strip(source))
        .filter(|source| !source.is_empty())
        .collect();
    if cleaned.is_empty() {
        return Ok("Error: sources must contain at least one non-empty tag.".into());
    }
    (cx.open)()?;
    let into = py::strip(&target);
    let shown: Vec<String> = cleaned.iter().map(|source| str_repr(source)).collect();
    let shown = format!("[{}]", shown.join(", "));
    let sources: BTreeSet<String> = cleaned
        .into_iter()
        .filter(|source| *source != into)
        .map(str::to_owned)
        .collect();
    let dry_run = args.flag("dry_run");
    let head = |n| format!("DRY RUN: merge {shown} → '{target}' would affect {n} chunks.");
    let done = if sources.is_empty() {
        match dry_run {
            true => Err(head(0) + APPLY),
            false => Ok(0),
        }
    } else {
        let change = TagChange::Merge {
            sources: &sources,
            target: into,
        };
        run(cx, &change, dry_run, head)?
    };
    Ok(match done {
        Ok(n) => format!("Merged {shown} → '{target}' across {n} chunks."),
        Err(preview) => preview,
    })
}

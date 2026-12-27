//! `mem_index`.

use super::{Context, mismatch_block, writable_namespace};
use crate::args::Args;
use crate::backend::{Answer, IndexOutcome, IndexRequest};
use crate::state::Written;

pub fn index(args: &Args, cx: &Context) -> Answer<String> {
    let namespace = writable_namespace(args)?;
    (cx.open)()?;
    if let Some(mismatch) = cx.backend.mismatch()? {
        return Ok(mismatch_block(&mismatch));
    }
    let request = IndexRequest {
        path: args.string("path"),
        recursive: args.flag("recursive"),
        force: args.flag("force"),
        namespace,
        session_namespace: cx.ambient.write_namespace(),
        auto_tag: args.flag("auto_tag"),
    };
    let done = cx.backend.index(&request, cx.cancel)?;
    if cx.ambient.session.is_some() {
        let written = Written {
            kind: "index",
            chunk_ids: &done.new_chunk_ids,
            contexts: &done.contexts,
            imprecise: false,
        };
        cx.state.record(cx.backend.store()?, cx.ambient, &written);
    }
    Ok(reply(&done))
}

fn indented(items: &[String]) -> String {
    let lines: Vec<String> = items.iter().map(|i| format!("    {i}")).collect();
    lines.join("\n")
}

fn reply(done: &IndexOutcome) -> String {
    let s = &done.stats;
    let (retryable, errors): (Vec<String>, Vec<String>) = s
        .errors
        .iter()
        .cloned()
        .partition(|e| s.retryable_errors.contains(e));
    if !s.errors.is_empty() && s.total_files == 0 {
        let mut lines = Vec::new();
        if !errors.is_empty() {
            lines.push(format!("Error: {}", errors.join("; ")));
        }
        if !retryable.is_empty() {
            lines.push(format!("Error (retryable): {}", retryable.join("; ")));
            lines.push("Retry: Call mem_index again once the chunk store is reachable.".into());
        }
        return lines.join("\n");
    }
    if s.total_files == 0 {
        return format!(
            "Indexing complete: no indexable files found\n- Path: {}\n\
             - Root registration: unchanged (one-shot index)",
            done.target
        );
    }
    let mut out = format!(
        "Indexing complete:\n- Files scanned: {}\n- Total chunks: {}\n- Indexed: {}\n\
         - Skipped (unchanged): {}\n- Deleted (stale): {}\n- Blocked (redaction): {}\n\
         - Duration: {:.0}ms",
        s.total_files,
        s.total_chunks,
        s.indexed_chunks,
        s.skipped_chunks,
        s.deleted_chunks,
        s.blocked_files,
        s.duration_ms
    );
    if !done.within_memory_dirs {
        out += "\n- Root registration: unchanged (one-shot index)";
    }
    if s.namespaces_preserved_against_rules != 0 {
        out += &format!(
            "\n- Namespaces preserved: {} file(s) kept their stored namespace; current path rules \
             would assign differently. Apply the rules with `mm index --reassign-namespaces <path>`.",
            s.namespaces_preserved_against_rules
        );
    }
    if s.namespaces_restored_from_name != 0 {
        out += &format!(
            "\n- Namespaces from file names: {} file(s) took their namespace from their day-file \
             name.",
            s.namespaces_restored_from_name
        );
    }
    if s.day_file_names_undecoded != 0 {
        out += &format!(
            "\n- Namespaces not restored: {} day file(s) are named for a namespace that could not \
             be read from the name, and were indexed into the rules' or session's namespace. Put \
             one back with `mm index --force --namespace <namespace> <file>`.",
            s.day_file_names_undecoded
        );
    }
    if s.chunks_missing_vectors != 0 {
        out += &format!(
            "\n- No embedding: {} unchanged chunk(s) have no vector, so dense search will not find \
             them. Re-embed with `mm index --force <path>` (CLI).",
            s.chunks_missing_vectors
        );
    }
    if !errors.is_empty() {
        out += &format!("\n- Errors:\n{}", indented(&errors));
    }
    if !retryable.is_empty() {
        out += &format!(
            "\n- Errors (retryable):\n{}\n- Retry: Call mem_index again once the chunk store is \
             reachable.",
            indented(&retryable)
        );
    }
    if s.blocked_files != 0 {
        out += &format!("\n- Blocked files:\n{}", indented(&s.blocked_paths));
        if s.blocked_project_shared_files != 0 {
            out += &format!(
                "\n- {} of these are project_shared (hard-refused; force_unsafe does not apply).",
                s.blocked_project_shared_files
            );
        }
    }
    if s.exempted_files != 0 {
        out += &format!(
            "\n- Declared redaction exemption: {} file(s) admitted by their own frontmatter \
             `redaction: documents-patterns` (audit-logged):\n{}",
            s.exempted_files,
            indented(&s.exempted_paths)
        );
    }
    if let Some(tagged) = done.auto_tagged {
        // Python prints the statistics object itself here.
        out += &format!(
            "\n- Auto-tagged: AutoTagStats(total_chunks={}, tagged_chunks={}, skipped_chunks={}, \
             samples=()) chunks",
            tagged.total_chunks, tagged.tagged_chunks, tagged.skipped_chunks
        );
    }
    out
}

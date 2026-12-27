//! The actions over stored chunks: a chunk's neighbours, its relations, the judgments of past
//! searches, and the search of one agent (search.py, cross_ref.py, search_history.py,
//! tag_management.py, multi_agent.py).

use super::format::{self, Envelope};
use super::read::uuid;
use super::session::storage;
use super::{Context, hint_tail, within};
use crate::args::Args;
use crate::backend::{Answer, Failure, NamespaceMove, NamespaceMoved, SearchRequest, display_path};
use crate::dates::DateTime;
use crate::json::Json;
use crate::names::{self, AGENT_PREFIX};
use crate::text::{head, str_repr};
use mm_core::model::Chunk;
use mm_core::py;
use mm_store::actions::Judged;

const SHARED: &str = "shared";

fn not_found(id: &str) -> String {
    format!("Chunk {id} not found.")
}

/// `str(KeyError(text))`.
fn no_run(run: &str) -> Failure {
    Failure::Known(str_repr(&format!("run_id {} not found", str_repr(run))))
}

pub fn tag_list(cx: &Context) -> Answer<String> {
    (cx.open)()?;
    let tags = cx.backend.tags()?;
    if tags.is_empty() {
        return Ok("No tags found.".into());
    }
    let mut lines = vec![format!("Tags: {}\n", tags.len())];
    lines.extend(
        tags.iter()
            .map(|(tag, n)| format!("  {}  — {n} chunks", tag.py_str())),
    );
    let total: i64 = tags.iter().map(|(_, n)| n).sum();
    lines.push(format!(
        "\nTotal: {} tags across {total} chunk-tag assignments",
        tags.len()
    ));
    Ok(lines.join("\n"))
}

pub fn expand(args: &Args, cx: &Context) -> Answer<String> {
    let window = match args.int("window") {
        Json::Int(n) => (*n).clamp(0, 10),
        Json::Big(text) if text.starts_with('-') => 0,
        _ => 10,
    };
    (cx.open)()?;
    let given = args.string("chunk_id");
    let Some(id) = uuid(&given) else {
        return Ok(format!("Error: invalid chunk ID format: {given}"));
    };
    let Some(chunk) = cx.backend.read_chunk(&id)? else {
        return Ok(not_found(&given));
    };
    let source = &chunk.metadata.source_file;
    let Some(around) = cx.backend.expand(source, &id, window)? else {
        return Ok(format!("Chunk {given} not found in source file listing."));
    };
    let mut parts = vec![
        format!(
            "## Expand: chunk {}/{} in {}",
            around.chunk_position,
            around.total_chunks_in_file,
            display_path(source)
        ),
        format!("Window: ±{window} chunks\n"),
    ];
    let neighbour = |c: &Chunk| -> Answer<String> {
        let meta = &c.metadata;
        let hierarchy = format::hierarchy(meta)?;
        let gap = if hierarchy.is_empty() { "" } else { " " };
        Ok(format!(
            "**[{} L{}-{}]**{gap}{hierarchy}\n```\n{}\n```",
            display_path(&meta.source_file),
            meta.start_line,
            meta.end_line,
            c.content
        ))
    };
    if !around.window_before.is_empty() {
        parts.push("### Before".into());
        for c in &around.window_before {
            parts.push(neighbour(c)?);
        }
    }
    parts.push("### Matched".into());
    parts.push(format!("```\n{}\n```", chunk.content));
    if !around.window_after.is_empty() {
        parts.push("### After".into());
        for c in &around.window_after {
            parts.push(neighbour(c)?);
        }
    }
    Ok(parts.join("\n\n"))
}

pub fn increment_access(args: &Args, cx: &Context) -> Answer<String> {
    (cx.open)()?;
    let ids = args.strings("chunk_ids").unwrap_or_default();
    if ids.is_empty() {
        return Ok("No chunk_ids provided.".into());
    }
    let valid: Vec<String> = ids.iter().filter_map(|id| uuid(id)).collect();
    let invalid = ids.len() - valid.len();
    if valid.is_empty() {
        return Ok(format!(
            "Error: no valid UUIDs in chunk_ids (rejected: {invalid})."
        ));
    }
    let mut own = Vec::new();
    for id in &valid {
        if cx.backend.read_chunk(id)?.is_some() {
            own.push(id.clone());
        }
    }
    const WAIT: std::time::Duration = std::time::Duration::from_secs(5);
    let store = cx.backend.store()?;
    store
        .increment_access(&own, WAIT)
        .map_err(|error| Failure::Internal("OperationalError".into(), error.to_string()))?;
    let mut out = format!("Accepted {} chunk id(s) for an access boost.", valid.len());
    if invalid > 0 {
        out += &format!(" Skipped {invalid} invalid id(s).");
    }
    Ok(out)
}

const BAD_UUID: &str = "Error: invalid UUID format: badly formed hexadecimal UUID string";

fn preview(content: &str, width: usize) -> String {
    head(content, width).replace('\n', " ")
}

pub fn link(args: &Args, cx: &Context) -> Answer<String> {
    let (source, target) = (args.string("source_id"), args.string("target_id"));
    if source == target {
        return Ok("Error: cannot link a chunk to itself.".into());
    }
    (cx.open)()?;
    let (Some(a), Some(b)) = (uuid(&source), uuid(&target)) else {
        return Ok(BAD_UUID.into());
    };
    let (from, to) = (cx.backend.read_chunk(&a)?, cx.backend.read_chunk(&b)?);
    let Some(from) = from else {
        return Ok(not_found(&source));
    };
    let Some(to) = to else {
        return Ok(not_found(&target));
    };
    let kind = args.string("relation_type");
    let store = cx.backend.store()?;
    store.add_relation(&a, &b, &kind).map_err(storage)?;
    Ok(format!(
        "Linked: {}... ←({kind})→ {}...\n  Source: {}...\n  Target: {}...",
        head(&source, 8),
        head(&target, 8),
        preview(&from.content, 60),
        preview(&to.content, 60)
    ))
}

pub fn unlink(args: &Args, cx: &Context) -> Answer<String> {
    (cx.open)()?;
    let (source, target) = (args.string("source_id"), args.string("target_id"));
    let (Some(a), Some(b)) = (uuid(&source), uuid(&target)) else {
        return Ok(BAD_UUID.into());
    };
    for (id, given) in [(&a, &source), (&b, &target)] {
        if cx.backend.read_chunk(id)?.is_none() {
            return Ok(not_found(given));
        }
    }
    let store = cx.backend.store()?;
    Ok(if store.delete_relation(&a, &b).map_err(storage)? {
        format!(
            "Unlinked: {}... ↔ {}...",
            head(&source, 8),
            head(&target, 8)
        )
    } else {
        "No link found between these chunks.".into()
    })
}

/// `format_source_name`: the last part of a path of either system.
fn source_name(path: &str) -> &str {
    let name = path
        .trim_end_matches(['/', '\\'])
        .rsplit(['/', '\\'])
        .next()
        .unwrap_or_default();
    if name.is_empty() { path } else { name }
}

pub fn related(args: &Args, cx: &Context) -> Answer<String> {
    (cx.open)()?;
    let given = args.string("chunk_id");
    let Some(id) = uuid(&given) else {
        return Ok(format!("Error: invalid chunk ID format: {given}"));
    };
    if cx.backend.read_chunk(&id)?.is_none() {
        return Ok(not_found(&given));
    }
    let store = cx.backend.store()?;
    let mut lines = Vec::new();
    let mut count = 0;
    for (other, is_there, kind) in store.relations(&id).map_err(storage)? {
        if !is_there {
            count += 1;
            lines.push(format!("  - [{kind}] {other} (deleted)"));
            continue;
        }
        // A row the caller may not read is in neither the list nor the count.
        if let Some(chunk) = cx.backend.read_chunk(&other)? {
            count += 1;
            let source = source_name(&chunk.metadata.source_file);
            lines.push(format!("  - [{kind}] {}... ({source})", head(&other, 8)));
            lines.push(format!("    {}...", preview(&chunk.content, 80)));
        }
    }
    let short = head(&given, 8);
    if count == 0 {
        return Ok(format!("No related chunks for {short}..."));
    }
    lines.insert(0, format!("Related to {short}... ({count} links):\n"));
    Ok(lines.join("\n"))
}

/// `utc_bound_from_iso` at the precision of the history's own times.
fn since_bound(since: &str) -> Answer<String> {
    let at = DateTime::parse(since).and_then(|_| mm_core::isotime::parse_iso(since));
    let at = at.ok_or_else(|| {
        let shown = str_repr(since);
        Failure::Known(format!("since must be an ISO-8601 timestamp, got {shown}"))
    })?;
    let seconds = at.utc_us.div_euclid(1_000_000);
    Ok(mm_core::isotime::utc_isoformat_seconds(seconds))
}

pub fn search_history(args: &Args, cx: &Context) -> Answer<String> {
    let limit = match within(args.int("limit"), 1, 200) {
        Ok(limit) => limit,
        Err(given) => {
            return Ok(format!(
                "Error: limit must be between 1 and 200, got {given}."
            ));
        }
    };
    (cx.open)()?;
    let since = args.optional("since").filter(|since| !since.is_empty());
    let since = since.as_deref().map(since_bound).transpose()?;
    let project = cx.backend.boundary()?;
    let rows = cx
        .backend
        .store()?
        .past_searches(limit, since.as_deref(), project.as_deref())
        .map_err(storage)?;
    if rows.is_empty() {
        return Ok("No search history found.".into());
    }
    let mut lines = vec![format!("Search History ({} queries):", rows.len())];
    for row in rows {
        let run = row.run_id.filter(|run| !run.is_empty());
        let run = run.map_or(String::new(), |run| format!(" run={run}"));
        lines.push(format!(
            "  [{}]{run} \"{}\" -> {} results",
            row.created_at, row.query, row.results
        ));
    }
    Ok(lines.join("\n"))
}

pub fn search_suggest(args: &Args, cx: &Context) -> Answer<String> {
    let prefix = args.string("prefix");
    if py::strip(&prefix).is_empty() {
        return Ok("Error: prefix cannot be empty.".into());
    }
    let Some(limit) = args.int("limit").as_i64() else {
        return Err(Failure::NotServed("limit is out of range".into()));
    };
    (cx.open)()?;
    let project = cx.backend.boundary()?;
    let found = cx
        .backend
        .store()?
        .suggest_queries(&prefix, limit, project.as_deref())
        .map_err(storage)?;
    if found.is_empty() {
        return Ok(format!("No suggestions for \"{prefix}\"."));
    }
    let mut lines = vec![format!("Suggestions for \"{prefix}\":")];
    lines.extend(found.iter().map(|query| format!("  - {query}")));
    Ok(lines.join("\n"))
}

pub fn search_feedback(args: &Args, cx: &Context) -> Answer<String> {
    let (run, chunk) = (args.string("run_id"), args.optional("chunk_id"));
    let Some(judgment) = args.optional("judgment") else {
        if chunk.is_some() {
            return Ok("Error: judgment is required when chunk_id is given.".into());
        }
        if args.flag("replace") {
            return Ok("Error: replace is only valid when judgment is given.".into());
        }
        (cx.open)()?;
        let project = cx.backend.boundary()?;
        let store = cx.backend.store()?;
        let found = store.judgments(&run, project.as_deref()).map_err(storage)?;
        let found = found.ok_or_else(|| no_run(&run))?;
        if found.is_empty() {
            return Ok(format!("No feedback recorded for run {run}."));
        }
        let mut lines = vec![format!(
            "Feedback for run {run} ({} judgments):",
            found.len()
        )];
        for j in found {
            lines.push(format!(
                "  {}: {} (updated {})",
                j.chunk_id, j.judgment, j.updated_at
            ));
        }
        return Ok(lines.join("\n"));
    };
    let Some(chunk) = chunk else {
        return Ok("Error: chunk_id is required when judgment is given.".into());
    };
    (cx.open)()?;
    if let Some(id) = uuid(&chunk)
        && cx.backend.read_chunk(&id)?.is_none()
    {
        return Ok(not_found(&chunk));
    }
    if !["relevant", "not_relevant"].contains(&judgment.as_str()) {
        return Err(Failure::Known(format!(
            "judgment must be one of ['not_relevant', 'relevant'], got {}",
            str_repr(&judgment)
        )));
    }
    let project = cx.backend.boundary()?;
    let store = cx.backend.store()?;
    let replace = args.flag("replace");
    let saved = store
        .judge_result(&run, &chunk, &judgment, replace, project.as_deref())
        .map_err(storage)?;
    match saved {
        Judged::Created(j) => Ok(format!(
            "Feedback recorded: run={run} chunk={chunk} judgment={} (created {})",
            j.judgment, j.created_at
        )),
        Judged::Replaced(j) => Ok(format!(
            "Feedback replaced: run={run} chunk={chunk} -> {} (updated {})",
            j.judgment, j.updated_at
        )),
        Judged::Unchanged(j) => Ok(format!(
            "Feedback unchanged: run={run} chunk={chunk} already {} (created {})",
            j.judgment, j.created_at
        )),
        Judged::NoRun => Err(no_run(&run)),
        Judged::NotInRun => Err(Failure::Known(format!(
            "chunk_id {} was not in the result snapshot for run {}",
            str_repr(&chunk),
            str_repr(&run)
        ))),
        Judged::Conflict(before) => Err(Failure::Known(format!(
            "feedback for run {} chunk {} is already {}; pass replace=true to overwrite",
            str_repr(&run),
            str_repr(&chunk),
            str_repr(&before)
        ))),
    }
}

pub fn agent_register(args: &Args, cx: &Context) -> Answer<String> {
    const SURFACE: &str = "mem_agent_register";
    let agent = args.string("agent_id");
    names::agent_id(&agent).map_err(Failure::Known)?;
    (cx.open)()?;
    let namespace = format!("{AGENT_PREFIX}{agent}");
    describe(args, cx, &namespace, SURFACE)?;
    let store = cx.backend.store()?;
    if !store.is_described(SHARED).map_err(storage)? {
        store
            .describe_namespace(SHARED, Some("Shared knowledge base for all agents"), None)
            .map_err(storage)?;
    }
    Ok(format!(
        "Agent registered: {agent}\n- Namespace: {namespace}\n- Shared namespace: {SHARED}\n\
         Use namespace='{namespace}' for agent-specific memories,\n\
         or namespace='{SHARED}' for cross-agent knowledge."
    ))
}

pub fn namespace_delete(args: &Args, cx: &Context) -> Answer<String> {
    let namespace = args.string("namespace");
    names::namespace(&namespace).map_err(Failure::Known)?;
    (cx.open)()?;
    let store = cx.backend.store()?;
    // What the session wrote and this removes is still named in its record.
    let session = cx.state.begin_untracked();
    let deleted = store.transaction(|w| w.delete_by_namespace(&namespace));
    if let Some(session) = session {
        if deleted.as_ref().is_ok_and(|n| *n > 0) {
            cx.state.mark_incomplete(store, &session);
        }
        cx.state.end_untracked(&session);
    }
    let deleted = deleted.map_err(storage)?;
    cx.backend.invalidate();
    Ok(format!(
        "Deleted {deleted} chunks from namespace '{namespace}'"
    ))
}

/// Runs a move. One that merges can drop chunks that the session's record names.
fn move_namespace(
    cx: &Context,
    what: &NamespaceMove,
    merge: bool,
) -> Answer<Result<NamespaceMoved, String>> {
    let session = if merge {
        cx.state.begin_untracked()
    } else {
        None
    };
    let moved = cx.backend.move_namespace(what, merge);
    if let Some(session) = session {
        if matches!(&moved, Ok(Ok(moved)) if moved.duplicates > 0) {
            cx.state.mark_incomplete(cx.backend.store()?, &session);
        }
        cx.state.end_untracked(&session);
    }
    cx.backend.invalidate();
    moved
}

pub fn namespace_rename(args: &Args, cx: &Context) -> Answer<String> {
    let (old, new) = (args.string("old"), args.string("new"));
    names::namespace(&new).map_err(Failure::Known)?;
    (cx.open)()?;
    if let Err(why) = names::namespace(&old) {
        // A name stored before names were checked may still be moved away.
        let stored = |w: &mm_store::write::Writer| w.is_stored_namespace(&old);
        let store = cx.backend.store()?;
        if old.is_empty() || !store.with_writer(stored).map_err(storage)? {
            return Err(Failure::Known(why));
        }
    }
    let what = NamespaceMove::Rename {
        old: old.clone(),
        new: new.clone(),
    };
    let moved = move_namespace(cx, &what, args.flag("merge"))?.map_err(|why| {
        Failure::Known(format!(
            "{why}. Pass merge=True to consolidate into it — the target's description/color are \
             kept, and chunks it already holds are dropped rather than duplicated"
        ))
    })?;
    if moved == NamespaceMoved::default() {
        return Ok(format!("Namespace '{old}' not found — nothing renamed."));
    }
    let detail = match (moved.merged, moved.duplicates) {
        (true, 0) => format!("merged into existing '{new}'"),
        (true, n) => format!(
            "merged into existing '{new}', {n} duplicate chunk(s) dropped (already present in \
             '{new}')"
        ),
        _ if moved.metadata_renamed => "metadata row renamed".into(),
        _ => "no metadata row".into(),
    };
    Ok(format!(
        "Renamed namespace '{old}' -> '{new}' ({} chunks moved, {detail})",
        moved.chunks
    ))
}

pub fn namespace_assign(args: &Args, cx: &Context) -> Answer<String> {
    let to = args.string("namespace");
    names::namespace(&to).map_err(Failure::Known)?;
    let from = args.optional("old_namespace");
    if let Some(from) = &from {
        names::namespace(from).map_err(Failure::Known)?;
    }
    let source_filter = args.optional("source_filter").filter(|f| !f.is_empty());
    if source_filter.is_none() && from.is_none() {
        return Ok(
            "Error: at least one filter (source_filter or old_namespace) is required.".into(),
        );
    }
    (cx.open)()?;
    let mut filters = Vec::new();
    if let Some(filter) = &source_filter {
        filters.push(format!("source={}", str_repr(filter)));
    }
    if let Some(from) = &from {
        filters.push(format!("from={}", str_repr(from)));
    }
    let what = NamespaceMove::Assign {
        to: to.clone(),
        source_filter,
        from,
    };
    let moved = move_namespace(cx, &what, args.flag("merge"))?.map_err(|why| {
        Failure::Known(format!(
            "{why}. Pass merge=True to consolidate deliberately — existing target copies are kept \
             and redundant selected copies are dropped"
        ))
    })?;
    let dropped = match moved.duplicates {
        0 => String::new(),
        n => format!(", {n} duplicate chunk(s) dropped"),
    };
    Ok(format!(
        "Assigned {} chunks to namespace '{to}' ({}){dropped}",
        moved.chunks,
        filters.join(", ")
    ))
}

pub fn namespace_update(args: &Args, cx: &Context) -> Answer<String> {
    let namespace = args.string("namespace");
    names::namespace(&namespace).map_err(Failure::Known)?;
    (cx.open)()?;
    describe(args, cx, &namespace, "mem_ns_update")?;
    Ok(format!("Updated metadata for namespace '{namespace}'"))
}

/// `set_namespace_meta` with the `description` and the `color` of the call.
fn describe(args: &Args, cx: &Context, namespace: &str, surface: &str) -> Answer<()> {
    let (description, color) = (args.optional("description"), args.optional("color"));
    if let Some(color) = color.as_deref().filter(|color| !color.is_empty()) {
        let hex = color.strip_prefix('#').unwrap_or_default();
        let is_hex = hex.bytes().all(|b| b.is_ascii_hexdigit());
        if !matches!(hex.len(), 3 | 4 | 6 | 8) || !is_hex {
            return Err(Failure::Known(format!(
                "Invalid namespace color: {} (expected '#' followed by 3, 4, 6 or 8 hex digits, \
                 or '' to clear)",
                str_repr(color)
            )));
        }
    }
    if let Some(text) = description.as_deref().filter(|text| !text.is_empty()) {
        cx.backend.guard_label(text, surface)?;
    }
    cx.backend
        .store()?
        .describe_namespace(namespace, description.as_deref(), color.as_deref())
        .map_err(storage)
}

pub fn agent_search(args: &Args, cx: &Context) -> Answer<String> {
    let agent = args.optional("agent_id");
    if let Some(agent) = &agent {
        names::agent_id(agent).map_err(Failure::Known)?;
    }
    let shared = args.optional("shared_namespace");
    if let Some(shared) = &shared {
        names::namespace(shared).map_err(Failure::Known)?;
    }
    let layout = args.string("output_format");
    if !["compact", "verbose", "structured"].contains(&layout.as_str()) {
        return Ok(format!("Error: invalid output_format '{layout}'."));
    }
    (cx.open)()?;
    let own = match &agent {
        Some(agent) => Some(format!("{AGENT_PREFIX}{agent}")),
        None => cx.ambient.write_namespace(),
    };
    let include_shared = args.flag("include_shared");
    let shared = shared.as_deref().unwrap_or(SHARED);
    let namespace = match own {
        Some(own) if include_shared => Some(format!("{own},{shared}")),
        Some(own) => Some(own),
        None if include_shared => None,
        None => {
            return Err(Failure::Known(
                "include_shared=False needs a resolved agent: with no agent there is no private \
                 bucket to keep, and dropping the shared one selects nothing at all. Pass \
                 agent_id, start an agent-bound session with mem_session_start, or call \
                 mem_search for an unpinned search."
                    .into(),
            ));
        }
    };
    let top_k = args.int("top_k").as_i64().and_then(|k| k.try_into().ok());
    let request = SearchRequest {
        query: args.string("query"),
        top_k: top_k.ok_or_else(|| Failure::NotServed("top_k is out of range".into()))?,
        namespace,
        record: args.flag("record"),
        ..SearchRequest::default()
    };
    let mut found = cx.backend.search(&request, cx.cancel)?;
    let stats = &found.stats;
    if !stats.dense_suppressed_mismatch {
        found.hints.extend(cx.announce_mismatch()?);
    }
    if layout == "structured" {
        let shown = !found.results.is_empty();
        return format::structured(
            &found.results,
            &Envelope {
                hints: &found.hints,
                score_scale: stats.score_scale.as_deref().filter(|_| shown),
                reranker: stats.reranker_model.as_deref().filter(|_| shown),
                query_run_id: stats.query_run_id.as_deref(),
                recorded: None,
            },
        );
    }
    if found.results.is_empty() {
        return Ok(format!(
            "No results found for agent '{}'.{}",
            agent
                .as_deref()
                .filter(|a| !a.is_empty())
                .unwrap_or("current"),
            hint_tail(&found.hints)
        ));
    }
    let mut out = format::results(&found.results, layout == "verbose")?;
    for hint in &found.hints {
        out += &format!("\n\n({hint})");
    }
    Ok(out)
}

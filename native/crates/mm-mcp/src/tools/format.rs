//! `server/formatters.py`.

use crate::backend::{Answer, display_path, short_path};
use crate::dates::DateTime;
use crate::json::Json;
use crate::text::{head, len, round, tail};
use mm_core::labels::Labels;
use mm_core::model::{Chunk, ChunkMetadata, SearchResult};

pub fn hierarchy(meta: &ChunkMetadata) -> Answer<String> {
    Ok(meta.heading_hierarchy.join(" > ")?)
}

pub fn namespace_badge(meta: &ChunkMetadata) -> String {
    if meta.namespace == "default" {
        String::new()
    } else {
        format!(" [{}]", meta.namespace)
    }
}

pub fn clip(content: &str, limit: usize) -> String {
    let shown = head(content, limit);
    if shown.len() < content.len() {
        format!("{shown}...")
    } else {
        shown.to_owned()
    }
}

pub fn results(found: &[SearchResult], verbose: bool) -> Answer<String> {
    let one = if verbose {
        verbose_result
    } else {
        compact_result
    };
    let parts = found.iter().map(one).collect::<Answer<Vec<_>>>()?;
    Ok(format!(
        "Found {} results:\n\n{}",
        found.len(),
        parts.join("\n\n")
    ))
}

fn compact_result(r: &SearchResult) -> Answer<String> {
    let meta = &r.chunk.metadata;
    let mut header = format!(
        "[{}] {:.2} |{} {}",
        r.rank,
        r.score,
        namespace_badge(meta),
        short_path(&meta.source_file)
    );
    let hierarchy = hierarchy(meta)?;
    if !hierarchy.is_empty() {
        header += &format!(" > {hierarchy}");
    }
    let body = clip(&r.chunk.content, 500);
    Ok(match &r.context {
        Some(c) if !c.window_before.is_empty() || !c.window_after.is_empty() => {
            let mut parts = vec![format!(
                "{header} [{}/{}]",
                c.chunk_position, c.total_chunks_in_file
            )];
            parts.extend(
                c.window_before
                    .iter()
                    .map(|w| format!("...{}", tail(&w.content, 200))),
            );
            parts.push(body);
            parts.extend(
                c.window_after
                    .iter()
                    .map(|w| format!("{}...", head(&w.content, 200))),
            );
            parts.join("\n")
        }
        _ => format!("{header}\n{body}"),
    })
}

fn verbose_result(r: &SearchResult) -> Answer<String> {
    let meta = &r.chunk.metadata;
    let mut header = format!(
        "**[{}]** score={:.4} | id={} |{} {}",
        r.rank,
        r.score,
        r.chunk.id,
        namespace_badge(meta),
        display_path(&meta.source_file)
    );
    let hierarchy = hierarchy(meta)?;
    if !hierarchy.is_empty() {
        header += &format!(" | {hierarchy}");
    }
    let body = format!("```\n{}\n```", clip(&r.chunk.content, 500));
    Ok(match &r.context {
        Some(c) if !c.window_before.is_empty() || !c.window_after.is_empty() => {
            let position = format!("[chunk {}/{}]", c.chunk_position, c.total_chunks_in_file);
            let mut parts = vec![format!("{header} {position}")];
            if !c.window_before.is_empty() {
                parts.push("--- context before ---".into());
            }
            parts.extend(
                c.window_before
                    .iter()
                    .map(|w| format!("...{}", tail(&w.content, 200))),
            );
            parts.push("--- matched ---".into());
            parts.push(body);
            if !c.window_after.is_empty() {
                parts.push("--- context after ---".into());
            }
            parts.extend(
                c.window_after
                    .iter()
                    .map(|w| format!("{}...", head(&w.content, 200))),
            );
            parts.join("\n")
        }
        _ => format!("{header}\n{body}"),
    })
}

type Entry = Vec<(String, Json)>;

fn put(entry: &mut Entry, key: &str, value: Json) {
    entry.push((key.to_owned(), value));
}

fn labels(labels: &Labels) -> Answer<Json> {
    Ok(Json::List(
        labels.values()?.into_iter().map(Json::from).collect(),
    ))
}

fn texts(items: &[String]) -> Json {
    Json::List(items.iter().map(Json::str).collect())
}

fn source_fields(entry: &mut Entry, meta: &ChunkMetadata) -> Answer<()> {
    put(
        entry,
        "source_file",
        Json::str(display_path(&meta.source_file)),
    );
    put(entry, "heading_hierarchy", labels(&meta.heading_hierarchy)?);
    put(entry, "start_line", Json::Int(meta.start_line));
    put(entry, "end_line", Json::Int(meta.end_line));
    if meta.scope != "user" {
        put(entry, "scope", Json::str(&meta.scope));
    }
    for (key, value) in [
        ("valid_from_unix", meta.valid_from_unix),
        ("valid_to_unix", meta.valid_to_unix),
    ] {
        if let Some(at) = value {
            put(entry, key, Json::Int(at));
        }
    }
    Ok(())
}

/// Keys that are present only when the chunk has them.
fn optional_fields(entry: &mut Entry, meta: &ChunkMetadata) {
    if !meta.retrieval_context.is_empty() {
        put(
            entry,
            "retrieval_context",
            Json::str(&meta.retrieval_context),
        );
    }
    if meta.redaction_count != 0 {
        put(entry, "redaction_count", Json::Int(meta.redaction_count));
    }
    if meta.source_read_only {
        put(entry, "source_read_only", Json::Bool(true));
    }
}

#[derive(Default)]
pub struct Envelope<'a> {
    pub hints: &'a [String],
    pub score_scale: Option<&'a str>,
    pub reranker: Option<&'a str>,
    pub query_run_id: Option<&'a str>,
    pub recorded: Option<bool>,
}

pub fn structured(found: &[SearchResult], envelope: &Envelope) -> Answer<String> {
    let entries = found.iter().map(|r| {
        let meta = &r.chunk.metadata;
        let mut entry = Entry::new();
        put(&mut entry, "rank", Json::Int(r.rank as i64));
        put(&mut entry, "score", Json::Float(round(r.score, 4)));
        put(
            &mut entry,
            "source",
            Json::str(short_path(&meta.source_file)),
        );
        put(&mut entry, "hierarchy", Json::str(hierarchy(meta)?));
        put(&mut entry, "namespace", Json::str(&meta.namespace));
        put(&mut entry, "chunk_id", Json::str(&r.chunk.id));
        put(&mut entry, "content", Json::str(&r.chunk.content));
        source_fields(&mut entry, meta)?;
        optional_fields(&mut entry, meta);
        if r.via_session_summary {
            put(&mut entry, "via_session_summary", Json::Bool(true));
        }
        Ok(Json::Dict(entry))
    });
    let mut payload = Entry::new();
    put(
        &mut payload,
        "results",
        Json::List(entries.collect::<Answer<_>>()?),
    );
    for (key, value) in [
        ("score_scale", envelope.score_scale),
        ("reranker", envelope.reranker),
        ("query_run_id", envelope.query_run_id),
    ] {
        if let Some(value) = value {
            put(&mut payload, key, Json::str(value));
        }
    }
    if let Some(recorded) = envelope.recorded {
        put(&mut payload, "recorded", Json::Bool(recorded));
    }
    if !envelope.hints.is_empty() {
        put(&mut payload, "hints", texts(envelope.hints));
    }
    Ok(Json::Dict(payload).dumps(false))
}

/// `created_at.isoformat()`; text that does not parse is shown as stored.
fn isoformat(stored: &str) -> String {
    DateTime::parse(stored).map_or_else(|| stored.to_owned(), |d| d.isoformat())
}

pub fn recall_structured(chunks: &[Chunk], hints: &[String]) -> Answer<String> {
    let entries = chunks.iter().map(|c| {
        let meta = &c.metadata;
        let mut entry = Entry::new();
        put(&mut entry, "chunk_id", Json::str(&c.id));
        put(&mut entry, "namespace", Json::str(&meta.namespace));
        put(
            &mut entry,
            "source",
            Json::str(short_path(&meta.source_file)),
        );
        put(&mut entry, "hierarchy", Json::str(hierarchy(meta)?));
        put(&mut entry, "content", Json::str(&c.content));
        put(
            &mut entry,
            "created_at",
            Json::str(isoformat(&c.created_at)),
        );
        put(&mut entry, "tags", labels(&meta.tags)?);
        source_fields(&mut entry, meta)?;
        optional_fields(&mut entry, meta);
        Ok(Json::Dict(entry))
    });
    let mut payload = Entry::new();
    put(&mut payload, "kind", Json::str("recall"));
    put(
        &mut payload,
        "results",
        Json::List(entries.collect::<Answer<_>>()?),
    );
    if !hints.is_empty() {
        put(&mut payload, "hints", texts(hints));
    }
    Ok(Json::Dict(payload).dumps(false))
}

pub fn recall_compact(chunks: &[Chunk]) -> Answer<Vec<String>> {
    let mut parts = Vec::with_capacity(chunks.len());
    for (i, chunk) in chunks.iter().enumerate() {
        let meta = &chunk.metadata;
        let date = DateTime::parse(&chunk.created_at)
            .map_or_else(|| head(&chunk.created_at, 10).to_owned(), |d| d.date());
        let mut part = format!(
            "**[{}]** {date} |{} {}",
            i + 1,
            namespace_badge(meta),
            display_path(&meta.source_file)
        );
        let hierarchy = hierarchy(meta)?;
        if !hierarchy.is_empty() {
            part += &format!(" | {hierarchy}");
        }
        if !meta.tags.is_empty() {
            part += &format!("  tags: {}", meta.tags.join(", ")?);
        }
        part += &format!("\n```\n{}\n```", clip(&chunk.content, 400));
        parts.push(part);
    }
    Ok(parts)
}

/// The chunk resource's JSON.
pub fn chunk_resource(chunk: &Chunk) -> Answer<String> {
    let meta = &chunk.metadata;
    Ok(Json::dict([
        ("id", Json::str(&chunk.id)),
        ("content", Json::str(&chunk.content)),
        ("retrieval_context", Json::str(&meta.retrieval_context)),
        ("redaction_count", Json::Int(meta.redaction_count)),
        ("source_read_only", Json::Bool(meta.source_read_only)),
        ("source_file", Json::str(&meta.source_file)),
        ("heading_hierarchy", labels(&meta.heading_hierarchy)?),
        ("tags", labels(&meta.tags)?),
        ("namespace", Json::str(&meta.namespace)),
        ("start_line", Json::Int(meta.start_line)),
        ("end_line", Json::Int(meta.end_line)),
        ("created_at", Json::str(isoformat(&chunk.created_at))),
        ("updated_at", Json::str(isoformat(&chunk.updated_at))),
    ])
    .dumps_indented())
}

/// `(max 10,000 characters, got N)` and the like count characters, not bytes.
pub fn over(text: &str, limit: usize) -> Option<usize> {
    let count = len(text);
    (count > limit).then_some(count)
}

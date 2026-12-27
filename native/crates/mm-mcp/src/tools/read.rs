//! `mem_list`, `mem_read`, `mem_stats`, `mem_status`, and the resources over the same reads.

use super::format::hierarchy;
use super::{Context, format, status, within};
use crate::args::Args;
use crate::backend::{Answer, Failure, SourcePageRequest, SourceRow, display_path};
use crate::json::{self, Json};
use crate::text::scrub;

const DEFAULT_LIMIT: i64 = 50;

pub fn list(args: &Args, cx: &Context) -> Answer<String> {
    let limit = match within(args.int("limit"), 1, 500) {
        Ok(limit) => limit,
        Err(given) => {
            return Ok(format!(
                "Error: limit must be between 1 and 500, got {given}."
            ));
        }
    };
    (cx.open)()?;
    let named = |key: &str| args.optional(key).filter(|v| !v.is_empty());
    let cursor = args.optional("cursor");
    let page = cx.backend.source_page(&SourcePageRequest {
        after: cursor.clone(),
        limit: limit as usize,
        source_filter: args.optional("source_filter"),
        namespace: args.optional("namespace"),
        hide_system: true,
    })?;
    if page.rows.is_empty() {
        if cursor.is_some() {
            return Ok("No more files.".into());
        }
        let any = cx.backend.source_page(&SourcePageRequest {
            limit: 1,
            ..Default::default()
        })?;
        let text = if any.rows.is_empty() {
            "No indexed files."
        } else {
            "No files match the filter."
        };
        return Ok(text.into());
    }
    let mut lines: Vec<String> = page.rows.iter().map(source_line).collect();
    let files = page.rows.len();
    let chunks: i64 = page.rows.iter().map(|r| r.chunks).sum();
    if cursor.is_none() && page.next.is_none() {
        lines.insert(0, format!("Indexed files: {files}\n"));
        lines.push(format!("\nTotal: {files} files, {chunks} chunks"));
        return Ok(lines.join("\n"));
    }
    lines.insert(0, format!("Indexed files (page): {files}\n"));
    lines.push(format!("\nPage: {files} files, {chunks} chunks"));
    match page.next {
        None => lines.push("End of list.".into()),
        Some(next) => {
            let mut parts = vec![format!("cursor={}", json::string(&next, true))];
            for key in ["source_filter", "namespace"] {
                parts.extend(named(key).map(|v| format!("{key}={}", json::string(&v, true))));
            }
            if limit != DEFAULT_LIMIT {
                parts.push(format!("limit={limit}"));
            }
            lines.push(format!("More: mem_list({})", parts.join(", ")));
        }
    }
    Ok(lines.join("\n"))
}

fn source_line(row: &SourceRow) -> String {
    let label = match row.namespaces.as_deref() {
        Some(ns) if !ns.is_empty() => format!(" [{ns}]"),
        _ => String::new(),
    };
    let path = display_path(&row.path);
    format!(
        "  {path}  — {} chunks, ~{} tok/chunk{label}",
        row.chunks, row.avg_tokens
    )
}

/// `str(UUID(text))`, or `None` where the constructor raises.
pub fn uuid(text: &str) -> Option<String> {
    let text = text.replace("urn:", "").replace("uuid:", "");
    let hex = text.trim_matches(['{', '}']).replace('-', "");
    if hex.chars().count() != 32 {
        return None;
    }
    // `int(hex, 16)` also takes surrounding space, a plus sign, a prefix and underscores.
    let digits = mm_core::py::strip(&hex);
    let digits = digits.strip_prefix('+').unwrap_or(digits);
    let digits = match digits
        .strip_prefix("0x")
        .or_else(|| digits.strip_prefix("0X"))
    {
        Some(rest) => rest.strip_prefix('_').unwrap_or(rest),
        None => digits,
    };
    if digits.starts_with('_') || digits.ends_with('_') || digits.contains("__") {
        return None;
    }
    let mut value: u128 = 0;
    let mut any = false;
    for c in digits.chars().filter(|c| *c != '_') {
        let digit = c.to_digit(16).or_else(|| crate::text::decimal(c))?;
        value = value << 4 | u128::from(digit);
        any = true;
    }
    let h = format!("{value:032x}");
    any.then(|| {
        format!(
            "{}-{}-{}-{}-{}",
            &h[..8],
            &h[8..12],
            &h[12..16],
            &h[16..20],
            &h[20..]
        )
    })
}

pub fn read(args: &Args, cx: &Context) -> Answer<String> {
    (cx.open)()?;
    let given = args.string("chunk_id");
    let Some(id) = uuid(&given) else {
        return Ok(format!("Error: invalid chunk ID format: {given}"));
    };
    let Some(chunk) = cx.backend.read_chunk(&id)? else {
        return Ok(format!("Chunk {given} not found."));
    };
    let meta = &chunk.metadata;
    let mut parts = vec![
        format!("## Chunk {}", chunk.id),
        format!("- Source: {}", display_path(&meta.source_file)),
        format!("- Lines: {}-{}", meta.start_line, meta.end_line),
    ];
    if !meta.heading_hierarchy.is_empty() {
        parts.push(format!("- Heading: {}", hierarchy(meta)?));
    }
    if !meta.tags.is_empty() {
        parts.push(format!("- Tags: {}", meta.tags.join(", ")?));
    }
    if !meta.namespace.is_empty() {
        parts.push(format!("- Namespace: {}", meta.namespace));
    }
    parts.push(format!("\n---\n\n{}", chunk.content));
    Ok(parts.join("\n"))
}

pub fn stats(cx: &Context) -> Answer<String> {
    (cx.open)()?;
    let totals = cx.backend.totals()?;
    let mut out = format!(
        "Memory index statistics:\n\
         - Stored chunks: {} (held and pending sources included)\n\
         - Stored sources: {}\n\
         - Storage backend: {}",
        totals.chunks, totals.sources, totals.backend
    );
    if let Some(m) = cx.backend.mismatch()? {
        let side = |e: &crate::backend::Embedding| {
            format!(
                "{}/{} ({}d)",
                scrub(&e.provider),
                scrub(&e.model),
                e.dimension
            )
        };
        let fix = match &m.config_fix {
            Some(fix) => format!("To repair, {fix}."),
            None => "Run mem_embedding_reset(mode=\"apply_current\") to repair.".into(),
        };
        out += &format!(
            "\n- Embedding: DEGRADED — stored {} vs configured {}. {fix}",
            side(&m.stored),
            side(&m.configured)
        );
    }
    Ok(out)
}

pub fn status(args: &Args, cx: &Context) -> Answer<String> {
    (cx.open)()?;
    let found = match args.optional("project_dir") {
        Some(dir) => Some(cx.backend.directory_project(&dir)?),
        None => None,
    };
    let mut report = cx.backend.status()?;
    if let Json::Dict(items) = &mut report
        && let Some((_, Json::List(warnings))) = items.iter_mut().find(|(k, _)| k == "warnings")
    {
        warnings.extend((cx.status_warnings)());
    }
    let mut text = status::render(&report, &status::home());
    if let Some(found) = found {
        text += &format!("\n\n{}", status::directory_block(&found));
    }
    Ok(text)
}

const SOURCES: &str = "memtomem://sources";
const SOURCES_MAX: i64 = 500;

/// Why a resource has no content: an unknown address, or a read that failed.
#[derive(Debug, PartialEq)]
pub enum ResourceError {
    /// The JSON-RPC code and message.
    Refused(i64, String),
    Failed(Failure),
}

fn refused(code: i64, text: &str, uri: &str) -> ResourceError {
    ResourceError::Refused(code, format!("{text} {uri}"))
}

const UNKNOWN: (i64, &str) = (-32602, "Unknown resource:");
const NOT_CREATED: (i64, &str) = (-32603, "Error creating resource from template");
const NOT_READ: (i64, &str) = (-32603, "Error reading resource");

/// The text of one resource (server/resources.py).
pub fn resource(uri: &str, cx: &Context) -> Result<String, ResourceError> {
    let template = |(code, text): (i64, &str)| refused(code, text, uri);
    // An exception's text stays on the server; only the kind of read it broke is told.
    let failed = |kind: (i64, &'static str)| {
        move |failure: Failure| match failure {
            Failure::NotServed(_) => ResourceError::Failed(failure),
            other => {
                eprintln!("memtomem: resource {uri}: {}", other.reply());
                refused(kind.0, kind.1, uri)
            }
        }
    };
    let pairs = |items: Vec<(Json, i64)>, key: &str| {
        let rows = items
            .into_iter()
            .map(|(name, count)| Json::dict([(key, name), ("chunks", Json::Int(count))]));
        Json::List(rows.collect()).dumps_indented()
    };
    match uri {
        SOURCES => {
            let page = SourcePageRequest {
                limit: 50,
                hide_system: true,
                ..Default::default()
            };
            return sources(cx, page).map_err(failed(NOT_READ));
        }
        "memtomem://namespaces" => {
            let found = (cx.open)().and_then(|()| cx.backend.namespaces());
            return found
                .map(|names| names.into_iter().map(|(name, n)| (Json::Str(name), n)))
                .map(|names| pairs(names.collect(), "namespace"))
                .map_err(failed(NOT_READ));
        }
        "memtomem://tags" => {
            let found = (cx.open)().and_then(|()| cx.backend.tags());
            return found
                .map(|tags| tags.into_iter().map(|(tag, n)| (Json::from(tag), n)))
                .map(|tags| pairs(tags.collect(), "tag"))
                .map_err(failed(NOT_READ));
        }
        "memtomem://stats" => {
            let found = (cx.open)().and_then(|()| cx.backend.totals());
            let totals = found.map_err(failed(NOT_READ))?;
            return Ok(Json::dict([
                ("total_chunks", Json::Int(totals.chunks)),
                ("total_sources", Json::Int(totals.sources)),
            ])
            .dumps_indented());
        }
        _ => {}
    }
    if let Some(query) = uri.strip_prefix(SOURCES) {
        let given = crate::uri::sources_query(query).ok_or_else(|| template(UNKNOWN))?;
        let limit = match &given.limit {
            None => Json::Int(50),
            Some(text) if crate::uri::is_unsafe(text) => return Err(template(UNKNOWN)),
            Some(text) => crate::args::int_text(text).ok_or_else(|| template(NOT_CREATED))?,
        };
        (cx.open)().map_err(failed(NOT_CREATED))?;
        let Ok(limit) = within(&limit, 1, SOURCES_MAX) else {
            let text = format!(
                "limit must be between 1 and {SOURCES_MAX}, got {}",
                limit.repr()
            );
            return Ok(Json::dict([("error", Json::Str(text))]).dumps(true));
        };
        let page = SourcePageRequest {
            after: given.cursor,
            limit: limit as usize,
            source_filter: None,
            namespace: given.namespace,
            hide_system: true,
        };
        return sources(cx, page).map_err(failed(NOT_CREATED));
    }
    let Some(id) = uri
        .strip_prefix("memtomem://chunks/")
        .and_then(crate::uri::segment)
    else {
        return Err(template(UNKNOWN));
    };
    if crate::uri::is_unsafe(&id) {
        return Err(template(UNKNOWN));
    }
    (cx.open)().map_err(failed(NOT_CREATED))?;
    let canonical = uuid(&id).ok_or_else(|| template(NOT_CREATED))?;
    match cx
        .backend
        .read_chunk(&canonical)
        .map_err(failed(NOT_CREATED))?
    {
        Some(chunk) => format::chunk_resource(&chunk).map_err(failed(NOT_CREATED)),
        None => Ok(Json::dict([("error", Json::Str(format!("Chunk {id} not found")))]).dumps(true)),
    }
}

fn sources(cx: &Context, page: SourcePageRequest) -> Answer<String> {
    (cx.open)()?;
    let found = cx.backend.source_page(&page)?;
    let rows = found.rows.into_iter().map(|row| {
        let text = |v: Option<String>| v.map_or(Json::Null, Json::Str);
        Json::dict([
            ("path", Json::Str(row.path)),
            ("chunks", Json::Int(row.chunks)),
            ("updated", text(row.updated)),
            ("namespaces", text(row.namespaces)),
            ("avg_tokens", Json::Int(row.avg_tokens)),
        ])
    });
    let next = found.next.map(|cursor| {
        let mut uri = format!("{SOURCES}?cursor={}", crate::uri::encode(&cursor));
        if page.limit != 50 {
            uri += &format!("&limit={}", page.limit);
        }
        if let Some(ns) = page.namespace.as_deref().filter(|ns| !ns.is_empty()) {
            uri += &format!("&namespace={}", crate::uri::encode(ns));
        }
        uri
    });
    Ok(Json::dict([
        ("sources", Json::List(rows.collect())),
        ("page_size", Json::Int(page.limit as i64)),
        ("next", next.map_or(Json::Null, Json::Str)),
    ])
    .dumps_indented())
}

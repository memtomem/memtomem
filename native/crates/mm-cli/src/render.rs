//! `render_search_results`: one search in each of the five formats.

use mm_core::labels::LabelError;
use mm_core::model::SearchResult;
use mm_core::paths::py_path;
use mm_core::py;
use mm_core::stats::RetrievalStats;

use crate::click::Format;

const MODIFIER_CAVEAT: &str = "decay/boost stages, when enabled, scale it";

/// What a score on this scale is. A listing that is not ranked gets no caption.
fn scale_note(scale: &str) -> Option<&'static str> {
    Some(match scale {
        "rrf" => "RRF fusion score, not a similarity or a percentage",
        "rerank" => "cross-encoder score; the range is model-dependent",
        "bm25" => "BM25 keyword score, not a similarity or a percentage",
        "dense" => "cosine similarity",
        _ => return None,
    })
}

/// `PureWindowsPath(source).name or source`: the file name, whichever separators the path has.
fn source_name(source: &str) -> &str {
    let drive_end = match source.as_bytes() {
        [letter, b':', ..] if letter.is_ascii_alphabetic() => 2,
        _ => 0,
    };
    let is_separator = |c| matches!(c, '/' | '\\');
    let path = &source[drive_end..];
    let mut parts = path
        .split(is_separator)
        .filter(|part| !matches!(*part, "" | "."));
    // The first two parts of `\\server\share` are its drive.
    let share =
        drive_end == 0 && path.starts_with(is_separator) && path[1..].starts_with(is_separator);
    if share {
        parts.next();
        parts.next();
    }
    parts.next_back().unwrap_or(source)
}

fn heading(result: &SearchResult) -> Result<String, LabelError> {
    result.chunk.metadata.heading_hierarchy.join(" > ")
}

/// The text the format prints on stdout.
pub fn render(
    query: &str,
    format: Format,
    results: &[SearchResult],
    stats: &RetrievalStats,
) -> Result<String, LabelError> {
    Ok(match format {
        Format::Context => context(query, results)?,
        Format::Smart => smart(query, results)?,
        Format::Json => json(results, stats),
        Format::Plain => plain(results),
        Format::Table => table(results, stats),
    })
}

fn context(query: &str, results: &[SearchResult]) -> Result<String, LabelError> {
    if results.is_empty() {
        return Ok(String::new());
    }
    let mut lines = vec![
        format!("## Relevant Memories (query: {query})"),
        String::new(),
    ];
    for r in results {
        let source = py_path(&r.chunk.metadata.source_file);
        let heading = heading(r)?;
        let title = if heading.is_empty() {
            &source
        } else {
            &heading
        };
        lines.push(format!(
            "### [{}] {title} (score: {})",
            r.rank,
            py::fixed(r.score, 3)
        ));
        lines.push(format!("Source: {source}"));
        lines.push(String::new());
        lines.push(py::strip(&r.chunk.content).to_owned());
        lines.push(String::new());
    }
    Ok(lines.join("\n") + "\n")
}

fn smart(query: &str, results: &[SearchResult]) -> Result<String, LabelError> {
    if results.is_empty() {
        return Ok(String::new());
    }
    let mut groups: Vec<(&str, Vec<&SearchResult>)> = Vec::new();
    for r in results {
        let namespace = match r.chunk.metadata.namespace.as_str() {
            "" => "default",
            name => name,
        };
        match groups.iter_mut().find(|(name, _)| *name == namespace) {
            Some((_, group)) => group.push(r),
            None => groups.push((namespace, vec![r])),
        }
    }
    let mut lines = vec![format!("## Memory Context (query: {query})"), String::new()];
    for (namespace, group) in groups {
        lines.push(format!("### [{namespace}]"));
        for r in group {
            let source = py_path(&r.chunk.metadata.source_file);
            let heading = heading(r)?;
            let label = if heading.is_empty() {
                source_name(&source)
            } else {
                &heading
            };
            let tags = r.chunk.metadata.tags.join(", ")?;
            let tags = if tags.is_empty() {
                tags
            } else {
                format!(" `{tags}`")
            };
            let content = if r.rank <= 3 {
                py::strip(&r.chunk.content).to_owned()
            } else {
                format!("{}...", py::strip(py::head(&r.chunk.content, 200)))
            };
            lines.push(format!("- **{label}** ({}){tags}", py::fixed(r.score, 2)));
            lines.push(format!("  {content}"));
            lines.push(String::new());
        }
    }
    Ok(lines.join("\n") + "\n")
}

fn json(results: &[SearchResult], stats: &RetrievalStats) -> String {
    if results.is_empty() {
        return "[]\n".into();
    }
    let mut out = String::from("[");
    for (at, r) in results.iter().enumerate() {
        out.push_str(if at == 0 { "\n  {" } else { ",\n  {" });
        out.push_str(&format!("\n    \"rank\": {},\n    \"score\": ", r.rank));
        py::push_json_float(&mut out, py::round(r.score, 4));
        let mut field = |name: &str, value: &str| {
            out.push_str(&format!(",\n    \"{name}\": "));
            py::push_json_str(&mut out, value, false);
        };
        if let Some(scale) = stats.score_scale {
            field("score_scale", scale);
        }
        if let Some(model) = &stats.reranker_model {
            field("reranker", model);
        }
        field("source", &py_path(&r.chunk.metadata.source_file));
        field("chunk_id", &r.chunk.id);
        field("content", &r.chunk.content);
        field("content_preview", py::head(&r.chunk.content, 200));
        field("retrieval_context", &r.chunk.metadata.retrieval_context);
        out.push_str("\n  }");
    }
    out + "\n]\n"
}

fn plain(results: &[SearchResult]) -> String {
    let mut out = String::new();
    for r in results {
        out += &format!(
            "[{}] {} {}\n{}\n\n",
            r.rank,
            py::fixed(r.score, 4),
            py_path(&r.chunk.metadata.source_file),
            py::head(&r.chunk.content, 200)
        );
    }
    out
}

fn table(results: &[SearchResult], stats: &RetrievalStats) -> String {
    let mut out = format!(
        "{:<6}{:<10}{:<40}Content\n{}\n",
        "Rank",
        "Score",
        "Source",
        "-".repeat(80)
    );
    for r in results {
        let mut source = py_path(&r.chunk.metadata.source_file);
        if source.chars().count() > 38 {
            source = format!("...{}", py::tail(&source, 35));
        }
        out += &format!(
            "{:<6}{:<10}{}{}\n",
            r.rank,
            py::fixed(r.score, 4),
            py::ljust(&source, 40),
            py::head(&r.chunk.content, 60).replace('\n', " ")
        );
    }
    let dense_note = if stats.dense_suppressed_mismatch {
        " (suppressed: embedding mismatch)"
    } else {
        ""
    };
    out += &format!(
        "\n{} BM25 + {} dense{dense_note} → {} results\n",
        stats.bm25_candidates, stats.dense_candidates, stats.final_total
    );
    if let Some(note) = stats.score_scale.and_then(scale_note) {
        out += &format!("Score: {note} ({MODIFIER_CAVEAT})\n");
    }
    out
}

#[cfg(test)]
mod tests {
    use super::source_name;

    #[test]
    fn file_names_split_on_both_separators() {
        for (path, name) in [
            ("/a/b.md", "b.md"),
            ("a\\b.md", "b.md"),
            ("C:\\b.md", "b.md"),
            ("C:", "C:"),
            ("/", "/"),
            ("", ""),
            ("a/.", "a"),
            ("//server/share", "//server/share"),
            ("//server/share/x", "x"),
        ] {
            assert_eq!(source_name(path), name, "{path}");
        }
    }
}

//! `SqliteBackend.rebuild_fts` for the unicode61 tokenizer.

use super::{WriteResult, Writer, fts_source_text};
use rusqlite::params;
use serde_json::Value;

/// `CREATE_CHUNKS_FTS_SQL`.
const CREATE: &str = "CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts \
    USING fts5(content, source_file, tokenize='unicode61', prefix='1 2 3')";

/// `_rebuild_fts_retrieval`.
fn under_headings(content: &str, hierarchy: &str) -> Option<String> {
    let headings: Vec<String> = match serde_json::from_str(hierarchy).ok()? {
        Value::Array(items) => items
            .into_iter()
            .map(|item| match item {
                Value::String(heading) => Some(heading),
                _ => None,
            })
            .collect::<Option<_>>()?,
        Value::Object(items) => items.into_iter().map(|(name, _)| name).collect(),
        Value::String(text) => text.chars().map(String::from).collect(),
        _ => return None,
    };
    (!headings.is_empty()).then(|| format!("{}\n\n{content}", headings.join(" > ")))
}

impl Writer<'_> {
    /// Replaces the keyword index with one of every chunk, and counts them.
    pub fn rebuild_fts(&self) -> WriteResult<usize> {
        self.db.execute_batch("DROP TABLE IF EXISTS chunks_fts")?;
        self.db.execute_batch(CREATE)?;
        let mut read = self.db.prepare(
            "SELECT rowid, content, source_file, heading_hierarchy, retrieval_context FROM chunks",
        )?;
        let mut insert = self
            .db
            .prepare("INSERT INTO chunks_fts(rowid, content, source_file) VALUES (?,?,?)")?;
        let mut rows = read.query([])?;
        let mut total = 0;
        while let Some(row) = rows.next()? {
            let rowid: i64 = row.get(0)?;
            let content: String = row.get(1)?;
            let source: String = row.get(2)?;
            let hierarchy: Option<String> = row.get(3)?;
            let context: Option<String> = row.get(4)?;
            let text = match context.filter(|context| !context.is_empty()) {
                Some(context) => format!("{context}\n\n{content}"),
                None => {
                    under_headings(&content, hierarchy.as_deref().unwrap_or("")).unwrap_or(content)
                }
            };
            insert.execute(params![rowid, text, fts_source_text(&source)])?;
            total += 1;
        }
        Ok(total)
    }
}

impl crate::Store {
    /// The rebuild in a transaction of its own: a pass that fails leaves the index it found.
    pub fn rebuild_fts(&self) -> WriteResult<usize> {
        self.transaction(|writer| writer.rebuild_fts())
    }
}

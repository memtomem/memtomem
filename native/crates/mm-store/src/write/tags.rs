//! Changing a tag on every visible chunk (`services/tag_management.py`). A tag lives in the row
//! only; the files keep theirs.

use super::{WriteError, WriteResult, Writer, now_stamp};
use crate::sql::visible_source;
use mm_core::model::Chunk;
use mm_core::py::push_json_str;
use rusqlite::types::Value;
use rusqlite::{params, params_from_iter};
use std::collections::BTreeSet;

/// `_DRY_RUN_SAMPLE_CAP`.
const SAMPLES: usize = 10;

#[derive(Debug, Clone, Copy)]
pub enum TagChange<'a> {
    Rename {
        old: &'a str,
        new: &'a str,
    },
    Delete {
        tag: &'a str,
    },
    Merge {
        sources: &'a BTreeSet<String>,
        target: &'a str,
    },
}

impl TagChange<'_> {
    fn sources(&self) -> Vec<&str> {
        match *self {
            Self::Rename { old, .. } => vec![old],
            Self::Delete { tag } => vec![tag],
            Self::Merge { sources, .. } => sources.iter().map(String::as_str).collect(),
        }
    }

    /// The tags of a chunk after the change, `None` when it stays as it is.
    fn apply(&self, tags: &[String]) -> Option<Vec<String>> {
        let sources = self.sources();
        if !tags.iter().any(|tag| sources.contains(&tag.as_str())) {
            return None;
        }
        let into = match *self {
            Self::Delete { tag } => {
                return Some(tags.iter().filter(|t| *t != tag).cloned().collect());
            }
            Self::Rename { new, .. } => new,
            Self::Merge { target, .. } => target,
        };
        let new: BTreeSet<&str> = tags
            .iter()
            .map(|tag| match sources.contains(&tag.as_str()) {
                true => into,
                false => tag.as_str(),
            })
            .collect();
        let new: Vec<String> = new.into_iter().map(str::to_owned).collect();
        (matches!(self, Self::Rename { .. }) || new != tags).then_some(new)
    }
}

/// `json.dumps` of a list of texts.
fn dumps(tags: &[String]) -> String {
    let mut out = String::from("[");
    for (i, tag) in tags.iter().enumerate() {
        out.push_str(if i == 0 { "" } else { ", " });
        push_json_str(&mut out, tag, true);
    }
    out.push(']');
    out
}

impl Writer<'_> {
    /// How many visible chunks have one of the tags, and a few of them.
    pub fn preview_tags(&self, change: &TagChange) -> WriteResult<(i64, Vec<Chunk>)> {
        let sources = change.sources();
        let visible = visible_source("chunks.");
        let marks = vec!["?"; sources.len()].join(", ");
        let count = self.db.query_row(
            &format!(
                "SELECT COUNT(*) FROM chunks WHERE EXISTS (SELECT 1 FROM json_each(chunks.tags) \
                 WHERE value IN ({marks})) AND {visible}"
            ),
            params_from_iter(&sources),
            |r| r.get(0),
        )?;
        let mut samples: Vec<Chunk> = Vec::new();
        let (db, columns) = self.reading();
        for tag in sources {
            let query = format!(
                "SELECT * FROM chunks WHERE EXISTS (SELECT 1 FROM json_each(chunks.tags) \
                 WHERE value = ?) AND {visible} ORDER BY created_at DESC, id LIMIT {SAMPLES}"
            );
            for chunk in crate::read::chunks(db, columns, &query, &[Value::Text(tag.into())])? {
                if samples.len() < SAMPLES && samples.iter().all(|s| s.id != chunk.id) {
                    samples.push(chunk);
                }
            }
        }
        Ok((count, samples))
    }

    /// `rename_tag`, `delete_tag` and `merge_tags`: the number of rows written.
    pub fn change_tags(&self, change: &TagChange) -> WriteResult<usize> {
        let sources = change.sources();
        let visible = visible_source("chunks.");
        // Tags are stored escaped, so this finds what Python's finds, wildcards included.
        let wanted = vec!["tags LIKE ?"; sources.len()].join(" OR ");
        let rows: Vec<(i64, Option<String>)> = self
            .db
            .prepare(&format!(
                "SELECT rowid, tags FROM chunks WHERE ({wanted}) AND {visible}"
            ))?
            .query_map(
                params_from_iter(sources.iter().map(|tag| format!("%\"{tag}\"%"))),
                |r| Ok((r.get(0)?, r.get(1)?)),
            )?
            .collect::<Result<_, _>>()?;
        let now = now_stamp();
        let mut write = self.db.prepare(&format!(
            "UPDATE chunks SET tags = ?, updated_at = ? WHERE rowid = ? AND {visible}"
        ))?;
        let mut written = 0;
        for (row, stored) in rows {
            let tags: Vec<String> = serde_json::from_str(stored.as_deref().unwrap_or("[]"))
                .map_err(|_| WriteError::Storage("a stored tag list only Python reads".into()))?;
            if let Some(tags) = change.apply(&tags) {
                written += write.execute(params![dumps(&tags), now, row])?;
            }
        }
        Ok(written)
    }
}

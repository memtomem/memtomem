//! `SqliteBackend._row_to_chunk`: one `chunks` row, with its corrupted fields degraded as there.

use std::collections::HashMap;

use mm_core::model::{Chunk, ChunkMetadata};
use mm_core::paths::py_path;
use rusqlite::Row;
use rusqlite::types::{FromSql, ValueRef};
use serde_json::Value;
use sha2::{Digest, Sha256};

use crate::error::{StoreError, StoreResult};

const CHUNK_TYPES: [&str; 10] = [
    "markdown_section",
    "python_function",
    "python_class",
    "js_function",
    "code_function",
    "code_class",
    "code_block",
    "rst_section",
    "raw_text",
    "procedure",
];

/// Positions of the columns whose order differs between stores (24 and up), by name.
#[derive(Debug, Clone, Default)]
pub(crate) struct Columns {
    pub count: usize,
    late: HashMap<String, usize>,
}

impl Columns {
    pub fn new(names: &[String]) -> Self {
        let late = names
            .iter()
            .enumerate()
            .skip(24)
            .map(|(i, n)| (n.clone(), i))
            .collect();
        Self {
            count: names.len(),
            late,
        }
    }
}

/// `str(UUID(text))`; `None` where the constructor raises.
pub(crate) fn uuid_str(text: &str) -> Option<String> {
    let hex: String = text
        .replace("urn:", "")
        .replace("uuid:", "")
        .trim_matches(['{', '}'])
        .replace('-', "")
        .to_ascii_lowercase();
    if hex.len() != 32 || !hex.bytes().all(|b| b.is_ascii_hexdigit()) {
        return None;
    }
    Some(format!(
        "{}-{}-{}-{}-{}",
        &hex[..8],
        &hex[8..12],
        &hex[12..16],
        &hex[16..20],
        &hex[20..]
    ))
}

/// `sha256(NFC(content))`, the hash a chunk without one is given.
fn content_hash(content: &str) -> String {
    hex(&Sha256::digest(mm_core::py::nfc(content).as_bytes()))
}

pub(crate) fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

enum Decoded {
    Items(Vec<String>),
    /// Python would degrade the field to an empty tuple.
    Corrupt,
    /// Python would carry a value this model has no place for.
    Foreign,
}

/// Whether `json.loads` takes text `serde_json` refuses: `NaN`, the infinities, lone surrogates.
fn python_only_json(raw: &str) -> bool {
    raw.contains("NaN") || raw.contains("Infinity") || raw.contains("\\ud") || raw.contains("\\uD")
}

fn string_items(items: Vec<Value>) -> Decoded {
    let mut out = Vec::with_capacity(items.len());
    for item in items {
        match item {
            Value::String(s) => out.push(s),
            _ => return Decoded::Foreign,
        }
    }
    Decoded::Items(out)
}

fn decode_tags(raw: ValueRef) -> Decoded {
    let ValueRef::Text(raw) = raw else {
        return Decoded::Corrupt;
    };
    match serde_json::from_slice(raw) {
        Ok(Value::Array(items)) => string_items(items),
        Ok(_) => Decoded::Corrupt,
        Err(_) if python_only_json(&String::from_utf8_lossy(raw)) => Decoded::Foreign,
        Err(_) => Decoded::Corrupt,
    }
}

/// `tuple(json.loads(raw))`: a string gives its characters and an object its keys.
fn decode_headings(raw: ValueRef) -> Decoded {
    let ValueRef::Text(raw) = raw else {
        return Decoded::Corrupt;
    };
    match serde_json::from_slice(raw) {
        Ok(Value::Array(items)) => string_items(items),
        Ok(Value::String(s)) => Decoded::Items(s.chars().map(String::from).collect()),
        Ok(Value::Object(map)) => Decoded::Items(map.keys().cloned().collect()),
        Ok(_) => Decoded::Corrupt,
        Err(_) if python_only_json(&String::from_utf8_lossy(raw)) => Decoded::Foreign,
        Err(_) => Decoded::Corrupt,
    }
}

fn items(decoded: Decoded, what: &str) -> StoreResult<Vec<String>> {
    match decoded {
        Decoded::Items(items) => Ok(items),
        Decoded::Corrupt => Ok(Vec::new()),
        Decoded::Foreign => Err(StoreError::NeedsPython(format!(
            "a stored chunk has {what} that are not all text, which only the Python program reads"
        ))),
    }
}

fn get<T: FromSql>(row: &Row, at: usize) -> StoreResult<T> {
    row.get(at).map_err(|e| match e {
        rusqlite::Error::InvalidColumnType(_, name, kind) => StoreError::NeedsPython(format!(
            "a stored chunk holds a {kind} value in {name}, which only the Python program reads"
        )),
        other => other.into(),
    })
}

/// Decodes a row that starts with `chunks.*`.
pub(crate) fn to_chunk(row: &Row, columns: &Columns) -> StoreResult<Chunk> {
    let has = |at: usize| at < columns.count;
    let late = |name: &str| columns.late.get(name).copied();
    let id: String = get(row, 0)?;
    let id = uuid_str(&id)
        .ok_or_else(|| StoreError::Value("badly formed hexadecimal UUID string".into()))?;
    let content: String = get(row, 1)?;
    let mut hash: String = get(row, 2)?;
    if hash.is_empty() {
        hash = content_hash(&content);
    }
    let kind: String = get(row, 5)?;
    let known = CHUNK_TYPES.contains(&kind.as_str());
    let optional = |at: usize| {
        if has(at) {
            get::<Option<i64>>(row, at)
        } else {
            Ok(None)
        }
    };
    let text = |at: usize| {
        if has(at) {
            get::<Option<String>>(row, at)
        } else {
            Ok(None)
        }
    };
    let late_text = |name| late(name).map_or(Ok(None), text);
    let late_int = |name| late(name).map_or(Ok(None), optional);
    Ok(Chunk {
        id,
        content,
        content_hash: hash,
        metadata: ChunkMetadata {
            source_file: py_path(&get::<String>(row, 3)?),
            heading_hierarchy: items(decode_headings(row.get_ref(4)?), "headings")?,
            chunk_type: if known { kind } else { "raw_text".into() },
            start_line: get(row, 6)?,
            end_line: get(row, 7)?,
            language: get(row, 8)?,
            tags: items(decode_tags(row.get_ref(9)?), "tags")?,
            namespace: get(row, 10)?,
            overlap_before: optional(16)?.unwrap_or(0),
            overlap_after: optional(17)?.unwrap_or(0),
            valid_from_unix: optional(19)?,
            valid_to_unix: optional(20)?,
            scope: text(21)?
                .filter(|s| !s.is_empty())
                .unwrap_or_else(|| "user".into()),
            project_root: text(22)?.filter(|s| !s.is_empty()).map(|s| py_path(&s)),
            origin: text(23)?,
            source_span_hash: late_text("source_span_hash")?,
            retrieval_context: late_text("retrieval_context")?.unwrap_or_default(),
            redaction_count: late_int("redaction_count")?.unwrap_or(0),
            source_read_only: late_int("source_read_only")?.unwrap_or(0) != 0,
            ..ChunkMetadata::default()
        },
        created_at: get(row, 11)?,
        updated_at: get(row, 12)?,
    })
}

/// `project_boundary_key`: the digest history rows are isolated by.
pub(crate) fn project_boundary_key(project_root: Option<&str>) -> String {
    let Some(root) = project_root else {
        return "user".into();
    };
    let canonical: String = mm_core::py::nfc(&mm_core::sources::norm_path(root)).into_owned();
    hex(&Sha256::digest(format!("project\0{canonical}").as_bytes()))
}

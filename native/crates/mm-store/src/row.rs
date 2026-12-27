//! `SqliteBackend._row_to_chunk`: one `chunks` row, with its corrupted fields degraded as there.

use std::collections::HashMap;

use mm_core::isotime::{now_us, parse_iso, utc_isoformat};
use mm_core::labels::{Corrupt, LabelError, Labels};
use mm_core::model::{Chunk, ChunkMetadata};
use mm_core::paths::py_path;
use rusqlite::Row;
use rusqlite::types::{FromSql, Type, ValueRef};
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
pub fn uuid_str(text: &str) -> Option<String> {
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

/// The text of a column whose value Python hands to `json.loads`; `None` where that raises what
/// the reader takes for corruption.
fn json_text<'a>(row: &'a Row, at: usize) -> StoreResult<Option<&'a str>> {
    match row.get_ref(at)? {
        ValueRef::Text(raw) => match std::str::from_utf8(raw) {
            Ok(text) => Ok(Some(text)),
            Err(_) => Err(undecodable(row)),
        },
        // `json.loads` takes bytes too, and guesses among UTF-8, 16 and 32.
        ValueRef::Blob(raw) => match std::str::from_utf8(raw) {
            Ok(text) if !text.contains(['\0', '\u{feff}']) => Ok(Some(text)),
            _ => Err(StoreError::NeedsPython(
                "a stored chunk has tags or headings that are bytes, which only the Python \
                 program reads"
                    .into(),
            )),
        },
        _ => Ok(None),
    }
}

/// What `sqlite3` raises for the first column of the row whose text is not UTF-8.
fn undecodable(row: &Row) -> StoreError {
    let names = row.as_ref().column_names();
    for (at, name) in names.enumerate() {
        if let Ok(ValueRef::Text(raw)) = row.get_ref(at)
            && std::str::from_utf8(raw).is_err()
        {
            let text = String::from_utf8_lossy(raw);
            return StoreError::Raised(
                "OperationalError",
                format!("Could not decode to UTF-8 column '{name}' with text '{text}'"),
            );
        }
    }
    StoreError::Raised("OperationalError", "Could not decode to UTF-8".into())
}

/// A timestamp as `isoformat()` prints it once read; one without an offset is UTC. `None` for
/// one that cannot be read.
fn timestamp(row: &Row, at: usize) -> StoreResult<Option<String>> {
    Ok(match row.get_ref(at)? {
        ValueRef::Text(raw) => {
            let text = std::str::from_utf8(raw).map_err(|_| undecodable(row))?;
            parse_iso(text).map(|at| at.isoformat())
        }
        _ => None,
    })
}

/// The tags or headings of a row; none for a corrupted value.
pub(crate) fn labels(
    row: &Row,
    at: usize,
    read: impl Fn(&str) -> Result<Result<Labels, Corrupt>, LabelError>,
) -> StoreResult<Labels> {
    Ok(intact_labels(row, at, read)?.unwrap_or_default())
}

/// [`labels`], or `None` for a value that Python takes for corrupted.
pub(crate) fn intact_labels(
    row: &Row,
    at: usize,
    read: impl Fn(&str) -> Result<Result<Labels, Corrupt>, LabelError>,
) -> StoreResult<Option<Labels>> {
    let Some(json) = json_text(row, at)? else {
        return Ok(None);
    };
    Ok(read(json)?.ok())
}

pub(crate) fn get<T: FromSql>(row: &Row, at: usize) -> StoreResult<T> {
    row.get(at).map_err(|e| match e {
        rusqlite::Error::InvalidColumnType(_, name, kind) => StoreError::NeedsPython(format!(
            "a stored chunk holds a {kind} value in {name}, which only the Python program reads"
        )),
        rusqlite::Error::FromSqlConversionFailure(_, Type::Text, _)
        | rusqlite::Error::Utf8Error(..) => undecodable(row),
        other => other.into(),
    })
}

/// Decodes a row that starts with `chunks.*`.
pub(crate) fn to_chunk(row: &Row, columns: &Columns) -> StoreResult<Chunk> {
    let has = |at: usize| at < columns.count;
    let late = |name: &str| columns.late.get(name).copied();
    let raw_id: String = get(row, 0)?;
    let id = uuid_str(&raw_id)
        .ok_or_else(|| StoreError::Value("badly formed hexadecimal UUID string".into()))?;
    let content: String = get(row, 1)?;
    let mut hash: String = get(row, 2)?;
    if hash.is_empty() {
        hash = content_hash(&content);
    }
    let kind = match row.get_ref(5)? {
        ValueRef::Text(_) => get::<String>(row, 5)?,
        _ => String::new(),
    };
    let known = CHUNK_TYPES.contains(&kind.as_str());
    let mut warnings = Vec::new();
    let mut corrupted = |name: &str| warnings.push(format!("Corrupted {name} for chunk {raw_id}"));
    let headings = intact_labels(row, 4, Labels::read)?;
    if headings.is_none() {
        corrupted("heading_hierarchy");
    }
    let tags = intact_labels(row, 9, Labels::read_array)?;
    if tags.is_none() {
        corrupted("tags");
    }
    let stamps = [timestamp(row, 11)?, timestamp(row, 12)?];
    for (name, stamp) in ["created_at", "updated_at"].into_iter().zip(&stamps) {
        if stamp.is_none() {
            corrupted(name);
        }
    }
    if !known {
        let at = usize::from(headings.is_none());
        let text = format!("Unknown chunk_type '{kind}' for chunk {raw_id}");
        warnings.insert(at, text);
    }
    let [created_at, updated_at] =
        stamps.map(|stamp| stamp.unwrap_or_else(|| utc_isoformat(now_us())));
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
            heading_hierarchy: headings.unwrap_or_default(),
            chunk_type: if known { kind } else { "raw_text".into() },
            start_line: get(row, 6)?,
            end_line: get(row, 7)?,
            language: get(row, 8)?,
            tags: tags.unwrap_or_default(),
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
        created_at,
        updated_at,
        warnings,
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

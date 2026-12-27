//! `memtomem.chunking` and the chunk half of `IndexEngine.chunk_content`.

pub mod bounded;
pub mod code;
mod ctype;
pub mod frontmatter;
pub mod languages;
pub mod markdown;
pub mod postprocess;
pub mod python_ast;
pub mod rst;
pub mod structured;

use crate::text::pyval::ParseError;
use crate::text::{FileName, content_hash, newlines};
use std::sync::atomic::{AtomicU64, Ordering};

/// Why a file has no chunks here.
#[derive(Debug, Clone, PartialEq, thiserror::Error)]
pub enum ChunkError {
    /// Python has an answer that this port does not reproduce: let Python index the file.
    #[error("not supported by the native indexer: {0}")]
    Unsupported(String),
    /// Python fails on this file too.
    #[error("{0}")]
    Failed(String),
}

impl From<ParseError> for ChunkError {
    fn from(e: ParseError) -> Self {
        ChunkError::Unsupported(match e {
            ParseError::Unsupported(what) => what.to_string(),
            ParseError::Raised | ParseError::Invalid => "a value Python fails to read".to_string(),
        })
    }
}

pub type Chunked<T> = Result<T, ChunkError>;

/// The fields of `IndexingConfig` that decide chunk boundaries and contents.
#[derive(Debug, Clone, PartialEq)]
pub struct ChunkOptions {
    pub max_chunk_tokens: usize,
    pub min_chunk_tokens: usize,
    pub target_chunk_tokens: usize,
    pub chunk_overlap_tokens: usize,
    pub paragraph_split_threshold: usize,
    pub hard_max_chunk_tokens: usize,
    pub chunk_context_tokens: usize,
    pub chunk_model_tokens: usize,
    pub chunk_input_prefix: String,
    /// `structured_chunk_mode == "recursive"`.
    pub recursive_structured: bool,
    /// Normalised, as the config validator leaves them.
    pub supported_extensions: Vec<String>,
}

impl Default for ChunkOptions {
    fn default() -> Self {
        ChunkOptions {
            max_chunk_tokens: 512,
            min_chunk_tokens: 128,
            target_chunk_tokens: 384,
            chunk_overlap_tokens: 0,
            paragraph_split_threshold: 800,
            hard_max_chunk_tokens: 0,
            chunk_context_tokens: 512,
            chunk_model_tokens: 8192,
            chunk_input_prefix: String::new(),
            recursive_structured: false,
            supported_extensions: languages::default_supported_extensions(),
        }
    }
}

/// A chunk before it has an id: `Chunk` with the `ChunkMetadata` fields a chunker sets.
#[derive(Debug, Clone, PartialEq)]
pub struct Draft {
    pub content: String,
    pub content_hash: String,
    /// Source line of each content line: negative when borrowed from a neighbour, 0 when the
    /// file does not hold it. `None` reads the body as its span, line for line.
    pub line_map: Option<Vec<i64>>,
    pub heading_hierarchy: Vec<String>,
    pub chunk_type: &'static str,
    pub start_line: i64,
    pub end_line: i64,
    pub language: String,
    pub tags: Vec<String>,
    pub overlap_before: i64,
    pub overlap_after: i64,
    pub parent_context: String,
    pub file_context: String,
    pub valid_from_unix: Option<i64>,
    pub valid_to_unix: Option<i64>,
    pub source_span_hash: Option<String>,
    pub retrieval_context: String,
    pub source_read_only: bool,
    /// Microseconds since the epoch, from the entry's `> created:` line.
    pub entry_created_at: Option<i64>,
    pub made: Made,
}

/// The place of a chunk among those this process made. Python dates a chunk when it makes the
/// object, so the chunks of one file differ in time in the order they were cut, merged and split,
/// and a recall lists them in it.
#[derive(Debug, Clone, Copy)]
pub struct Made(pub u64);

impl Made {
    fn now() -> Made {
        static COUNT: AtomicU64 = AtomicU64::new(0);
        Made(COUNT.fetch_add(1, Ordering::Relaxed))
    }
}

/// It says nothing about what a chunk holds.
impl PartialEq for Made {
    fn eq(&self, _: &Made) -> bool {
        true
    }
}

pub const RAW_TEXT: &str = "raw_text";

impl Draft {
    pub fn new(content: String, start_line: usize, end_line: usize) -> Draft {
        Draft {
            content_hash: content_hash(&content),
            content,
            line_map: None,
            heading_hierarchy: Vec::new(),
            chunk_type: RAW_TEXT,
            start_line: start_line as i64,
            end_line: end_line as i64,
            language: "en".to_string(),
            tags: Vec::new(),
            overlap_before: 0,
            overlap_after: 0,
            parent_context: String::new(),
            file_context: String::new(),
            valid_from_unix: None,
            valid_to_unix: None,
            source_span_hash: None,
            retrieval_context: String::new(),
            source_read_only: false,
            entry_created_at: None,
            made: Made::now(),
        }
    }

    /// The same metadata over another body.
    pub fn with_content(&self, content: String) -> Draft {
        Draft {
            content_hash: content_hash(&content),
            content,
            line_map: None,
            made: Made::now(),
            ..self.clone()
        }
    }

    pub fn source_line_map(&self) -> Vec<i64> {
        if let Some(map) = &self.line_map {
            return map.clone();
        }
        let count = newlines(&self.content) as i64 + 1;
        if self.start_line >= 1 {
            (self.start_line..self.start_line + count).collect()
        } else {
            vec![0; count as usize]
        }
    }

    /// The text that is embedded and keyword-indexed.
    pub fn retrieval_content(&self) -> String {
        if !self.retrieval_context.is_empty() {
            return format!("{}\n\n{}", self.retrieval_context, self.content);
        }
        if self.heading_hierarchy.is_empty() {
            return self.content.clone();
        }
        format!("{}\n\n{}", self.heading_hierarchy.join(" > "), self.content)
    }
}

/// `ChunkerRegistry.get(suffix) is not None`.
pub fn is_registered(suffix: &str, options: &ChunkOptions) -> bool {
    let ext = suffix.to_lowercase();
    if languages::never_indexed(&ext) {
        return false;
    }
    matches!(
        ext.as_str(),
        ".md" | ".markdown" | ".json" | ".yaml" | ".yml" | ".toml" | ".rst"
    ) || languages::is_code(&ext)
        || options.supported_extensions.contains(&ext)
}

/// Whether the registry gives the suffix to the Markdown chunker.
pub fn is_markdown(suffix: &str) -> bool {
    matches!(suffix.to_lowercase().as_str(), ".md" | ".markdown")
}

/// `IndexEngine.active_extensions`: what a directory walk picks up.
pub fn is_active(suffix: &str, options: &ChunkOptions) -> bool {
    let ext = suffix.to_lowercase();
    !languages::never_indexed(&ext) && options.supported_extensions.contains(&ext)
}

/// `ChunkerRegistry.chunk_file`.
fn chunk_registered(file: &FileName, content: &str, o: &ChunkOptions) -> Chunked<Vec<Draft>> {
    let ext = file.suffix_lower();
    if !is_registered(&file.suffix, o) || crate::text::is_blank(content) {
        return Ok(Vec::new());
    }
    match ext.as_str() {
        ".md" | ".markdown" => markdown::chunk_file(file, content, o),
        ".json" | ".yaml" | ".yml" | ".toml" => structured::chunk_file(file, content, o),
        ".rst" => Ok(rst::chunk_file(file, content)),
        _ => code::chunk_file(file, content, o),
    }
}

/// `IndexEngine._chunk_projected_content`. `budget` is present when `hard_max_chunk_tokens` is set.
pub fn chunk_text(
    file: &FileName,
    content: &str,
    o: &ChunkOptions,
    budget: Option<&bounded::TokenBudget>,
) -> Chunked<Vec<Draft>> {
    let ext = file.suffix_lower();
    if let Some(budget) = budget {
        if languages::is_code(&ext) {
            return bounded::chunk_code(file, content, o, budget);
        }
        if ext == ".json" {
            return bounded::chunk_json(file, content, o, budget);
        }
    }
    let chunks = chunk_registered(file, content, o)?;
    let chunks = postprocess::merge_short_chunks(
        chunks,
        o.min_chunk_tokens,
        o.max_chunk_tokens,
        o.target_chunk_tokens,
    );
    let chunks = postprocess::add_overlap(chunks, o.chunk_overlap_tokens);
    match budget {
        Some(budget) => bounded::bound_chunks(file, chunks, budget, false),
        None => Ok(chunks),
    }
}

/// Why [`chunk_content`] leaves the text to Python, if it does. Reading a tokenizer costs more
/// than everything else a hook does, so no tokens are counted for the kinds of file whose answer
/// does not depend on them.
pub fn refusal(
    file: &FileName,
    content: &str,
    o: &ChunkOptions,
    budget: Option<&bounded::TokenBudget>,
) -> Option<String> {
    let ext = file.suffix_lower();
    let tried = match budget {
        Some(_) if languages::is_code(&ext) => bounded::code_refusal(&ext, content),
        Some(budget) if ext == ".json" => bounded::chunk_json(file, content, o, budget).map(drop),
        _ => chunk_registered(file, content, o).map(drop),
    };
    match tried {
        Err(ChunkError::Unsupported(why)) => Some(why),
        _ => None,
    }
}

/// `IndexEngine.chunk_content`, minus masking, which ships disabled. `read_only_root` says the
/// file is under a configured read-only directory.
pub fn chunk_content(
    file: &FileName,
    content: &str,
    o: &ChunkOptions,
    budget: Option<&bounded::TokenBudget>,
    read_only_root: bool,
) -> Chunked<Vec<Draft>> {
    let mut chunks = chunk_text(file, content, o, budget)?;
    postprocess::bind_source_spans(&mut chunks, content, read_only_root);
    Ok(postprocess::drop_storage_key_copies(chunks))
}

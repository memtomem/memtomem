//! The core tools. Each takes checked arguments and answers with the text Python answers with.

pub mod add;
pub mod format;
mod index;
pub mod meta;
mod read;
mod search;
pub mod status;

use crate::args::Args;
use crate::backend::{Answer, Backend, Cancel, Mismatch};
use crate::json::Json;
use std::sync::atomic::{AtomicBool, Ordering};

/// What a tool call runs against.
pub struct Context<'a> {
    pub backend: &'a dyn Backend,
    pub cancel: &'a Cancel,
    /// Opens the store on first use, after the lifecycle barrier.
    pub open: &'a dyn Fn() -> Answer<()>,
    /// The dimension notice is given once per process.
    pub mismatch_announced: &'a AtomicBool,
    /// Lines that say what this server does not do in the background.
    pub status_warnings: &'a dyn Fn() -> Vec<Json>,
}

impl Context<'_> {
    /// `_announce_dim_mismatch_once`.
    fn announce_mismatch(&self) -> Answer<Option<String>> {
        let Some(found) = self.backend.mismatch()? else {
            return Ok(None);
        };
        let first = !self.mismatch_announced.swap(true, Ordering::SeqCst);
        Ok(first.then(|| mismatch_note(&found)))
    }
}

fn embedding(e: &crate::backend::Embedding) -> String {
    format!("{}/{} ({}d)", e.provider, e.model, e.dimension)
}

/// `_dim_mismatch_hint`.
fn mismatch_note(m: &Mismatch) -> String {
    let kind = if m.changed_while_open {
        "settings"
    } else {
        "dimension"
    };
    let reset = "`uv run mm embedding-reset --mode apply-current`";
    format!(
        "Note: embedding {kind} mismatch — DB stored {}, config uses {}. Semantic search falls \
         back to BM25 until resolved. Fix: {} (see docs/guides/configuration.md#reset-flow).",
        embedding(&m.stored),
        embedding(&m.configured),
        m.config_fix.as_deref().unwrap_or(reset),
    )
}

/// `_check_embedding_mismatch`: why nothing can be indexed.
pub fn mismatch_block(m: &Mismatch) -> String {
    let fix = match &m.config_fix {
        Some(fix) => format!("To fix it, {fix}.\n"),
        None => "Run 'mm embedding-reset --mode apply-current' (CLI) \
                 or mem_embedding_reset(mode=\"apply_current\") (MCP) to reset DB.\n"
            .to_owned(),
    };
    format!(
        "Embedding mismatch detected — indexing blocked.\n  DB stored:  {}\n  Config:     {}\n{fix}\
         See docs/guides/configuration.md#reset-flow for the full flow.",
        embedding(&m.stored),
        embedding(&m.configured),
    )
}

/// An integer argument inside `min..=max`, or its text for the refusal.
fn within(value: &Json, min: i64, max: i64) -> Result<i64, String> {
    match value.as_i64() {
        Some(i) if (min..=max).contains(&i) => Ok(i),
        _ => Err(value.repr()),
    }
}

/// The tail that carries hints under compact text.
fn hint_tail(hints: &[String]) -> String {
    if hints.is_empty() {
        return String::new();
    }
    let lines: Vec<String> = hints.iter().map(|h| format!("({h})")).collect();
    format!("\n\n{}", lines.join("\n"))
}

/// Run a core tool other than `mem_do`. `None` when `name` is not one.
pub fn call(name: &str, args: &Args, cx: &Context) -> Option<Answer<String>> {
    Some(match name {
        "mem_search" => search::search(args, cx),
        "mem_recall" => search::recall(args, cx),
        "mem_list" => read::list(args, cx),
        "mem_read" => read::read(args, cx),
        "mem_stats" => read::stats(cx),
        "mem_status" => read::status(args, cx),
        "mem_index" => index::index(args, cx),
        "mem_add" => add::add(args, cx),
        _ => return None,
    })
}

pub use read::{ResourceError, resource};

//! The core tools. Each takes checked arguments and answers with the text Python answers with.

pub mod add;
mod admin;
mod change;
pub mod format;
mod index;
mod library;
mod listing;
pub mod meta;
mod read;
mod search;
mod session;
pub mod status;
mod tags;
mod temporal;

use crate::args::Args;
use crate::backend::{Answer, Backend, Cancel, Failure, Mismatch};
use crate::json::Json;
use crate::names;
use crate::state::{Ambient, State};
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
    pub state: &'a State,
    /// The state this call runs under.
    pub ambient: &'a Ambient,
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

/// `writable_namespace_arg`.
fn writable_namespace(args: &Args) -> Answer<Option<String>> {
    let given = args.optional("namespace").filter(|name| !name.is_empty());
    if let Some(name) = &given {
        names::writable(name).map_err(Failure::Known)?;
    }
    Ok(given)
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

type Action = fn(&Args, &Context) -> Answer<String>;

/// The `mem_do` actions this server has.
const ACTIONS: &[(&str, Action)] = &[
    ("activity", temporal::activity),
    ("batch_add", change::batch_add),
    ("delete", change::delete),
    ("edit", change::edit),
    ("config", admin::config),
    ("agent_register", library::agent_register),
    ("agent_search", library::agent_search),
    ("entity_search", listing::entity_search),
    ("expand", library::expand),
    ("importance_scan", listing::importance_scan),
    ("increment_access", library::increment_access),
    ("link", library::link),
    ("ns_assign", library::namespace_assign),
    ("ns_delete", library::namespace_delete),
    ("ns_get", |_, cx| session::namespace_get(cx)),
    ("ns_list", |_, cx| session::namespace_list(cx)),
    ("ns_rename", library::namespace_rename),
    ("ns_set", session::namespace_set),
    ("ns_update", library::namespace_update),
    ("policy_delete", listing::policy_delete),
    ("policy_list", listing::policy_list),
    ("project_bind", session::project_bind),
    ("related", library::related),
    ("schedule_delete", listing::schedule_delete),
    ("schedule_list", |_, cx| listing::schedule_list(cx)),
    ("scratch_get", session::scratch_get),
    ("scratch_set", session::scratch_set),
    ("search_feedback", library::search_feedback),
    ("search_history", library::search_history),
    ("search_suggest", library::search_suggest),
    ("session_end", session::end),
    ("session_list", session::list),
    ("session_start", session::start),
    ("tag_delete", tags::delete),
    ("tag_list", |_, cx| library::tag_list(cx)),
    ("tag_merge", tags::merge),
    ("tag_rename", tags::rename),
    ("timeline", temporal::timeline),
    ("unlink", library::unlink),
    ("update_coverage", admin::update_coverage),
    ("version", |_, cx| admin::version(cx)),
];

pub fn is_native(action: &str) -> bool {
    ACTIONS.iter().any(|(name, _)| *name == action)
}

pub fn action(name: &str, args: &Args, cx: &Context) -> Option<Answer<String>> {
    let (_, run) = ACTIONS.iter().find(|(own, _)| *own == name)?;
    Some(run(args, cx))
}

pub use read::{ResourceError, resource};

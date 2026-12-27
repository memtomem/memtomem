//! Adding one entry (`mem_add`, `mm add`): the gates, the append and the re-index after it.
//!
//! The order is what makes a crash safe. Everything that can refuse comes first, then the claim
//! on the idempotency key, then the append in one `write`, then the index, then the ledger's
//! result. A process that dies before the append has changed nothing; one that dies after it
//! leaves the claim pending, so a retry with the key is told to wait instead of appending twice.
//!
//! A write this program cannot make exactly as Python does ends in [`Failed::NeedsPython`], and
//! nothing is in the file or the ledger then.

mod batch;
pub mod cli;
mod entry;
mod file;
pub mod rewrite;
mod similar;
pub mod summary;
mod tier;
mod write;

use crate::engine::{Attribution, Engine};
use entry::{Entry, NoTemplate};
use mm_core::config::Sections;
use mm_core::error::CoreError;
use mm_core::isotime;
use mm_core::paths::Env;
use mm_core::project_context::resolve_project_context_root;
use mm_core::py;
use mm_store::Store;
use mm_store::write::WriteError;
use std::path::{Path, PathBuf};
use std::sync::atomic::AtomicBool;
use tier::Tiers;

pub use batch::{BatchRequest, Item};
pub use file::Identity;
use write::{Job, Surface, Target};

/// The arguments of `mem_add`. `namespace` has passed `writable_namespace_arg`.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct AddRequest {
    pub content: String,
    pub title: Option<String>,
    pub tags: Vec<String>,
    pub file: Option<String>,
    pub namespace: Option<String>,
    pub template: Option<String>,
    pub force_unsafe: bool,
    /// `user`, `project_shared` or `project_local`.
    pub scope: String,
    pub confirm_project_shared: bool,
    pub idempotency_key: Option<String>,
    pub allow_namespace_mix: bool,
}

/// A write that landed.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Added {
    pub target: String,
    /// How many entries a batch had, and how many of them had something to write.
    pub batch: Option<(usize, usize)>,
    /// The namespace the entry was stored under.
    pub namespace: String,
    pub indexed_chunks: usize,
    /// The stored chunks describe the file as this write left it.
    pub indexed: bool,
    pub entry_chunk_ids: Vec<String>,
    pub attribution: Attribution,
    /// Facts of the write that follow the counts: an exclusion, a relink or an open fence.
    pub notices: Vec<String>,
    /// Near-duplicates, best first: the dense score and the chunk's content.
    pub similar: Vec<(f64, String)>,
    /// Every chunk the re-index of the file made.
    pub new_chunk_ids: Vec<String>,
    /// `write_contexts` of the re-index.
    pub contexts: Vec<(String, String)>,
    /// The chunks hold more or less than this entry (`_flag_imprecise_write`).
    pub imprecise: bool,
}

impl Added {
    /// The part of the reply that the ledger keeps for a replay.
    pub fn base_reply(&self) -> String {
        if let Some((given, written)) = self.batch {
            let mut out = format!(
                "Batch add complete ({given} entries) → {}\n- Namespace: {}\n- Chunks indexed: {}",
                self.target, self.namespace, self.indexed_chunks
            );
            if given > written {
                out += &format!("\n- Skipped: {} entries (empty content)", given - written);
            }
            for notice in &self.notices {
                out += &format!("\n- {notice}");
            }
            return out;
        }
        let count = self.entry_chunk_ids.len();
        let chunks = match (self.indexed, self.attribution) {
            (false, _) => "unknown (this write did not index the file)".to_owned(),
            (true, Attribution::Exact) => count.to_string(),
            (true, Attribution::Merged) => {
                format!("{count} (shares its first chunk with text before the entry)")
            }
            (true, Attribution::Unverified) => "unknown".to_owned(),
        };
        let mut out = format!(
            "Memory added to {0}\n- Namespace: {1}\n- Chunks indexed: {2}\n- Entry chunks: \
             {chunks}\n- File: {0}",
            self.target, self.namespace, self.indexed_chunks
        );
        for notice in &self.notices {
            out += &format!("\n- {notice}");
        }
        out
    }
}

/// The answer to a call that ended as Python's returns.
#[derive(Debug, Clone, PartialEq)]
pub enum Outcome {
    Added(Added),
    /// The whole reply, prefix included. Nothing was written, unless it says so.
    Refused(String),
    /// The ledger already held a result for the key. The caller adds the replay marker.
    Replayed(String),
}

/// A call without an answer.
#[derive(Debug, Clone, PartialEq)]
pub enum Failed {
    /// Nothing was written and no claim is left: the Python program can make this write.
    NeedsPython(String),
    /// Python raises `class` too. The entry may be in the file, so nobody may repeat the call.
    Raised { class: String, message: String },
    /// Cancelled before anything was written.
    Cancelled,
}

/// How a step ends the call.
enum Halt {
    /// Refused before the claim, without the `Error: ` prefix. With a key, the ledger is asked
    /// first: the key may be held by a call on another file.
    Refuse {
        text: String,
        /// The text is the only report of something the refusal did.
        effect: bool,
    },
    /// The whole reply to a call that wrote nothing.
    Refused(String),
    /// What the ledger holds for the key.
    Replayed(String),
    Fail(Failed),
    NeedsPython(String),
}

impl Halt {
    fn refuse(text: impl Into<String>) -> Self {
        Self::Refuse {
            text: text.into(),
            effect: false,
        }
    }

    fn end(text: impl std::fmt::Display) -> Self {
        Self::Refused(format!("Error: {text}"))
    }
}

/// Raised in Python before anything is written, with a text that is Python's to choose.
impl From<CoreError> for Halt {
    fn from(e: CoreError) -> Self {
        Self::NeedsPython(e.to_string())
    }
}

impl From<WriteError> for Halt {
    fn from(e: WriteError) -> Self {
        Self::NeedsPython(e.to_string())
    }
}

fn outcome(done: Result<Added, Halt>) -> Result<Outcome, Failed> {
    match done {
        Ok(added) => Ok(Outcome::Added(added)),
        Err(Halt::Refused(text)) => Ok(Outcome::Refused(text)),
        Err(Halt::Replayed(stored)) => Ok(Outcome::Replayed(stored)),
        Err(Halt::Refuse { text, .. }) => Ok(Outcome::Refused(format!("Error: {text}"))),
        Err(Halt::Fail(failed)) => Err(failed),
        Err(Halt::NeedsPython(why)) => Err(Failed::NeedsPython(why)),
    }
}

/// What an entry takes from outside its arguments.
#[derive(Clone, Copy)]
pub struct Sources {
    /// Microseconds since 1970, UTC.
    pub now_us: fn() -> i64,
    /// A fresh UUID in hex.
    pub unique: fn() -> Result<String, String>,
}

impl Default for Sources {
    fn default() -> Self {
        Self {
            now_us: isotime::now_us,
            unique: || {
                let mut b = [0u8; 16];
                getrandom::fill(&mut b).map_err(|e| format!("no random source: {e}"))?;
                b[6] = b[6] & 0x0f | 0x40;
                b[8] = b[8] & 0x3f | 0x80;
                Ok(b.iter().map(|b| format!("{b:02x}")).collect())
            },
        }
    }
}

/// Adds entries to one open store. Several threads may each have their own over the same store.
pub struct Adder<'a> {
    pub env: &'a Env,
    pub config: &'a Sections,
    pub store: &'a Store,
    pub engine: &'a Engine<'a>,
    /// The file the engine's token budget was read from.
    pub tokenizer: Option<&'a Path>,
    pub sources: Sources,
    /// Set from elsewhere, it stops a call that has not written yet.
    pub cancel: Option<&'a AtomicBool>,
    /// The project this process is bound to, in place of the working directory's.
    pub bound: Option<&'a Path>,
    /// Is set once the entry is in the file, whatever happens after that.
    pub appended: Option<&'a AtomicBool>,
}

const MAX_CONTENT_LENGTH: usize = 100_000;
const MAX_KEY_LENGTH: usize = 256;

impl Adder<'_> {
    pub(crate) fn project(&self) -> Result<Option<PathBuf>, CoreError> {
        if let Some(bound) = self.bound {
            return Ok(Some(bound.to_owned()));
        }
        let dirs = &self.config.indexing.project_memory_dirs;
        resolve_project_context_root(self.env, dirs, None)
    }

    fn today(&self) -> String {
        let seconds = (self.sources.now_us)().div_euclid(1_000_000);
        isotime::utc_isoformat_seconds(seconds)[..10].to_owned()
    }

    /// `_mem_add_core`, for `mem_add`. What Python logs as warnings is added to `log`.
    pub fn add(&self, request: &AddRequest, log: &mut Vec<String>) -> Result<Outcome, Failed> {
        let key = request.idempotency_key.as_deref();
        outcome(self.settled(Surface::Mcp, key, self.add_or_halt(request, log)))
    }

    fn add_or_halt(&self, request: &AddRequest, log: &mut Vec<String>) -> Result<Added, Halt> {
        let key = request.idempotency_key.as_deref();
        if let Some(key) = key {
            if py::strip(key).is_empty() {
                return Err(Halt::end("idempotency_key must be non-empty."));
            }
            let length = key.chars().count();
            if length > MAX_KEY_LENGTH {
                return Err(Halt::end(format!(
                    "idempotency_key too long (max {MAX_KEY_LENGTH} chars, got {length})."
                )));
            }
        }
        if py::strip(&request.content).is_empty() {
            return Err(Halt::end("content cannot be empty."));
        }
        if request.content.chars().count() > MAX_CONTENT_LENGTH {
            return Err(Halt::end("content too large (max 100,000 characters)."));
        }
        let webhook = &self.config.webhook;
        if webhook.enabled && webhook.events.iter().any(|event| event == "add") {
            return Err(Halt::NeedsPython("webhooks".into()));
        }
        if let Some(key) = key
            && let Some(stored) = self.store.ledger_result(Surface::Mcp.ledger(), key)?
        {
            return Err(Halt::Replayed(stored));
        }
        if self.store.embedding_mismatch().is_some() {
            return Err(Halt::NeedsPython(
                "the store's embedding settings differ from the configured ones".into(),
            ));
        }

        let tiers = Tiers::new(self.env, &self.config.indexing);
        let today = self.today();
        let asked = request.scope.as_str();
        let explicit = self.explicit(&tiers, request.file.as_deref(), asked)?;
        let (scope, mut project) = match &explicit {
            Some((_, (scope, project))) => (*scope, project.as_ref().map(PathBuf::from)),
            None => (asked, None),
        };
        if scope == "project_shared" && !request.confirm_project_shared {
            let hint = if scope == asked {
                String::new()
            } else {
                let project = project.as_deref().unwrap_or(Path::new("None"));
                format!(
                    " (scope inferred from file= path; the target directory is a registered \
                     project_shared tier under {})",
                    project.display()
                )
            };
            return Err(Halt::refuse(format!(
                "scope='project_shared' writes to a git-tracked directory. Pass \
                 confirm_project_shared=True to proceed.{hint}"
            )));
        }

        // A template puts the title into its own heading, so it is rendered before the guard
        // reads the entry.
        let mut content = request.content.clone();
        let mut title = request.title.as_deref();
        if let Some(name) = request.template.as_deref().filter(|name| !name.is_empty()) {
            content = match entry::render_template(name, &content, title, &today) {
                Ok(content) => content,
                Err(NoTemplate::Unknown(text)) => return Err(Halt::refuse(text)),
                Err(NoTemplate::NeedsPython(why)) => return Err(Halt::NeedsPython(why)),
            };
            title = None;
        }
        let entry = Entry {
            content: &content,
            title,
            tags: &request.tags,
        };
        let inferred = if scope == asked { "False" } else { "True" };
        let bypassed = write::guard(
            Surface::Mcp,
            entry,
            request.force_unsafe,
            scope,
            &[
                (
                    "namespace",
                    request.namespace.as_deref().unwrap_or_default(),
                ),
                ("file", request.file.as_deref().unwrap_or_default()),
                ("scope", scope),
                ("scope_inferred_from_path", inferred),
            ],
            log,
        )?;

        let target = match explicit {
            Some((path, _)) => Target::Chosen(path),
            None => {
                let (base, of) = self.day_base(&tiers, scope)?;
                project = of;
                Target::DayFile { base, date: today }
            }
        };
        let job = Job {
            surface: Surface::Mcp,
            entries: &[entry],
            given: 1,
            scope,
            target,
            namespace: request.namespace.as_deref().filter(|ns| !ns.is_empty()),
            allow_mix: request.allow_namespace_mix,
            bypassed,
            key,
        };
        let mut added = self.write(&job, &tiers, log)?.added;
        if content.chars().count() > 20 {
            let project = project.map_or_else(|| self.project(), |root| Ok(Some(root)));
            let found = project
                .map_err(|e| e.to_string())
                .and_then(|root| self.similar(&content, &added.new_chunk_ids, root.as_deref()));
            match found {
                Ok(similar) => added.similar = similar,
                Err(e) => log.push(format!("Duplicate check after mem_add failed: {e}")),
            }
        }
        Ok(added)
    }

    /// `_judge_explicit_file`: the file the caller named, and the tier it is in.
    fn explicit(
        &self,
        tiers: &Tiers,
        file: Option<&str>,
        asked: &str,
    ) -> Result<Option<(PathBuf, tier::Tier)>, Halt> {
        let Some(file) = file.filter(|file| !file.is_empty()) else {
            return Ok(None);
        };
        let project = if asked == "user" {
            None
        } else {
            match self.project() {
                Ok(project) => project,
                Err(CoreError::Unsupported(why)) => return Err(Halt::NeedsPython(why)),
                Err(_) => return Err(Halt::refuse(tier::UNRESOLVABLE_ROOTS)),
            }
        };
        tiers
            .explicit_file(file, asked, project.as_deref())
            .map(Some)
    }

    /// The directory of a tier's day files, and the project it belongs to.
    fn day_base(&self, tiers: &Tiers, scope: &str) -> Result<(PathBuf, Option<PathBuf>), Halt> {
        if scope == "user" {
            return Ok((tiers.user_base()?, None));
        }
        let project = self.project()?;
        let base = tiers.project_base(scope, project.as_deref())?;
        tiers.require_registered(&base, scope)?;
        Ok((base, project))
    }
}

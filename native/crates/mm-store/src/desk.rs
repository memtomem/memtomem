//! The large reads of a search, made for this process by one that stays.
//!
//! Most of the time a new process spends on them goes to opening connections and to mapping the
//! pages of the database, which it then throws away. A [`Desk`] in a process that stays keeps
//! both. It keeps no data: every answer is read from the database in a transaction of its own, by
//! the code that would have run here, so another process's commit is seen as it would be here.
//!
//! Whatever goes wrong there, the read is made here instead.

use std::collections::HashMap;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};

use mm_core::filter::{NamespaceFilter, ScopeFilter, SearchMetadataFilter};
use mm_core::model::Chunk;
use serde::{Deserialize, Serialize};

use crate::error::StoreResult;
use crate::open::Store;
use crate::read::KnnRequest;
use crate::sql::Filters;

/// Carries a question to the process that stays and brings back its answer, or `None`.
pub type Messenger = Box<dyn Fn(&[u8]) -> Option<Vec<u8>> + Send + Sync>;

/// The files a store consists of now. A path can come to name another database.
#[derive(Clone, PartialEq, Serialize, Deserialize)]
struct Files(Vec<Option<(u64, u64)>>);

impl Files {
    fn of(path: &str) -> Self {
        Self(
            ["", "-wal", "-shm"]
                .map(|end| identity(&PathBuf::from(format!("{path}{end}"))))
                .to_vec(),
        )
    }
}

#[cfg(unix)]
fn identity(path: &Path) -> Option<(u64, u64)> {
    use std::os::unix::fs::MetadataExt;
    std::fs::metadata(path).ok().map(|m| (m.dev(), m.ino()))
}

/// Windows lets nobody remove or replace a file that another process has open, so nothing is
/// read by one that stays.
#[cfg(not(unix))]
fn identity(_: &Path) -> Option<(u64, u64)> {
    None
}

#[derive(Serialize, Deserialize)]
struct Question {
    path: String,
    files: Files,
    dimension: usize,
    ask: Ask,
}

#[derive(Serialize, Deserialize)]
enum Ask {
    /// [`Store::nearest_parallel`]. The numbers travel as their bits.
    Nearest {
        embedding: Vec<u32>,
        top_k: usize,
        filters: Owned,
        exhaustive: bool,
        escalate: bool,
    },
    /// [`Store::bm25_parallel`].
    Keywords {
        tokens: Vec<String>,
        columns: Vec<String>,
        top_k: usize,
        filters: Owned,
    },
    /// [`Store::tag_counts_parallel`].
    Tags {
        scope: Option<ScopeFilter>,
        project_root: Option<String>,
        namespace: Option<NamespaceFilter>,
    },
    /// Whether [`Store::settle_source_keys`] finds nothing to move.
    Keys,
}

#[derive(Serialize, Deserialize)]
enum Answer {
    Rows(Vec<(Chunk, u64)>),
    Tags(Vec<(String, i64)>),
    KeysAreFolded,
}

/// [`Filters`], with the values.
#[derive(Serialize, Deserialize)]
struct Owned {
    namespace: Option<NamespaceFilter>,
    scope: Option<ScopeFilter>,
    project_root: Option<String>,
    metadata: Option<SearchMetadataFilter>,
    source_filter: Option<String>,
}

impl Owned {
    fn of(filters: &Filters) -> Self {
        // Every field is named, so that one added later cannot be left behind.
        let Filters {
            namespace,
            scope,
            project_root,
            metadata,
            source_filter,
        } = *filters;
        Self {
            namespace: namespace.cloned(),
            scope: scope.cloned(),
            project_root: project_root.map(str::to_owned),
            metadata: metadata.cloned(),
            source_filter: source_filter.map(str::to_owned),
        }
    }

    fn filters(&self) -> Filters<'_> {
        Filters {
            namespace: self.namespace.as_ref(),
            scope: self.scope.as_ref(),
            project_root: self.project_root.as_deref(),
            metadata: self.metadata.as_ref(),
            source_filter: self.source_filter.as_deref(),
        }
    }
}

type Rows = Vec<(Chunk, f64)>;

impl Store {
    fn ask(&self, ask: Ask) -> Option<Answer> {
        let messenger = self.messenger.as_ref()?;
        let files = Files::of(&self.path);
        files.0[0]?;
        let question = Question {
            path: self.path.clone(),
            files,
            dimension: self.dimension,
            ask,
        };
        serde_json::from_slice(&messenger(&serde_json::to_vec(&question).ok()?)?).ok()
    }

    fn ask_rows(&self, ask: Ask) -> Option<Rows> {
        match self.ask(ask)? {
            Answer::Rows(rows) => Some(
                rows.into_iter()
                    .map(|(chunk, key)| (chunk, f64::from_bits(key)))
                    .collect(),
            ),
            _ => None,
        }
    }

    pub(crate) fn ask_nearest(&self, req: &KnnRequest) -> Option<Rows> {
        self.messenger.as_ref()?;
        self.ask_rows(Ask::Nearest {
            embedding: req.embedding.iter().map(|x| x.to_bits()).collect(),
            top_k: req.top_k,
            filters: Owned::of(&req.filters),
            exhaustive: req.exhaustive,
            escalate: req.escalate,
        })
    }

    pub(crate) fn ask_keywords(
        &self,
        tokens: &[String],
        columns: &[&str],
        top_k: usize,
        filters: &Filters,
    ) -> Option<Rows> {
        self.messenger.as_ref()?;
        self.ask_rows(Ask::Keywords {
            tokens: tokens.to_vec(),
            columns: columns.iter().map(|c| (*c).to_owned()).collect(),
            top_k,
            filters: Owned::of(filters),
        })
    }

    pub(crate) fn ask_tags(
        &self,
        scope: Option<&ScopeFilter>,
        project_root: Option<&str>,
        namespace: Option<&NamespaceFilter>,
    ) -> Option<Vec<(String, i64)>> {
        self.messenger.as_ref()?;
        match self.ask(Ask::Tags {
            scope: scope.cloned(),
            project_root: project_root.map(str::to_owned),
            namespace: namespace.cloned(),
        })? {
            Answer::Tags(counts) => Some(counts),
            _ => None,
        }
    }

    /// Whether the other process found every source key folded.
    pub(crate) fn ask_keys(&self) -> bool {
        matches!(self.ask(Ask::Keys), Some(Answer::KeysAreFolded))
    }
}

struct Kept {
    files: Files,
    dimension: usize,
    /// `PRAGMA schema_version` when it was opened.
    schema: i64,
    store: Arc<Store>,
}

fn lock<T>(m: &Mutex<T>) -> MutexGuard<'_, T> {
    m.lock().unwrap_or_else(PoisonError::into_inner)
}

/// The stores a process that stays has open, by path.
#[derive(Default)]
pub struct Desk(Mutex<HashMap<String, Kept>>);

impl Desk {
    /// Answers a question; an empty answer sends the caller to do its own reading.
    pub fn answer(&self, question: &[u8]) -> Vec<u8> {
        serde_json::from_slice(question)
            .ok()
            .and_then(|question: Question| {
                let answer = self.look_up(&question).ok()?;
                // With the files unchanged from before the first connection to after the last
                // read, every connection was one to them.
                if Files::of(&question.path) == question.files {
                    return answer;
                }
                lock(&self.0).remove(&question.path);
                None
            })
            .and_then(|answer| serde_json::to_vec(&answer).ok())
            .unwrap_or_default()
    }

    fn look_up(&self, question: &Question) -> StoreResult<Option<Answer>> {
        let Some(store) = self.store(question)? else {
            return Ok(None);
        };
        let rows = |found: Option<Rows>| {
            let bits = |rows: Rows| {
                rows.into_iter()
                    .map(|(c, key)| (c, key.to_bits()))
                    .collect()
            };
            found.map(|rows| Answer::Rows(bits(rows)))
        };
        Ok(match &question.ask {
            Ask::Nearest {
                embedding,
                top_k,
                filters,
                exhaustive,
                escalate,
            } => {
                let embedding: Vec<f32> = embedding.iter().map(|x| f32::from_bits(*x)).collect();
                if embedding.len() != question.dimension {
                    return Ok(None);
                }
                rows(store.nearest_parallel(&KnnRequest {
                    embedding: &embedding,
                    top_k: *top_k,
                    filters: filters.filters(),
                    exhaustive: *exhaustive,
                    escalate: *escalate,
                    probe: None,
                })?)
            }
            Ask::Keywords {
                tokens,
                columns,
                top_k,
                filters,
            } => {
                if !store.known_fts {
                    return Ok(None);
                }
                let columns: Vec<&str> = columns.iter().map(String::as_str).collect();
                rows(store.bm25_parallel(tokens, &columns, *top_k, &filters.filters())?)
            }
            Ask::Tags {
                scope,
                project_root,
                namespace,
            } => store
                .tag_counts_parallel(scope.as_ref(), project_root.as_deref(), namespace.as_ref())?
                .map(Answer::Tags),
            Ask::Keys => {
                let db = store.lease()?;
                let moved = crate::open::legacy_key(&db)?;
                store.give_back(db);
                (!moved).then_some(Answer::KeysAreFolded)
            }
        })
    }

    /// The store of a question, if its path names the files here that it named there. One that
    /// was replaced or migrated is opened again.
    fn store(&self, question: &Question) -> StoreResult<Option<Arc<Store>>> {
        let files = Files::of(&question.path);
        if files != question.files || files.0.contains(&None) {
            return Ok(None);
        }
        let mut kept = lock(&self.0);
        if let Some(known) = kept.get(&question.path) {
            if known.files == files
                && known.dimension == question.dimension
                && known.schema == known.store.schema_version()?
            {
                return Ok(Some(known.store.clone()));
            }
            kept.remove(&question.path);
        }
        // The files were looked at before anything is opened: had they been replaced meanwhile,
        // the next question would find that and open them again.
        let store = Arc::new(Store::attach(&question.path, question.dimension)?);
        let entry = Kept {
            files,
            dimension: question.dimension,
            schema: store.schema_version()?,
            store: store.clone(),
        };
        kept.insert(question.path.clone(), entry);
        Ok(Some(store))
    }
}

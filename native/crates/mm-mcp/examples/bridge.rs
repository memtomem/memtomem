//! The native server over the Python components (`tests/parity-mcp/backend_bridge.py`). It exists
//! for the differential tests: with equal data on both sides, any difference in a reply is a
//! defect of this crate.
//!
//! `MM_BRIDGE` is the interpreter and `MM_BRIDGE_SCRIPT` the script.

use mm_core::model::{Chunk, ChunkMetadata, ContextInfo, SearchResult};
use mm_core::pyjson::Val;
use mm_mcp::backend::*;
use mm_mcp::json::{Json, Reader};
use std::io::{BufRead, BufReader, Write};
use std::path::PathBuf;
use std::process::{Child, ChildStdin, ChildStdout, Command, Stdio};
use std::sync::{Arc, Mutex};

struct Pipe {
    _child: Child,
    to: ChildStdin,
    from: BufReader<ChildStdout>,
}

struct Bridge(Mutex<Pipe>);

fn some(v: Option<&str>) -> Json {
    v.map_or(Json::Null, Json::str)
}

fn text(v: &Json, key: &str) -> String {
    v.get(key)
        .and_then(Json::as_str)
        .unwrap_or_default()
        .to_owned()
}

fn maybe(v: &Json, key: &str) -> Option<String> {
    v.get(key).and_then(Json::as_str).map(str::to_owned)
}

fn int(v: &Json, key: &str) -> i64 {
    v.get(key).and_then(Json::as_i64).unwrap_or(0)
}

fn flag(v: &Json, key: &str) -> bool {
    v.get(key) == Some(&Json::Bool(true))
}

fn float(v: &Json) -> f64 {
    match v {
        Json::Float(f) => *f,
        Json::Int(i) => *i as f64,
        _ => 0.0,
    }
}

fn items(v: &Json, key: &str) -> Vec<Json> {
    match v.get(key) {
        Some(Json::List(items)) => items.clone(),
        _ => Vec::new(),
    }
}

fn texts(v: &Json, key: &str) -> Vec<String> {
    items(v, key).iter().map(Json::py_str).collect()
}

fn chunk(v: &Json) -> Chunk {
    Chunk {
        id: text(v, "id"),
        content: text(v, "content"),
        content_hash: String::new(),
        created_at: text(v, "created_at"),
        updated_at: text(v, "updated_at"),
        warnings: Vec::new(),
        metadata: ChunkMetadata {
            source_file: text(v, "source_file"),
            heading_hierarchy: texts(v, "heading_hierarchy").into(),
            start_line: int(v, "start_line"),
            end_line: int(v, "end_line"),
            tags: texts(v, "tags").into(),
            namespace: text(v, "namespace"),
            scope: text(v, "scope"),
            valid_from_unix: v.get("valid_from_unix").and_then(Json::as_i64),
            valid_to_unix: v.get("valid_to_unix").and_then(Json::as_i64),
            retrieval_context: text(v, "retrieval_context"),
            redaction_count: int(v, "redaction_count"),
            source_read_only: flag(v, "source_read_only"),
            ..ChunkMetadata::default()
        },
    }
}

fn result(v: &Json) -> SearchResult {
    let context = v
        .get("context")
        .filter(|c| !c.is_null())
        .map(|c| ContextInfo {
            window_before: items(c, "before").iter().map(chunk).collect(),
            window_after: items(c, "after").iter().map(chunk).collect(),
            chunk_position: int(c, "position"),
            total_chunks_in_file: int(c, "total"),
            context_tier_used: None,
        });
    SearchResult {
        chunk: chunk(v.get("chunk").unwrap_or(&Json::Null)),
        score: v.get("score").map_or(0.0, float),
        rank: int(v, "rank") as usize,
        source: "fused",
        context,
        via_session_summary: flag(v, "via_session_summary"),
    }
}

fn embedding(v: Option<&Json>) -> Embedding {
    let v = v.unwrap_or(&Json::Null);
    Embedding {
        provider: text(v, "provider"),
        model: text(v, "model"),
        dimension: int(v, "dimension"),
    }
}

impl Bridge {
    fn start() -> std::io::Result<Bridge> {
        let var = |name| std::env::var_os(name).unwrap_or_default();
        let mut child = Command::new(var("MM_BRIDGE"))
            .arg(var("MM_BRIDGE_SCRIPT"))
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()?;
        let (to, from) = (child.stdin.take(), child.stdout.take());
        let missing = || std::io::Error::other("no pipe");
        let from = BufReader::new(from.ok_or_else(missing)?);
        Ok(Bridge(Mutex::new(Pipe {
            to: to.ok_or_else(missing)?,
            from,
            _child: child,
        })))
    }

    fn ask<const N: usize>(&self, op: &str, args: [(&str, Json); N]) -> Answer<Json> {
        let lost = |e: &dyn std::fmt::Display| Failure::Internal("Bridge".into(), e.to_string());
        let mut pipe = self.0.lock().map_err(|e| lost(&e))?;
        let line = Json::dict([("op", Json::str(op)), ("args", Json::dict(args))]).compact();
        pipe.to
            .write_all(format!("{line}\n").as_bytes())
            .map_err(|e| lost(&e))?;
        let mut got = String::new();
        pipe.from.read_line(&mut got).map_err(|e| lost(&e))?;
        let got = Reader::PYTHON
            .parse(&got)
            .ok_or_else(|| lost(&"no answer"))?;
        if let Some(ok) = got.get("ok") {
            return Ok(ok.clone());
        }
        let why = texts(&got, "fail");
        let part = |i: usize| why.get(i).cloned().unwrap_or_default();
        Err(match part(0).as_str() {
            "retryable" => Failure::Retryable(part(1)),
            "permanent" => Failure::Permanent(part(1)),
            "known" => Failure::Known(part(1)),
            _ => Failure::Internal(part(2), part(1)),
        })
    }

    fn ask_search(&self, op: &str, r: &SearchRequest) -> Answer<Json> {
        let number = |v: Option<f64>| v.map_or(Json::Null, Json::Float);
        self.ask(
            op,
            [
                ("query", Json::str(&r.query)),
                ("top_k", Json::Int(r.top_k as i64)),
                ("source_filter", some(r.source_filter.as_deref())),
                ("tag_filter", some(r.tag_filter.as_deref())),
                ("namespace", some(r.namespace.as_deref())),
                ("as_of", some(r.as_of.as_deref())),
                ("bm25_weight", number(r.bm25_weight)),
                ("dense_weight", number(r.dense_weight)),
                ("context_window", Json::Int(r.context_window)),
                ("scope", some(r.scope.as_deref())),
                ("rerank", r.rerank.map_or(Json::Null, Json::Bool)),
                ("record", Json::Bool(r.record)),
                ("deadline_ms", r.deadline_ms.map_or(Json::Null, Json::Int)),
            ],
        )
    }

    fn pairs(&self, op: &str) -> Answer<Vec<(String, i64)>> {
        let Json::List(rows) = self.ask(op, [])? else {
            return Ok(Vec::new());
        };
        Ok(rows
            .iter()
            .filter_map(|row| match row {
                Json::List(p) => Some((p.first()?.py_str(), p.get(1)?.as_i64()?)),
                _ => None,
            })
            .collect())
    }
}

impl Backend for Bridge {
    fn store_path(&self) -> Option<PathBuf> {
        self.ask("store_path", []).ok()?.as_str().map(PathBuf::from)
    }

    fn open(&self) -> Answer<()> {
        self.ask("open", []).map(|_| ())
    }

    fn open_path(&self) -> Option<PathBuf> {
        self.store_path()
    }

    fn duties(&self) -> Duties {
        let d = self.ask("duties", []).unwrap_or(Json::Null);
        Duties {
            consolidation: flag(&d, "consolidation"),
            policy: flag(&d, "policy"),
            health_watchdog: flag(&d, "health_watchdog"),
            scheduler: flag(&d, "scheduler"),
            webhook: flag(&d, "webhook"),
            warmup: flag(&d, "warmup"),
        }
    }

    fn check_search(&self, r: &SearchRequest) -> Answer<()> {
        self.ask_search("check_search", r).map(|_| ())
    }

    fn search(&self, r: &SearchRequest, _: &Cancel) -> Answer<SearchOutcome> {
        let v = self.ask_search("search", r)?;
        let s = v.get("stats").cloned().unwrap_or(Json::Null);
        Ok(SearchOutcome {
            results: items(&v, "results").iter().map(result).collect(),
            hints: texts(&v, "hints"),
            stats: SearchStats {
                bm25_candidates: int(&s, "bm25_candidates") as usize,
                dense_candidates: int(&s, "dense_candidates") as usize,
                fused_total: int(&s, "fused_total") as usize,
                final_total: int(&s, "final_total") as usize,
                bm25_error: maybe(&s, "bm25_error"),
                dense_error: maybe(&s, "dense_error"),
                score_scale: maybe(&s, "score_scale"),
                reranker_model: maybe(&s, "reranker_model"),
                query_run_id: maybe(&s, "query_run_id"),
                dense_suppressed_mismatch: flag(&s, "dense_suppressed_mismatch"),
            },
        })
    }

    fn check_scope(&self, scope: Option<&str>) -> Answer<()> {
        self.ask("check_scope", [("scope", some(scope))])
            .map(|_| ())
    }

    fn recall(&self, r: &RecallRequest) -> Answer<RecallOutcome> {
        let v = self.ask(
            "recall",
            [
                ("since", some(r.since.as_deref())),
                ("until", some(r.until.as_deref())),
                ("source_filter", some(r.source_filter.as_deref())),
                ("tag_filter", some(r.tag_filter.as_deref())),
                ("namespace", some(r.namespace.as_deref())),
                ("limit", Json::Int(r.limit as i64)),
                ("scope", some(r.scope.as_deref())),
            ],
        )?;
        Ok(RecallOutcome {
            chunks: items(&v, "chunks").iter().map(chunk).collect(),
            hidden_hint: maybe(&v, "hidden_hint"),
        })
    }

    fn source_page(&self, r: &SourcePageRequest) -> Answer<SourcePage> {
        let v = self.ask(
            "source_page",
            [
                ("after", some(r.after.as_deref())),
                ("limit", Json::Int(r.limit as i64)),
                ("source_filter", some(r.source_filter.as_deref())),
                ("namespace", some(r.namespace.as_deref())),
                ("hide_system", Json::Bool(r.hide_system)),
            ],
        )?;
        let row = |v: &Json| SourceRow {
            path: text(v, "path"),
            chunks: int(v, "chunks"),
            updated: maybe(v, "updated"),
            namespaces: maybe(v, "namespaces"),
            avg_tokens: int(v, "avg_tokens"),
        };
        Ok(SourcePage {
            rows: items(&v, "rows").iter().map(row).collect(),
            next: maybe(&v, "next"),
        })
    }

    fn read_chunk(&self, id: &str) -> Answer<Option<Chunk>> {
        let v = self.ask("read_chunk", [("id", Json::str(id))])?;
        Ok((!v.is_null()).then(|| chunk(&v)))
    }

    fn totals(&self) -> Answer<Totals> {
        let v = self.ask("totals", [])?;
        Ok(Totals {
            chunks: int(&v, "chunks"),
            sources: int(&v, "sources"),
            backend: text(&v, "backend"),
        })
    }

    fn mismatch(&self) -> Answer<Option<Mismatch>> {
        let v = self.ask("mismatch", [])?;
        Ok((!v.is_null()).then(|| Mismatch {
            stored: embedding(v.get("stored")),
            configured: embedding(v.get("configured")),
            changed_while_open: flag(&v, "changed_while_open"),
            config_fix: maybe(&v, "config_fix"),
        }))
    }

    fn status(&self) -> Answer<Json> {
        self.ask("status", [])
    }

    fn directory_project(&self, directory: &str) -> Answer<DirectoryProject> {
        let v = self.ask("directory_project", [("directory", Json::str(directory))])?;
        let get = |key: &str| text(&v, key);
        let project = match get("project_root").as_str() {
            "unknown" => FoundProject::Unknown(get("reason")),
            "none" => FoundProject::None,
            root => FoundProject::Root {
                root: root.to_owned(),
                relation: get("relation"),
                slug: maybe(&v, "project_slug"),
                server: match get("server_project").as_str() {
                    "unknown" => ServerProject::Unknown(get("reason")),
                    "none" => ServerProject::None,
                    "same" => ServerProject::Same,
                    other => ServerProject::Different(
                        other
                            .trim_start_matches("different (")
                            .trim_end_matches(')')
                            .to_owned(),
                    ),
                },
            },
        };
        Ok(DirectoryProject {
            directory: get("project_dir"),
            project,
        })
    }

    fn namespaces(&self) -> Answer<Vec<(String, i64)>> {
        self.pairs("namespaces")
    }

    fn tags(&self) -> Answer<Vec<(Val, i64)>> {
        let tags = self.pairs("tags")?;
        Ok(tags.into_iter().map(|(t, n)| (Val::Str(t), n)).collect())
    }

    fn index(&self, r: &IndexRequest, _: &Cancel) -> Answer<IndexOutcome> {
        let v = self.ask(
            "index",
            [
                ("path", Json::str(&r.path)),
                ("recursive", Json::Bool(r.recursive)),
                ("force", Json::Bool(r.force)),
                ("namespace", some(r.namespace.as_deref())),
                ("auto_tag", Json::Bool(r.auto_tag)),
            ],
        )?;
        let s = v.get("stats").cloned().unwrap_or(Json::Null);
        let n = |key: &str| int(&s, key);
        Ok(IndexOutcome {
            target: text(&v, "target"),
            within_memory_dirs: flag(&v, "within_memory_dirs"),
            auto_tagged: v
                .get("auto_tagged")
                .filter(|t| !t.is_null())
                .map(|t| AutoTagged {
                    total_chunks: int(t, "total_chunks"),
                    tagged_chunks: int(t, "tagged_chunks"),
                    skipped_chunks: int(t, "skipped_chunks"),
                }),
            stats: IndexStats {
                total_files: n("total_files"),
                total_chunks: n("total_chunks"),
                indexed_chunks: n("indexed_chunks"),
                skipped_chunks: n("skipped_chunks"),
                deleted_chunks: n("deleted_chunks"),
                duration_ms: s.get("duration_ms").map_or(0.0, float),
                errors: texts(&s, "errors"),
                retryable_errors: texts(&s, "retryable_errors"),
                blocked_files: n("blocked_files"),
                blocked_paths: texts(&s, "blocked_paths"),
                blocked_project_shared_files: n("blocked_project_shared_files"),
                namespaces_preserved_against_rules: n("namespaces_preserved_against_rules"),
                namespaces_restored_from_name: n("namespaces_restored_from_name"),
                day_file_names_undecoded: n("day_file_names_undecoded"),
                chunks_missing_vectors: n("chunks_missing_vectors"),
                exempted_files: n("exempted_files"),
                exempted_paths: texts(&s, "exempted_paths"),
            },
            ..Default::default()
        })
    }

    fn add(
        &self,
        r: &AddRequest,
        _: &Cancel,
        _: &std::sync::atomic::AtomicBool,
    ) -> Answer<AddOutcome> {
        let tags = r
            .tags
            .as_ref()
            .map(|t| Json::List(t.iter().map(Json::str).collect()));
        let v = self.ask(
            "add",
            [
                ("content", Json::str(&r.content)),
                ("title", some(r.title.as_deref())),
                ("tags", tags.unwrap_or(Json::Null)),
                ("file", some(r.file.as_deref())),
                ("namespace", some(r.namespace.as_deref())),
                ("template", some(r.template.as_deref())),
                ("force_unsafe", Json::Bool(r.force_unsafe)),
                ("scope", Json::str(&r.scope)),
                (
                    "confirm_project_shared",
                    Json::Bool(r.confirm_project_shared),
                ),
                ("idempotency_key", some(r.idempotency_key.as_deref())),
                ("allow_namespace_mix", Json::Bool(r.allow_namespace_mix)),
            ],
        )?;
        if let Some(reply) = maybe(&v, "refused") {
            return Ok(AddOutcome::Refused(reply));
        }
        if let Some(stored) = maybe(&v, "replayed") {
            return Ok(AddOutcome::Replayed(stored));
        }
        let a = v.get("added").cloned().unwrap_or(Json::Null);
        let near = |v: &Json| match v {
            Json::List(p) => Some((float(p.first()?), p.get(1)?.py_str())),
            _ => None,
        };
        Ok(AddOutcome::Added(Added {
            target: text(&a, "target"),
            namespace: text(&a, "namespace"),
            indexed_chunks: int(&a, "indexed_chunks"),
            indexed: flag(&a, "indexed"),
            entry_chunks: int(&a, "entry_chunks") as usize,
            attribution: match text(&a, "attribution").as_str() {
                "exact" => Attribution::Exact,
                "merged" => Attribution::Merged,
                _ => Attribution::Unverified,
            },
            notices: texts(&a, "notices"),
            similar: items(&a, "similar").iter().filter_map(near).collect(),
            ..Default::default()
        }))
    }
}

fn main() -> std::process::ExitCode {
    match Bridge::start() {
        Ok(bridge) => mm_mcp::entry::main(std::env::args_os().skip(1).collect(), Arc::new(bridge)),
        Err(e) => {
            eprintln!("bridge: {e}");
            std::process::ExitCode::FAILURE
        }
    }
}

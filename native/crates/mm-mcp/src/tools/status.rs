//! The text of a status report (`iter_status_lines` in server/tools/status_config.py) from the
//! dict `collect_status_report` builds.

use crate::backend::{DirectoryProject, FoundProject, ServerProject};
use crate::json::Json;
use crate::text::{ljust, scrub};
use std::path::Path;

const NOT_COVERED: &str = "Not covered: Langfuse session tracing, webhooks, and content returned to the connected MCP client.";
const MAX_SOURCE_ROWS: usize = 8;
const GUIDANCE: &str = "  -> To change: re-run `mm init` for provider/tokenizer/backend, \
    or `mm embedding-reset` to switch embedder (re-index required).";

struct Report {
    lines: Vec<String>,
    home: String,
}

fn at<'a>(data: &'a Json, path: &[&str]) -> &'a Json {
    path.iter()
        .try_fold(data, |found, key| found.get(key))
        .unwrap_or(&Json::Null)
}

fn shown(value: &Json) -> String {
    value.py_str()
}

fn paths(data: &Json, key: &str) -> Vec<String> {
    match at(data, &["config", key]) {
        Json::List(items) => items.iter().map(shown).collect(),
        _ => Vec::new(),
    }
}

fn truthy(value: &Json) -> bool {
    match value {
        Json::Null | Json::Bool(false) | Json::Int(0) => false,
        Json::Str(s) => !s.is_empty(),
        _ => true,
    }
}

/// Render the report. `home` is the resolved home directory.
pub fn render(data: &Json, home: &str) -> String {
    let mut r = Report {
        lines: Vec::new(),
        home: home.to_owned(),
    };
    r.head(data);
    if data.get("inference").is_some() {
        r.inference(&data.get("inference").cloned().unwrap_or(Json::Null));
    }
    r.runtime(data);
    r.sources(data);
    r.index(data);
    r.immutable(data);
    r.warnings(data);
    r.lines.join("\n")
}

impl Report {
    fn line(&mut self, text: impl AsRef<str>) {
        self.lines.push(scrub(text.as_ref()));
    }

    fn row(&mut self, key: &str, width: usize, value: impl AsRef<str>) {
        self.line(ljust(key, width) + value.as_ref());
    }

    fn section(&mut self, title: &str, rule: &str) {
        self.line("");
        self.line(title);
        self.line(rule);
    }

    fn head(&mut self, data: &Json) {
        let cfg = |key: &str| at(data, &["config", key]);
        let optional = |key: &str| {
            data.get("config")
                .and_then(|c| c.get(key))
                .map_or("(unavailable)".into(), shown)
        };
        self.line("memtomem Status");
        self.line("==============");
        self.row("Storage:", 11, shown(cfg("storage_backend")));
        let db = self.shorten(&shown(cfg("db_path")));
        self.row("DB path:", 11, db);
        let embedding = |key: &str| shown(at(data, &["config", "embedding", key]));
        self.row(
            "Embedding:",
            11,
            format!("{} / {}", embedding("provider"), embedding("model")),
        );
        self.row("Dimension:", 11, embedding("dimension"));
        self.row("Top-K:", 11, shown(cfg("top_k")));
        self.row("RRF k:", 11, shown(cfg("rrf_k")));
        self.row("RRF weights: ", 0, optional("rrf_weights"));
        self.row("BM25 candidates: ", 0, optional("bm25_candidates"));
        self.row("Dense candidates: ", 0, optional("dense_candidates"));
        self.row("Watcher:", 11, shown(cfg("watcher_backend")));
    }

    fn inference(&mut self, inference: &Json) {
        for (label, key) in [("LLM:", "llm"), ("Reranker:", "rerank")] {
            let on = truthy(at(inference, &[key, "enabled"]));
            let provider = shown(at(inference, &[key, "provider"]));
            self.row(label, 11, if on { provider } else { "off".into() });
        }
        self.section("Remote inference endpoints", "--------------------------");
        match at(inference, &["remote_endpoints"]) {
            Json::List(endpoints) if !endpoints.is_empty() => {
                for ep in endpoints {
                    let get = |key: &str| shown(at(ep, &[key]));
                    self.line(format!(
                        "  - {} ({}) -> {}: sends {}",
                        get("component"),
                        get("provider"),
                        get("host"),
                        get("sends")
                    ));
                }
            }
            _ => self.line("  none configured"),
        }
        self.line(format!("  {NOT_COVERED}"));
    }

    fn runtime(&mut self, data: &Json) {
        let runtime = |key: &str| at(data, &["runtime", key]);
        self.section("Runtime context", "---------------");
        let cwd = match runtime("cwd") {
            v if truthy(v) => self.shorten(&shown(v)),
            _ => "(unavailable)".into(),
        };
        self.row("CWD:", 17, cwd);
        let source = runtime("project_context_source")
            .as_str()
            .unwrap_or_default();
        let root = match runtime("project_context_root") {
            v if truthy(v) => {
                let bound = if source == "bound" { " (bound)" } else { "" };
                self.shorten(&shown(v)) + bound
            }
            _ if source == "unavailable" => "(unavailable: see warnings)".into(),
            _ => "(none registered for CWD)".into(),
        };
        self.row("Project root:", 17, root);
        if source == "linked_worktree" {
            let value = "CWD is a git worktree of this project's main checkout";
            self.row("Linked worktree:", 17, value);
        }
    }

    fn sources(&mut self, data: &Json) {
        let root = at(data, &["runtime", "project_context_root"]);
        let priority = truthy(root).then(|| shown(root));
        self.source_tier("User sources", &paths(data, "memory_dirs"), true);
        let mut projects = paths(data, "project_memory_dirs");
        if let Some(root) = priority {
            // Stable: `false` sorts first, so the active project's directories lead.
            projects.sort_by_key(|p| !belongs_to(p, &root));
        }
        self.source_tier("Project sources", &projects, false);
        for (label, key) in [
            ("Read-only roots", "read_only_memory_dirs"),
            ("Retain-missing dirs", "retain_missing_dirs"),
        ] {
            let dirs = paths(data, key);
            if !dirs.is_empty() {
                self.source_tier(label, &dirs, false);
            }
        }
    }

    fn source_tier(&mut self, label: &str, dirs: &[String], user: bool) {
        let key = format!("{label}:");
        if dirs.is_empty() {
            self.row(&key, 17, "0 (none)");
            return;
        }
        let entries = self.source_entries(dirs, user);
        self.row(&key, 17, dirs.len().to_string());
        for (text, _) in entries.iter().take(MAX_SOURCE_ROWS) {
            self.line(format!("  - {text}"));
        }
        let hidden: usize = entries.iter().skip(MAX_SOURCE_ROWS).map(|(_, n)| n).sum();
        if hidden > 0 {
            self.line(format!("  … (+{hidden} more; use `mm status --json`)"));
        } else if entries.iter().any(|(_, n)| *n > 1) {
            self.line("  … (use `mm status --json` for full paths)");
        }
    }

    /// Display rows with the number of directories each stands for. The first user directory is
    /// where writes go, so it is never folded into a provider's row.
    fn source_entries(&self, dirs: &[String], user: bool) -> Vec<(String, usize)> {
        let one = |path: &String| (self.shorten(path), 1);
        let [first, rest @ ..] = dirs else {
            return Vec::new();
        };
        if !user {
            return dirs.iter().map(one).collect();
        }
        let mut entries = vec![one(first)];
        let categories: Vec<_> = rest.iter().map(|p| provider(p)).collect();
        let mut seen = Vec::new();
        for (path, category) in rest.iter().zip(&categories) {
            let count = categories.iter().filter(|c| *c == category).count();
            match category {
                Some(label) if count > 1 => {
                    if !seen.contains(label) {
                        seen.push(*label);
                        entries.push((format!("{label} ({count} dirs)"), count));
                    }
                }
                _ => entries.push(one(path)),
            }
        }
        entries
    }

    fn index(&mut self, data: &Json) {
        let index = |key: &str| at(data, &["index", key]);
        let count = |key: &str| index(key).as_i64().unwrap_or(0);
        self.section("Index stats", "-----------");
        self.row("Total chunks:", 15, shown(index("total_chunks")));
        let (orphaned, held) = (count("orphaned_sources"), count("held_sources"));
        let pending = count("pending_source_checks");
        let suffix = if held != 0 || pending != 0 {
            format!(
                " ({orphaned} orphaned, {held} held, {pending} pending; restore available sources \
                 with `mm index <path>`, or run `mm gc orphan-sources` to review missing ones)"
            )
        } else if orphaned != 0 {
            format!(" ({orphaned} orphaned — run `mm gc orphan-sources`)")
        } else {
            String::new()
        };
        self.row("Source files:", 15, shown(index("total_sources")) + &suffix);
        let archived = count("archived_sources");
        if archived != 0 {
            let why = "(missing on disk, kept searchable by retain_missing_dirs)";
            self.row("Archived:", 15, format!("{archived} {why}"));
        }
        let coverage = index("dense_coverage");
        if !coverage.is_null() {
            let get = |key: &str| at(coverage, &[key]);
            let mut value = format!("{}/{}", shown(get("with_dense")), shown(get("total")));
            if !get("percent").is_null() {
                let hint = match get("state").as_str() {
                    Some("none") => "  (BM25-only — dense retrieval will return nothing)",
                    Some("partial") => "  (partial dense coverage — some chunks BM25-only)",
                    _ => "",
                };
                value += &format!(" ({}%){hint}", shown(get("percent")));
            }
            self.row("Dense vectors:", 15, value);
        }
    }

    fn immutable(&mut self, data: &Json) {
        self.section(
            "Immutable fields (set once at init)",
            "------------------------------------",
        );
        if let Json::Dict(items) = at(data, &["immutable"]) {
            for (key, value) in items {
                let value = if value.is_null() {
                    "(unset)".into()
                } else {
                    shown(value)
                };
                self.row(&format!("{key}:"), 21, value);
            }
        }
        self.line(GUIDANCE);
    }

    fn warnings(&mut self, data: &Json) {
        let Json::List(warnings) = at(data, &["warnings"]) else {
            return;
        };
        if warnings.is_empty() {
            return;
        }
        self.section("Warnings", "--------");
        for warning in warnings {
            let Json::Dict(items) = warning else { continue };
            for (i, (key, value)) in items.iter().enumerate() {
                let text = match value {
                    Json::Dict(_) => {
                        let get = |key: &str| shown(at(value, &[key]));
                        format!(
                            "{}/{} ({}d)",
                            get("provider"),
                            get("model"),
                            get("dimension")
                        )
                    }
                    Json::Null => "(unknown)".into(),
                    other => shown(other),
                };
                let mut label = ljust(&format!("{key}:"), 12);
                if !label.ends_with(' ') {
                    label.push(' ');
                }
                self.line(format!("{}{label}{text}", if i == 0 { "- " } else { "  " }));
            }
        }
    }

    /// `~` for the home directory, in the slash style the path came in.
    fn shorten(&self, path: &str) -> String {
        let windows = windows_shaped(&self.home);
        let (whole, home) = (normalize(path, windows), normalize(&self.home, windows));
        if home.is_empty() {
            return path.to_owned();
        }
        let fold = |s: &str| {
            if windows {
                s.to_lowercase()
            } else {
                s.to_owned()
            }
        };
        let (folded, folded_home) = (fold(&whole), fold(&home));
        if folded != folded_home && !folded.starts_with(&format!("{folded_home}/")) {
            return path.to_owned();
        }
        let relative = whole
            .get(home.len()..)
            .unwrap_or_default()
            .trim_start_matches('/');
        if relative.is_empty() {
            return "~".into();
        }
        let back = windows && path.contains('\\') && !path.contains('/');
        let separator = if back { "\\" } else { "/" };
        format!("~{separator}{}", relative.replace('/', separator))
    }
}

fn windows_shaped(text: &str) -> bool {
    let bytes = text.as_bytes();
    let drive = bytes.len() >= 2 && bytes[1] == b':' && bytes[0].is_ascii_alphabetic();
    drive || text.starts_with("//") || text.starts_with("\\\\")
}

fn normalize(text: &str, windows: bool) -> String {
    let text = if windows {
        text.replace('\\', "/")
    } else {
        text.to_owned()
    };
    text.trim_end_matches('/').to_owned()
}

/// The label of the agent whose memory directory this is.
fn provider(path: &str) -> Option<&'static str> {
    let path = path.replace('\\', "/");
    let path = path.trim_end_matches('/');
    if path.ends_with("/.claude/plans") {
        return Some("Claude plans");
    }
    if path.ends_with("/.codex/memories") {
        return Some("Codex memories");
    }
    let (rest, project) = path.strip_suffix("/memory")?.rsplit_once('/')?;
    (!project.is_empty() && rest.ends_with("/.claude/projects"))
        .then_some("Claude project memories")
}

/// Whether a registered project directory (`<root>/.memtomem/<leaf>`) is one of `root`'s.
fn belongs_to(path: &str, root: &str) -> bool {
    let path = normalize(path, windows_shaped(path));
    let Some((parent, _leaf)) = path.rsplit_once('/') else {
        return false;
    };
    let Some((own, ".memtomem")) = parent.rsplit_once('/') else {
        return false;
    };
    let windows = windows_shaped(root);
    let fold = |s: &str| {
        if windows {
            s.to_lowercase()
        } else {
            s.to_owned()
        }
    };
    fold(own.trim_end_matches('/')) == fold(&normalize(root, windows))
}

/// `_directory_project_block`.
pub fn directory_block(found: &DirectoryProject) -> String {
    let mut lines = vec![
        "Project for directory".to_owned(),
        "---------------------".to_owned(),
        format!("project_dir: {}", found.directory),
    ];
    match &found.project {
        FoundProject::Unknown(reason) => {
            lines.push("project_root: unknown".into());
            lines.push(format!("reason: {reason}"));
        }
        FoundProject::None => {
            lines.push("project_root: none".into());
            lines.push("relation: none".into());
        }
        FoundProject::Root {
            root,
            relation,
            slug,
            server,
        } => {
            lines.push(format!("project_root: {root}"));
            lines.push(format!("relation: {relation}"));
            lines.extend(slug.iter().map(|s| format!("project_slug: {s}")));
            match server {
                ServerProject::Unknown(reason) => {
                    lines.push("server_project: unknown".into());
                    lines.push(format!("reason: {reason}"));
                }
                ServerProject::None => lines.push("server_project: none".into()),
                ServerProject::Same => lines.push("server_project: same".into()),
                ServerProject::Different(root) => {
                    lines.push(format!("server_project: different ({root})"));
                }
            }
        }
    }
    lines.join("\n")
}

/// `Path.home().resolve()`.
pub fn home() -> String {
    let home = std::env::home_dir().unwrap_or_default();
    let resolved = home.canonicalize().unwrap_or(home);
    strip_verbatim(&resolved)
}

/// `canonicalize` answers with a `\\?\` prefix on Windows; Python's `resolve` does not.
fn strip_verbatim(path: &Path) -> String {
    let text = path.to_string_lossy();
    match text.strip_prefix(r"\\?\") {
        Some(rest) if cfg!(windows) => rest
            .strip_prefix("UNC\\")
            .map_or_else(|| rest.to_owned(), |share| format!(r"\\{share}")),
        _ => text.into_owned(),
    }
}

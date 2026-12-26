//! One test per filter that keeps a row from a caller. Each fails when its filter is taken out
//! of the statement that reads the row; the parallel and the plain form are both asked.

use mm_core::filter::{NamespaceFilter, ScopeFilter, SearchMetadataFilter};
use mm_core::model::SearchResult;

use crate::{Filters, KnnRequest, Scan, Store, StoreConfig};

struct Temp {
    dir: std::path::PathBuf,
    store: Store,
}

impl Drop for Temp {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.dir);
    }
}

/// `(name, scope, project_root, namespace, origin, source_file)`.
type Row = (
    &'static str,
    &'static str,
    Option<&'static str>,
    &'static str,
    Option<&'static str>,
    &'static str,
);

const PLAIN: Row = ("plain", "user", None, "default", None, "/n/plain.md");
const VECTOR: [f32; 3] = [1.0, 0.0, 0.0];

fn id(n: usize) -> String {
    format!("00000000-0000-4000-8000-{n:012}")
}

fn store(name: &str, scan: Scan, rows: &[Row], sql: &str) -> Temp {
    let dir = std::env::temp_dir().join(format!("mm-store-{name}-{scan:?}-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    let cfg = StoreConfig {
        sqlite_path: dir.join("s.db").to_string_lossy().into_owned(),
        dimension: 3,
        embedding_provider: "ollama".into(),
        embedding_model: "toy".into(),
        embedding_policy_fingerprint: "ollama:v1".into(),
        embedding_max_sequence_tokens: None,
        fts_tokenizer: "unicode61".into(),
        bm25_path_fallback: true,
        extract_entities: false,
    };
    let store = Store::open(&cfg).unwrap().with_scan(scan);
    store
        .write(|db| {
            for (n, (name, scope, root, namespace, origin, source)) in rows.iter().enumerate() {
                db.execute(
                    "INSERT INTO chunks(id, content, content_hash, source_file, start_line, tags, \
                     namespace, created_at, updated_at, scope, project_root, origin) \
                     VALUES (?, ?, ?, ?, ?, '[\"t\"]', ?, '2026-01-01', '2026-01-01', ?, ?, ?)",
                    rusqlite::params![
                        id(n),
                        format!("needle {name}"),
                        name,
                        source,
                        n as i64,
                        namespace,
                        scope,
                        root,
                        origin
                    ],
                )?;
                let rowid = db.last_insert_rowid();
                db.execute(
                    "INSERT INTO chunks_fts(rowid, content, source_file) VALUES (?, ?, ?)",
                    rusqlite::params![rowid, format!("needle {name}"), name],
                )?;
                let vector: Vec<u8> = VECTOR.iter().flat_map(|x| x.to_le_bytes()).collect();
                db.execute(
                    "INSERT INTO chunks_vec(rowid, embedding) VALUES (?, ?)",
                    rusqlite::params![rowid, vector],
                )?;
            }
            Ok(db.execute_batch(sql)?)
        })
        .unwrap();
    Temp { dir, store }
}

fn names(results: Vec<SearchResult>) -> Vec<String> {
    let mut names: Vec<String> = results
        .into_iter()
        .map(|r| r.chunk.content.replace("needle ", ""))
        .collect();
    names.sort();
    names
}

/// What each read that returns chunks to a search gives under `filters`.
fn seen(store: &Store, filters: Filters) -> [Vec<String>; 3] {
    let dense = KnnRequest {
        embedding: &VECTOR,
        top_k: 50,
        filters,
        exhaustive: false,
        escalate: true,
        probe: None,
    };
    let mut recalled: Vec<String> = store
        .recall_chunks(&filters, None, None, 50)
        .unwrap()
        .into_iter()
        .map(|c| c.content.replace("needle ", ""))
        .collect();
    recalled.sort();
    [
        names(store.bm25_search("needle", 50, &filters, false).unwrap()),
        names(store.dense_search(&dense).unwrap()),
        recalled,
    ]
}

fn everywhere(name: &str, rows: &[Row], sql: &str, filters: Filters, want: &[&str]) {
    for scan in [Scan::Parallel, Scan::Sql] {
        let t = store(name, scan, rows, sql);
        for (read, got) in ["bm25", "dense", "recall"]
            .iter()
            .zip(seen(&t.store, filters))
        {
            assert_eq!(got, want, "{read}, {scan:?}");
        }
    }
}

const TIERS: [Row; 4] = [
    PLAIN,
    (
        "a-shared",
        "project_shared",
        Some("/a"),
        "default",
        None,
        "/a/x.md",
    ),
    (
        "a-local",
        "project_local",
        Some("/a"),
        "default",
        None,
        "/a/y.md",
    ),
    (
        "b-shared",
        "project_shared",
        Some("/b"),
        "default",
        None,
        "/b/x.md",
    ),
];

#[test]
fn another_projects_rows_stay_out_without_any_filter() {
    everywhere("outside", &TIERS, "", Filters::default(), &["plain"]);
    let inside = Filters {
        project_root: Some("/a"),
        ..Default::default()
    };
    everywhere(
        "inside",
        &TIERS,
        "",
        inside,
        &["a-local", "a-shared", "plain"],
    );
}

#[test]
fn a_scope_filter_stays_inside_the_project() {
    let shared = ScopeFilter {
        scopes: vec!["project_shared".into()],
        ..Default::default()
    };
    let inside = Filters {
        scope: Some(&shared),
        project_root: Some("/a"),
        ..Default::default()
    };
    everywhere("scoped-inside", &TIERS, "", inside, &["a-shared"]);
    let outside = Filters {
        scope: Some(&shared),
        ..Default::default()
    };
    everywhere(
        "scoped-outside",
        &TIERS,
        "",
        outside,
        &["a-shared", "b-shared"],
    );
    let empty = ScopeFilter::default();
    let none = Filters {
        scope: Some(&empty),
        ..Default::default()
    };
    everywhere("scoped-empty", &TIERS, "", none, &["plain"]);
}

#[test]
fn held_and_pending_sources_stay_out() {
    let rows = [
        PLAIN,
        ("held", "user", None, "default", None, "/n/held.md"),
        ("pending", "user", None, "default", None, "/n/pending.md"),
    ];
    let sql = "INSERT INTO held_sources VALUES ('/n/held.md', '', '', 'source_missing'); \
               INSERT INTO pending_source_checks VALUES ('/n/pending.md', '')";
    everywhere("holds", &rows, sql, Filters::default(), &["plain"]);
}

#[test]
fn a_summary_of_a_held_or_pending_source_stays_out() {
    let policy = Some("consolidation_policy");
    let rows = [
        PLAIN,
        (
            "of-held",
            "user",
            None,
            "default",
            policy,
            "/n/held.md.consolidated.md",
        ),
        (
            "of-pending",
            "user",
            None,
            "default",
            policy,
            "/n/pending.md.consolidated.md",
        ),
        (
            "typed",
            "user",
            None,
            "default",
            None,
            "/n/held.md.consolidated.md",
        ),
    ];
    let sql = "INSERT INTO held_sources VALUES ('/n/held.md', '', '', 'redaction_blocked'); \
               INSERT INTO pending_source_checks VALUES ('/n/pending.md', '')";
    everywhere(
        "summaries",
        &rows,
        sql,
        Filters::default(),
        &["plain", "typed"],
    );
}

#[test]
fn system_namespaces_stay_out_of_a_default_search_and_are_counted() {
    let rows = [
        PLAIN,
        ("old", "user", None, "Archive:x", None, "/n/old.md"),
        (
            "other",
            "project_shared",
            Some("/b"),
            "archive:y",
            None,
            "/b/old.md",
        ),
        ("held", "user", None, "archive:x", None, "/n/held.md"),
    ];
    let sql = "INSERT INTO held_sources VALUES ('/n/held.md', '', '', 'source_missing')";
    let system = ["archive:".to_owned()];
    let ns = NamespaceFilter {
        exclude_prefixes: system.to_vec(),
        ..Default::default()
    };
    let filters = Filters {
        namespace: Some(&ns),
        ..Default::default()
    };
    everywhere("system", &rows, sql, filters, &["plain"]);
    // The count tells of no row that naming the namespace would not return.
    let t = store("system-count", Scan::Parallel, &rows, sql);
    assert_eq!(
        t.store.count_hidden(&system, None, None).unwrap(),
        (1, vec![("archive:".into(), 1)])
    );
}

#[test]
fn tags_and_sources_are_matched_by_both_retrievers() {
    let rows = [
        PLAIN,
        ("other", "user", None, "default", None, "/m/other.md"),
    ];
    let retag = "UPDATE chunks SET tags='[\"u\"]' WHERE content='needle other'";
    let meta = SearchMetadataFilter {
        tags_any: vec!["t".into()],
        ..Default::default()
    };
    everywhere(
        "tags",
        &rows,
        retag,
        Filters {
            metadata: Some(&meta),
            ..Default::default()
        },
        &["plain"],
    );
    everywhere(
        "source",
        &rows,
        "",
        Filters {
            source_filter: Some("/n/"),
            ..Default::default()
        },
        &["plain"],
    );
}

#[test]
fn tag_expansion_reads_only_what_the_search_could_return() {
    let rows = [
        PLAIN,
        (
            "b",
            "project_shared",
            Some("/b"),
            "default",
            None,
            "/b/x.md",
        ),
        ("held", "user", None, "default", None, "/n/held.md"),
    ];
    let sql = "UPDATE chunks SET tags='[\"secret\"]' WHERE source_file<>'/n/plain.md'; \
               INSERT INTO held_sources VALUES ('/n/held.md', '', '', 'source_missing')";
    let t = store("expansion", Scan::Parallel, &rows, sql);
    assert_eq!(t.store.tags_by_count(None, None, None).unwrap(), ["t"]);
}

/// The neighbours of the first row and the visible total around it.
fn window(name: &str, hold: &str) -> (Vec<String>, i64) {
    let one_file = |name| -> Row { (name, "user", None, "default", None, "/n/file.md") };
    let summary: Row = (
        "summary",
        "user",
        None,
        "default",
        Some("consolidation_policy"),
        "/n/file.md",
    );
    let t = store(
        name,
        Scan::Parallel,
        &[one_file("hit"), summary, one_file("next")],
        hold,
    );
    let anchors = [id(0)];
    let windows = t
        .store
        .context_windows("/n/file.md", &anchors, 5, None, &[], None, None, None)
        .unwrap();
    let rows = windows[&anchors[0]].clone().unwrap();
    let after = rows
        .after
        .iter()
        .map(|c| c.content.replace("needle ", ""))
        .collect();
    (after, rows.visible_total_excluding_anchor)
}

#[test]
fn a_context_window_hides_and_does_not_count_what_a_search_hides() {
    assert_eq!(
        window("window-open", ""),
        (vec!["summary".into(), "next".into()], 2)
    );
    // The summary is judged by the key cut from its own, whatever that key is.
    let parent = "/n/file.md".len().saturating_sub(".consolidated.md".len());
    let cut = &"/n/file.md"[..parent];
    for (n, reason) in ["redaction_blocked", "source_missing"].iter().enumerate() {
        let hold = format!("INSERT INTO held_sources VALUES ('{cut}', '', '', '{reason}')");
        assert_eq!(
            window(&format!("window-{n}"), &hold),
            (vec!["next".into()], 1),
            "{reason}"
        );
    }
    let hold = "INSERT INTO held_sources VALUES ('/n/file.md', '', '', 'redaction_blocked')";
    assert_eq!(window("window-all", hold), (vec![], 0));
}

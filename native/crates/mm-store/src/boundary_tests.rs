//! One test per filter that keeps a row from a caller. Each fails when its filter is taken out
//! of the statement that reads the row; the parallel and the plain form are both asked.

use mm_core::filter::{NamespaceFilter, ScopeFilter, SearchMetadataFilter};
use mm_core::model::SearchResult;

use std::sync::Arc;
use std::sync::atomic::{AtomicUsize, Ordering};

use crate::{Desk, Filters, KnnRequest, Scan, Store, StoreConfig};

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

/// The absolute paths in `text`, as this system stores them: `/n/a.md` is `C:\n\a.md` on Windows.
fn native(text: &str) -> String {
    if cfg!(unix) {
        return text.to_owned();
    }
    let mut out = String::new();
    for c in text.chars() {
        match c {
            '/' if out.ends_with(|c: char| c.is_alphanumeric()) => out.push('\\'),
            '/' => out.push_str("C:\\"),
            c => out.push(c),
        }
    }
    out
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
                        native(source),
                        n as i64,
                        namespace,
                        scope,
                        root.map(native),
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
            Ok(db.execute_batch(&native(sql))?)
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
    let root = filters.project_root.map(native);
    let filters = Filters {
        project_root: root.as_deref(),
        ..filters
    };
    for scan in [Scan::Parallel, Scan::Sql] {
        let t = store(name, scan, rows, sql);
        for (read, got) in ["bm25", "dense", "recall"]
            .iter()
            .zip(seen(&t.store, filters))
        {
            assert_eq!(got, want, "{read}, {scan:?}");
        }
        if cfg!(unix) && scan == Scan::Parallel {
            through_a_desk(t, filters, want);
        }
    }
}

/// The two large reads once more, made by a [`Desk`].
fn through_a_desk(mut t: Temp, filters: Filters, want: &[&str]) {
    let answers = Arc::new(AtomicUsize::new(0));
    let (desk, counted) = (Desk::default(), answers.clone());
    t.store.messenger = Some(Box::new(move |question| {
        let answer = Some(desk.answer(question)).filter(|a| !a.is_empty())?;
        counted.fetch_add(1, Ordering::SeqCst);
        Some(answer)
    }));
    let [bm25, dense, _] = seen(&t.store, filters);
    assert_eq!(bm25, want, "bm25, desk");
    assert_eq!(dense, want, "dense, desk");
    assert_eq!(answers.load(Ordering::SeqCst), 2);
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
            source_filter: Some(&native("/n/")),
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
    let tags = t.store.tags_by_count(None, None, None).unwrap();
    let tags: Vec<_> = tags.iter().map(mm_core::pyjson::Val::py_repr).collect();
    assert_eq!(tags, ["'t'"]);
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
        .context_windows(
            &native("/n/file.md"),
            &anchors,
            5,
            None,
            &[],
            None,
            None,
            None,
            true,
        )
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
    let parent = native("/n/file.md")
        .len()
        .saturating_sub(".consolidated.md".len());
    let cut = &native("/n/file.md")[..parent];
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

#[test]
fn a_damaged_timestamp_does_not_stop_the_walk_over_chunks_without_entities() {
    let sql = "UPDATE chunks SET created_at = 'soon'; UPDATE chunks SET updated_at = x'00'";
    let kept = store("bare", Scan::Sql, &[PLAIN, PLAIN], sql);
    assert_eq!(kept.store.chunks_missing_entities(0, 10).unwrap().len(), 2);
}

/// Windows opens one file under many spellings. A caller's spelling must find the file's rows, and
/// a hold must keep them out, whichever it is.
#[cfg(windows)]
#[test]
fn a_hold_is_kept_for_every_spelling_of_a_windows_path() {
    let dir = std::env::temp_dir().join(format!("Mm-Holds-{}", std::process::id()));
    std::fs::create_dir_all(dir.join("Notes")).unwrap();
    std::fs::write(dir.join(r"Notes\Held.md"), "x").unwrap();
    std::fs::write(dir.join(r"Notes\Open.md"), "x").unwrap();
    let key = |name: &str| mm_core::sources::norm_path(&format!(r"{}\Notes\{name}", dir.display()));
    let (held, open) = (key("Held.md"), key("Open.md"));
    let t = store("spellings", Scan::Parallel, &[PLAIN; 5], "");
    t.store
        .write(|db| {
            for (source, first) in [(&held, 1), (&open, 3)] {
                db.execute(
                    "UPDATE chunks SET source_file=? WHERE start_line IN (?, ?)",
                    rusqlite::params![source, first, first + 1],
                )?;
            }
            db.execute(
                "INSERT INTO held_sources VALUES (?, '', '', 'redaction_blocked')",
                [&held],
            )?;
            Ok(())
        })
        .unwrap();
    let window = |source: &str, anchor: usize| {
        let anchors = [id(anchor)];
        let windows = t
            .store
            .context_windows(source, &anchors, 5, None, &[], None, None, None, true)
            .unwrap();
        let found = windows[&anchors[0]].clone();
        found
            .unwrap_or_else(|| panic!("{source}"))
            .visible_total_excluding_anchor
    };
    for (stored, anchor, others) in [(&held, 1, 0), (&open, 3, 1)] {
        for spelled in [
            stored.clone(),
            stored.to_uppercase(),
            stored.to_lowercase(),
            stored.replace('\\', "/"),
            stored.replace(r"\Notes\", r"\none\..\notes\"),
        ] {
            assert_eq!(window(&spelled, anchor), others, "{spelled}");
            let meta = SearchMetadataFilter {
                source_exact: vec![spelled.clone()],
                ..Default::default()
            };
            let filters = Filters {
                metadata: Some(&meta),
                ..Default::default()
            };
            let want: &[&str] = if others == 0 {
                &[]
            } else {
                &["plain", "plain"]
            };
            for (read, got) in seen(&t.store, filters).iter().enumerate() {
                assert_eq!(got, want, "{read} {spelled}");
            }
        }
    }
    let _ = std::fs::remove_dir_all(&dir);
}

/// Each value gets a stand-in, in the words Python logs, and none of them hides the row.
#[test]
fn damaged_fields_are_read_as_python_reads_them() {
    let sql = "UPDATE chunks SET tags = 'x', heading_hierarchy = '[', chunk_type = 'mystery', \
               created_at = 'soon', updated_at = '2026-01-01T00:00:00Z' WHERE rowid = 1; \
               UPDATE chunks SET tags = '{}', heading_hierarchy = '7', chunk_type = x'00', \
               created_at = x'00', updated_at = '2026-01-01T01:00:00.5-03:30' WHERE rowid = 2";
    for scan in [Scan::Parallel, Scan::Sql] {
        let two = [PLAIN, ("b", "user", None, "default", None, "/n/b.md")];
        let kept = store("damaged", scan, &two, sql);
        let mut found = kept
            .store
            .bm25_search("needle", 9, &Filters::default(), false)
            .unwrap();
        found.sort_by(|a, b| a.chunk.id.cmp(&b.chunk.id));
        let [a, b] = [&found[0].chunk, &found[1].chunk];
        for chunk in [a, b] {
            assert!(chunk.metadata.tags.is_empty() && chunk.metadata.heading_hierarchy.is_empty());
            assert_eq!(chunk.metadata.chunk_type, "raw_text");
            assert!(mm_core::isotime::parse_iso(&chunk.created_at).is_some());
        }
        assert_eq!(a.updated_at, "2026-01-01T00:00:00+00:00");
        assert_eq!(b.updated_at, "2026-01-01T01:00:00.500000-03:30");
        let first = id(0);
        assert_eq!(
            a.warnings,
            [
                format!("Corrupted heading_hierarchy for chunk {first}"),
                format!("Unknown chunk_type 'mystery' for chunk {first}"),
                format!("Corrupted tags for chunk {first}"),
                format!("Corrupted created_at for chunk {first}"),
            ]
        );
    }
}

#[test]
fn a_tag_that_no_set_holds_fails_the_leg_that_filters_after_the_read() {
    let sql = "UPDATE chunks SET tags = '[\"t\", [1]]'";
    let meta = SearchMetadataFilter {
        tags_any: vec!["t".into()],
        ..Default::default()
    };
    let filters = Filters {
        metadata: Some(&meta),
        ..Default::default()
    };
    for scan in [Scan::Parallel, Scan::Sql] {
        let kept = store("nested-tag", scan, &[PLAIN], sql);
        assert_eq!(
            kept.store
                .bm25_search("needle", 9, &filters, false)
                .unwrap()
                .len(),
            1
        );
        let dense = kept.store.dense_search(&KnnRequest {
            embedding: &VECTOR,
            top_k: 9,
            filters,
            exhaustive: false,
            escalate: true,
            probe: None,
        });
        let error = dense.unwrap_err();
        assert_eq!(error.python_type(), "TypeError");
        assert_eq!(error.to_string(), "unhashable type: 'list'");
        let tags = kept.store.tag_counts(None, None, None).unwrap();
        let tags: Vec<_> = tags.iter().map(|(tag, n)| (tag.py_repr(), *n)).collect();
        assert_eq!(tags, [("'[1]'".into(), 1), ("'t'".into(), 1)]);
    }
}

#[test]
fn a_damaged_search_history_ends_the_listing() {
    let sql = "INSERT INTO query_history (query_text, query_embedding, result_chunk_ids, \
               result_scores, created_at, run_id, project_key, legacy_unscoped) \
               VALUES ('q', x'', '[1, 2]', 'x', '2026-01-01', 'r', 'user', 0)";
    let kept = store("history", Scan::Sql, &[PLAIN], sql);
    let listed = || kept.store.past_searches(5, None, None);
    let error = listed().unwrap_err();
    assert!(
        matches!(error, crate::write::WriteError::Raised("ValueError", _)),
        "{error}"
    );
    let mend = "UPDATE query_history SET result_scores = ''";
    kept.store.write(|db| Ok(db.execute_batch(mend)?)).unwrap();
    assert_eq!(listed().unwrap()[0].results, 2);
}

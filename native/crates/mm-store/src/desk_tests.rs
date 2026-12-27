//! A desk has to answer as a new process would, whatever other processes did since its last
//! answer: commits, checkpoints, a file that shrank, a file that is another one now.

use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

use rusqlite::Connection;

use crate::{Desk, Filters, KnnRequest, Scan, Store, StoreConfig};

const DIMENSION: usize = 8;

struct Dice(u64);

impl Dice {
    fn below(&mut self, n: u64) -> u64 {
        self.0 ^= self.0 << 13;
        self.0 ^= self.0 >> 7;
        self.0 ^= self.0 << 17;
        self.0 % n
    }

    fn vector(&mut self) -> Vec<f32> {
        // Few values, so that distances tie.
        (0..DIMENSION).map(|_| self.below(5) as f32 - 2.0).collect()
    }
}

struct Dir(PathBuf);

impl Dir {
    fn new(name: &str) -> Self {
        let dir = std::env::temp_dir().join(format!("mm-desk-{name}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        Self(dir)
    }
}

impl Drop for Dir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn open(dir: &Path) -> Store {
    Store::open(&StoreConfig {
        sqlite_path: dir.join("s.db").to_string_lossy().into_owned(),
        dimension: DIMENSION,
        embedding_provider: "ollama".into(),
        embedding_model: "toy".into(),
        embedding_policy_fingerprint: "ollama:v1".into(),
        embedding_max_sequence_tokens: None,
        fts_tokenizer: "unicode61".into(),
        bm25_path_fallback: true,
        extract_entities: false,
    })
    .unwrap()
}

fn insert(db: &Connection, dice: &mut Dice, rows: usize) {
    db.execute_batch("BEGIN IMMEDIATE").unwrap();
    for _ in 0..rows {
        let words = ["needle", "hay", "straw", "barn"];
        let text: Vec<&str> = (0..40).map(|_| words[dice.below(4) as usize]).collect();
        let text = text.join(" ");
        // A tag can be there twice, and be written in more than one way.
        let tags = [
            "[]",
            "[]",
            "[\"a\"]",
            "[\"b\", \"a\"]",
            "[\"a\",\"a\"]",
            "[\"\\u0062\"]",
            "[\"é\"]",
        ];
        let tags = tags[dice.below(7) as usize];
        let id = format!("00000000-0000-4000-8000-{:012x}", dice.below(1 << 47));
        db.execute(
            "INSERT INTO chunks(id, content, content_hash, source_file, start_line, tags, \
             namespace, created_at, updated_at, scope) VALUES \
             (?1, ?2, ?1, '/n/a.md', 1, ?3, 'default', '2026-01-01', '2026-01-01', 'user')",
            rusqlite::params![id, text, tags],
        )
        .unwrap();
        let rowid = db.last_insert_rowid();
        db.execute(
            "INSERT INTO chunks_fts(rowid, content, source_file) VALUES (?, ?, 'a')",
            rusqlite::params![rowid, text],
        )
        .unwrap();
        let vector: Vec<u8> = dice.vector().iter().flat_map(|x| x.to_le_bytes()).collect();
        db.execute(
            "INSERT INTO chunks_vec(rowid, embedding) VALUES (?, ?)",
            rusqlite::params![rowid, vector],
        )
        .unwrap();
    }
    db.execute_batch("COMMIT").unwrap();
}

fn delete(db: &Connection, dice: &mut Dice, one_in: u64) {
    // Chosen first: the rows that name them go one table after another.
    let rest = dice.below(one_in);
    db.execute_batch(&format!(
        "BEGIN IMMEDIATE; \
         DELETE FROM chunks_vec WHERE rowid IN (SELECT rowid FROM chunks WHERE rowid % {one_in} = {rest}); \
         DELETE FROM chunks_fts WHERE rowid IN (SELECT rowid FROM chunks WHERE rowid % {one_in} = {rest}); \
         DELETE FROM chunks WHERE rowid % {one_in} = {rest}; COMMIT"
    ))
    .unwrap();
}

type Seen = (Vec<Vec<(String, u64)>>, Vec<(String, i64)>);

fn seen(store: &Store, vector: &[f32]) -> Seen {
    let filters = Filters::default();
    let dense = store.dense_search(&KnnRequest {
        embedding: vector,
        top_k: 30,
        filters,
        exhaustive: false,
        escalate: true,
        probe: None,
    });
    let words = store.bm25_search("needle straw", 30, &filters, false);
    let tags = store.tag_counts(None, None, None).unwrap();
    let tags = tags.iter().map(|(tag, n)| (tag.py_str(), *n)).collect();
    let found = [dense, words]
        .map(|found| {
            found
                .unwrap()
                .into_iter()
                .map(|r| (r.chunk.id, r.score.to_bits()))
                .collect()
        })
        .to_vec();
    (found, tags)
}

#[derive(Default)]
struct Asked {
    desk: Arc<Desk>,
    made: Arc<AtomicUsize>,
}

impl Asked {
    /// Another process's view of the store at `dir`, which has the desk read for it.
    fn store(&self, dir: &Path) -> Store {
        let (desk, made) = (self.desk.clone(), self.made.clone());
        open(dir).with_messenger(Box::new(move |question| {
            let answer = Some(desk.answer(question)).filter(|a| !a.is_empty())?;
            made.fetch_add(1, Ordering::SeqCst);
            Some(answer)
        }))
    }

    fn agrees(&self, dir: &Path, dice: &mut Dice, what: &str) {
        let vector = dice.vector();
        let before = self.made.load(Ordering::SeqCst);
        let got = seen(&self.store(dir), &vector);
        let made = self.made.load(Ordering::SeqCst) - before;
        assert_eq!(made, 3, "{what}: the desk did not answer");
        let want = seen(&open(dir).with_scan(Scan::Sql), &vector);
        assert_eq!(got, want, "{what}");
    }
}

fn filled(dir: &Path, dice: &mut Dice, rows: usize) {
    open(dir)
        .write(|db| {
            insert(db, dice, rows);
            Ok(())
        })
        .unwrap();
}

#[test]
fn every_commit_and_checkpoint_is_seen() {
    let (dir, mut dice, asked) = (Dir::new("commits"), Dice(77), Asked::default());
    let dir = dir.0.as_path();
    filled(dir, &mut dice, 9000);
    asked.agrees(dir, &mut dice, "first");
    for step in 0..40 {
        let what = open(dir)
            .write(|db| {
                Ok(match dice.below(8) {
                    0 | 1 => {
                        insert(db, &mut dice, 40);
                        "insert"
                    }
                    2 => {
                        insert(db, &mut dice, 1500);
                        "many"
                    }
                    3 | 4 => {
                        delete(db, &mut dice, 7);
                        "delete"
                    }
                    5 => {
                        db.query_row("PRAGMA wal_checkpoint(TRUNCATE)", [], |_| Ok(()))?;
                        "checkpoint"
                    }
                    6 => {
                        delete(db, &mut dice, 2);
                        db.execute_batch("VACUUM")?;
                        db.query_row("PRAGMA wal_checkpoint(TRUNCATE)", [], |_| Ok(()))?;
                        "shrink"
                    }
                    _ => {
                        db.execute_batch("UPDATE chunks SET access_count = access_count + 1")?;
                        "touch"
                    }
                })
            })
            .unwrap();
        asked.agrees(dir, &mut dice, &format!("{step}: {what}"));
    }
}

#[test]
fn another_file_at_the_same_path_is_opened() {
    let (dir, mut dice, asked) = (Dir::new("replaced"), Dice(5), Asked::default());
    let dir = dir.0.as_path();
    for round in 0..4 {
        filled(dir, &mut dice, 300);
        asked.agrees(dir, &mut dice, &format!("file {round}"));
        std::fs::remove_dir_all(dir).unwrap();
    }
}

#[test]
fn a_changed_keyword_table_is_left_to_the_store() {
    let (dir, mut dice, asked) = (Dir::new("schema"), Dice(9), Asked::default());
    let dir = dir.0.as_path();
    filled(dir, &mut dice, 300);
    asked.agrees(dir, &mut dice, "before");
    // Opened before the change, so this one still takes the table for the known one.
    let store = asked.store(dir);
    open(dir)
        .write(|db| {
            Ok(db.execute_batch(
                "DROP TABLE chunks_fts; CREATE VIRTUAL TABLE chunks_fts USING \
                 fts5(content, source_file, tokenize='porter unicode61')",
            )?)
        })
        .unwrap();
    let words = ["needle".to_owned()];
    let found = store.ask_keywords(&words, &["content"], 5, &Filters::default());
    assert!(found.is_none());
}

#[test]
fn reads_beside_a_writer_see_one_commit() {
    let (dir, mut dice, asked) = (Dir::new("beside"), Dice(3), Asked::default());
    let dir = dir.0.as_path();
    filled(dir, &mut dice, 9000);
    let vector = dice.vector();
    let want = seen(&open(dir).with_scan(Scan::Sql), &vector);
    let done = AtomicBool::new(false);
    let results: Vec<Seen> = std::thread::scope(|threads| {
        // The writer takes vectors out and puts them back in one transaction, so a read of two
        // commits at once would lose rows or have them twice.
        threads.spawn(|| {
            let store = open(dir);
            let mut round = 0;
            while !done.load(Ordering::SeqCst) {
                round += 1;
                store
                    .write(|db| {
                        db.execute_batch(
                            "CREATE TEMP TABLE IF NOT EXISTS kept(id INTEGER, v BLOB); \
                             BEGIN IMMEDIATE; DELETE FROM kept; \
                             INSERT INTO kept SELECT rowid, embedding FROM chunks_vec \
                             WHERE rowid % 9 = 4; \
                             DELETE FROM chunks_vec WHERE rowid % 9 = 4; \
                             INSERT INTO chunks_vec(rowid, embedding) SELECT id, v FROM kept; \
                             COMMIT",
                        )?;
                        if round % 5 == 0 {
                            db.query_row("PRAGMA wal_checkpoint(PASSIVE)", [], |_| Ok(()))?;
                        }
                        Ok(())
                    })
                    .unwrap();
            }
        });
        let store = asked.store(dir);
        let results = (0..60).map(|_| seen(&store, &vector)).collect();
        done.store(true, Ordering::SeqCst);
        results
    });
    for got in results {
        assert_eq!(got, want);
    }
    assert!(asked.made.load(Ordering::SeqCst) > 100);
}

/// What an older memtomem would have left, in a store the desk has open and reads while it is
/// upgraded.
const AGED: &str = "
    DROP INDEX idx_chunks_unique_content;
    INSERT INTO chunks(rowid, id, content, content_hash, source_file, start_line, namespace,
        created_at, updated_at, scope)
        SELECT rowid + 100000, 'twin-' || id, content, content_hash, source_file, start_line,
        namespace, '2026-02-01', '2026-02-01', scope FROM chunks WHERE rowid % 3 = 0;
    INSERT INTO chunks_fts(rowid, content, source_file)
        SELECT rowid, content, source_file FROM chunks WHERE rowid > 100000;
    INSERT INTO chunks_vec(rowid, embedding)
        SELECT rowid + 100000, embedding FROM chunks_vec WHERE rowid % 3 = 0;
    ALTER TABLE chunks DROP COLUMN source_read_only;
    UPDATE chunks SET source_file = '/n/cafe' || char(769) || '.md' WHERE rowid % 2 = 0;
    DELETE FROM _memtomem_meta WHERE key IN ('tags_unicode_repair_v1', 'fts_source_text_v1',
        'chunk_timestamps_utc_repair_v1', 'schema_version');";

#[test]
fn an_upgrade_and_a_moved_key_are_seen_and_not_held_up() {
    let (dir, mut dice, asked) = (Dir::new("upgrade"), Dice(5), Asked::default());
    let dir = dir.0.as_path();
    filled(dir, &mut dice, 9000);
    asked.agrees(dir, &mut dice, "before");
    let aging = Connection::open(dir.join("s.db")).unwrap();
    crate::ffi::register_vec(&aging).unwrap();
    aging.execute_batch(AGED).unwrap();
    // A read under way, as the desk may have one.
    let reader = Connection::open(dir.join("s.db")).unwrap();
    reader.execute_batch("BEGIN").unwrap();
    let count = "SELECT count(*) FROM chunks";
    let before: i64 = reader.query_row(count, [], |r| r.get(0)).unwrap();
    assert_eq!(before, 12_000);

    let started = std::time::Instant::now();
    let store = asked.store(dir);
    assert!(started.elapsed() < crate::open::BUSY_TIMEOUT);
    let after = store.read(|db| Ok(db.query_row(count, [], |r| r.get::<_, i64>(0))?));
    assert_eq!(after.unwrap(), 9000);
    let folds = mm_core::paths::FOLDS_UNICODE_FORMS;
    assert_eq!(store.settle_source_keys().unwrap(), folds);
    assert!(!store.settle_source_keys().unwrap());
    let vector = dice.vector();
    let made = asked.made.load(Ordering::SeqCst);
    assert_eq!(
        seen(&store, &vector),
        seen(&open(dir).with_scan(Scan::Sql), &vector)
    );
    assert_eq!(asked.made.load(Ordering::SeqCst) - made, 3);
    drop(store);
    assert!(!asked.store(dir).settle_source_keys().unwrap());
    asked.agrees(dir, &mut dice, "after");
}

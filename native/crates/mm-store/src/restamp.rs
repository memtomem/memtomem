//! `save_embedding_identity`: another embedding identity for a store that holds no vectors.

use rusqlite::{Connection, OptionalExtension, Transaction, TransactionBehavior};

use crate::error::StoreResult;
use crate::open::{Store, StoreConfig};
use crate::schema::{self, create_vectors, put};

fn vectors(db: &Connection) -> rusqlite::Result<i64> {
    let table = db
        .query_row(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='chunks_vec'",
            [],
            |_| Ok(()),
        )
        .optional()?;
    match table {
        Some(()) => db.query_row("SELECT count(*) FROM chunks_vec", [], |r| r.get(0)),
        None => Ok(0),
    }
}

/// Records the identity of `cfg` in its store and calls `save`, which writes the settings that
/// go with it. A failed `save` leaves the store as it was, except that one without chunks takes any
/// identity it is opened with. `false`: the store holds vectors of another model, and nothing was
/// changed.
pub fn change_empty_identity(
    cfg: &StoreConfig,
    save: impl FnOnce() -> StoreResult<()>,
) -> StoreResult<bool> {
    let store = Store::open(cfg)?;
    store.write(|db| {
        // What the store holds is read again under the write lock.
        let tx = Transaction::new_unchecked(db, TransactionBehavior::Immediate)?;
        let policy = schema::stamp(&tx)?.policy.unwrap_or_default();
        let fits = store.mismatch.is_none()
            && (policy.is_empty() || policy == cfg.embedding_policy_fingerprint);
        if fits {
            save()?;
            return Ok(true);
        }
        if vectors(&tx)? != 0 {
            return Ok(false);
        }
        tx.execute_batch("DROP TABLE IF EXISTS chunks_vec; DROP TABLE IF EXISTS chunks_vec_info")?;
        put(&tx, "embedding_dimension", &cfg.dimension.to_string())?;
        put(&tx, "embedding_provider", &cfg.embedding_provider)?;
        put(&tx, "embedding_model", &cfg.embedding_model)?;
        if !cfg.embedding_policy_fingerprint.is_empty() {
            let policy = &cfg.embedding_policy_fingerprint;
            put(&tx, "embedding_policy_fingerprint", policy)?;
        }
        if let Some(max) = cfg.embedding_max_sequence_tokens {
            put(&tx, "embedding_max_sequence_tokens", &max.to_string())?;
        }
        if cfg.dimension > 0 {
            create_vectors(&tx, cfg.dimension as i64)?;
        }
        save()?;
        tx.commit()?;
        Ok(true)
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::error::StoreError;

    fn config(path: &std::path::Path, provider: &str, dimension: usize) -> StoreConfig {
        StoreConfig {
            sqlite_path: path.to_string_lossy().into_owned(),
            dimension,
            embedding_provider: provider.into(),
            embedding_model: if dimension > 0 { "m".into() } else { "".into() },
            embedding_policy_fingerprint: String::new(),
            embedding_max_sequence_tokens: Some(512),
            fts_tokenizer: "unicode61".into(),
            bm25_path_fallback: true,
            extract_entities: false,
        }
    }

    #[test]
    fn only_a_store_without_vectors_changes_its_model() {
        let path = std::env::temp_dir().join(format!("mm-restamp-{}.db", std::process::id()));
        let _ = std::fs::remove_file(&path);
        let (none, onnx) = (config(&path, "none", 0), config(&path, "onnx", 3));
        let fits = |cfg: &StoreConfig| Store::open(cfg).unwrap().mismatch.is_none();
        Store::open(&none)
            .unwrap()
            .write(|db| {
                let chunk = "INSERT INTO chunks(id, content, content_hash, source_file, \
                             created_at, updated_at) VALUES ('a', 'x', 'x', '/x', '', '')";
                Ok(db.execute_batch(chunk)?)
            })
            .unwrap();

        let refused = change_empty_identity(&onnx, || Err(StoreError::Config("full".into())));
        assert!(refused.is_err() && fits(&none));

        assert!(change_empty_identity(&onnx, || Ok(())).unwrap());
        assert!(fits(&onnx) && !fits(&none));
        assert!(change_empty_identity(&none, || Ok(())).unwrap());
        assert!(change_empty_identity(&onnx, || Ok(())).unwrap());

        Store::open(&onnx)
            .unwrap()
            .write(|db| {
                let vector = "INSERT INTO chunks_vec(rowid, embedding) VALUES (1, '[1,2,3]')";
                Ok(db.execute_batch(vector)?)
            })
            .unwrap();
        let never = || panic!("the settings are not saved");
        assert!(!change_empty_identity(&none, never).unwrap());
        assert!(fits(&onnx));
        let _ = std::fs::remove_file(&path);
    }
}

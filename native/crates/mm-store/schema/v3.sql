CREATE TABLE _memtomem_meta (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        )
;;
CREATE TABLE source_index_receipts (
            source_file TEXT PRIMARY KEY, source_hash TEXT NOT NULL,
            policy TEXT NOT NULL, state_hash TEXT NOT NULL
        , keyed_by_pass INTEGER)
;;
CREATE TABLE held_sources (
            source_file TEXT PRIMARY KEY,
            first_seen_at TEXT NOT NULL,
            last_checked_at TEXT NOT NULL,
            reason TEXT NOT NULL
        )
;;
CREATE TABLE pending_source_checks (
            source_file TEXT PRIMARY KEY,
            queued_at TEXT NOT NULL
        )
;;
CREATE TABLE deferred_reindexes (
            path TEXT PRIMARY KEY,
            token TEXT NOT NULL,
            deferred_at TEXT NOT NULL
        )
;;
CREATE TABLE source_visibility_generations (
            source_file TEXT PRIMARY KEY,
            generation INTEGER NOT NULL
        )
;;
CREATE TABLE chunks (
            id TEXT PRIMARY KEY,
            content TEXT NOT NULL,
            content_hash TEXT NOT NULL,
            source_file TEXT NOT NULL,
            heading_hierarchy TEXT NOT NULL DEFAULT '[]',
            chunk_type TEXT NOT NULL DEFAULT 'raw_text',
            start_line INTEGER NOT NULL DEFAULT 0,
            end_line INTEGER NOT NULL DEFAULT 0,
            language TEXT NOT NULL DEFAULT 'en',
            tags TEXT NOT NULL DEFAULT '[]',
            namespace TEXT NOT NULL DEFAULT 'default',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            access_count INTEGER NOT NULL DEFAULT 0,
            use_count INTEGER NOT NULL DEFAULT 0,
            last_accessed_at TEXT,
            overlap_before INTEGER NOT NULL DEFAULT 0,
            overlap_after INTEGER NOT NULL DEFAULT 0,
            importance_score REAL NOT NULL DEFAULT 0.0,
            valid_from_unix INTEGER,
            valid_to_unix INTEGER,
            scope TEXT NOT NULL DEFAULT 'user',
            project_root TEXT,
            origin TEXT,
            source_span_hash TEXT
        , retrieval_context TEXT NOT NULL DEFAULT '', redaction_count INTEGER NOT NULL DEFAULT 0, source_read_only INTEGER NOT NULL DEFAULT 0)
;;
CREATE TRIGGER invalidate_receipt_on_chunk_update
        AFTER UPDATE OF content, source_file ON chunks
        WHEN NEW.content IS NOT OLD.content OR NEW.source_file IS NOT OLD.source_file
        BEGIN
            DELETE FROM source_index_receipts WHERE source_file = NEW.source_file;
        END
;;
CREATE TRIGGER invalidate_receipt_on_chunk_insert
        AFTER INSERT ON chunks
        BEGIN
            DELETE FROM source_index_receipts WHERE source_file = NEW.source_file;
        END
;;
CREATE VIRTUAL TABLE chunks_fts USING fts5(content, source_file, tokenize='unicode61', prefix='1 2 3')
;;
CREATE UNIQUE INDEX idx_chunks_unique_content ON chunks(namespace, source_file, content_hash, start_line)
;;
CREATE INDEX idx_chunks_source
        ON chunks(source_file)
    
;;
CREATE INDEX idx_chunks_source_start
        ON chunks(source_file, start_line)
    
;;
CREATE INDEX idx_chunks_hash
        ON chunks(content_hash)
    
;;
CREATE INDEX idx_chunks_namespace
        ON chunks(namespace)
    
;;
CREATE INDEX idx_chunks_created_at
        ON chunks(created_at)
    
;;
CREATE INDEX idx_chunks_access_count
        ON chunks(access_count)
    
;;
CREATE INDEX idx_chunks_importance
        ON chunks(importance_score)
    
;;
CREATE INDEX idx_chunks_scope
        ON chunks(scope, project_root)
    
;;
CREATE INDEX idx_chunks_project_root
        ON chunks(project_root)
        WHERE project_root IS NOT NULL
    
;;
CREATE INDEX idx_chunks_policy_source
        ON chunks(source_file)
        WHERE origin = 'consolidation_policy'
    
;;
CREATE TABLE access_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chunk_id TEXT NOT NULL,
            action TEXT NOT NULL,
            query_hash TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (chunk_id) REFERENCES chunks(id) ON DELETE CASCADE
        )
;;
CREATE INDEX idx_access_log_chunk ON access_log(chunk_id)
;;
CREATE INDEX idx_access_log_created ON access_log(created_at)
;;
CREATE TABLE query_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            query_text TEXT NOT NULL,
            query_embedding BLOB NOT NULL,
            result_chunk_ids TEXT NOT NULL,
            result_scores TEXT NOT NULL,
            run_id TEXT,
            observation_json TEXT NOT NULL DEFAULT '{}',
            result_snapshot_json TEXT NOT NULL DEFAULT '[]',
            project_key TEXT,
            effective_scope_json TEXT NOT NULL DEFAULT '[]',
            legacy_unscoped INTEGER NOT NULL DEFAULT 0 CHECK (legacy_unscoped IN (0, 1)),
            created_at TEXT NOT NULL
        )
;;
CREATE INDEX idx_query_history_created ON query_history(created_at)
;;
CREATE INDEX idx_query_history_project_created ON query_history(project_key, legacy_unscoped, created_at)
;;
CREATE UNIQUE INDEX idx_query_history_run_id ON query_history(run_id)
;;
CREATE TABLE search_feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL REFERENCES query_history(run_id) ON DELETE CASCADE,
            chunk_id TEXT NOT NULL,
            judgment TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
;;
CREATE UNIQUE INDEX idx_search_feedback_run_chunk ON search_feedback(run_id, chunk_id)
;;
CREATE TABLE eval_cases (
            case_id TEXT PRIMARY KEY,
            name TEXT,
            query_text TEXT NOT NULL,
            top_k INTEGER NOT NULL,
            filters_json TEXT NOT NULL DEFAULT '{}',
            source_run_id TEXT,
            promoted_profile_fingerprint TEXT NOT NULL,
            promoted_corpus_fingerprint TEXT NOT NULL,
            promoted_index_fingerprint TEXT NOT NULL,
            promotion_snapshot_json TEXT NOT NULL DEFAULT '[]',
            version INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
;;
CREATE UNIQUE INDEX idx_eval_cases_name ON eval_cases(name) WHERE name IS NOT NULL
;;
CREATE TABLE eval_case_labels (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            case_id TEXT NOT NULL REFERENCES eval_cases(case_id) ON DELETE CASCADE,
            chunk_id TEXT,
            content_hash TEXT NOT NULL,
            judgment TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
;;
CREATE UNIQUE INDEX idx_eval_case_labels_case_hash ON eval_case_labels(case_id, content_hash)
;;
CREATE TABLE namespace_metadata (
            namespace TEXT PRIMARY KEY,
            description TEXT NOT NULL DEFAULT '',
            color TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
;;
CREATE TABLE sessions (
            id TEXT PRIMARY KEY,
            agent_id TEXT NOT NULL DEFAULT 'default',
            started_at TEXT NOT NULL,
            ended_at TEXT,
            summary TEXT,
            metadata TEXT NOT NULL DEFAULT '{}',
            namespace TEXT NOT NULL DEFAULT 'default'
        )
;;
CREATE INDEX idx_sessions_agent ON sessions(agent_id)
;;
CREATE INDEX idx_sessions_started ON sessions(started_at)
;;
CREATE TABLE session_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
            event_type TEXT NOT NULL,
            content TEXT NOT NULL,
            chunk_ids TEXT DEFAULT '[]',
            created_at TEXT NOT NULL
        , metadata TEXT DEFAULT '{}')
;;
CREATE INDEX idx_session_events_session ON session_events(session_id)
;;
CREATE TABLE working_memory (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL,
            session_id TEXT,
            created_at TEXT NOT NULL,
            expires_at TEXT,
            promoted BOOLEAN DEFAULT 0
        )
;;
CREATE INDEX idx_working_session_created ON working_memory(session_id, created_at)
;;
CREATE INDEX idx_working_expires ON working_memory(expires_at) WHERE expires_at IS NOT NULL
;;
CREATE TABLE idempotency_ledger (
            tool TEXT NOT NULL,
            key TEXT NOT NULL,
            result TEXT,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            PRIMARY KEY (tool, key)
        )
;;
CREATE INDEX idx_idempotency_expires ON idempotency_ledger(expires_at)
;;
CREATE TABLE chunk_relations (
            source_id TEXT NOT NULL,
            target_id TEXT NOT NULL,
            relation_type TEXT NOT NULL DEFAULT 'related',
            created_at TEXT NOT NULL,
            PRIMARY KEY (source_id, target_id),
            FOREIGN KEY (source_id) REFERENCES chunks(id) ON DELETE CASCADE,
            FOREIGN KEY (target_id) REFERENCES chunks(id) ON DELETE CASCADE
        )
;;
CREATE INDEX idx_relations_source ON chunk_relations(source_id)
;;
CREATE INDEX idx_relations_target ON chunk_relations(target_id)
;;
CREATE TABLE chunk_links (
            source_id TEXT,
            target_id TEXT NOT NULL,
            link_type TEXT NOT NULL DEFAULT 'shared',
            namespace_target TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (target_id, link_type),
            FOREIGN KEY (source_id) REFERENCES chunks(id) ON DELETE SET NULL,
            FOREIGN KEY (target_id) REFERENCES chunks(id) ON DELETE CASCADE
        )
;;
CREATE INDEX idx_chunk_links_source ON chunk_links(source_id, link_type)
;;
CREATE INDEX idx_chunk_links_namespace ON chunk_links(namespace_target)
;;
CREATE TABLE chunk_entities (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chunk_id TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            entity_value TEXT NOT NULL,
            confidence REAL NOT NULL DEFAULT 1.0,
            position INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL,
            FOREIGN KEY (chunk_id) REFERENCES chunks(id) ON DELETE CASCADE
        )
;;
CREATE INDEX idx_entities_chunk ON chunk_entities(chunk_id)
;;
CREATE INDEX idx_entities_type ON chunk_entities(entity_type)
;;
CREATE INDEX idx_entities_type_value ON chunk_entities(entity_type, entity_value)
;;
CREATE UNIQUE INDEX idx_entities_unique ON chunk_entities(chunk_id, entity_type, entity_value COLLATE NOCASE)
;;
CREATE TABLE memory_candidates (
            id TEXT PRIMARY KEY,
            session_id TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
            kind TEXT NOT NULL,
            operation TEXT NOT NULL,
            destination TEXT NOT NULL,
            content TEXT NOT NULL,
            evidence TEXT NOT NULL DEFAULT '[]',
            matched_existing_ids TEXT NOT NULL DEFAULT '[]',
            confidence REAL NOT NULL,
            sensitivity TEXT NOT NULL DEFAULT 'normal',
            proposed_diff TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            extractor_version TEXT NOT NULL,
            fingerprint TEXT NOT NULL,
            reviewer TEXT,
            decision_reason TEXT,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            decided_at TEXT,
            claim_started_at TEXT,
            UNIQUE(session_id, fingerprint)
        )
;;
CREATE INDEX idx_memory_candidates_status ON memory_candidates(status, created_at)
;;
CREATE INDEX idx_memory_candidates_stale_claim ON memory_candidates(status, claim_started_at)
;;
CREATE TABLE memory_candidate_transitions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            candidate_id TEXT NOT NULL REFERENCES memory_candidates(id) ON DELETE CASCADE,
            from_status TEXT NOT NULL,
            to_status TEXT NOT NULL,
            actor TEXT NOT NULL,
            reason TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
;;
CREATE INDEX idx_memory_candidate_transitions_candidate ON memory_candidate_transitions(candidate_id, created_at)
;;
CREATE TABLE canonical_entities (
            id TEXT PRIMARY KEY,
            canonical_name TEXT NOT NULL,
            entity_type TEXT NOT NULL,
            aliases TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            UNIQUE(canonical_name, entity_type)
        )
;;
CREATE TABLE memory_assertions (
            id TEXT PRIMARY KEY,
            subject_entity_id TEXT NOT NULL REFERENCES canonical_entities(id) ON DELETE CASCADE,
            predicate TEXT NOT NULL,
            object_value TEXT NOT NULL,
            source_chunk_id TEXT REFERENCES chunks(id) ON DELETE SET NULL,
            recorded_at TEXT NOT NULL,
            valid_from TEXT,
            valid_to TEXT,
            status TEXT NOT NULL DEFAULT 'active',
            confidence REAL NOT NULL DEFAULT 1.0,
            extractor_version TEXT NOT NULL
        )
;;
CREATE INDEX idx_memory_assertions_lookup ON memory_assertions(subject_entity_id, predicate, status)
;;
CREATE INDEX idx_memory_assertions_source_chunk ON memory_assertions(source_chunk_id)
;;
CREATE TABLE assertion_edges (
            source_assertion_id TEXT NOT NULL REFERENCES memory_assertions(id) ON DELETE CASCADE,
            target_assertion_id TEXT NOT NULL REFERENCES memory_assertions(id) ON DELETE CASCADE,
            edge_type TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (source_assertion_id, target_assertion_id, edge_type)
        )
;;
CREATE TABLE memory_policies (
            id TEXT PRIMARY KEY,
            name TEXT NOT NULL UNIQUE,
            policy_type TEXT NOT NULL,
            config TEXT NOT NULL DEFAULT '{}',
            enabled INTEGER NOT NULL DEFAULT 1,
            namespace_filter TEXT,
            last_run_at TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        )
;;
CREATE TABLE maintenance_runs (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            kind            TEXT NOT NULL,
            policy_name     TEXT,
            source          TEXT NOT NULL,
            status          TEXT NOT NULL,
            started_at      TEXT NOT NULL,
            completed_at    TEXT,
            affected_count  INTEGER NOT NULL DEFAULT 0,
            namespaces_json TEXT NOT NULL DEFAULT '[]',
            summary_json    TEXT NOT NULL DEFAULT '{}',
            error           TEXT
        )
;;
CREATE INDEX idx_maintenance_runs_kind ON maintenance_runs(kind, id)
;;
CREATE INDEX idx_maintenance_runs_policy ON maintenance_runs(policy_name, id)
;;
CREATE INDEX idx_maintenance_runs_started ON maintenance_runs(started_at)
;;
CREATE TABLE update_review_coverage (
            project_root TEXT NOT NULL,
            sha          TEXT NOT NULL,
            run_id       TEXT NOT NULL,
            reviewed_at  TEXT NOT NULL,
            PRIMARY KEY (project_root, sha)
        )
;;
CREATE INDEX idx_update_review_coverage_reviewed ON update_review_coverage(reviewed_at)
;;
CREATE TABLE health_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tier TEXT NOT NULL,
            check_name TEXT NOT NULL,
            value_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'ok',
            created_at REAL NOT NULL
        )
;;
CREATE INDEX idx_health_snap_name ON health_snapshots(check_name, created_at)
;;
CREATE TABLE schedules (
            id              TEXT PRIMARY KEY,
            cron_expr       TEXT NOT NULL,
            job_kind        TEXT NOT NULL,
            params_json     TEXT NOT NULL DEFAULT '{}',
            enabled         INTEGER NOT NULL DEFAULT 1,
            created_at      TEXT NOT NULL,
            last_run_at     TEXT,
            last_run_status TEXT,
            last_run_error  TEXT,
            last_run_result TEXT,
            job_state       TEXT
        )
;;
CREATE INDEX idx_schedules_enabled ON schedules(enabled)
;;
CREATE TABLE hermes_mirror_entries (
            owner      TEXT NOT NULL,
            target     TEXT NOT NULL,
            entry_key  TEXT NOT NULL,
            content    TEXT NOT NULL,
            ts         INTEGER NOT NULL,
            tombstone  INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (owner, target, entry_key)
        )
;;
CREATE TABLE hermes_mirror_targets (
            owner             TEXT NOT NULL,
            target            TEXT NOT NULL,
            revision          INTEGER NOT NULL DEFAULT 0,
            rendered_revision INTEGER NOT NULL DEFAULT 0,
            render_pending    INTEGER NOT NULL DEFAULT 0,
            purged_at         INTEGER,
            updated_at        TEXT NOT NULL,
            PRIMARY KEY (owner, target)
        )

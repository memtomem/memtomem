//! `mem_config` with a value: changing a setting of the running server, and saving it.

use super::{Native, Watcher, log, not_served, raised};
use crate::engine::Engine;
use crate::settings::{accepted, refused_value, saved_note};
use mm_core::config::{Attribute, Config, SaveError, is_mutable};
use mm_core::error::{Class, CoreError};
use mm_core::masking::mask_secrets;
use mm_core::pyjson::Val;
use mm_mcp::backend::{Answer, Failure};
use std::sync::PoisonError;

/// A setting that was accepted, or the reply that refuses it.
type Checked<T> = Result<T, String>;

fn unsupported(error: CoreError) -> Failure {
    match error {
        CoreError::Unsupported(why) => Failure::NotServed(why),
        CoreError::Raised { class, message } => match class {
            Class::Value | Class::Config => Failure::Known(message),
            Class::Runtime => raised("RuntimeError".into(), message),
            _ => raised("OSError".into(), message),
        },
    }
}

/// `_set_config_key` on a copy of `config`, with the text that says what was set.
fn set_key(live: &Engine, key: &str, value: &Val) -> Answer<Checked<(Config, String)>> {
    let refused = |text: String| Ok(Err(text));
    let parts: Vec<&str> = key.split('.').collect();
    let [section, field] = parts[..] else {
        return refused(format!(
            "Key must be in 'section.field' format (e.g. 'search.default_top_k'). Got: '{key}'"
        ));
    };
    let private = || not_served(format!("'{key}' names a part of the settings object"));
    match Config::has_section(section) {
        Attribute::Has => {}
        Attribute::HasNot => {
            return refused(format!("Section '{section}' not found in configuration."));
        }
        Attribute::Private => return private(),
    }
    match live.config.has_field(section, field) {
        Attribute::Has => {}
        Attribute::HasNot => {
            return refused(format!("Field '{field}' not found in section '{section}'."));
        }
        Attribute::Private => return private(),
    }
    if section == "session_trace" {
        return refused(format!(
            "'{key}' cannot be changed through MCP: whether session traces are recorded, and where \
             they go, is set by the user. Run `mm config set {key} <value>` in a terminal."
        ));
    }
    if !is_mutable(section, field) {
        return refused(format!(
            "'{key}' is not mutable at runtime (read-only). Use 'mm init' to change it."
        ));
    }
    let coerced = match accepted(Config::coerce(&live.env, section, field, value)) {
        Ok(Ok(coerced)) => coerced,
        Ok(Err(why)) => return refused(refused_value(section, field, value, &why)),
        Err(error) => return Err(unsupported(error)),
    };
    let changed = match accepted(live.config.assign(&live.env, section, field, &coerced)) {
        Ok(Ok(changed)) => changed,
        Ok(Err(why)) => return refused(format!("Cannot set '{key}': {why}")),
        Err(error) => return Err(unsupported(error)),
    };
    let shown = mask_secrets(&coerced, key).py_repr();
    Ok(Ok((changed, format!("Set {key} = {shown}"))))
}

/// `_save_or_restore`, which leaves the running settings alone when it fails.
fn save(live: &Engine, config: &Config, key: &str) -> Answer<Checked<String>> {
    let (section, field) = key.split_once('.').unwrap_or((key, ""));
    let refused = match config.save(&live.env, section, field, false) {
        Ok(receipt) => return Ok(Ok(saved_note(&live.env, section, field, &receipt))),
        Err(SaveError::Timeout) => "Could not persist config: another process is writing \
                                    config.json. Runtime change rolled back; retry in a moment."
            .to_owned(),
        Err(SaveError::Unusable(why)) => format!(
            "Failed to persist config: {why}. Runtime change rolled back. Once the file is usable, \
             restart the MCP server before saving again."
        ),
        Err(SaveError::Value(why)) => {
            format!("Failed to persist config: {why}. Runtime change rolled back.")
        }
        Err(SaveError::Other(error)) => return Err(unsupported(error)),
    };
    Ok(Err(refused))
}

impl Native {
    pub(super) fn change_setting(&self, key: &str, value: &Val, persist: bool) -> Answer<String> {
        let _one = self.changing.lock().unwrap_or_else(PoisonError::into_inner);
        let live = self.engine()?;
        let (config, mut reply) = match set_key(&live, key, value)? {
            Ok(set) => set,
            Err(refused) => return Ok(refused),
        };
        if key == "search.tokenizer" && config.search.tokenizer != "unicode61" {
            return not_served(format!(
                "only the Python program has the {} tokenizer",
                config.search.tokenizer
            ));
        }
        let was_active = live.reranks();
        let active = if key == "rerank.enabled" {
            config.rerank.enabled
        } else {
            was_active
        };
        // Built and loaded first: nothing is changed when it cannot run.
        let next = live
            .with_config(config, active)
            .map_err(Failure::NotServed)?;
        if persist {
            match save(&live, &next.config, key)? {
                Ok(note) => {
                    self.install(next);
                    reply += &self.rebuilt(key)?;
                    reply += &note;
                }
                Err(refused) => return Ok(refused),
            }
        } else {
            self.install(next);
            reply += &self.rebuilt(key)?;
            reply += " (runtime only — not persisted)";
        }
        if active != was_active {
            let state = if active { "on" } else { "off" };
            reply += &format!("\nReranking is now {state} for new searches on this server.");
        }
        Ok(reply)
    }

    /// Every later call sees these settings; one that runs keeps those it began with.
    fn install(&self, next: Engine) {
        let mut sections = next.config.sections.clone();
        if let Some(roots) = &mut *self.roots.lock().unwrap_or_else(PoisonError::into_inner) {
            let old = std::mem::replace(&mut roots.indexing, sections.indexing.clone());
            let live = &mut roots.indexing;
            live.memory_dirs = old.memory_dirs;
            live.project_memory_dirs = old.project_memory_dirs;
            live.read_only_memory_dirs = old.read_only_memory_dirs;
            live.retain_missing_dirs = old.retain_missing_dirs;
            live.watcher_backend = old.watcher_backend;
            sections.indexing = live.clone();
        }
        self.publish(next);
        if let Watcher::Runs(watcher) = &*self.watcher()
            && let Err(why) = watcher.reconfigure(&sections)
        {
            log(&format!("the watcher keeps its settings: {why}"));
        }
    }

    /// `_rebuild_fts_for_tokenizer`, which runs on every set of the tokenizer.
    fn rebuilt(&self, key: &str) -> Answer<String> {
        if key != "search.tokenizer" {
            return Ok(String::new());
        }
        let engine = self.engine()?;
        let count = engine
            .store
            .rebuild_fts()
            .map_err(|error| raised("OperationalError".into(), error.to_string()))?;
        let tokenizer = &engine.config.search.tokenizer;
        Ok(format!(
            "\nFTS index rebuilt with {tokenizer} ({count} chunks)."
        ))
    }
}

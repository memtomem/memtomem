//! `mm config set` and `mm config unset`.

use crate::settings::accepted;
use crate::{engine, output};
use mm_core::config::{
    self, Config, MUTABLE, Receipt, SaveError, env_bindings, is_mutable, mutable_fields,
};
use mm_core::error::CoreError;
use mm_core::masking::mask_secrets;
use mm_core::paths::Env;
use mm_core::py;
use mm_core::pyjson::Val;
use mm_index::cli::args::closest;
use mm_store::StoreError;

/// What a command says and its exit code. `Err` is why Python has to run it; nothing was
/// written then.
type Said = Result<(String, i32), String>;

fn red(text: &str) -> String {
    format!("\x1b[31m{text}\x1b[0m\n")
}

fn yellow(text: &str) -> String {
    output::yellow(text) + "\n"
}

fn refused(text: &str) -> Said {
    Ok((red(text), 1))
}

fn finish(said: Said) -> Result<i32, String> {
    let (text, code) = said?;
    Ok(if output::stdout(&text).is_err() {
        1
    } else {
        code
    })
}

pub fn set(words: &[String; 2]) -> Result<i32, String> {
    let [key, value] = words;
    finish(changed(key, value))
}

pub fn unset(keys: &[String]) -> Result<i32, String> {
    finish(removed(keys))
}

fn stopped(error: CoreError) -> String {
    error.to_string()
}

/// `_masked`.
fn masked(key: &str, value: &Val) -> String {
    py::scrub_text(&mask_secrets(value, key).py_str()).into_owned()
}

/// Whether a model on another machine reads notes. The lines on that name its address, which
/// Python takes from its HTTP client.
fn calls_out(config: &Config) -> bool {
    !matches!(
        py::lower(&config.embedding.provider).as_str(),
        "none" | "onnx"
    ) || config.llm.enabled
        || (config.rerank.enabled
            && !matches!(
                py::lower(&config.rerank.provider).as_str(),
                "local" | "fastembed"
            ))
}

/// `_fresh_effective_config`.
fn fresh(env: &Env) -> Result<Config, String> {
    config::load_to_show(env).config.map_err(stopped)
}

fn changed(key: &str, value: &str) -> Said {
    let Some((section, field)) = key.split_once('.') else {
        return refused("Key must be section.field (e.g., search.default_top_k)");
    };
    if !is_mutable(section, field) {
        return Ok((rejection(key, section, field)?, 1));
    }
    let env = Env::process();
    let given = Val::Str(value.to_owned());
    let coerced = match accepted(Config::coerce(&env, section, field, &given)).map_err(stopped)? {
        Ok(coerced) => coerced,
        Err(why) => return refused(&format!("{key}: {why}")),
    };
    let current = fresh(&env)?;
    let unsaved = |why: &str| {
        let text = red(&format!("{key}: {why}")) + &format!("{key} was not saved.\n");
        Ok((text, 1))
    };
    let proposal = match accepted(current.assign(&env, section, field, &coerced)) {
        Ok(Ok(proposal)) => proposal,
        Ok(Err(why)) => return unsaved(&why),
        Err(error) => return Err(stopped(error)),
    };
    if let Err(why) = accepted(proposal.check_profile(&env)).map_err(stopped)? {
        return unsaved(&why);
    }
    if calls_out(&current) || calls_out(&proposal) {
        return Err("a model on another machine is configured".into());
    }
    let tokenizer = key == "search.tokenizer";
    if tokenizer
        && [&coerced, current.value(section, field)]
            .iter()
            .any(|name| name.py_str() != "unicode61")
    {
        return Err("only the Python program has another tokenizer".into());
    }
    let store = tokenizer.then(|| engine::open_store(&env, &proposal));
    match &store {
        Some(Err(StoreError::NeedsPython(why))) => return Err(why.clone()),
        Some(Ok(store))
            if store
                .embedding_mismatch()
                .is_some_and(|found| found["stored"]["dimension"] == 0) =>
        {
            return Err("the store was made without a model and one is configured".into());
        }
        _ => {}
    }

    let current = if current.rejects(section) {
        current
    } else {
        let mut log = Vec::new();
        let migrated = current.migrate_auto_discover(&env, &mut log);
        for line in log {
            output::stderr(&format!("{line}\n"));
        }
        migrated.map_err(stopped)?
    };
    let old = current.value(section, field).clone();
    let edited = current
        .assign(&env, section, field, &coerced)
        .map_err(stopped)?;
    let receipt = match edited.save(&env, section, field, true) {
        Ok(receipt) => receipt,
        Err(SaveError::Unusable(why) | SaveError::Value(why)) => {
            return refused(&format!("{key}: {why}"));
        }
        Err(SaveError::Timeout) => {
            return refused(
                "Could not lock config.json: another process is writing it. Retry in a moment.",
            );
        }
        Err(SaveError::Other(error)) => return refused(&format!("{key}: {error}")),
    };
    let effective = match fresh(&env) {
        Ok(fresh) => fresh.value(section, field).clone(),
        Err(why) => return refused(&format!("{key} was saved, but it cannot be read: {why}")),
    };
    let (before, after) = (masked(key, &old), masked(key, &coerced));
    let mut text = format!("{key}: {before} -> {after}\n");
    text += &effects(&env, (key, section, field), &coerced, &receipt, &effective);
    if section == "rerank" {
        let off = field == "enabled" && matches!(coerced, Val::Bool(false));
        let provider = off.then_some(edited.rerank.provider.as_str());
        text += &yellow(&restart_note(provider));
    }
    let Some(store) = store else {
        return Ok((text, 0));
    };
    let rebuilt = store
        .map_err(|error| error.to_string())
        .and_then(|store| store.rebuild_fts().map_err(|error| error.to_string()));
    Ok(match rebuilt {
        Ok(count) => {
            text += &format!("FTS index rebuilt with unicode61 ({count} chunks).\n");
            (text, 0)
        }
        Err(why) => {
            text += &red(&format!(
                "error: search.tokenizer was saved, but the FTS index rebuild failed: {}",
                py::scrub_text(&why)
            ));
            text += &red(
                "Searches tokenize with unicode61 against an index built the old way until a \
                 rebuild succeeds. Re-run 'mm config set search.tokenizer unicode61' to retry.",
            );
            (text, 1)
        }
    })
}

/// `_rerank_restart_note`.
fn restart_note(turned_off: Option<&str>) -> String {
    let note = "Running MCP servers keep their current rerank settings until you restart them.";
    if turned_off.is_some_and(|provider| py::lower(provider) == "cohere") {
        return format!("{note} They may still send search queries and candidate text to Cohere.");
    }
    note.into()
}

/// `_effect_lines`.
fn effects(
    env: &Env,
    (key, section, field): (&str, &str, &str),
    coerced: &Val,
    receipt: &Receipt,
    effective: &Val,
) -> String {
    let bindings = env_bindings(env, section, field);
    let mut out = String::new();
    let (after, shown) = (masked(key, coerced), masked(key, effective));
    if !effective.py_eq(coerced) {
        out += &yellow(&match bindings.as_slice() {
            [] => format!(
                "warning: a fresh load does not put {key} at {after} — the effective value is \
                 {shown}. Run 'mm config show' and check the log for the reason."
            ),
            [first, rest @ ..] => {
                let remedy = match rest.first() {
                    Some(second) => format!(
                        "it applies once neither {} nor {} supplies {field}, in any case spelling \
                         — clearing one of them hands the field to the other, not to the file.",
                        first.name, second.name
                    ),
                    None if first.whole_section => format!(
                        "it applies once no case spelling of that name carries the field — drop \
                         {field} from that JSON, or unset the variable to release every field it \
                         carries."
                    ),
                    None => "it applies once no case spelling of that name is set.".into(),
                };
                let supplies = if first.whole_section {
                    format!("carries {key} in its JSON payload and takes precedence")
                } else {
                    "is set and takes precedence".into()
                };
                format!(
                    "warning: {} {supplies} — the effective value is still {shown}. config.json \
                     holds your value and {remedy}",
                    first.name
                )
            }
        });
    }
    if receipt.pinned_after(section, field).is_none() {
        let lower = "a lower layer (default, embedding profile, or config.d)";
        let from = bindings
            .first()
            .map_or(lower.into(), |first| format!("{} or {lower}", first.name));
        let displaced = match receipt.pinned_before(section, field) {
            Some(before) => format!(" (it held {})", masked(key, before)),
            None => " (it had no entry for it)".into(),
        };
        out += &yellow(&format!(
            "note: config.json does not pin {key}{displaced} — {after} already comes from {from}, \
             so the delta-only write had nothing to store. Use 'mm config unset {key}' when \
             removal is the goal."
        ));
    }
    out
}

fn settable() -> Vec<String> {
    let mut keys: Vec<String> = MUTABLE
        .iter()
        .flat_map(|(section, fields)| fields.iter().map(move |field| format!("{section}.{field}")))
        .collect();
    keys.sort();
    keys
}

/// `_suggest_key`.
fn suggestion(key: &str, known: &[String]) -> Option<String> {
    let (section, field) = key.split_once('.').unwrap_or((key, ""));
    if field.chars().count() >= 3 {
        let holds = |name: &&String| {
            name.split_once('.')
                .is_some_and(|(own, known)| own == section && known.contains(field))
        };
        let holding: Vec<&String> = known.iter().filter(holds).collect();
        match holding.as_slice() {
            [] => {}
            [one] => return Some((*one).clone()),
            _ => return None,
        }
    }
    closest(key, known.iter().map(String::as_str), 0.7).map(str::to_owned)
}

/// `_rejection_lines`.
fn rejection(key: &str, section: &str, field: &str) -> Result<String, String> {
    if key == "indexing.memory_dirs" {
        return Ok(red(&format!(
            "{key}: not a mutable field — re-run 'mm init', set MEMTOMEM_INDEXING__MEMORY_DIRS, \
             or add the path from the Web UI (Sources). 'mm config unset {key}' clears it."
        )));
    }
    if key == "rerank.top_k" {
        return Ok(red(&format!(
            "{key}: deprecated and not settable — use 'mm config set rerank.min_pool <value>' \
             instead."
        )));
    }
    let mut allowed = mutable_fields(section).to_vec();
    allowed.sort_unstable();
    let fields = format!("Mutable fields in [{section}]: {}\n", allowed.join(", "));
    let see = "Run 'mm config show' to see current values.\n";
    if config::is_field(section, field) {
        let path = config::override_path(&Env::process()).map_err(stopped)?;
        let mut detail = match key {
            "embedding.provider"
            | "embedding.model"
            | "embedding.api_key"
            | "storage.sqlite_path"
            | "rerank.model" => "re-run 'mm init', or ",
            "indexing.project_memory_dirs" => "run 'mm mem init' in the project, or ",
            _ => "",
        }
        .to_owned();
        detail += &format!("edit {}", path.display());
        if matches!(
            key,
            "embedding.provider" | "embedding.model" | "embedding.dimension"
        ) {
            detail += " (provider, model and dimension must be set together)";
        }
        detail += " and restart";
        if matches!(
            key,
            "embedding.provider"
                | "embedding.model"
                | "embedding.dimension"
                | "embedding.max_sequence_tokens"
        ) {
            detail += "; 'mm embedding-reset' then reports whether indexed content needs a reset";
        }
        let mut out = red(&format!("{key}: not settable at runtime — {detail}."));
        if !allowed.is_empty() {
            out += &fields;
        }
        return Ok(out + see);
    }
    let mut out = red(&match suggestion(key, &settable()) {
        Some(near) => format!("{key}: not a mutable field (did you mean '{near}'?)"),
        None => format!("{key}: not a mutable field"),
    });
    if allowed.is_empty() {
        let mut sections: Vec<&str> = MUTABLE.iter().map(|(name, _)| *name).collect();
        sections.sort_unstable();
        out += &format!("Mutable sections: {}\n", sections.join(", "));
    } else {
        out += &fields;
    }
    Ok(out + see)
}

fn removed(keys: &[String]) -> Said {
    const DIRS: &str = "indexing.memory_dirs";
    let env = Env::process();
    let path = config::override_path(&env).map_err(stopped)?;
    let shown = path.display().to_string();
    let mut known = settable();
    known.push(DIRS.into());
    known.sort();
    let mut lines: Vec<String> = Vec::new();
    let mut unpinned: Vec<(usize, &str)> = Vec::new();
    let (mut dirs, mut skipped) = (false, false);
    let mut rerank: Vec<&str> = Vec::new();
    let edited = config::edit_file(&env, |data| {
        for key in keys {
            if !known.contains(key) {
                skipped = true;
                let near = suggestion(key, &known)
                    .map_or(String::new(), |near| format!(" (did you mean '{near}'?)"));
                lines.push(yellow(&format!("Skipped {key}: not set{near}")));
                continue;
            }
            let (section, field) = key.split_once('.').unwrap_or((key, ""));
            let at = data.iter().position(|(name, _)| name == section);
            let fields = at.and_then(|at| match &mut data[at].1 {
                Val::Dict(fields) => Some((at, fields)),
                _ => None,
            });
            let Some((at, fields)) =
                fields.filter(|(_, fields)| fields.iter().any(|(name, _)| name == field))
            else {
                unpinned.push((lines.len(), key));
                lines.push(String::new());
                continue;
            };
            fields.retain(|(name, _)| name != field);
            if fields.is_empty() {
                data.remove(at);
            }
            lines.push(format!("Removed: {key}\n"));
            dirs |= key == DIRS;
            if section == "rerank" {
                rerank.push(field);
            }
        }
    });
    match edited {
        Ok(false) => {}
        Ok(true) => lines.push("Note: config.json now empty, file removed.\n".into()),
        Err(config::EditError::Malformed(why)) => {
            return refused(&format!(
                "Cannot read {shown}: malformed {why}. Run 'mm init --fresh' or edit the file \
                 manually."
            ));
        }
        Err(config::EditError::Save(SaveError::Timeout)) => {
            return refused(&format!(
                "Could not lock {shown}: another process is writing config. Retry in a moment."
            ));
        }
        Err(config::EditError::Save(SaveError::Unusable(why))) => return refused(&why),
        Err(config::EditError::Save(SaveError::Value(why))) => return Err(why),
        Err(config::EditError::Save(SaveError::Other(error))) => return Err(stopped(error)),
    }
    if !unpinned.is_empty() {
        let loaded = config::load(&env, false).config.ok();
        for (at, key) in unpinned {
            let source = loaded.as_ref().and_then(|config| source(&env, config, key));
            let source = source.unwrap_or_else(|| "nothing to remove".into());
            lines[at] = format!("Unset: {key} ({source})\n");
        }
    }
    let mut text = lines.concat();
    if dirs {
        text += &yellow(
            "Warning: indexing.memory_dirs is normally managed via dedicated endpoints. Run 'mm \
             status' and check 'User sources' to verify; run 'mm index' if the list changed \
             materially.",
        );
    }
    if !rerank.is_empty() {
        let now = if rerank.contains(&"enabled") {
            fresh(&env).ok()
        } else {
            None
        };
        let off = now.filter(|now| !now.rerank.enabled);
        let provider = off.as_ref().map(|now| now.rerank.provider.as_str());
        text += &yellow(&restart_note(provider));
    }
    Ok((text, i32::from(skipped)))
}

/// `_unpinned_sources` for one key.
fn source(env: &Env, config: &Config, key: &str) -> Option<String> {
    let (section, field) = key.split_once('.')?;
    let effective = config.value(section, field);
    let default = config::default_value(env, section, field).ok()?;
    let shown = masked(key, effective);
    Some(match env_bindings(env, section, field).first() {
        Some(binding) => {
            let carries = if binding.whole_section {
                "carries it in its JSON payload"
            } else {
                "is set"
            };
            format!(
                "nothing to remove — {} {carries} and supplies {shown}",
                binding.name
            )
        }
        None if effective.py_eq(&default) => "already at default".into(),
        None => format!("nothing to remove — a fresh load puts it at {shown}"),
    })
}

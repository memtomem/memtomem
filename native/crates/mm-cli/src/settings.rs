//! What a change of one setting says, for the server and for `mm config`.

use mm_core::config::{EnvBinding, Receipt, env_bindings};
use mm_core::error::{Class, CoreError};
use mm_core::paths::Env;
use mm_core::pyjson::Val;

/// Splits a refused value, a `ValueError` in Python, from what stops the command.
pub fn accepted<T>(checked: Result<T, CoreError>) -> Result<Result<T, String>, CoreError> {
    match checked {
        Ok(value) => Ok(Ok(value)),
        Err(CoreError::Raised {
            class: Class::Value,
            message,
        }) => Ok(Err(message)),
        Err(other) => Err(other),
    }
}

/// `_set_config_key`'s refusal. A list can hold a credential, so its message names the item only.
pub fn refused_value(section: &str, field: &str, value: &Val, why: &str) -> String {
    let list = matches!(
        field,
        "exclude_patterns" | "supported_extensions" | "rrf_weights" | "rules"
    );
    let shown = if list {
        String::new()
    } else {
        format!(" '{}'", value.py_str())
    };
    format!("Invalid value{shown} for '{section}.{field}': {why}")
}

/// `persistence_suffix`: what the save left in the file.
pub fn saved_note(env: &Env, section: &str, field: &str, receipt: &Receipt) -> String {
    let binding = env_bindings(env, section, field).into_iter().next();
    let precedence = binding.map(
        |EnvBinding {
             name,
             whole_section,
         }| {
            if whole_section {
                format!("{name} carries this field in its JSON payload and takes precedence")
            } else {
                format!("{name} takes precedence")
            }
        },
    );
    if receipt.pinned_after(section, field).is_some() {
        return match precedence {
            None => " (persisted to config.json)".into(),
            Some(why) => format!(
                " (persisted to config.json, but {why} — a restart reads that variable, not this \
                 value)"
            ),
        };
    }
    let reason = precedence.unwrap_or_else(|| {
        "the value already comes from a lower layer (default, embedding profile, or config.d)"
            .into()
    });
    format!(" (runtime only — not written to config.json: {reason})")
}

//! `coerce_and_validate(value, FIELD_CONSTRAINTS[key], for_write=False)`: the checks one value
//! of `config.json` passes before its section is validated.

use super::Loader;
use super::pattern::gitignore_error;
use super::validate::{Invalid, check_rrf_weights, error_message};
use crate::error::{Class, CoreError, Result};
use crate::py::{self, IntError};
use crate::pyjson::{self, JsonError, Val};

enum Constraint {
    Bool,
    Int(i128, Option<i128>),
    Float(f64, Option<f64>),
    Str(&'static [&'static str]),
    ExcludePatterns,
    Extensions,
    RrfWeights,
    Rules,
}

/// `FIELD_CONSTRAINTS`.
fn constraint(section: &str, field: &str) -> Option<Constraint> {
    use Constraint::{Bool, ExcludePatterns, Extensions, Float, Int, RrfWeights, Rules, Str};
    Some(match (section, field) {
        ("search", "default_top_k") => Int(1, Some(500)),
        ("search", "bm25_candidates" | "dense_candidates" | "rrf_k") => Int(1, Some(1000)),
        ("search", "enable_bm25" | "enable_dense") => Bool,
        ("search", "tokenizer") => Str(&["unicode61", "kiwipiepy"]),
        ("search", "rrf_weights") => RrfWeights,
        ("indexing", "max_chunk_tokens") => Int(64, Some(8192)),
        ("indexing", "min_chunk_tokens") => Int(0, Some(256)),
        ("indexing", "target_chunk_tokens") => Int(0, Some(8192)),
        ("indexing", "chunk_overlap_tokens") => Int(0, Some(512)),
        ("indexing", "structured_chunk_mode") => Str(&["original", "recursive"]),
        ("indexing", "exclude_patterns") => ExcludePatterns,
        ("indexing", "supported_extensions") => Extensions,
        ("indexing", "auto_discover" | "auto_summarize" | "extract_entities") => Bool,
        ("indexing", "summary_language") => Str(&[]),
        ("indexing", "summary_max_input_chars") => Int(200, Some(50000)),
        ("indexing", "summary_max_tokens") => Int(32, Some(2048)),
        ("embedding", "batch_size") => Int(1, Some(1024)),
        ("embedding", "onnx_batch_size") => Int(1, Some(256)),
        ("embedding", "progress_threshold") => Int(0, Some(100_000)),
        ("decay" | "mmr" | "rerank" | "session_trace", "enabled") => Bool,
        ("decay", "half_life_days") => Float(0.1, None),
        ("mmr", "lambda_param") => Float(0.0, Some(1.0)),
        ("namespace", "default_namespace") => Str(&[]),
        ("namespace", "enable_auto_ns") => Bool,
        ("namespace", "rules") => Rules,
        ("rerank", "oversample") => Float(0.1, Some(10.0)),
        ("rerank", "min_pool" | "max_pool") => Int(1, Some(1000)),
        ("hooks", "target_scope") => Str(&["user", "project_shared", "project_local"]),
        ("session_trace", "jsonl_enabled" | "langfuse_enabled") => Bool,
        (
            "session_trace",
            "jsonl_path" | "langfuse_public_key" | "langfuse_secret_key" | "langfuse_host",
        ) => Str(&[]),
        ("session_trace", "sampling_rate") => Float(0.0, Some(1.0)),
        ("session_trace", "payload_mode") => Str(&["metadata", "redacted", "full"]),
        ("session_trace", "max_payload_chars") => Int(1, None),
        _ => return None,
    })
}

fn refuse<T>(message: impl Into<String>) -> Result<T> {
    Err(CoreError::raised(Class::Value, message))
}

fn huge<T>() -> Result<T> {
    Err(CoreError::unsupported("an integer of more than 38 digits"))
}

/// `coerced < low` or `coerced > high`, with the message for it.
fn in_range<T: PartialOrd>(value: T, low: T, high: Option<T>, show: fn(&T) -> String) -> Result<T> {
    if value < low {
        return refuse(format!("must be >= {}, got {}", show(&low), show(&value)));
    }
    match high {
        Some(high) if value > high => {
            refuse(format!("must be <= {}, got {}", show(&high), show(&value)))
        }
        _ => Ok(value),
    }
}

impl Loader<'_> {
    pub(crate) fn coerce_override(&self, section: &str, field: &str, value: &Val) -> Result<Val> {
        let Some(constraint) = constraint(section, field) else {
            return Ok(value.clone());
        };
        match constraint {
            Constraint::Bool => to_bool(value),
            Constraint::Int(low, high) => {
                in_range(to_int(value)?, low, high, i128::to_string).map(Val::Int)
            }
            Constraint::Float(low, high) => {
                in_range(to_float(value)?, low, high, |f| py::repr_float(*f)).map(Val::Float)
            }
            Constraint::Str(allowed) => {
                if matches!(value, Val::Dict(_) | Val::List(_)) {
                    return refuse(format!("cannot convert {} to str", value.type_name()));
                }
                let text = value.py_str();
                if !allowed.is_empty() && !allowed.contains(&text.as_str()) {
                    let allowed: Vec<_> = allowed.iter().map(|a| format!("'{a}'")).collect();
                    return refuse(format!(
                        "must be one of {{{}}}, got {}",
                        allowed.join(", "),
                        py::repr_str(&text)
                    ));
                }
                Ok(Val::Str(text))
            }
            Constraint::ExcludePatterns => {
                let patterns = to_strings(value, None)?;
                check_exclude_patterns(&patterns)?;
                Ok(Val::List(patterns.into_iter().map(Val::Str).collect()))
            }
            Constraint::Extensions => {
                let names = to_strings(value, saved_set_repr(value)?)?;
                Ok(Val::List(names.into_iter().map(Val::Str).collect()))
            }
            Constraint::RrfWeights => {
                let weights = to_weights(value)?;
                check_rrf_weights(&weights).or_else(refuse)?;
                Ok(weights)
            }
            Constraint::Rules => self.to_rules(value),
        }
    }

    fn to_rules(&self, value: &Val) -> Result<Val> {
        let parsed;
        let value = match value {
            Val::Str(text) => {
                parsed = match pyjson::loads(text) {
                    Ok(parsed) => parsed,
                    Err(JsonError::Decode(message)) => {
                        return refuse(format!("cannot parse JSON: {message}"));
                    }
                    Err(JsonError::Unsupported(what)) => return Err(CoreError::unsupported(what)),
                };
                &parsed
            }
            other => other,
        };
        let Val::List(items) = value else {
            return refuse(format!(
                "cannot convert {} to list[NamespacePolicyRule]",
                value.type_name()
            ));
        };
        let rule = |(at, item): (usize, &Val)| match item {
            Val::Dict(fields) => match self.rule(fields) {
                Ok(rule) => Ok(Val::Rule(rule)),
                Err(Invalid::Errors(errors)) => {
                    refuse(format!("item[{at}]: {}", error_message(&errors)))
                }
                Err(Invalid::Core(error)) => Err(error),
            },
            other => refuse(format!(
                "item[{at}]: expected dict or NamespacePolicyRule, got {}",
                other.type_name()
            )),
        };
        items
            .iter()
            .enumerate()
            .map(rule)
            .collect::<Result<_>>()
            .map(Val::List)
    }
}

fn to_bool(value: &Val) -> Result<Val> {
    let found = match value {
        Val::Bool(b) => *b,
        Val::Str(text) => match py::lower(text).as_str() {
            "true" | "1" | "yes" => true,
            "false" | "0" | "no" => false,
            _ => return refuse(format!("cannot convert '{text}' to bool")),
        },
        Val::Int(_) | Val::Float(_) => value.as_number() != Some(0.0),
        other => return refuse(format!("cannot convert {} to bool", other.type_name())),
    };
    Ok(Val::Bool(found))
}

fn to_int(value: &Val) -> Result<i128> {
    let refused = || refuse(format!("cannot convert '{}' to int", value.py_str()));
    match value {
        Val::Int(i) => Ok(*i),
        Val::Bool(b) => Ok(i128::from(*b)),
        Val::Str(text) => match py::int_from_str(text) {
            Ok(i) => Ok(i),
            Err(IntError::Invalid) => refused(),
            Err(IntError::TooLarge) => huge(),
        },
        Val::Float(f) if !f.is_finite() => refused(),
        Val::Float(f) if f.abs() >= 1e38 => huge(),
        Val::Float(f) => Ok(*f as i128),
        other => refuse(format!("cannot convert {} to int", other.type_name())),
    }
}

fn to_float(value: &Val) -> Result<f64> {
    match value {
        Val::Str(text) => match py::float_from_str(text) {
            Some(f) => Ok(f),
            None => refuse(format!("cannot convert '{text}' to float")),
        },
        other => match other.as_number() {
            Some(f) => Ok(f),
            None => refuse(format!("cannot convert {} to float", other.type_name())),
        },
    }
}

/// The items of a scalar list field, from a list or either string spelling.
fn list_items(value: &Val) -> Result<Vec<Val>> {
    match value {
        Val::Str(text) => split_list_string(text),
        Val::List(items) => Ok(items.clone()),
        other => refuse(format!("cannot convert {} to list", other.type_name())),
    }
}

pub(super) fn to_strings(value: &Val, recovered: Option<Vec<String>>) -> Result<Vec<String>> {
    if let Some(recovered) = recovered {
        return Ok(recovered);
    }
    let items = list_items(value)?;
    if items
        .iter()
        .any(|item| matches!(item, Val::Dict(_) | Val::List(_)))
    {
        return refuse("cannot convert list items to str");
    }
    Ok(items.iter().map(Val::py_str).collect())
}

fn to_weights(value: &Val) -> Result<Val> {
    let number = |item: &Val| match item {
        Val::Str(text) => py::float_from_str(text),
        Val::Int(_) | Val::Float(_) => item.as_number(),
        _ => None,
    };
    let items: Option<Vec<f64>> = list_items(value)?.iter().map(number).collect();
    match items {
        None => refuse("cannot convert list items to float"),
        Some(items) if items.len() != 2 => {
            refuse(format!("expected length 2, got {}", items.len()))
        }
        Some(items) => Ok(Val::List(items.into_iter().map(Val::Float).collect())),
    }
}

/// `_split_scalar_list_string`.
fn split_list_string(text: &str) -> Result<Vec<Val>> {
    let stripped = py::strip(text);
    if stripped.starts_with('[') {
        match pyjson::loads(stripped) {
            Ok(Val::List(items)) => {
                let odd = items
                    .iter()
                    .enumerate()
                    .find(|(_, item)| matches!(item, Val::None | Val::Dict(_) | Val::List(_)));
                return match odd {
                    Some((at, item)) => refuse(format!(
                        "item[{at}]: expected a string or number, got {}",
                        item.type_name()
                    )),
                    None => Ok(items),
                };
            }
            Err(JsonError::Unsupported(what)) => return Err(CoreError::unsupported(what)),
            Err(JsonError::Decode(message))
                if stripped.ends_with(']') && stripped.contains('"') =>
            {
                return refuse(format!(
                    "looks like a JSON array but is not valid JSON ({message}). Use a JSON array \
                     ('[\"*a*\", \"*b*\"]') or a comma list ('*a*,*b*')"
                ));
            }
            _ => {}
        }
    }
    Ok(text
        .split(',')
        .map(|item| Val::Str(py::strip(item).to_owned()))
        .collect())
}

/// `_validate_exclude_patterns`.
fn check_exclude_patterns(patterns: &[String]) -> Result<()> {
    for (at, pattern) in patterns.iter().enumerate() {
        if py::strip(pattern).is_empty() {
            return refuse(format!("exclude_patterns[{at}]: empty pattern"));
        }
        if patterns[..at].contains(pattern) {
            return refuse(format!(
                "exclude_patterns[{at}]: duplicate pattern {}",
                py::repr_str(pattern)
            ));
        }
        if let Some(error) = gitignore_error(&py::lower(pattern))? {
            return refuse(format!("exclude_patterns[{at}]: {error}"));
        }
    }
    Ok(())
}

/// `_parse_saved_set_repr`: the strings of a `frozenset({...})` an older version saved, sorted.
fn saved_set_repr(value: &Val) -> Result<Option<Vec<String>>> {
    let Val::Str(text) = value else {
        return Ok(None);
    };
    let text = py::strip(text);
    let Some(inside) = text
        .strip_prefix("frozenset(")
        .or_else(|| text.strip_prefix("set("))
        .and_then(|rest| rest.strip_suffix(')'))
    else {
        return Ok(None);
    };
    if inside.is_empty() {
        return Ok(Some(Vec::new()));
    }
    let Some(inside) = inside
        .strip_prefix('{')
        .and_then(|rest| rest.strip_suffix('}'))
    else {
        return Ok(None);
    };
    // The literal of an empty dict, which is not a set.
    if inside.trim_matches([' ', '\t']).is_empty() {
        return Ok(None);
    }
    match plain_strings(inside) {
        Some(mut names) => {
            names.sort();
            names.dedup();
            Ok(Some(names))
        }
        // Python evaluates any literal here; only the shape memtomem wrote is read.
        None => Err(CoreError::unsupported(
            "a saved frozenset() of an unusual form",
        )),
    }
}

/// `'a', "b"` with no escapes.
fn plain_strings(text: &str) -> Option<Vec<String>> {
    let mut rest = text.trim_start_matches(' ');
    let mut names = Vec::new();
    loop {
        let quote = rest.chars().next().filter(|c| matches!(c, '\'' | '"'))?;
        let (name, after) = rest[1..].split_once(quote)?;
        if name.contains(['\\', '\n', '\r', '\0']) {
            return None;
        }
        names.push(name.to_owned());
        rest = after.trim_start_matches(' ');
        if rest.is_empty() {
            return Some(names);
        }
        rest = rest.strip_prefix(',')?.trim_start_matches(' ');
        if rest.is_empty() {
            return Some(names);
        }
    }
}

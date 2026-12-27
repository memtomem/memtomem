//! `model_validate` for the config sections: pydantic's lax coercions, the validators of
//! `memtomem.config`, and the text of the errors.

use std::collections::BTreeSet;
use std::path::Path;

use super::Loader;
use super::pattern::gitignore_error;
use super::profiles;
use super::schema::{FieldSpec, Section, SectionSpec, Ty, default_extensions};
use crate::error::{Class, CoreError, Result};
use crate::paths::{expanduser_in, norm_dir_prefix, py_path};
use crate::py;
use crate::pyjson::{Rule, Val, get, set};

/// The pydantic release whose documentation links the reference prints.
const PYDANTIC_VERSION: &str = "2.14";

#[derive(Debug, Clone, PartialEq)]
pub(crate) struct LineError {
    pub loc: Vec<String>,
    pub kind: &'static str,
    pub msg: String,
}

impl LineError {
    fn new(kind: &'static str, msg: impl Into<String>) -> Self {
        LineError {
            loc: Vec::new(),
            kind,
            msg: msg.into(),
        }
    }

    /// What pydantic makes of a `ValueError` raised in a validator.
    pub fn value(msg: impl std::fmt::Display) -> Self {
        LineError::new("value_error", format!("Value error, {msg}"))
    }

    pub fn under(mut self, part: impl ToString) -> Self {
        self.loc.insert(0, part.to_string());
        self
    }
}

/// Why a model was not built.
#[derive(Debug, Clone, PartialEq)]
pub(crate) enum Invalid {
    /// `ValidationError`.
    Errors(Vec<LineError>),
    /// Anything pydantic lets through.
    Core(CoreError),
}

impl From<CoreError> for Invalid {
    fn from(error: CoreError) -> Self {
        Invalid::Core(error)
    }
}

/// `str(exc)` for a `ValidationError` of the model `title`.
pub(crate) fn error_text(title: &str, errors: &[LineError]) -> String {
    let plural = if errors.len() == 1 { "" } else { "s" };
    let mut text = format!("{} validation error{plural} for {title}", errors.len());
    for error in errors {
        if !error.loc.is_empty() {
            text += &format!("\n{}", error.loc.join("."));
        }
        text += &format!("\n  {} [type={}]", error.msg, error.kind);
        // A custom error, which pydantic has no page for.
        if error.kind != "path_type" {
            text += &format!(
                "\n    For further information visit \
                 https://errors.pydantic.dev/{PYDANTIC_VERSION}/v/{}",
                error.kind
            );
        }
    }
    text
}

/// `validation_error_message(exc)`: the messages without the fields they are about.
pub(crate) fn plain_message(errors: &[LineError]) -> String {
    let line = |error: &LineError| {
        let msg = error.msg.strip_prefix("Value error, ");
        msg.unwrap_or(&error.msg).to_owned()
    };
    errors.iter().map(line).collect::<Vec<_>>().join("; ")
}

/// `validation_error_message(exc, fields=True)`.
pub(crate) fn error_message(errors: &[LineError]) -> String {
    let line = |error: &LineError| {
        let msg = error
            .msg
            .strip_prefix("Value error, ")
            .unwrap_or(&error.msg);
        if error.loc.is_empty() {
            msg.into()
        } else {
            format!("{}: {msg}", error.loc.join("."))
        }
    };
    errors.iter().map(line).collect::<Vec<_>>().join("; ")
}

type Coerced<T = Val> = Result<T, Vec<LineError>>;

fn one<T>(kind: &'static str, msg: impl Into<String>) -> Coerced<T> {
    Err(vec![LineError::new(kind, msg)])
}

/// A number pydantic accepts and this program does not hold.
const HUGE: &str = "unsupported";

/// pydantic-core's `str_as_int`.
fn int_from_text(text: &str) -> Coerced<i128> {
    fn plain(s: &str) -> Option<Option<i128>> {
        let digits = s.strip_prefix('-').unwrap_or(s);
        let valid = !digits.is_empty() && digits.bytes().all(|b| b.is_ascii_digit());
        // The inner `None` is a valid integer that does not fit.
        valid.then(|| s.parse().ok())
    }
    fn without_leading_zeros(s: &str) -> Option<&str> {
        let mut chars = s.char_indices();
        match chars.next() {
            Some((_, '0')) => {}
            Some((_, '1'..='9' | '-')) => return Some(s),
            _ => return None,
        }
        for (at, c) in chars {
            match c {
                '0' | '_' => {}
                '1'..='9' | '-' => return Some(&s[at..]),
                '.' => return Some(&s[at - 1..]),
                _ => return None,
            }
        }
        Some(&s[s.len() - 1..])
    }
    fn cleaned(s: &str) -> Option<String> {
        let s = s.trim();
        let s = match s.strip_prefix('+') {
            Some(rest) if rest.starts_with('-') => return None,
            Some(rest) => rest,
            None => s,
        };
        let negative = s.starts_with('-');
        let mut s = without_leading_zeros(s.strip_prefix('-').unwrap_or(s))?;
        // A sign inside the zeros is read as the sign, and no zero may follow it.
        if s.starts_with('-') && (negative || (s.starts_with("-0") && s.len() > 2)) {
            return None;
        }
        if let Some((whole, zeros)) = s.split_once('.') {
            if zeros.is_empty() || !zeros.bytes().all(|b| b == b'0') {
                return None;
            }
            s = whole;
        }
        let misplaced = s.starts_with('_') || s.ends_with('_') || s.contains("__");
        let sign = if negative { "-" } else { "" };
        (!misplaced).then(|| format!("{sign}{}", s.replace('_', "")))
    }
    let invalid = "Input should be a valid integer, unable to parse string as an integer";
    let trimmed = text.trim();
    let direct = plain(
        trimmed
            .strip_prefix('+')
            .filter(|s| !s.starts_with('-'))
            .unwrap_or(trimmed),
    );
    match direct.or_else(|| plain(&cleaned(text)?)) {
        Some(Some(value)) => Ok(value),
        Some(None) => one(HUGE, "an integer of more than 38 digits"),
        None => one("int_parsing", invalid),
    }
}

fn int(value: &Val) -> Coerced<i128> {
    match value {
        Val::Int(i) => Ok(*i),
        Val::Bool(b) => Ok(i128::from(*b)),
        Val::Str(s) => int_from_text(s),
        Val::Float(f) if !f.is_finite() => one("finite_number", "Input should be a finite number"),
        Val::Float(f) if f.fract() != 0.0 => one(
            "int_from_float",
            "Input should be a valid integer, got a number with a fractional part",
        ),
        Val::Float(f) if *f <= i64::MIN as f64 || *f >= i64::MAX as f64 => one(
            "int_parsing_size",
            "Unable to parse input string as an integer, exceeded maximum size",
        ),
        Val::Float(f) => Ok(*f as i128),
        _ => one("int_type", "Input should be a valid integer"),
    }
}

fn float(value: &Val) -> Coerced<f64> {
    match value {
        Val::Str(s) => {
            let s = s.trim();
            let misplaced = s.starts_with('_') || s.ends_with('_') || s.contains("__");
            let without = || {
                (!misplaced)
                    .then(|| s.replace('_', "").parse().ok())
                    .flatten()
            };
            s.parse().ok().or_else(without).map_or_else(
                || {
                    one(
                        "float_parsing",
                        "Input should be a valid number, unable to parse string as a number",
                    )
                },
                Ok,
            )
        }
        other => match other.as_number() {
            Some(f) => Ok(f),
            None => one("float_type", "Input should be a valid number"),
        },
    }
}

fn bool(value: &Val) -> Coerced<bool> {
    let unknown = "Input should be a valid boolean, unable to interpret input";
    match value {
        Val::Bool(b) => Ok(*b),
        Val::Int(0) => Ok(false),
        Val::Int(1) => Ok(true),
        Val::Int(i) if i64::try_from(*i).is_ok() => one("bool_parsing", unknown),
        Val::Float(f) if *f == 0.0 => Ok(false),
        Val::Float(f) if *f == 1.0 => Ok(true),
        Val::Float(f) if f.fract() == 0.0 && f.abs() < i64::MAX as f64 => {
            one("bool_parsing", unknown)
        }
        Val::Str(s) => match s.to_ascii_lowercase().as_str() {
            "0" | "off" | "f" | "false" | "n" | "no" => Ok(false),
            "1" | "on" | "t" | "true" | "y" | "yes" => Ok(true),
            _ => one("bool_parsing", unknown),
        },
        _ => one("bool_type", "Input should be a valid boolean"),
    }
}

fn string(value: &Val) -> Coerced<String> {
    match value {
        Val::Str(s) => Ok(s.clone()),
        _ => one("string_type", "Input should be a valid string"),
    }
}

fn path(value: &Val) -> Coerced<Val> {
    match value {
        Val::Str(s) => Ok(Val::Path(py_path(s))),
        Val::Path(_) => Ok(value.clone()),
        _ => one(
            "path_type",
            "Input is not a valid path for <class 'pathlib._local.Path'>",
        ),
    }
}

/// `rule` items come back typed; a list of errors has every item's.
fn list(value: &Val, item: impl Fn(&Val) -> Coerced) -> Coerced<Vec<Val>> {
    let owned;
    let items = match value {
        Val::List(items) => items,
        Val::Set(names) => {
            owned = names.iter().cloned().map(Val::Str).collect();
            &owned
        }
        _ => return one("list_type", "Input should be a valid list"),
    };
    collect(items, item)
}

fn collect(items: &[Val], item: impl Fn(&Val) -> Coerced) -> Coerced<Vec<Val>> {
    let mut kept = Vec::with_capacity(items.len());
    let mut errors = Vec::new();
    for (at, value) in items.iter().enumerate() {
        match item(value) {
            Ok(value) => kept.push(value),
            Err(found) => errors.extend(found.into_iter().map(|error| error.under(at))),
        }
    }
    if errors.is_empty() {
        Ok(kept)
    } else {
        Err(errors)
    }
}

fn bounded(value: i128, ge: Option<i128>, gt: Option<i128>, le: Option<i128>) -> Coerced<i128> {
    if let Some(le) = le.filter(|&le| value > le) {
        return one(
            "less_than_equal",
            format!("Input should be less than or equal to {le}"),
        );
    }
    if let Some(ge) = ge.filter(|&ge| value < ge) {
        return one(
            "greater_than_equal",
            format!("Input should be greater than or equal to {ge}"),
        );
    }
    if let Some(gt) = gt.filter(|&gt| value <= gt) {
        return one("greater_than", format!("Input should be greater than {gt}"));
    }
    Ok(value)
}

fn quoted_choices(choices: &[&str]) -> String {
    let quoted: Vec<_> = choices.iter().map(|choice| format!("'{choice}'")).collect();
    match quoted.split_last() {
        Some((last, rest)) if !rest.is_empty() => format!("{} or {last}", rest.join(", ")),
        _ => quoted.concat(),
    }
}

impl Loader<'_> {
    /// The value a field of type `ty` takes from `value`, before the field's own validator.
    fn coerce(&self, ty: Ty, value: &Val) -> Result<Val, Invalid> {
        // The one coercion that can fail with something other than a validation error.
        if ty == Ty::RuleList {
            return self.rules(value);
        }
        let coerced = match ty {
            Ty::Str => string(value).map(Val::Str),
            Ty::Int => int(value).map(Val::Int),
            Ty::IntIn(ge, gt, le) => int(value)
                .and_then(|i| bounded(i, ge, gt, le))
                .map(Val::Int),
            Ty::Float => float(value).map(Val::Float),
            Ty::UnitFloat => float(value)
                .and_then(|f| match f {
                    f if f.is_nan() || f > 1.0 => {
                        one("less_than_equal", "Input should be less than or equal to 1")
                    }
                    f if f < 0.0 => one(
                        "greater_than_equal",
                        "Input should be greater than or equal to 0",
                    ),
                    f => Ok(f),
                })
                .map(Val::Float),
            Ty::Bool => bool(value).map(Val::Bool),
            Ty::Path => path(value),
            Ty::Literal(choices) => match value {
                Val::Str(s) if choices.contains(&s.as_str()) => Ok(value.clone()),
                _ => one(
                    "literal_error",
                    format!("Input should be {}", quoted_choices(choices)),
                ),
            },
            Ty::StrList => list(value, |item| string(item).map(Val::Str)).map(Val::List),
            Ty::FloatList => list(value, |item| float(item).map(Val::Float)).map(Val::List),
            Ty::PathList => list(value, path).map(Val::List),
            Ty::StrSet => match value {
                Val::Set(_) => Ok(value.clone()),
                Val::List(items) => collect(items, |item| string(item).map(Val::Str)).map(|kept| {
                    Val::Set(
                        kept.iter()
                            .filter_map(Val::as_str)
                            .map(str::to_owned)
                            .collect(),
                    )
                }),
                _ => one("frozen_set_type", "Input should be a valid frozenset"),
            },
            Ty::RuleList => unreachable!("handled above"),
        };
        coerced.map_err(
            |errors| match errors.iter().find(|error| error.kind == HUGE) {
                Some(huge) => Invalid::Core(CoreError::unsupported(huge.msg.clone())),
                None => Invalid::Errors(errors),
            },
        )
    }

    fn rules(&self, value: &Val) -> Result<Val, Invalid> {
        let Val::List(items) = value else {
            return Err(Invalid::Errors(vec![LineError::new(
                "list_type",
                "Input should be a valid list",
            )]));
        };
        let mut kept = Vec::new();
        let mut errors = Vec::new();
        for (at, item) in items.iter().enumerate() {
            let rule = match item {
                Val::Rule(rule) => Ok(rule.clone()),
                Val::Dict(fields) => self.rule(fields),
                _ => Err(Invalid::Errors(vec![model_type("NamespacePolicyRule")])),
            };
            match rule {
                Ok(rule) => kept.push(Val::Rule(rule)),
                Err(Invalid::Errors(found)) => {
                    errors.extend(found.into_iter().map(|error| error.under(at)));
                }
                Err(other) => return Err(other),
            }
        }
        if errors.is_empty() {
            Ok(Val::List(kept))
        } else {
            Err(Invalid::Errors(errors))
        }
    }

    /// `NamespacePolicyRule.model_validate(fields)`.
    pub(crate) fn rule(&self, fields: &[(String, Val)]) -> Result<Rule, Invalid> {
        let mut errors = Vec::new();
        let mut text = |name: &str, check: &dyn Fn(&str) -> Result<String, Invalid>| {
            let found = match get(fields, name) {
                None => Err(Invalid::Errors(vec![LineError::new(
                    "missing",
                    "Field required",
                )])),
                Some(value) => string(value)
                    .map_err(Invalid::Errors)
                    .and_then(|s| check(&s)),
            };
            match found {
                Ok(text) => Ok(text),
                Err(Invalid::Errors(found)) => {
                    errors.extend(found.into_iter().map(|error| error.under(name)));
                    Ok(String::new())
                }
                Err(other) => Err(other),
            }
        };
        let path_glob = text("path_glob", &|s| self.path_glob(s))?;
        let namespace = text("namespace", &|s| rule_namespace(s))?;
        for (name, _) in fields {
            if name != "path_glob" && name != "namespace" {
                errors.push(extra(name));
            }
        }
        if errors.is_empty() {
            Ok(Rule {
                path_glob,
                namespace,
            })
        } else {
            Err(Invalid::Errors(errors))
        }
    }

    fn path_glob(&self, text: &str) -> Result<String, Invalid> {
        let refused = |msg: String| Invalid::Errors(vec![LineError::value(msg)]);
        let mut glob = py::strip(text).to_owned();
        if glob.is_empty() {
            return Err(refused("path_glob must be non-empty".into()));
        }
        if glob == "~" || glob.starts_with("~/") {
            let expanded = expanduser_in(self.env, Path::new(&py_path(&glob)))?;
            let expanded = expanded.to_str().ok_or_else(|| {
                CoreError::unsupported("a home directory whose name is not Unicode")
            })?;
            glob = py_path(expanded).replace(std::path::MAIN_SEPARATOR, "/");
        } else if Path::new(&glob).is_absolute() {
            glob = py_path(&glob).replace(std::path::MAIN_SEPARATOR, "/");
        }
        match gitignore_error(&py::lower(&glob))? {
            Some(error) => Err(refused(format!("path_glob: {error}"))),
            None => Ok(glob),
        }
    }

    /// `section_cls.model_validate(input)`.
    pub(crate) fn validate(
        &mut self,
        spec: &'static SectionSpec,
        input: &[(String, Val)],
    ) -> Result<Section, Invalid> {
        let mut input = input.to_vec();
        if spec.name == "rerank" {
            self.migrate_legacy_top_k(&mut input);
        }
        let mut section = Section::defaults(spec);
        let mut errors = Vec::new();
        for (at, field) in spec.fields.iter().enumerate() {
            let Some(value) = get(&input, field.name) else {
                continue;
            };
            match self.field(spec, field, value) {
                Ok(value) => {
                    section.values[at] = value;
                    section.set[at] = true;
                }
                Err(Invalid::Errors(found)) => {
                    errors.extend(found.into_iter().map(|error| error.under(field.name)));
                }
                Err(other) => return Err(other),
            }
        }
        errors.extend(
            input
                .iter()
                .filter(|(name, _)| spec.position(name).is_none())
                .map(|(n, _)| extra(n)),
        );
        if !errors.is_empty() {
            return Err(Invalid::Errors(errors));
        }
        match self.check_section(&mut section) {
            Ok(()) => Ok(section),
            Err(CoreError::Raised {
                class: Class::Value,
                message,
            }) => Err(Invalid::Errors(vec![LineError::value(message)])),
            Err(other) => Err(Invalid::Core(other)),
        }
    }

    /// `RerankConfig._migrate_legacy_top_k`.
    fn migrate_legacy_top_k(&mut self, input: &mut Vec<(String, Val)>) {
        let Some(at) = input.iter().position(|(name, _)| name == "top_k") else {
            return;
        };
        let (_, value) = input.remove(at);
        if get(input, "min_pool").is_some() {
            self.deprecations.push(
                "rerank.top_k is deprecated and is ignored when rerank.min_pool is set. Remove \
                 rerank.top_k from your config. (Slated for removal in a future release.)",
            );
        } else {
            self.deprecations.push(
                "rerank.top_k is deprecated; migrating to rerank.min_pool. Use rerank.oversample + \
                 rerank.min_pool + rerank.max_pool to scale the reranker candidate pool with the \
                 request top_k. (Slated for removal in a future release.)",
            );
            set(input, "min_pool", value);
        }
    }

    fn field(
        &mut self,
        spec: &SectionSpec,
        field: &FieldSpec,
        value: &Val,
    ) -> Result<Val, Invalid> {
        let refused = |msg: String| Invalid::Errors(vec![LineError::value(msg)]);
        let normalized;
        let value = match (spec.name, field.name) {
            ("search", "rrf_weights") => {
                check_rrf_weights(value).map_err(refused)?;
                value
            }
            ("indexing", "supported_extensions") => {
                normalized = self.extensions(value).map_err(refused)?;
                &normalized
            }
            _ => value,
        };
        let coerced = self.coerce(field.ty, value)?;
        check_field(spec.name, field.name, coerced).map_err(refused)
    }

    /// `IndexingConfig.normalize_supported_extensions`.
    fn extensions(&mut self, value: &Val) -> Result<Val, String> {
        let owned;
        let items = match value {
            Val::Dict(_) => return Err("expected a list of extensions, got dict".into()),
            Val::List(items) => items,
            Val::Set(names) => {
                owned = names.iter().cloned().map(Val::Str).collect();
                &owned
            }
            _ => return Ok(value.clone()),
        };
        let mut kept = BTreeSet::new();
        let mut dropped = BTreeSet::new();
        for item in items {
            let Val::Str(item) = item else {
                return Err(format!(
                    "extension must be a string, got {}",
                    item.type_name()
                ));
            };
            let mut extension = py::lower(py::strip(item));
            if extension.is_empty() || extension == "." {
                continue;
            }
            if !extension.starts_with('.') {
                extension.insert(0, '.');
            }
            if matches!(extension.as_str(), ".lock" | ".tmp" | ".bak") {
                dropped.insert(extension);
            } else {
                kept.insert(extension);
            }
        }
        if dropped.is_empty() {
            return Ok(Val::Set(kept));
        }
        let names = dropped
            .iter()
            .map(String::as_str)
            .collect::<Vec<_>>()
            .join(", ");
        let fell_back = kept.is_empty();
        if self.warned_extensions.insert((names.clone(), fell_back)) {
            let rest = "; falling back to defaults";
            self.warn(format!(
                "Ignoring reserved internal extension(s) in indexing.supported_extensions: \
                 {names}{}",
                if fell_back {
                    format!(" (no valid extensions remained{rest})")
                } else {
                    "".into()
                }
            ));
        }
        Ok(if fell_back {
            default_extensions()
        } else {
            Val::Set(kept)
        })
    }

    /// The `mode="after"` model validators. A `Value` error is one of theirs.
    fn check_section(&self, section: &mut Section) -> Result<()> {
        let refuse = |msg: String| Err(CoreError::raised(Class::Value, msg));
        match section.spec.name {
            "embedding" => profiles::check_embedding(section),
            "indexing" => {
                check_chunk_tokens(section)?;
                self.check_read_only_roots(section)
            }
            "rerank" => {
                let (low, high) = (section.int("min_pool"), section.int("max_pool"));
                if high < low {
                    return refuse(format!(
                        "rerank.max_pool ({high}) must be >= rerank.min_pool ({low})"
                    ));
                }
                Ok(())
            }
            "session_trace" if section.bool("enabled") && section.bool("langfuse_enabled") => {
                let given = |name| self.env.get(name).is_some_and(|value| !value.is_empty());
                let keys = !section.str("langfuse_public_key").is_empty()
                    && !section.str("langfuse_secret_key").is_empty();
                if !keys && !(given("LANGFUSE_PUBLIC_KEY") && given("LANGFUSE_SECRET_KEY")) {
                    return refuse(
                        "SessionTraceConfig.langfuse_enabled=true requires langfuse_public_key and \
                         langfuse_secret_key — set them in config \
                         (MEMTOMEM_SESSION_TRACE__LANGFUSE_PUBLIC_KEY / \
                         MEMTOMEM_SESSION_TRACE__LANGFUSE_SECRET_KEY) or export the Langfuse SDK's \
                         LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY."
                            .into(),
                    );
                }
                // Python goes on to ask whether its `langfuse` package is installed.
                Err(CoreError::unsupported("session_trace.langfuse_enabled"))
            }
            _ => Ok(()),
        }
    }

    /// `IndexingConfig.check_read_only_roots_disjoint`.
    fn check_read_only_roots(&self, section: &Section) -> Result<()> {
        let texts =
            |field: &str| -> Vec<String> { section.list(field).iter().map(Val::py_str).collect() };
        let read_only = texts("read_only_memory_dirs");
        if read_only.is_empty() {
            return Ok(());
        }
        let mut writable = Vec::new();
        for field in [
            "memory_dirs",
            "project_memory_dirs",
            "read_only_memory_dirs",
        ] {
            for dir in texts(field) {
                expand_setting_path(self.env, &format!("indexing.{field} entry"), &dir)?;
                if field != "read_only_memory_dirs" {
                    writable.push(dir);
                }
            }
        }
        let writable = writable
            .into_iter()
            .map(|dir| Ok((norm_dir_prefix(self.env, &dir)?, dir)))
            .collect::<Result<Vec<_>>>()?;
        for dir in read_only {
            let prefix = norm_dir_prefix(self.env, &dir)?;
            for (other, writable) in &writable {
                if prefix.starts_with(other.as_str()) || other.starts_with(&prefix) {
                    return Err(CoreError::raised(
                        Class::Value,
                        format!(
                            "read_only_memory_dirs entry {dir} overlaps the writable index root \
                             {writable}. A read-only root must be disjoint from every entry in \
                             memory_dirs and project_memory_dirs — otherwise a write routed \
                             through the writable root would land under the read-only one."
                        ),
                    ));
                }
            }
        }
        Ok(())
    }
}

/// `memtomem._file_access.expand_setting_path`.
pub(crate) fn expand_setting_path(
    env: &crate::paths::Env,
    setting: &str,
    value: &str,
) -> Result<std::path::PathBuf> {
    expanduser_in(env, Path::new(&py_path(value))).map_err(|error| match error {
        CoreError::Raised {
            class: Class::Runtime,
            message,
        } => CoreError::raised(Class::Runtime, format!("{setting} {value}: {message}")),
        other => other,
    })
}

pub(crate) fn model_type(class: &str) -> LineError {
    LineError::new(
        "model_type",
        format!("Input should be a valid dictionary or instance of {class}"),
    )
}

fn extra(name: &str) -> LineError {
    LineError::new("extra_forbidden", "Extra inputs are not permitted").under(name)
}

/// `_validate_rrf_weights`.
pub(crate) fn check_rrf_weights(value: &Val) -> Result<(), String> {
    let Val::List(items) = value else {
        return Err("rrf_weights must be a list".into());
    };
    if items.len() != 2 {
        return Err(format!(
            "rrf_weights must have exactly 2 entries, got {}",
            items.len()
        ));
    }
    for (at, item) in items.iter().enumerate() {
        let (Val::Int(_) | Val::Float(_), Some(weight)) = (item, item.as_number()) else {
            return Err(format!("rrf_weights[{at}]: must be a number"));
        };
        if !weight.is_finite() {
            return Err(format!(
                "rrf_weights[{at}]: must be a finite number, got {}",
                item.py_str()
            ));
        }
        if weight < 0.0 {
            return Err(format!(
                "rrf_weights[{at}]: must be >= 0, got {}",
                item.py_str()
            ));
        }
    }
    if items.iter().all(|item| item.as_number() == Some(0.0)) {
        return Err("rrf_weights cannot both be zero — at least one leg must carry weight".into());
    }
    Ok(())
}

/// The `field_validator`s that run on a value of the right type.
fn check_field(section: &str, field: &str, value: Val) -> Result<Val, String> {
    let positive = |shown: String| format!("{field} must be positive, got {shown}");
    let refused = match (section, field, &value) {
        ("embedding", "dimension", Val::Int(v)) if *v < 0 => {
            "must be non-negative (0 = no embeddings)".into()
        }
        ("embedding", "batch_size" | "onnx_batch_size" | "max_concurrent_batches", Val::Int(v))
        | (
            "search",
            "default_top_k" | "bm25_candidates" | "dense_candidates" | "rrf_k",
            Val::Int(v),
        )
        | ("rerank", "top_k" | "min_pool" | "max_pool", Val::Int(v))
        | ("llm", "max_tokens", Val::Int(v))
        | (
            "session_summary",
            "min_chunks"
            | "max_summary_tokens"
            | "max_input_chars"
            | "max_summary_links"
            | "expansion_lookup_top_k",
            Val::Int(v),
        ) if *v <= 0 => positive(v.to_string()),
        ("embedding", "onnx_batch_size", Val::Int(v)) if *v > 256 => {
            "onnx_batch_size must be at most 256".into()
        }
        ("embedding", "threads", Val::Int(v)) if *v < 0 => {
            "threads must be non-negative (0 = ORT default)".into()
        }
        ("embedding", "max_sequence_tokens", Val::Int(v)) if *v < 0 => {
            "max_sequence_tokens must be non-negative (0 = model limit)".into()
        }
        ("embedding", "progress_threshold", Val::Int(v)) if *v < 0 => {
            "progress_threshold must be non-negative (0 = always emit)".into()
        }
        ("search", "tokenizer", Val::Str(v)) if v != "unicode61" && v != "kiwipiepy" => {
            "tokenizer must be one of {'unicode61', 'kiwipiepy'}".into()
        }
        ("search", "system_namespace_prefixes", Val::List(items)) => {
            if items.len() > 10 {
                return Err(format!(
                    "system_namespace_prefixes has {} entries; cap is 10. Did you accidentally \
                     generate prefixes dynamically?",
                    items.len()
                ));
            }
            let nul = items.iter().position(|item| item.py_str().contains('\0'));
            let Some(at) = nul else { return Ok(value) };
            format!(
                "system_namespace_prefixes[{at}] = {} contains a NUL character; SQLite reads a \
                 LIKE pattern only up to its first NUL, so this prefix would not hide what it names",
                items[at].py_repr()
            )
        }
        (
            "indexing",
            "max_chunk_tokens"
            | "min_chunk_tokens"
            | "target_chunk_tokens"
            | "chunk_overlap_tokens"
            | "paragraph_split_threshold"
            | "summary_max_input_chars"
            | "summary_max_tokens",
            Val::Int(v),
        ) if *v < 0 => format!("{field} must be non-negative, got {v}"),
        ("decay", "half_life_days", Val::Float(v))
        | ("scheduler", "runner_timeout_seconds", Val::Float(v))
        | ("llm", "timeout", Val::Float(v))
            if *v <= 0.0 =>
        {
            positive(py::repr_float(*v))
        }
        ("rerank", "oversample" | "timeout_s", Val::Float(v)) if !v.is_finite() || *v <= 0.0 => {
            positive(py::repr_float(*v))
        }
        ("mmr", "lambda_param", Val::Float(v)) if !(0.0..=1.0).contains(v) => {
            "lambda_param must be between 0.0 and 1.0".into()
        }
        ("entity_boost", "min_confidence", Val::Float(v)) if !(0.0..=1.0).contains(v) => {
            "min_confidence must be between 0.0 and 1.0".into()
        }
        (_, "max_boost", Val::Float(v)) if !v.is_finite() => {
            "max_boost must be a finite number".into()
        }
        (_, "max_boost", Val::Float(v)) if *v < 1.0 => "max_boost must be >= 1.0".into(),
        ("query_expansion", "strategy", Val::Str(v))
            if !matches!(v.as_str(), "tags" | "headings" | "both" | "llm") =>
        {
            "strategy must be 'tags', 'headings', 'both', or 'llm'".into()
        }
        ("entity_boost", "query_entity_types", Val::List(items)) => {
            const TYPES: [&str; 6] = [
                "action_item",
                "concept",
                "date",
                "decision",
                "person",
                "technology",
            ];
            let found: BTreeSet<String> = items.iter().map(Val::py_str).collect();
            if found.is_empty() {
                "query_entity_types must not be empty".into()
            } else if found.iter().any(|name| !TYPES.contains(&name.as_str())) {
                format!(
                    "query_entity_types entries must be one of: {}",
                    TYPES.join(", ")
                )
            } else {
                return Ok(Val::List(found.into_iter().map(Val::Str).collect()));
            }
        }
        ("context_window", "window_size", Val::Int(v)) if !(0..=10).contains(v) => {
            "window_size must be 0-10".into()
        }
        ("scheduler", "max_concurrent_jobs", Val::Int(v)) if *v < 1 => {
            format!("max_concurrent_jobs must be >= 1, got {v}")
        }
        (
            "session_summary",
            "expansion_score_threshold" | "expansion_rescue_weight",
            Val::Float(v),
        ) if *v < 0.0 => {
            format!("{field} must be non-negative, got {}", py::repr_float(*v))
        }
        _ => return Ok(value),
    };
    Err(refused)
}

/// `IndexingConfig.check_chunk_token_range`.
fn check_chunk_tokens(section: &Section) -> Result<()> {
    /// `_COMPOSED_INPUT_RESERVE`.
    const RESERVE: i128 = 8;
    let max = section.int("max_chunk_tokens");
    let refuse = |msg: String| Err(CoreError::raised(Class::Value, msg));
    for field in ["min_chunk_tokens", "target_chunk_tokens"] {
        let value = section.int(field);
        if value > max {
            return refuse(format!(
                "{field} ({value}) must be <= max_chunk_tokens ({max})"
            ));
        }
    }
    let hard = section.int("hard_max_chunk_tokens");
    if hard != 0 {
        if section.str("chunk_tokenizer_path").is_empty() {
            return refuse("hard_max_chunk_tokens requires chunk_tokenizer_path".into());
        }
        if hard + section.int("chunk_context_tokens") + RESERVE >= section.int("chunk_model_tokens")
        {
            return refuse("chunk model budget must exceed body plus context budgets".into());
        }
    } else if section.bool("enrich_chunk_context") {
        return refuse("enrich_chunk_context requires a hard chunk budget".into());
    }
    Ok(())
}

/// `NamespacePolicyRule._validate_namespace`.
fn rule_namespace(text: &str) -> Result<String, Invalid> {
    let refused = |msg: String| Err(Invalid::Errors(vec![LineError::value(msg)]));
    let namespace = py::strip(text);
    if namespace.is_empty() {
        return refused("namespace must be non-empty".into());
    }
    let length = namespace.chars().count();
    if length > 128 {
        return refused(format!("namespace must be <= 128 chars, got {length}"));
    }
    let chars: Vec<char> = namespace.chars().collect();
    let mut at = 0;
    while at < chars.len() {
        let (next, field) = match format_field(&chars, at) {
            Ok(found) => found,
            Err(msg) => return refused(msg.into()),
        };
        at = next;
        let Some((name, spec)) = field else { continue };
        match name.as_str() {
            "parent" if !spec.is_empty() => {
                return refused("{parent} does not accept a format spec; use {ancestor:N}".into());
            }
            "parent" => {}
            "ancestor" if spec.is_empty() => {
                return refused("{ancestor} requires an integer index, e.g. {ancestor:1}".into());
            }
            "ancestor" => match py::int_from_str(&spec) {
                Err(py::IntError::Invalid) => {
                    return refused(format!(
                        "{{ancestor:{spec}}} index must be a non-negative integer"
                    ));
                }
                Ok(index) if index < 0 => {
                    return refused(format!("{{ancestor:{spec}}} index must be non-negative"));
                }
                _ if spec.starts_with('-') => {
                    return refused(format!("{{ancestor:{spec}}} index must be non-negative"));
                }
                _ => {}
            },
            _ => {
                return refused(format!(
                    "unknown placeholder '{{{name}}}' in namespace; supported: ['ancestor', \
                     'parent']"
                ));
            }
        }
    }
    if chars.iter().any(|&c| c < ' ') {
        return refused("namespace must not contain control characters".into());
    }
    Ok(namespace.to_owned())
}

/// One step of `string.Formatter().parse`: where the next step starts, and the field name and
/// format spec when the step ends in a replacement field.
#[allow(clippy::type_complexity)]
pub(crate) fn format_field(
    text: &[char],
    start: usize,
) -> Result<(usize, Option<(String, String)>), &'static str> {
    let brace = text[start..]
        .iter()
        .position(|c| matches!(c, '{' | '}'))
        .map(|at| start + at);
    let Some(brace) = brace else {
        return Ok((text.len(), None));
    };
    let mut at = brace + 1;
    let doubled = text.get(at) == Some(&text[brace]);
    if doubled {
        return Ok((at + 1, None));
    }
    if text[brace] == '}' {
        return Err("Single '}' encountered in format string");
    }
    if at >= text.len() {
        return Err("Single '{' encountered in format string");
    }
    let name_start = at;
    let mut last = None;
    while let Some(&c) = text.get(at) {
        at += 1;
        last = Some(c);
        match c {
            '{' => return Err("unexpected '{' in field name"),
            '[' => {
                while text.get(at).is_some_and(|&c| c != ']') {
                    at += 1;
                }
            }
            '}' | ':' | '!' => break,
            _ => {}
        }
    }
    let name: String = text[name_start..at - 1].iter().collect();
    match last {
        Some('}') => return Ok((at, Some((name, String::new())))),
        Some('!') => {
            if at >= text.len() {
                return Err("end of string while looking for conversion specifier");
            }
            at += 1;
            if let Some(&c) = text.get(at) {
                at += 1;
                match c {
                    '}' => return Ok((at, Some((name, String::new())))),
                    ':' => {}
                    _ => return Err("expected ':' after conversion specifier"),
                }
            }
        }
        Some(':') => {}
        _ => return Err("expected '}' before end of string"),
    }
    let spec_start = at;
    let mut open = 1;
    while let Some(&c) = text.get(at) {
        at += 1;
        match c {
            '{' => open += 1,
            '}' => {
                open -= 1;
                if open == 0 {
                    let spec = text[spec_start..at - 1].iter().collect();
                    return Ok((at, Some((name, spec))));
                }
            }
            _ => {}
        }
    }
    Err("unmatched '{' in format spec")
}

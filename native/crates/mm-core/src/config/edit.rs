//! Changing one setting: `coerce_and_validate` for a value a user gives, `assign_section_fields`
//! and `save_config_overrides(changed={key})`.

use std::collections::BTreeSet;
use std::path::Path;
use std::time::Duration;

use super::coerce::to_strings;
use super::migrate::{Lock, nonfinite_places, write_atomically};
use super::validate::{Invalid, error_text, plain_message};
use super::{Config, FileError, LoadDiagnostic, Loader, NOT_AN_OBJECT, Raw, Section, Snapshot};
use super::{Layer, dump, env, override_path, read_fragments};
use crate::error::{Class, CoreError, Result};
use crate::names;
use crate::paths::Env;
use crate::py;
use crate::pyjson::{self, JsonError, Rule, Val, get, set};

/// `_CONFIG_LOCK_BUDGET_S`.
const LOCK_BUDGET: Duration = Duration::from_secs(30);
/// `_EXTRA_MUTATION_FIELDS`, which a save prunes and no command sets.
const MEMORY_DIRS: &str = "memory_dirs";

/// `MUTABLE_FIELDS`.
pub const MUTABLE: &[(&str, &[&str])] = &[
    (
        "search",
        &[
            "default_top_k",
            "bm25_candidates",
            "dense_candidates",
            "rrf_k",
            "enable_bm25",
            "enable_dense",
            "tokenizer",
            "rrf_weights",
        ],
    ),
    (
        "indexing",
        &[
            "max_chunk_tokens",
            "min_chunk_tokens",
            "target_chunk_tokens",
            "chunk_overlap_tokens",
            "structured_chunk_mode",
            "exclude_patterns",
            "auto_discover",
            "supported_extensions",
            "auto_summarize",
            "summary_language",
            "summary_max_input_chars",
            "summary_max_tokens",
            "extract_entities",
        ],
    ),
    (
        "embedding",
        &["batch_size", "onnx_batch_size", "progress_threshold"],
    ),
    ("decay", &["enabled", "half_life_days"]),
    ("mmr", &["enabled", "lambda_param"]),
    (
        "namespace",
        &["default_namespace", "enable_auto_ns", "rules"],
    ),
    ("rerank", &["enabled", "oversample", "min_pool", "max_pool"]),
    ("hooks", &["target_scope"]),
    (
        "session_trace",
        &[
            "enabled",
            "jsonl_enabled",
            "jsonl_path",
            "langfuse_enabled",
            "langfuse_public_key",
            "langfuse_secret_key",
            "langfuse_host",
            "sampling_rate",
            "payload_mode",
            "max_payload_chars",
        ],
    ),
];

/// What a section model has besides its fields and private names.
const MODEL_ATTRIBUTES: &[&str] = &[
    "construct",
    "copy",
    "dict",
    "from_orm",
    "json",
    "model_computed_fields",
    "model_config",
    "model_construct",
    "model_copy",
    "model_dump",
    "model_dump_json",
    "model_extra",
    "model_fields",
    "model_fields_set",
    "model_json_schema",
    "model_parametrized_name",
    "model_post_init",
    "model_rebuild",
    "model_validate",
    "model_validate_json",
    "model_validate_strings",
    "parse_file",
    "parse_obj",
    "parse_raw",
    "schema",
    "schema_json",
    "update_forward_refs",
    "validate",
];

/// `MUTABLE_FIELDS.get(section, set())`.
pub fn mutable_fields(section: &str) -> &'static [&'static str] {
    let found = MUTABLE.iter().find(|(name, _)| *name == section);
    found.map_or(&[], |(_, fields)| fields)
}

pub fn is_mutable(section: &str, field: &str) -> bool {
    mutable_fields(section).contains(&field)
}

/// `_is_config_model_field`.
pub fn is_field(section: &str, field: &str) -> bool {
    Raw::position(section).is_some_and(|at| super::SPECS[at].position(field).is_some())
}

/// The value of a setting in a section made of defaults alone.
pub fn default_value(env: &Env, section: &str, field: &str) -> Result<Val> {
    let Some(at) = Raw::position(section) else {
        return Ok(Val::None);
    };
    let made = Loader::new(env).validate(&super::SPECS[at], &[]);
    let made = made.map_err(|invalid| invalid.raise(super::SPECS[at].class))?;
    Ok(made.get(field).clone())
}

/// Why [`edit_file`] left the file alone.
#[derive(Debug)]
pub enum EditError {
    /// What is wrong with the file, after the word "malformed".
    Malformed(String),
    Save(SaveError),
}

impl From<SaveError> for EditError {
    fn from(error: SaveError) -> Self {
        EditError::Save(error)
    }
}

impl From<CoreError> for EditError {
    fn from(error: CoreError) -> Self {
        EditError::Save(error.into())
    }
}

/// `mm config unset`'s read, edit and write of `config.json` under its lock. Whether nothing was
/// left and the file is gone.
pub fn edit_file(env: &Env, edit: impl FnOnce(&mut Vec<(String, Val)>)) -> Result<bool, EditError> {
    let path = override_path(env)?;
    let Some(_lock) = Lock::take(&path, LOCK_BUDGET)? else {
        return Err(EditError::Save(SaveError::Timeout));
    };
    let file = Snapshot::read_optional(&path)?;
    let there = file.is_some();
    let mut data = match file.map(|file| file.data) {
        None => Vec::new(),
        Some(Ok(Val::Dict(data))) => data,
        Some(Err(FileError::Os(_, why) | FileError::Json(why))) => {
            return Err(EditError::Malformed(format!("JSON ({why})")));
        }
        Some(Ok(_)) => {
            let why = "top-level value (expected object)";
            return Err(EditError::Malformed(why.into()));
        }
    };
    edit(&mut data);
    if data.is_empty() {
        if there {
            std::fs::remove_file(&path).map_err(|error| CoreError::os(&error, &path))?;
        }
        return Ok(there);
    }
    Loader::new(env).relativize(&mut data)?;
    write(&path, &data)?;
    Ok(false)
}

/// `_atomic_write_json`.
fn write(path: &Path, data: &[(String, Val)]) -> Result<(), SaveError> {
    if let Some(places) = nonfinite_places(data) {
        let name = path.file_name().unwrap_or_default().to_string_lossy();
        return Err(SaveError::Unusable(format!(
            "{name} was left unchanged because it would hold infinity or NaN, which JSON cannot, \
             in {places}. Set a finite number there or remove it first"
        )));
    }
    let text = pyjson::dumps(&Val::Dict(data.to_vec()), Some(2), true);
    write_atomically(path, &text).map_err(|(error, at)| CoreError::os(&error, &at).into())
}

/// `EnvBinding`: a variable that supplies a setting.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EnvBinding {
    pub name: String,
    pub whole_section: bool,
}

/// `env_bindings_for`: every shape the environment gives the setting in, the winner first.
pub fn env_bindings(env: &Env, section: &str, field: &str) -> Vec<EnvBinding> {
    let section_wanted = format!("memtomem_{section}");
    let field_wanted = format!("{section_wanted}__{field}");
    let (mut own, mut whole) = (None, None);
    for (name, value) in &env.0 {
        let name = name.to_string_lossy();
        let lowered = py::lower(&name);
        if lowered == field_wanted {
            own = Some(name.into_owned());
        } else if lowered == section_wanted {
            whole = Some((name.into_owned(), value));
        }
    }
    let binding = |name, whole_section| EnvBinding {
        name,
        whole_section,
    };
    let own = own.map(|name| binding(name, false));
    let payload = whole.and_then(|(name, value)| match pyjson::loads(value.to_str()?) {
        Ok(Val::Dict(payload)) => Some((name, payload)),
        _ => None,
    });
    let Some((name, payload)) = payload else {
        return own.into_iter().collect();
    };
    let spellings: Vec<&str> = payload
        .iter()
        .map(|(key, _)| key.as_str())
        .filter(|key| py::lower(key) == field)
        .collect();
    let Some(last) = spellings.last() else {
        return own.into_iter().collect();
    };
    let whole = binding(name, true);
    let outranks = spellings.contains(&field) && *last != field;
    match own {
        None => vec![whole],
        Some(own) if outranks => vec![whole, own],
        Some(own) => vec![own, whole],
    }
}

/// `SaveReceipt`: what the file held before and after one save.
#[derive(Debug)]
pub struct Receipt {
    pub before: Vec<(String, Val)>,
    pub after: Vec<(String, Val)>,
}

impl Receipt {
    fn pinned<'v>(data: &'v [(String, Val)], section: &str, field: &str) -> Option<&'v Val> {
        get(get(data, section)?.as_dict()?, field)
    }

    pub fn pinned_before(&self, section: &str, field: &str) -> Option<&Val> {
        Self::pinned(&self.before, section, field)
    }

    pub fn pinned_after(&self, section: &str, field: &str) -> Option<&Val> {
        Self::pinned(&self.after, section, field)
    }
}

/// Why nothing was saved. The texts are those of the Python exceptions.
#[derive(Debug)]
pub enum SaveError {
    /// Another process kept the lock.
    Timeout,
    /// `UnusableConfigFileError`.
    Unusable(String),
    /// `UnsavedDependencyError` and any other `ValueError`.
    Value(String),
    Other(CoreError),
}

impl From<CoreError> for SaveError {
    fn from(error: CoreError) -> Self {
        match error {
            CoreError::Raised {
                class: Class::Value,
                message,
            } => SaveError::Value(message),
            other => SaveError::Other(other),
        }
    }
}

fn refuse<T>(message: String) -> Result<T> {
    Err(CoreError::raised(Class::Value, message))
}

/// Whether an object has an attribute.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Attribute {
    Has,
    HasNot,
    /// A private name, which depends on the version of pydantic.
    Private,
}

impl Config {
    /// `getattr(config, section, None) is not None` for a name that is a section.
    pub fn has_section(section: &str) -> Attribute {
        if Raw::position(section).is_some() {
            Attribute::Has
        } else if section.starts_with('_') || MODEL_ATTRIBUTES.contains(&section) {
            Attribute::Private
        } else {
            match section {
                "from_environment"
                | "load_diagnostics"
                | "model_chunk_defaults"
                | "settings_cached"
                | "settings_clear_cache"
                | "settings_customise_sources"
                | "without_environment" => Attribute::Private,
                _ => Attribute::HasNot,
            }
        }
    }

    /// `hasattr(section, field)`.
    pub fn has_field(&self, section: &str, field: &str) -> Attribute {
        let validators: &[&str] = match section {
            "embedding" => &[
                "cpu_model_defaults",
                "dimension_non_negative",
                "max_sequence_tokens_non_negative",
                "must_be_positive",
                "progress_threshold_non_negative",
                "threads_non_negative",
            ],
            "search" => &["must_be_positive", "prefix_count_capped", "valid_tokenizer"],
            "indexing" => &[
                "all_index_roots",
                "check_chunk_token_range",
                "check_read_only_roots_disjoint",
                "must_be_non_negative",
                "normalize_supported_extensions",
            ],
            "decay" => &["must_be_positive"],
            "rerank" => &["must_be_positive", "oversample_must_be_positive"],
            "mmr" | "context_window" => &["must_be_in_range"],
            "access" | "importance" => &["must_be_at_least_one"],
            "query_expansion" => &["valid_strategy"],
            "entity_boost" => &[
                "confidence_in_range",
                "must_be_at_least_one",
                "valid_entity_types",
            ],
            "llm" => &["max_tokens_positive", "timeout_positive"],
            "session_summary" => &["min_chunks_positive", "non_negative_float", "positive_int"],
            _ => &[],
        };
        if self.raw.get(section).spec.position(field).is_some()
            || MODEL_ATTRIBUTES.contains(&field)
            || validators.contains(&field)
        {
            Attribute::Has
        } else if field.starts_with('_') {
            Attribute::Private
        } else {
            Attribute::HasNot
        }
    }

    /// `getattr(getattr(config, section), field)`.
    pub fn value(&self, section: &str, field: &str) -> &Val {
        self.raw.get(section).get(field)
    }

    /// `coerce_and_validate(value, FIELD_CONSTRAINTS[key])` for a mutable setting.
    pub fn coerce(env: &Env, section: &str, field: &str, value: &Val) -> Result<Val> {
        let loader = Loader::new(env);
        if (section, field) == ("indexing", "supported_extensions") {
            return extensions(&to_strings(value, None)?);
        }
        let coerced = loader.coerce_override(section, field, value)?;
        match (field, &coerced) {
            ("half_life_days", Val::Float(days)) if !days.is_finite() => {
                return refuse("must be a finite number".into());
            }
            ("default_namespace", Val::Str(name)) if name != "default" => {
                names::writable(name).or_else(refuse)?;
            }
            ("rules", Val::List(rules)) => check_rules(rules)?,
            (
                "langfuse_public_key" | "langfuse_secret_key" | "langfuse_host",
                Val::Str(credential),
            ) if credential.contains("***") => {
                return refuse(
                    "the value contains ***, which stands for a hidden part; give it in full"
                        .into(),
                );
            }
            _ => {}
        }
        Ok(coerced)
    }

    /// `assign_section_fields(getattr(config, section), {field: value})` on a copy.
    pub fn assign(&self, env: &Env, section: &str, field: &str, value: &Val) -> Result<Config> {
        let mut raw = self.raw.clone();
        assign(env, raw.get_mut(section), field, value)?;
        Config::from_raw(raw)
    }

    /// The sections of `config.json` that are not in use, `rejected_sections`.
    pub fn rejects(&self, section: &str) -> bool {
        rejected(&self.raw.diagnostics).any(|entry| entry.section.as_deref() == Some(section))
    }

    /// `apply_e5_defaults(config)` on a copy: whether the profile accepts the settings.
    pub fn check_profile(&self, env: &Env) -> Result<()> {
        let mut loader = Loader::new(env);
        let mut raw = self.raw.clone();
        let Err(refused) = loader.apply_e5_defaults(&mut raw, true) else {
            return Ok(());
        };
        // The texts of a model's errors are shown without the model.
        let indexing = raw.get("indexing");
        match loader.validate(indexing.spec, &dump(indexing, |_, _| true)) {
            Err(Invalid::Errors(errors))
                if refused.to_string() == error_text(indexing.spec.class, &errors) =>
            {
                refuse(plain_message(&errors))
            }
            _ => Err(refused),
        }
    }

    /// `_migrate_auto_discover_once(config)`.
    pub fn migrate_auto_discover(self, env: &Env, warnings: &mut Vec<String>) -> Result<Config> {
        let mut loader = Loader::new(env);
        loader.vars = env::Vars::read(env)?;
        let mut raw = self.raw;
        loader.migrate_auto_discover_once(&mut raw, &override_path(env)?)?;
        warnings.append(&mut loader.warnings);
        Config::from_raw(raw)
    }

    /// `save_config_overrides(self, changed={"section.field"}, repair=repair)`.
    pub fn save(
        &self,
        env: &Env,
        section: &str,
        field: &str,
        repair: bool,
    ) -> Result<Receipt, SaveError> {
        let path = override_path(env)?;
        let name = path.file_name().unwrap_or_default().to_string_lossy();
        let mut loader = Loader::new(env);
        let Some(_lock) = Lock::take(&path, LOCK_BUDGET)? else {
            return Err(SaveError::Timeout);
        };
        let mut data = match loader.read_for_save(&self.raw, &path, &name)? {
            Ok(data) => data,
            Err(reason) => return Err(SaveError::Unusable(reason)),
        };
        let before = data.clone();
        let shown = path.to_string_lossy().into_owned();
        let file = |data: Vec<(String, Val)>| Snapshot {
            path: shown.clone(),
            data: Ok(Val::Dict(data)),
        };
        let fragments = read_fragments(env)?;
        let layers = || Ok(fragments.clone());
        let mut saved = loader.replay(Some(&file(data.clone())), layers)?;
        loader.apply_e5_defaults(&mut saved, false)?;
        let identity = saved.get("embedding").clone();
        let mut comparand = loader.comparand(&identity, &fragments)?;
        loader.apply_e5_defaults(&mut comparand, false)?;

        let is_rejected = |name: &str| {
            rejected(&self.raw.diagnostics)
                .chain(rejected(&saved.diagnostics))
                .any(|entry| entry.section.as_deref() == Some(name))
        };
        let embedding_rejected = is_rejected("embedding");
        // The auto_discover migration writes the default directories. They go when that is what
        // the file holds.
        if let Some(Val::Dict(indexing)) = get(&data, "indexing")
            && get(indexing, MEMORY_DIRS).is_some()
            && !is_rejected("indexing")
            && !embedding_rejected
            && !loader.vars.own("indexing", MEMORY_DIRS)
            && saved
                .get("indexing")
                .get(MEMORY_DIRS)
                .py_eq(comparand.get("indexing").get(MEMORY_DIRS))
        {
            let mut indexing = indexing.clone();
            indexing.retain(|(name, _)| name != MEMORY_DIRS);
            put_section(&mut data, "indexing", indexing);
        }
        let merged = is_rejected(section) || (section == "indexing" && embedding_rejected);
        if is_rejected(section) && !repair {
            return Err(SaveError::Unusable(rejected_text(
                &name,
                section,
                "failed validation",
            )));
        }
        let mut fields = match get(&data, section) {
            Some(Val::Dict(fields)) => fields.clone(),
            _ => Vec::new(),
        };
        let live = self.raw.get(section).get(field);
        if matches!(live, Val::None) || live.py_eq(comparand.get(section).get(field)) {
            fields.retain(|(name, _)| name != field);
        } else {
            set(&mut fields, field, live.clone());
        }
        put_section(&mut data, section, fields);

        // A kept section stays as the user wrote it, path spelling included.
        let mut spelled = data.clone();
        loader.relativize(&mut spelled)?;
        for ((name, value), (_, spelled)) in data.iter_mut().zip(spelled) {
            if !is_rejected(name) {
                *value = spelled;
            }
        }

        // The edit was valid beside the live values; the file's can conflict with it.
        let text = pyjson::dumps(&Val::Dict(data.clone()), Some(2), true);
        let as_read = match pyjson::loads(&text) {
            Ok(Val::Dict(as_read)) => as_read,
            Err(JsonError::Unsupported(what)) => return Err(CoreError::unsupported(what).into()),
            _ => Vec::new(),
        };
        let profile = matches!(section, "embedding" | "indexing");
        let checked = loader
            .replay(Some(&file(as_read)), layers)
            .and_then(|mut raw| {
                loader.apply_e5_defaults(&mut raw, profile)?;
                Ok(raw)
            });
        let invalid = match checked {
            Ok(raw) => rejected(&raw.diagnostics)
                .find(|entry| entry.section.as_deref() == Some(section))
                .map(|entry| entry.error.clone()),
            Err(CoreError::Raised {
                class: Class::Value | Class::Config,
                message,
            }) => Some(message),
            Err(other) => return Err(other.into()),
        };
        if let Some(invalid) = invalid {
            let reason = if repair {
                format!(": {invalid}")
            } else {
                String::new()
            };
            return Err(if merged {
                let problem = format!("is not valid with this change{reason}");
                SaveError::Unusable(rejected_text(&name, section, &problem))
            } else {
                SaveError::Value(format!(
                    "The edit was not saved because a restart would not accept {name} with \
                     it{reason}. `mm config show` lists the values that are set now"
                ))
            });
        }
        write(&path, &data)?;
        Ok(Receipt {
            before,
            after: data,
        })
    }
}

impl Loader<'_> {
    /// `_build_config(include_overrides=False, embedding_context=identity)`.
    fn comparand(&mut self, identity: &Section, fragments: &[Snapshot]) -> Result<Raw> {
        let mut raw = self.read_environment()?;
        let projected = self.embedding_identity(&raw, fragments, None)?;
        let context = self.rebase_embedding(identity, &projected)?;
        self.apply_layers(&mut raw, None, fragments, &context)?;
        let embedding = self.rebase_embedding(identity, raw.get("embedding"))?;
        *raw.get_mut("embedding") = embedding;
        Ok(raw)
    }

    /// `rebase_embedding`: the identity of one section with the editable fields of another.
    fn rebase_embedding(&mut self, identity: &Section, pins: &Section) -> Result<Section> {
        let editable =
            |section: &Section, at: usize| is_mutable("embedding", section.spec.fields[at].name);
        let mut inputs = dump(identity, |at, _| {
            identity.set[at] && !editable(identity, at)
        });
        inputs.extend(dump(pins, |at, _| pins.set[at] && editable(pins, at)));
        self.validate(identity.spec, &inputs)
            .map_err(|invalid| invalid.raise("EmbeddingConfig"))
    }
}

fn rejected(diagnostics: &[LoadDiagnostic]) -> impl Iterator<Item = &LoadDiagnostic> {
    diagnostics.iter().filter(|entry| {
        entry.layer == Layer::ConfigJson && entry.section.is_some() && entry.error != NOT_AN_OBJECT
    })
}

/// `rejected_section_error`.
fn rejected_text(file: &str, section: &str, problem: &str) -> String {
    format!(
        "{file} was left unchanged because its [{section}] section {problem}. Fix that section in \
         the file or with `mm config set`"
    )
}

/// An empty section leaves the file.
fn put_section(data: &mut Vec<(String, Val)>, section: &str, fields: Vec<(String, Val)>) {
    if fields.is_empty() {
        data.retain(|(name, _)| name != section);
    } else {
        set(data, section, Val::Dict(fields));
    }
}

fn assign(env: &Env, section: &mut Section, field: &str, value: &Val) -> Result<()> {
    let value = match (section.get(field), value) {
        (Val::Set(_), Val::List(items)) => Val::Set(items.iter().map(Val::py_str).collect()),
        _ => value.clone(),
    };
    section.put(field, value);
    section.mark(field, true);
    let fields = section.spec.fields;
    let payload = dump(section, |at, value| {
        fields[at].name == field || !value.py_eq(&(fields[at].default)())
    });
    match Loader::new(env).validate(section.spec, &payload) {
        Ok(_) => Ok(()),
        Err(Invalid::Errors(errors)) => refuse(plain_message(&errors)),
        Err(Invalid::Core(error)) => Err(error),
    }
}

/// `_validate_supported_extensions_write`, and the canonical list it leaves.
fn extensions(items: &[String]) -> Result<Val> {
    let (mut kept, mut reserved) = (BTreeSet::new(), BTreeSet::new());
    for item in items {
        let mut name = py::lower(py::strip(item));
        if !name.is_empty() && !name.starts_with('.') {
            name.insert(0, '.');
        }
        if name.is_empty() || name == "." {
            return refuse(format!("invalid empty extension: {}", py::repr_str(item)));
        }
        let suffix = |b: u8| matches!(b, b'a'..=b'z' | b'0'..=b'9' | b'_' | b'+' | b'-');
        if !name.bytes().skip(1).all(suffix) {
            return refuse(format!(
                "invalid extension {}: expected a single suffix like '.py' or '.go'",
                py::repr_str(item)
            ));
        }
        if matches!(name.as_str(), ".lock" | ".tmp" | ".bak") {
            reserved.insert(name);
        } else {
            kept.insert(name);
        }
    }
    if !reserved.is_empty() {
        let reserved: Vec<String> = reserved.into_iter().collect();
        return refuse(format!(
            "reserved internal extension(s) cannot be indexed: {}",
            reserved.join(", ")
        ));
    }
    if kept.is_empty() {
        return refuse("at least one extension is required".into());
    }
    Ok(Val::List(kept.into_iter().map(Val::Str).collect()))
}

/// `_validate_rules_write`.
fn check_rules(rules: &[Val]) -> Result<()> {
    for (at, rule) in rules.iter().enumerate() {
        let Val::Rule(Rule { namespace, .. }) = rule else {
            continue;
        };
        if let Err(why) = names::writable(&sample(namespace)) {
            return refuse(format!(
                "item[{at}] namespace {}: {why}",
                py::repr_str(namespace)
            ));
        }
    }
    Ok(())
}

/// The template with `x` in the place of every placeholder. It passed the rule's own check, so
/// its braces are balanced.
fn sample(template: &str) -> String {
    let mut out = String::new();
    let mut chars = template.chars().peekable();
    while let Some(c) = chars.next() {
        match c {
            '{' | '}' if chars.peek() == Some(&c) => {
                chars.next();
                out.push(c);
            }
            '{' => {
                chars.by_ref().find(|c| *c == '}');
                out.push('x');
            }
            other => out.push(other),
        }
    }
    out
}

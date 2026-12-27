//! `memtomem.config` and `config_signature.build_fresh_config`: the configuration every command
//! runs with.
//!
//! Layers, lowest first: defaults, `config.d/*.json`, `config.json`, `MEMTOMEM_*` variables. A
//! section is a transaction: when the values a file gives it do not validate together, none of
//! that file's values for the section are used, and the load goes on with a warning.

mod coerce;
mod edit;
mod env;
mod migrate;
mod pattern;
pub mod profiles;
mod schema;
mod validate;

use std::collections::HashSet;
use std::path::{Path, PathBuf};

pub use edit::{
    Attribute, EditError, EnvBinding, MUTABLE, Receipt, SaveError, default_value, edit_file,
    env_bindings, is_field, is_mutable, mutable_fields,
};
pub use migrate::{Lock, lock, portable, provider_dirs, write_json};
pub use profiles::embedding_policy_fingerprint;
pub use schema::*;

use crate::error::{Class, CoreError, Result, io_strerror, open_error_text};
use crate::paths::{Env, expanduser_in, means_absent, stat_if_present};
use crate::py;
use crate::pyjson::{self, JsonError, Val, get, rule_dict, set};
use schema::{Merge, SPECS, Section, Ty};
use validate::{Invalid, error_message, error_text};

const NOT_AN_OBJECT: &str = "not a JSON object";

/// Which file layer a diagnostic is about.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Layer {
    ConfigJson,
    ConfigD,
}

/// `ConfigLoadDiagnostic`: a section, or with `section` `None` a whole file, that was ignored.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LoadDiagnostic {
    pub section: Option<String>,
    pub path: String,
    pub error: String,
    pub layer: Layer,
}

#[derive(Debug, Clone)]
pub struct Config {
    pub sections: Sections,
    /// `model_dump()`: every field, with its credentials.
    pub dumped: Val,
    pub load_diagnostics: Vec<LoadDiagnostic>,
    raw: Raw,
}

impl Config {
    fn from_raw(raw: Raw) -> Result<Self> {
        let section = |section: &Section| {
            let fields = dump(section, |_, _| true);
            (section.spec.name.to_owned(), Val::Dict(fields))
        };
        Ok(Config {
            sections: Sections::from_raw(&raw.sections)?,
            dumped: Val::Dict(raw.sections.iter().map(section).collect()),
            load_diagnostics: raw.diagnostics.clone(),
            raw,
        })
    }
}

impl std::ops::Deref for Config {
    type Target = Sections;

    fn deref(&self) -> &Sections {
        &self.sections
    }
}

/// A load that ended, well or not, and the log lines the Python loader writes to stderr for it.
#[derive(Debug)]
pub struct Load {
    pub config: Result<Config>,
    pub warnings: Vec<String>,
}

/// The sections before they are typed, in `SPECS` order.
#[derive(Debug, Clone)]
pub(crate) struct Raw {
    sections: Vec<Section>,
    diagnostics: Vec<LoadDiagnostic>,
}

impl Raw {
    fn defaults() -> Self {
        Raw {
            sections: SPECS.iter().map(Section::defaults).collect(),
            diagnostics: Vec::new(),
        }
    }

    fn position(name: &str) -> Option<usize> {
        SPECS.iter().position(|spec| spec.name == name)
    }

    fn get(&self, name: &str) -> &Section {
        &self.sections[Self::position(name).unwrap_or(0)]
    }

    fn get_mut(&mut self, name: &str) -> &mut Section {
        &mut self.sections[Self::position(name).unwrap_or(0)]
    }
}

pub(crate) struct Loader<'a> {
    env: &'a Env,
    vars: env::Vars,
    warnings: Vec<String>,
    /// Deprecations the last validation raised. Python shows them for `config.json` only.
    deprecations: Vec<&'static str>,
    warned_extensions: HashSet<(String, bool)>,
    /// Read in place of `config.json`.
    candidate: Option<Val>,
}

impl Invalid {
    /// The exception as it leaves the model named `title`.
    fn raise(self, title: &str) -> CoreError {
        match self {
            Invalid::Errors(errors) => CoreError::raised(Class::Value, error_text(title, &errors)),
            Invalid::Core(error) => error,
        }
    }
}

/// `~/.memtomem/config.json`.
pub fn override_path(env: &Env) -> Result<PathBuf> {
    expanduser_in(env, Path::new("~/.memtomem/config.json"))
}

/// `build_fresh_config(migrate=migrate, strict_overrides=False)`, the load behind every command.
///
/// With `migrate`, a config that still has `indexing.auto_discover` on is rewritten the way
/// Python rewrites it; a reader that must not write passes `false`.
pub fn load(env: &Env, migrate: bool) -> Load {
    load_layers(env, migrate, true, None)
}

/// The same with `validate_profile=False`, to show settings that no model can run with. It writes
/// nothing.
pub fn load_to_show(env: &Env) -> Load {
    load_layers(env, false, false, None)
}

/// The same as [`load`] once `config.json` holds `data`, to refuse it before it is written.
pub fn load_candidate(env: &Env, data: Val) -> Load {
    load_layers(env, false, true, Some(data))
}

fn load_layers(env: &Env, migrate: bool, validate_profile: bool, candidate: Option<Val>) -> Load {
    let mut loader = Loader::new(env);
    loader.candidate = candidate;
    let config = loader
        .build(migrate, validate_profile)
        .and_then(Config::from_raw);
    Load {
        config,
        warnings: loader.warnings,
    }
}

/// The configured paths that are relative, `relative_config_paths`. A resident process refuses
/// them: it has no working directory of its own.
pub fn relative_config_paths(env: &Env, config: &Sections) -> Result<Vec<&'static str>> {
    let mut found = Vec::new();
    let mut check = |name: &'static str, values: &[String]| -> Result<()> {
        let field = name.rsplit('.').next().unwrap_or(name);
        for value in values {
            if profiles::is_relative(env, field, value)? {
                found.push(name);
                break;
            }
        }
        Ok(())
    };
    let one = std::slice::from_ref::<String>;
    let indexing = &config.indexing;
    check("storage.sqlite_path", one(&config.storage.sqlite_path))?;
    check("indexing.memory_dirs", &indexing.memory_dirs)?;
    check(
        "indexing.project_memory_dirs",
        &indexing.project_memory_dirs,
    )?;
    check(
        "indexing.read_only_memory_dirs",
        &indexing.read_only_memory_dirs,
    )?;
    check(
        "indexing.retain_missing_dirs",
        &indexing.retain_missing_dirs,
    )?;
    check(
        "indexing.index_masking_manifest_path",
        one(&indexing.index_masking_manifest_path),
    )?;
    check(
        "indexing.chunk_tokenizer_path",
        one(&indexing.chunk_tokenizer_path),
    )?;
    check(
        "embedding.onnx_artifact_path",
        one(&config.embedding.onnx_artifact_path),
    )?;
    check(
        "context_gateway.known_projects_path",
        one(&config.context_gateway.known_projects_path),
    )?;
    check(
        "session_trace.jsonl_path",
        one(&config.session_trace.jsonl_path),
    )?;
    Ok(found)
}

/// `check_relative_config_paths`, for a process that refuses relative paths.
pub fn check_relative_config_paths(env: &Env, config: &Sections) -> Result<()> {
    let refuse = |message| Err(CoreError::raised(Class::Value, message));
    match relative_config_paths(env, config) {
        Ok(found) if found.is_empty() => Ok(()),
        Ok(found) => refuse(format!(
            "a shared daemon cannot use a relative configured path, because it has no working \
             directory of its own: {}. Use an absolute path or ~.",
            found.join(", ")
        )),
        Err(CoreError::Raised { message, .. }) => {
            refuse(format!("a configured path cannot be checked: {message}"))
        }
        Err(other) => Err(other),
    }
}

/// `section.model_dump()` of the fields `keep` selects. Rules come out as dicts.
pub(crate) fn dump(section: &Section, keep: impl Fn(usize, &Val) -> bool) -> Vec<(String, Val)> {
    let plain = |value: &Val| match value {
        Val::List(items) => Val::List(
            items
                .iter()
                .map(|item| match item {
                    Val::Rule(rule) => rule_dict(rule),
                    other => other.clone(),
                })
                .collect(),
        ),
        other => other.clone(),
    };
    let fields = section.spec.fields.iter().zip(&section.values).enumerate();
    fields
        .filter(|(at, (_, value))| keep(*at, value))
        .map(|(_, (field, value))| (field.name.to_owned(), plain(value)))
        .collect()
}

#[derive(Clone)]
enum FileError {
    /// `strerror`, and `str(exc)`.
    Os(String, String),
    Json(String),
}

/// One read of a config file, shared by profile resolution and the load.
#[derive(Clone)]
struct Snapshot {
    path: String,
    data: Result<Val, FileError>,
}

impl Snapshot {
    /// `path.read_text(encoding="utf-8")` through `json.loads`.
    fn read(path: &Path) -> Result<Self> {
        let shown = path
            .to_str()
            .ok_or_else(|| CoreError::unsupported("a config file whose path is not Unicode"))?
            .to_owned();
        let bytes = match std::fs::read(path) {
            Ok(bytes) => bytes,
            Err(error) => {
                let failed = FileError::Os(io_strerror(&error), open_error_text(&error, path));
                return Ok(Snapshot {
                    path: shown,
                    data: Err(failed),
                });
            }
        };
        // The one failure here that Python does not catch.
        let text = py::decode_utf8(&bytes).map_err(|msg| CoreError::raised(Class::Value, msg))?;
        let data = match pyjson::loads(&text.replace("\r\n", "\n").replace('\r', "\n")) {
            Ok(value) => Ok(value),
            Err(JsonError::Decode(message)) => Err(FileError::Json(message)),
            Err(JsonError::Unsupported(what)) => {
                return Err(CoreError::unsupported(format!("{what} in {shown}")));
            }
        };
        Ok(Snapshot { path: shown, data })
    }

    /// `_read_config_file(path, optional=True)`.
    fn read_optional(path: &Path) -> Result<Option<Self>> {
        if stat_if_present(path)?.is_none() {
            return Ok(None);
        }
        Snapshot::read(path).map(Some)
    }

    fn unusable_reason(&self) -> Option<String> {
        match &self.data {
            Err(FileError::Os(reason, _)) => Some(format!("could not be read: {reason}")),
            Err(FileError::Json(message)) => Some(format!("not valid JSON: {message}")),
            Ok(Val::Dict(_)) => None,
            Ok(_) => Some(NOT_AN_OBJECT.into()),
        }
    }

    fn error_text(&self) -> Option<&str> {
        match &self.data {
            Err(FileError::Os(_, text) | FileError::Json(text)) => Some(text),
            Ok(_) => None,
        }
    }

    fn embedding_only(&self) -> Self {
        let section = match &self.data {
            Ok(Val::Dict(sections)) => get(sections, "embedding"),
            _ => None,
        };
        let sections = section.map(|value| ("embedding".to_owned(), value.clone()));
        Snapshot {
            path: self.path.clone(),
            data: Ok(Val::Dict(sections.into_iter().collect())),
        }
    }

    /// The sections, `embedding` first: validating the others reads the profile it selects.
    fn sections(&self) -> impl Iterator<Item = &(String, Val)> {
        let sections = match &self.data {
            Ok(Val::Dict(sections)) => sections.as_slice(),
            _ => &[],
        };
        let is_embedding = |(name, _): &&(String, Val)| name == "embedding";
        let rest = sections
            .iter()
            .filter(move |section| !is_embedding(section));
        sections.iter().filter(is_embedding).chain(rest)
    }
}

/// `_read_config_fragments`.
fn read_fragments(env: &Env) -> Result<Vec<Snapshot>> {
    let directory = expanduser_in(env, Path::new("~/.memtomem/config.d"))?;
    if !stat_if_present(&directory)?.is_some_and(|found| found.is_dir()) {
        return Ok(Vec::new());
    }
    let failed = |error: std::io::Error| CoreError::os(&error, &directory);
    let mut paths = Vec::new();
    for entry in std::fs::read_dir(&directory).map_err(failed)? {
        let path = entry.map_err(failed)?.path();
        if stat_if_present(&path)?.is_some_and(|found| found.is_file()) && has_json_suffix(&path) {
            paths.push(path);
        }
    }
    paths.sort();
    paths.iter().map(|path| Snapshot::read(path)).collect()
}

/// `path.suffix == ".json"`.
fn has_json_suffix(path: &Path) -> bool {
    let name = path
        .file_name()
        .map(|name| name.as_encoded_bytes())
        .unwrap_or_default();
    name.len() > 5 && name.ends_with(b".json")
}

/// What applying a layer reports, and where.
#[derive(Clone, Copy)]
struct Reporting {
    layer: Layer,
    /// `false` while the embedding identity is resolved ahead of the load.
    on: bool,
}

impl<'a> Loader<'a> {
    fn new(env: &'a Env) -> Self {
        Loader {
            env,
            vars: env::Vars::default(),
            warnings: Vec::new(),
            deprecations: Vec::new(),
            warned_extensions: HashSet::new(),
            candidate: None,
        }
    }
}

impl Loader<'_> {
    fn warn(&mut self, message: String) {
        self.warnings.push(message);
    }

    fn report(&mut self, to: Reporting, message: String) {
        if to.on {
            self.warnings.push(py::scrub_text(&message).into_owned());
        }
    }

    fn diagnose(raw: &mut Raw, to: Reporting, section: Option<&str>, path: &str, error: &str) {
        if to.on {
            raw.diagnostics.push(LoadDiagnostic {
                section: section.map(str::to_owned),
                path: path.to_owned(),
                error: error.to_owned(),
                layer: to.layer,
            });
        }
    }

    /// `_build_config`.
    fn build(&mut self, migrate: bool, validate_profile: bool) -> Result<Raw> {
        let override_path = override_path(self.env)?;
        let override_file = match self.candidate.take() {
            Some(data) => Some(Snapshot {
                path: override_path.to_string_lossy().into_owned(),
                data: Ok(data),
            }),
            None => Snapshot::read_optional(&override_path)?,
        };
        let read = || read_fragments(self.env);
        let mut raw = self.replay(override_file.as_ref(), read)?;
        let usable = override_file.is_some_and(|file| matches!(file.data, Ok(Val::Dict(_))));
        if usable && migrate {
            self.migrate_auto_discover_once(&mut raw, &override_path)?;
        }
        self.apply_e5_defaults(&mut raw, validate_profile)?;
        Ok(raw)
    }

    /// Every layer of a load, without the values a model profile generates at the end.
    fn replay(
        &mut self,
        override_file: Option<&Snapshot>,
        fragments: impl FnOnce() -> Result<Vec<Snapshot>>,
    ) -> Result<Raw> {
        self.vars = env::Vars::read(self.env)?;
        let mut raw = self.read_environment()?;
        let fragments = fragments()?;
        let identity = self.embedding_identity(&raw, &fragments, override_file)?;
        self.apply_layers(&mut raw, override_file, &fragments, &identity)?;
        Ok(raw)
    }

    fn apply_layers(
        &mut self,
        raw: &mut Raw,
        override_file: Option<&Snapshot>,
        fragments: &[Snapshot],
        identity: &Section,
    ) -> Result<()> {
        for fragment in fragments {
            let to = Reporting {
                layer: Layer::ConfigD,
                on: true,
            };
            self.apply_fragment(raw, fragment, Some(identity), to)?;
        }
        if let Some(file) = override_file {
            let to = Reporting {
                layer: Layer::ConfigJson,
                on: true,
            };
            self.apply_override(raw, file, Some(identity), to)?;
        }
        Ok(())
    }

    /// `_resolve_embedding_context`: the embedding section all layers together select.
    fn embedding_identity(
        &mut self,
        seed: &Raw,
        fragments: &[Snapshot],
        override_file: Option<&Snapshot>,
    ) -> Result<Section> {
        let mut projection = seed.clone();
        for fragment in fragments {
            let to = Reporting {
                layer: Layer::ConfigD,
                on: false,
            };
            self.apply_fragment(&mut projection, &fragment.embedding_only(), None, to)?;
        }
        if let Some(file) = override_file {
            let to = Reporting {
                layer: Layer::ConfigJson,
                on: false,
            };
            self.apply_override(&mut projection, &file.embedding_only(), None, to)?;
        }
        Ok(projection.get("embedding").clone())
    }

    /// `_validate_loaded_section`.
    fn validate_loaded(
        &mut self,
        embedding: &Section,
        section: &Section,
        payload: &[(String, Val)],
        assembled: &[(String, Val)],
        identity: Option<&Section>,
    ) -> Result<Section, Invalid> {
        if section.spec.name != "indexing" {
            return self.validate(section.spec, payload);
        }
        let first = self.validate_with_defaults(embedding, section, payload, assembled);
        if !matches!(first, Err(Invalid::Errors(_))) {
            return first;
        }
        let generic = self.validate(section.spec, payload);
        if let (Err(Invalid::Errors(_)), Some(identity)) = (&generic, identity) {
            let last = self.validate_with_defaults(identity, section, payload, assembled);
            if !matches!(last, Err(Invalid::Errors(_))) {
                return last;
            }
        }
        generic
    }

    /// Validates explicit indexing values on top of the ones the model profile generates, and
    /// then puts the generated ones back to what they were.
    fn validate_with_defaults(
        &mut self,
        embedding: &Section,
        section: &Section,
        payload: &[(String, Val)],
        assembled: &[(String, Val)],
    ) -> Result<Section, Invalid> {
        let mut generated = profiles::e5_indexing_defaults(self.env, embedding)?;
        generated.retain(|(field, _)| get(payload, field).is_none());
        let mut input: Vec<_> = generated
            .iter()
            .map(|(field, value)| ((*field).to_owned(), value.clone()))
            .collect();
        input.extend_from_slice(payload);
        let mut validated = self.validate(section.spec, &input)?;
        for (field, _) in generated {
            if let Some(value) = get(assembled, field) {
                validated.put(field, value.clone());
            }
            validated.mark(field, false);
        }
        Ok(validated)
    }

    /// The payload one layer's values for a section are validated as, and the whole dump.
    fn payload(section: &Section, touched: &HashSet<&str>) -> [Vec<(String, Val)>; 2] {
        let assembled = dump(section, |_, _| true);
        let by_set = matches!(section.spec.name, "embedding" | "indexing");
        let mut payload = dump(section, |at, value| {
            if by_set {
                section.set[at]
            } else {
                !value.py_eq(&(section.spec.fields[at].default)())
            }
        });
        for (field, value) in &assembled {
            if touched.contains(field.as_str()) {
                set(&mut payload, field, value.clone());
            }
        }
        [payload, assembled]
    }

    /// `_rejects_a_protection_request`: dropping these values would leave roots the user asked
    /// to protect without protection.
    fn drops_protection(section: &str, payload: &[(String, Val)], touched: &HashSet<&str>) -> bool {
        const FIELD: &str = "read_only_memory_dirs";
        section == "indexing"
            && touched.contains(FIELD)
            && !matches!(get(payload, FIELD), Some(Val::List(items)) if items.is_empty())
    }

    /// `_apply_override_snapshot` for one file.
    fn apply_override(
        &mut self,
        raw: &mut Raw,
        file: &Snapshot,
        identity: Option<&Section>,
        to: Reporting,
    ) -> Result<()> {
        let path = &file.path;
        if let Some(reason) = file.unusable_reason() {
            Self::diagnose(raw, to, None, path, &reason);
        }
        if let Some(error) = file.error_text() {
            self.report(
                to,
                format!("Failed to read config overrides from {path}: {error}"),
            );
            return Ok(());
        }
        if !matches!(file.data, Ok(Val::Dict(_))) {
            self.report(
                to,
                format!("Config overrides in {path} are not a JSON object (ignored)"),
            );
            return Ok(());
        }
        for (name, updates) in file.sections() {
            let Some((at, updates)) = self.section_updates(raw, name, updates, path, to) else {
                continue;
            };
            let before = raw.sections[at].clone();
            let mut section = before.clone();
            let mut applied: HashSet<&str> = HashSet::new();
            for (field, value) in updates {
                let Some(position) = section.spec.position(field) else {
                    continue;
                };
                if self.vars.own(name, field) {
                    continue;
                }
                match self.coerce_override(name, field, value) {
                    Ok(value) => {
                        section.values[position] = value;
                        section.set[position] = true;
                        applied.insert(field);
                    }
                    Err(CoreError::Raised {
                        class: Class::Value,
                        message,
                    }) => self.report(
                        to,
                        format!(
                            "Invalid config value for {name}.{field} in {path}: {message} (using \
                             default)"
                        ),
                    ),
                    Err(other) => return Err(other),
                }
            }
            if applied.is_empty() {
                continue;
            }
            let [payload, assembled] = Self::payload(&section, &applied);
            let embedding = raw.get("embedding").clone();
            self.deprecations.clear();
            match self.validate_loaded(&embedding, &section, &payload, &assembled, identity) {
                Ok(validated) => {
                    raw.sections[at] = validated;
                    for message in std::mem::take(&mut self.deprecations) {
                        self.report(
                            to,
                            format!(
                                "Config DeprecationWarning [{name}] in {path}: {message} (the \
                                 typed in-memory config applies this migration, but config.json is \
                                 not auto-rewritten — update the replacement field named above)"
                            ),
                        );
                    }
                }
                Err(Invalid::Errors(errors)) => {
                    raw.sections[at] = before;
                    let message = error_message(&errors);
                    Self::diagnose(raw, to, Some(name), path, &message);
                    if Self::drops_protection(name, &payload, &applied) {
                        return Err(invalid_section(name, path, &message));
                    }
                    self.report(
                        to,
                        format!(
                            "Invalid config section [{name}] in {path}: {message} (that file's \
                             values for the section are ignored)"
                        ),
                    );
                }
                Err(Invalid::Core(error)) => return Err(error),
            }
        }
        Ok(())
    }

    /// The known section `updates` is for, reporting anything else.
    fn section_updates<'v>(
        &mut self,
        raw: &mut Raw,
        name: &str,
        updates: &'v Val,
        path: &str,
        to: Reporting,
    ) -> Option<(usize, &'v [(String, Val)])> {
        match (Raw::position(name), updates.as_dict()) {
            (Some(at), Some(updates)) => return Some((at, updates)),
            (None, Some(_)) => {
                self.report(
                    to,
                    format!("Unknown config section '{name}' in {path} (ignored)"),
                );
            }
            (Some(_), None) => {
                Self::diagnose(raw, to, Some(name), path, NOT_AN_OBJECT);
                self.report(
                    to,
                    format!("Config section '{name}' in {path} is not a JSON object (ignored)"),
                );
            }
            (None, None) => {}
        }
        None
    }

    /// `_apply_config_fragments` for one fragment.
    fn apply_fragment(
        &mut self,
        raw: &mut Raw,
        file: &Snapshot,
        identity: Option<&Section>,
        to: Reporting,
    ) -> Result<()> {
        let path = &file.path;
        if let Some(reason) = file.unusable_reason() {
            Self::diagnose(raw, to, None, path, &reason);
        }
        if let Some(error) = file.error_text() {
            self.report(
                to,
                format!("Failed to read config fragment {path}: {error}"),
            );
            return Ok(());
        }
        if !matches!(file.data, Ok(Val::Dict(_))) {
            self.report(
                to,
                format!("Config fragment {path} is not a JSON object (ignored)"),
            );
            return Ok(());
        }
        for (name, updates) in file.sections() {
            let Some((at, updates)) = self.section_updates(raw, name, updates, path, to) else {
                continue;
            };
            let before = raw.sections[at].clone();
            let mut section = before.clone();
            let mut touched: HashSet<&str> = HashSet::new();
            for (field, value) in updates {
                let Some(position) = section.spec.position(field) else {
                    self.report(
                        to,
                        format!("Unknown config field '{name}.{field}' in {path} (ignored)"),
                    );
                    continue;
                };
                if self.vars.own(name, field) {
                    continue;
                }
                let value = if section.spec.fields[position].merge == Merge::Append {
                    let Val::List(items) = value else {
                        let found = value.type_name();
                        if field == "read_only_memory_dirs" {
                            return Err(invalid_section(
                                name,
                                path,
                                &format!("{field} must be a list of directories, got {found}"),
                            ));
                        }
                        self.report(
                            to,
                            format!(
                                "Expected list for {name}.{field} in {path} (got {found}); skipping"
                            ),
                        );
                        continue;
                    };
                    self.append(&section, position, items, path, to)?
                } else {
                    if (name.as_str(), field.as_str()) == ("search", "rrf_weights")
                        && let Err(message) = validate::check_rrf_weights(value)
                    {
                        self.report(
                            to,
                            format!(
                                "Skipping invalid fragment value {name}.{field} from {path}: \
                                 {message}"
                            ),
                        );
                        continue;
                    }
                    value.clone()
                };
                section.values[position] = value;
                section.set[position] = true;
                touched.insert(field);
            }
            if touched.is_empty() {
                continue;
            }
            let [payload, assembled] = Self::payload(&section, &touched);
            let embedding = raw.get("embedding").clone();
            match self.validate_loaded(&embedding, &section, &payload, &assembled, identity) {
                Ok(validated) => raw.sections[at] = validated,
                Err(Invalid::Errors(errors)) => {
                    raw.sections[at] = before;
                    let message = error_message(&errors);
                    Self::diagnose(raw, to, Some(name), path, &message);
                    if Self::drops_protection(name, &payload, &touched) {
                        return Err(invalid_section(name, path, &message));
                    }
                    let text = error_text(section.spec.class, &errors);
                    self.report(
                        to,
                        format!("Invalid config section [{name}] in {path}: {text}"),
                    );
                }
                Err(Invalid::Core(error)) => return Err(error),
            }
        }
        Ok(())
    }

    /// The `APPEND` merge: `items` after the field's values, without duplicates.
    fn append(
        &mut self,
        section: &Section,
        position: usize,
        items: &[Val],
        path: &str,
        to: Reporting,
    ) -> Result<Val> {
        let spec = &section.spec.fields[position];
        let mut merged = match &section.values[position] {
            Val::List(current) => current.clone(),
            _ => Vec::new(),
        };
        let mut seen: Vec<Val> = merged.iter().map(dedup_key).collect();
        for item in items {
            let item = match item {
                Val::Dict(fields) if spec.ty == Ty::RuleList => match self.rule(fields) {
                    Ok(rule) => Val::Rule(rule),
                    Err(Invalid::Errors(errors)) => {
                        let text = error_text("NamespacePolicyRule", &errors);
                        let field = format!("{}.{}", section.spec.name, spec.name);
                        self.report(
                            to,
                            format!("Skipping invalid {field} entry in {path}: {text}"),
                        );
                        continue;
                    }
                    // Python's `except Exception` here also takes an unknown `~user`.
                    Err(Invalid::Core(CoreError::Raised { message, .. })) => {
                        let field = format!("{}.{}", section.spec.name, spec.name);
                        self.report(
                            to,
                            format!("Skipping invalid {field} entry in {path}: {message}"),
                        );
                        continue;
                    }
                    Err(Invalid::Core(error)) => return Err(error),
                },
                other => other.clone(),
            };
            let key = dedup_key(&item);
            if !seen.iter().any(|other| other.py_eq(&key)) {
                seen.push(key);
                merged.push(item);
            }
        }
        Ok(Val::List(merged))
    }
}

/// `_dedup_key`.
fn dedup_key(item: &Val) -> Val {
    match item {
        Val::Path(path) => Val::Str(path.clone()),
        Val::Rule(rule) => dedup_key(&rule_dict(rule)),
        other => other.clone(),
    }
}

fn invalid_section(name: &str, path: &str, message: &str) -> CoreError {
    CoreError::raised(
        Class::Config,
        format!("Invalid config section [{name}] in {path}: {message}"),
    )
}

/// `Path.is_dir()`, which raises where the directory cannot be examined.
fn is_dir(path: &Path) -> Result<bool> {
    match std::fs::metadata(path) {
        Ok(found) => Ok(found.is_dir()),
        Err(error) if means_absent(&error) => Ok(false),
        Err(error) => Err(CoreError::os(&error, path)),
    }
}

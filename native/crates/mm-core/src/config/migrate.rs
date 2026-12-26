//! The one write a load makes: `_migrate_auto_discover_once`, which replaces the legacy
//! `indexing.auto_discover` flag with the provider directories it used to add.

use std::io::Write;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use super::Layer;
use super::{Loader, NOT_AN_OBJECT, Raw, SPECS, Snapshot, is_dir};
use crate::error::{Class, CoreError, Result, os_error_text};
use crate::paths::{expanduser_in, py_path, resolve, stat_if_present};
use crate::pyjson::{self, Val, get, set};

const LOCK_BUDGET: Duration = Duration::from_secs(5);

fn text(path: &Path) -> Result<String> {
    let text = path
        .to_str()
        .ok_or_else(|| CoreError::unsupported("a path that is not Unicode"))?;
    Ok(text.to_owned())
}

/// `sorted(directory.iterdir())`.
fn children(directory: &Path) -> Result<Vec<PathBuf>> {
    let failed = |error: std::io::Error| CoreError::os(&error, directory);
    let mut found = std::fs::read_dir(directory)
        .map_err(failed)?
        .map(|entry| entry.map(|entry| entry.path()).map_err(failed))
        .collect::<Result<Vec<_>>>()?;
    found.sort();
    Ok(found)
}

impl Loader<'_> {
    /// `_canonical_provider_dirs`.
    fn provider_dirs(&self) -> Result<Vec<PathBuf>> {
        let expand = |path: &str| expanduser_in(self.env, Path::new(path));
        let mut found = Vec::new();
        let projects = expand("~/.claude/projects")?;
        if is_dir(&projects)? {
            for project in children(&projects)? {
                if !is_dir(&project)? {
                    continue;
                }
                let memory = project.join("memory");
                // A glob that cannot list the directory matches nothing.
                let has_markdown = || {
                    std::fs::read_dir(&memory).is_ok_and(|entries| {
                        entries
                            .flatten()
                            .any(|e| e.file_name().as_encoded_bytes().ends_with(b".md"))
                    })
                };
                if is_dir(&memory)? && has_markdown() {
                    found.push(memory);
                }
            }
        }
        for path in ["~/.claude/plans", "~/.codex/memories"] {
            let path = expand(path)?;
            if is_dir(&path)? {
                found.push(path);
            }
        }
        Ok(found)
    }

    pub(super) fn migrate_auto_discover_once(&mut self, raw: &mut Raw, file: &Path) -> Result<()> {
        if !raw.get("indexing").bool("auto_discover") {
            return Ok(());
        }
        let rejected = raw.diagnostics.iter().any(|entry| {
            entry.layer == Layer::ConfigJson
                && entry.section.as_deref() == Some("indexing")
                && entry.error != NOT_AN_OBJECT
        });
        if rejected || self.vars.own("indexing", "memory_dirs") || stat_if_present(file)?.is_none()
        {
            return Ok(());
        }
        if cfg!(windows) {
            return Err(CoreError::unsupported(
                "saving the auto_discover migration on Windows",
            ));
        }
        let mut dirs = raw.get("indexing").list("memory_dirs").to_vec();
        let known = dirs
            .iter()
            .map(|dir| resolve(&expanduser_in(self.env, Path::new(&dir.py_str()))?))
            .collect::<Result<Vec<_>>>()?;
        for dir in self.provider_dirs()? {
            if !known.contains(&resolve(&dir)?) {
                dirs.push(Val::Path(text(&dir)?));
            }
        }
        let indexing = raw.get_mut("indexing");
        indexing.put("memory_dirs", Val::List(dirs.clone()));
        indexing.put("auto_discover", Val::Bool(false));
        indexing.mark("auto_discover", true);
        self.persist_migration(raw, file, dirs)
    }

    /// `_persist_auto_discover_migration`.
    fn persist_migration(&mut self, raw: &Raw, file: &Path, dirs: Vec<Val>) -> Result<()> {
        let name = file.file_name().unwrap_or_default().to_string_lossy();
        let _lock = match Lock::take(&file.with_file_name(format!(".{name}.lock")))? {
            Some(lock) => lock,
            None => {
                self.warn(format!(
                    "auto_discover migration could not lock {} (another writer holds it); \
                     skipping this run, will retry next config load",
                    file.display()
                ));
                return Ok(());
            }
        };
        let mut data = match self.read_for_save(raw, file, &name)? {
            Ok(data) => data,
            Err(reason) => {
                self.warn(format!(
                    "Skipped saving the auto_discover migration: {reason}"
                ));
                return Ok(());
            }
        };
        let mut indexing = match get(&data, "indexing") {
            Some(Val::Dict(indexing)) => indexing.clone(),
            _ => Vec::new(),
        };
        let dirs = dirs.iter().map(|dir| Val::Str(dir.py_str())).collect();
        set(&mut indexing, "memory_dirs", Val::List(dirs));
        set(&mut indexing, "auto_discover", Val::Bool(false));
        set(&mut data, "indexing", Val::Dict(indexing));
        self.relativize(&mut data)?;
        if let Some(places) = nonfinite_places(&data) {
            self.warn(format!(
                "Skipped saving the auto_discover migration: {name} was left unchanged because it \
                 would hold infinity or NaN, which JSON cannot, in {places}. Set a finite number \
                 there or remove it first"
            ));
            return Ok(());
        }
        if let Err((error, at)) =
            write_atomically(file, &pyjson::dumps(&Val::Dict(data), Some(2), true))
        {
            self.warn(format!(
                "Failed to persist auto_discover migration to {}: {}",
                file.display(),
                os_error_text(&error, &at)
            ));
        }
        Ok(())
    }

    /// `_read_config_for_save`: the file's content, or why it must be left alone.
    #[allow(clippy::type_complexity)]
    fn read_for_save(
        &self,
        raw: &Raw,
        file: &Path,
        name: &str,
    ) -> Result<Result<Vec<(String, Val)>, String>> {
        let snapshot = match Snapshot::read_optional(file) {
            Ok(snapshot) => snapshot,
            Err(CoreError::Raised {
                class: Class::Value,
                message,
            }) => {
                return Ok(Err(cannot_be_used(
                    name,
                    &format!("not valid JSON: {message}"),
                )));
            }
            Err(other) => return Err(other),
        };
        let Some(snapshot) = snapshot else {
            return Ok(Ok(Vec::new()));
        };
        if let Some(reason) = snapshot.unusable_reason() {
            return Ok(Err(cannot_be_used(name, &reason)));
        }
        let data = match snapshot.data {
            Ok(Val::Dict(data)) => data,
            _ => Vec::new(),
        };
        let broken: Vec<_> = data
            .iter()
            .filter(|(name, value)| Raw::position(name).is_some() && value.as_dict().is_none())
            .map(|(name, _)| format!("[{name}]"))
            .collect();
        if !broken.is_empty() {
            let reason = format!("{} {NOT_AN_OBJECT}", broken.join(", "));
            return Ok(Err(cannot_be_used(name, &reason)));
        }
        let loaded_broken = raw.diagnostics.iter().any(|entry| {
            entry.layer == Layer::ConfigJson
                && (entry.section.is_none() || entry.error == NOT_AN_OBJECT)
        });
        if loaded_broken {
            return Ok(Err(format!(
                "{name} was left unchanged because the settings in use were loaded while it could \
                 not be used. Run the command again, or restart the server"
            )));
        }
        Ok(Ok(data))
    }

    /// `_relativize_config_paths_in_place`.
    fn relativize(&self, data: &mut [(String, Val)]) -> Result<()> {
        let home = expanduser_in(self.env, Path::new("~")).ok();
        let home = home
            .map(|home| text(&home))
            .transpose()?
            .map(|home| py_path(&home));
        let portable = |value: &mut Val| {
            if let Val::Str(path) = value {
                *path = portable_path(path, home.as_deref());
            }
        };
        for (section, field) in [
            ("storage", "sqlite_path"),
            ("session_trace", "jsonl_path"),
            ("indexing", "memory_dirs"),
            ("indexing", "project_memory_dirs"),
        ] {
            let Some((_, Val::Dict(fields))) = data.iter_mut().find(|(name, _)| name == section)
            else {
                continue;
            };
            match fields.iter_mut().find(|(name, _)| name == field) {
                Some((_, Val::List(items))) if section == "indexing" => {
                    items.iter_mut().for_each(portable);
                }
                Some((_, value)) if section != "indexing" => portable(value),
                _ => {}
            }
        }
        Ok(())
    }
}

fn cannot_be_used(name: &str, reason: &str) -> String {
    format!(
        "{name} was left unchanged because it cannot be used: {reason}. Fix the file or move it \
         away first"
    )
}

/// `_portable_path_str` on POSIX.
fn portable_path(path: &str, home: Option<&str>) -> String {
    let Some(home) = home.filter(|_| path.starts_with('/')) else {
        return path.to_owned();
    };
    let normal = py_path(path);
    if normal == home {
        return "~".into();
    }
    let home = home.strip_suffix('/').unwrap_or(home);
    match normal
        .strip_prefix(home)
        .and_then(|rest| rest.strip_prefix('/'))
    {
        Some(rest) => format!("~/{rest}"),
        None => path.to_owned(),
    }
}

/// `refuse_nonfinite_numbers`: where the data holds a number JSON does not have.
fn nonfinite_places(data: &[(String, Val)]) -> Option<String> {
    fn holds(value: &Val) -> bool {
        match value {
            Val::Float(f) => !f.is_finite(),
            Val::List(items) => items.iter().any(holds),
            Val::Dict(items) => items.iter().any(|(_, value)| holds(value)),
            _ => false,
        }
    }
    let mut places: Vec<String> = Vec::new();
    let mut add = |place: String| {
        if !places.contains(&place) {
            places.push(place);
        }
    };
    for (name, value) in data.iter().filter(|(_, value)| holds(value)) {
        let Some(at) = Raw::position(name) else {
            add("unknown sections".into());
            continue;
        };
        for (field, _) in value
            .as_dict()
            .unwrap_or(&[])
            .iter()
            .filter(|(_, value)| holds(value))
        {
            add(match SPECS[at].position(field) {
                Some(_) => format!("{name}.{field}"),
                None => format!("unknown keys in {name}"),
            });
        }
    }
    let more = if places.len() > 3 { " and more" } else { "" };
    places.truncate(3);
    (!places.is_empty()).then(|| format!("{}{more}", places.join(", ")))
}

/// `_atomic_write_json`: a private temporary file beside `path`, renamed over it.
fn write_atomically(path: &Path, content: &str) -> Result<(), (std::io::Error, PathBuf)> {
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    let mut attempt = 0;
    let (mut file, temporary) = loop {
        let seed = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map_or(0, |now| now.subsec_nanos());
        let temporary = path.with_file_name(format!(
            ".config.{:x}{seed:x}{attempt:x}.tmp",
            std::process::id()
        ));
        match options.open(&temporary) {
            Ok(file) => break (file, temporary),
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists && attempt < 100 => {
                attempt += 1;
            }
            Err(error) => return Err((error, temporary)),
        }
    };
    let written = file.write_all(content.as_bytes()).and_then(|()| {
        drop(file);
        std::fs::rename(&temporary, path)
    });
    written.map_err(|error| {
        let _ = std::fs::remove_file(&temporary);
        (error, temporary)
    })
}

/// `_config_write_lock`: the sidecar lock every writer of the file takes. Dropping it unlocks.
struct Lock(#[allow(dead_code)] std::fs::File);

impl Lock {
    /// `None` when another process kept it for the whole budget.
    fn take(path: &Path) -> Result<Option<Self>> {
        let mut options = std::fs::OpenOptions::new();
        options.read(true).write(true).create(true).truncate(false);
        #[cfg(unix)]
        std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
        let file = options
            .open(path)
            .map_err(|error| CoreError::os(&error, path))?;
        let deadline = Instant::now() + LOCK_BUDGET;
        let mut delay = Duration::from_millis(50);
        loop {
            match file.try_lock() {
                Ok(()) => return Ok(Some(Lock(file))),
                Err(std::fs::TryLockError::Error(error)) => {
                    return Err(CoreError::os(&error, path));
                }
                Err(std::fs::TryLockError::WouldBlock) => {
                    let left = deadline.saturating_duration_since(Instant::now());
                    if left.is_zero() {
                        return Ok(None);
                    }
                    std::thread::sleep(delay.min(left));
                    delay = (delay * 2).min(Duration::from_millis(500));
                }
            }
        }
    }
}

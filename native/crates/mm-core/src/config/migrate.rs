//! The one write a load makes: `_migrate_auto_discover_once`, which replaces the legacy
//! `indexing.auto_discover` flag with the provider directories it used to add.

use std::io::Write;
use std::path::{Path, PathBuf};
use std::time::{Duration, Instant};

use super::Layer;
use super::{Loader, NOT_AN_OBJECT, Raw, SPECS, Snapshot, is_dir};
use crate::error::{Class, CoreError, Result, os_error_text};
use crate::paths::{Env, expanduser_in, py_path, resolve, stat_if_present};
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

/// `_canonical_provider_dirs`: the memory folders of the coding agents, those that exist.
pub fn provider_dirs(env: &Env) -> Result<Vec<PathBuf>> {
    let expand = |path: &str| expanduser_in(env, Path::new(path));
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

impl Loader<'_> {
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
        let mut dirs = raw.get("indexing").list("memory_dirs").to_vec();
        let known = dirs
            .iter()
            .map(|dir| resolve(&expanduser_in(self.env, Path::new(&dir.py_str()))?))
            .collect::<Result<Vec<_>>>()?;
        for dir in provider_dirs(self.env)? {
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
        let _lock = match Lock::take(file, LOCK_BUDGET)? {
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
    pub(super) fn read_for_save(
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
    pub(super) fn relativize(&self, data: &mut [(String, Val)]) -> Result<()> {
        let home = home(self.env)?;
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

fn home(env: &Env) -> Result<Option<String>> {
    let home = expanduser_in(env, Path::new("~")).ok();
    Ok(home
        .map(|home| text(&home))
        .transpose()?
        .map(|home| py_path(&home)))
}

/// A path as the settings spell it: from `~` when it is in the home directory.
pub fn portable(env: &Env, path: &Path) -> Result<String> {
    Ok(portable_path(&text(path)?, home(env)?.as_deref()))
}

/// Replaces the settings file with `data`. The caller holds [`Lock`].
pub fn write_json(path: &Path, data: &Val) -> Result<()> {
    write_atomically(path, &pyjson::dumps(data, Some(2), true))
        .map_err(|(error, at)| CoreError::os(&error, &at))
}

/// The lock of the settings file at `path`.
pub fn lock(path: &Path) -> Result<Option<Lock>> {
    Lock::take(path, LOCK_BUDGET)
}

/// `_portable_path_str`: under the home directory a path is saved as `~/...`.
fn portable_path(path: &str, home: Option<&str>) -> String {
    let under = |home| {
        if path.starts_with('~') {
            None
        } else if cfg!(windows) {
            under_windows_home(&py_path(path), home)
        } else {
            under_home(path, home)
        }
    };
    home.and_then(under).unwrap_or_else(|| path.to_owned())
}

fn under_home(path: &str, home: &str) -> Option<String> {
    let normal = py_path(path.starts_with('/').then_some(path)?);
    if normal == home {
        return Some("~".into());
    }
    let rest = normal.strip_prefix(home.strip_suffix('/').unwrap_or(home))?;
    rest.strip_prefix('/').map(|rest| format!("~/{rest}"))
}

/// The drive or share is compared without case and the names with it: a directory can have a
/// sibling whose name differs in case only.
fn under_windows_home(normal: &str, home: &str) -> Option<String> {
    fn split(path: &str) -> Option<(&str, &str)> {
        let drive = match path.strip_prefix(r"\\") {
            None => path.find(':')? + 1,
            Some(share) => {
                let server = share.find('\\')? + 1;
                let name = &share[server..];
                2 + server + name.find('\\').unwrap_or(name.len())
            }
        };
        let (drive, rest) = path.split_at(drive);
        Some((drive, rest.strip_prefix('\\')?))
    }
    let (drive, rest) = split(normal)?;
    let (home_drive, home) = split(home)?;
    if crate::py::casefold(drive) != crate::py::casefold(home_drive) {
        return None;
    }
    if rest == home {
        return Some("~".into());
    }
    let rest = if home.is_empty() {
        rest
    } else {
        rest.strip_prefix(home)?.strip_prefix('\\')?
    };
    Some(format!("~/{}", rest.replace('\\', "/")))
}

/// `refuse_nonfinite_numbers`: where the data holds a number JSON does not have.
pub(super) fn nonfinite_places(data: &[(String, Val)]) -> Option<String> {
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
pub(super) fn write_atomically(
    path: &Path,
    content: &str,
) -> Result<(), (std::io::Error, PathBuf)> {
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
pub struct Lock(#[allow(dead_code)] std::fs::File);

impl Lock {
    /// The lock of `config`. `None` when another process kept it for the whole budget.
    pub fn take(config: &Path, budget: Duration) -> Result<Option<Self>> {
        let name = config.file_name().unwrap_or_default().to_string_lossy();
        let path = &config.with_file_name(format!(".{name}.lock"));
        if let Some(parent) = path.parent() {
            std::fs::create_dir_all(parent).map_err(|error| CoreError::os(&error, parent))?;
        }
        let mut options = std::fs::OpenOptions::new();
        options.read(true).write(true).create(true).truncate(false);
        #[cfg(unix)]
        std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
        let file = options
            .open(path)
            .map_err(|error| CoreError::os(&error, path))?;
        let deadline = Instant::now() + budget;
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

#[cfg(test)]
mod tests {
    use super::{under_home, under_windows_home};

    #[test]
    fn paths_under_home_are_saved_relative_to_it() {
        let windows = [
            (r"C:\Users\Me\notes\a", Some("~/notes/a")),
            (r"c:\Users\Me\notes", Some("~/notes")),
            (r"C:\Users\Me", Some("~")),
            (r"C:\users\me\notes", None),
            (r"C:\Users\Mental", None),
            (r"D:\Users\Me\notes", None),
            (r"C:notes", None),
            (r"\\host\share\notes", None),
        ];
        for (path, want) in windows {
            let found = under_windows_home(path, r"C:\Users\Me");
            assert_eq!(found.as_deref(), want, "{path}");
        }
        let share = under_windows_home(r"\\HOST\share\me\a", r"\\host\share\me");
        assert_eq!(share.as_deref(), Some("~/a"));
        if cfg!(unix) {
            assert_eq!(under_home("/h/me//a", "/h/me").as_deref(), Some("~/a"));
            assert_eq!(under_home("/h/men", "/h/me"), None);
            assert_eq!(under_home("a", "/h/me"), None);
        }
    }
}

//! One entry in an agent's JSON file, with everything else in it kept.

use std::io::{self, Write};
use std::path::{Path, PathBuf};

use mm_core::py::scrub_text;
use mm_core::pyjson::{self, JsonError, Val, get, set};

use super::state::Dict;

/// A private temporary file beside `path`, renamed over it once `ready` has agreed.
pub fn replace(
    path: &Path,
    bytes: &[u8],
    mode: u32,
    ready: impl FnOnce() -> io::Result<()>,
) -> io::Result<()> {
    let (mut file, temporary) = beside(path, "tmp")?;
    let written = (|| {
        file.write_all(bytes)?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            file.set_permissions(std::fs::Permissions::from_mode(mode))?;
        }
        #[cfg(windows)]
        let _ = mode;
        drop(file);
        ready()?;
        std::fs::rename(&temporary, path)
    })();
    if written.is_err() {
        let _ = std::fs::remove_file(&temporary);
    }
    written
}

/// A new private file `<name of path>.<suffix>[-n]`.
fn beside(path: &Path, suffix: &str) -> io::Result<(std::fs::File, PathBuf)> {
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    let name = path.file_name().unwrap_or_default().to_string_lossy();
    for n in 0..100 {
        let end = if n == 0 {
            String::new()
        } else {
            format!("-{n}")
        };
        let candidate = path.with_file_name(format!("{name}.{suffix}{end}"));
        match options.open(&candidate) {
            Ok(file) => return Ok((file, candidate)),
            Err(error) if error.kind() == io::ErrorKind::AlreadyExists => {}
            Err(error) => return Err(error),
        }
    }
    Err(io::Error::other(format!(
        "no free name beside {}",
        path.display()
    )))
}

/// The object in `path` and its bytes; an absent or empty file is `{}`. `Err` completes "it".
pub fn read(path: &Path) -> Result<(Dict, Option<Vec<u8>>), String> {
    let raw = match std::fs::read(path) {
        Ok(raw) => raw,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok((Dict::new(), None)),
        Err(error) => return Err(format!("it cannot be read ({error})")),
    };
    if raw.iter().all(u8::is_ascii_whitespace) {
        return Ok((Dict::new(), Some(raw)));
    }
    let text = std::str::from_utf8(&raw).map_err(|_| "it is not valid JSON")?;
    Ok((object(text)?, Some(raw)))
}

/// The object `text` holds.
pub fn object(text: &str) -> Result<Dict, String> {
    match pyjson::loads(text) {
        Ok(Val::Dict(data)) => Ok(data),
        Ok(_) => Err("it is not a JSON object".into()),
        Err(JsonError::Decode(_)) => Err("it is not valid JSON".into()),
        Err(JsonError::Unsupported(what)) => Err(format!(
            "it holds {what}, which this program cannot write back"
        )),
    }
}

/// Why [`write`] left a file as it was.
pub enum Unwritten {
    Changed,
    Failed(io::Error),
}

/// Writes `data` to `path` unless it no longer holds `read`, the bytes it was made from.
pub fn write(
    path: &Path,
    data: Dict,
    read: Option<&[u8]>,
    meanwhile: &dyn Fn(),
) -> Result<(), Unwritten> {
    #[cfg(unix)]
    let mode = match read {
        Some(_) => {
            use std::os::unix::fs::PermissionsExt;
            let found = std::fs::metadata(path).map_err(Unwritten::Failed)?;
            found.permissions().mode() & 0o777
        }
        None => 0o600,
    };
    #[cfg(windows)]
    let mode = 0;
    let text = pyjson::dumps(&Val::Dict(data), Some(2), false) + "\n";
    let mut changed = false;
    let written = replace(path, text.as_bytes(), mode, || {
        meanwhile();
        let now = match std::fs::read(path) {
            Ok(now) => Some(now),
            Err(error) if error.kind() == io::ErrorKind::NotFound => None,
            Err(error) => return Err(error),
        };
        if now.as_deref() != read {
            changed = true;
            return Err(io::Error::other("changed"));
        }
        Ok(())
    });
    written.map_err(|error| match changed {
        true => Unwritten::Changed,
        false => Unwritten::Failed(error),
    })
}

/// Sets `section.memtomem` in the file at `target` to `entry` and returns the copy made of what
/// was there. `data` and `raw` are what [`read`] gave.
pub fn put(
    target: &Path,
    (mut data, raw): (Dict, Option<Vec<u8>>),
    section: &str,
    entry: &Val,
    meanwhile: &dyn Fn(),
) -> Result<Option<PathBuf>, Unwritten> {
    let mut servers = match get(&data, section) {
        Some(Val::Dict(servers)) => servers.clone(),
        _ => Dict::new(),
    };
    set(&mut servers, "memtomem", entry.clone());
    set(&mut data, section, Val::Dict(servers));
    if let Some(parent) = target.parent() {
        std::fs::create_dir_all(parent).map_err(Unwritten::Failed)?;
    }
    let mut backup = None;
    if let Some(raw) = &raw {
        let (mut file, path) = beside(target, &format!("mm-backup-{}", super::clock::stamp()))
            .map_err(Unwritten::Failed)?;
        if let Err(error) = file.write_all(raw) {
            let _ = std::fs::remove_file(&path);
            return Err(Unwritten::Failed(error));
        }
        backup = Some(path);
    }
    let written = write(target, data, raw.as_deref(), meanwhile);
    if written.is_err()
        && let Some(backup) = &backup
    {
        let _ = std::fs::remove_file(backup);
    }
    written.map(|()| backup)
}

/// Takes back the entry a record describes: whether it is gone, and what to say.
pub fn undo(record: &[(String, Val)], meanwhile: &dyn Fn()) -> (bool, String) {
    let text = |key: &str| get(record, key).and_then(Val::as_str);
    let (Some(path), Some(section), Some(entry)) =
        (text("path"), text("section"), get(record, "entry"))
    else {
        return (false, "its record cannot be read".into());
    };
    let shown = scrub_text(path);
    let left = |why: &str| {
        let text = format!("{shown} was not changed: {why}. Remove its \"memtomem\" entry by hand");
        (false, text)
    };
    let path = match mm_core::paths::resolve(Path::new(path)) {
        Ok(path) => path,
        Err(error) => return left(&error.to_string()),
    };
    let (mut data, raw) = match read(&path) {
        Ok(found) => found,
        Err(why) => return left(&why),
    };
    let servers = data.iter_mut().find(|(name, _)| name == section);
    let found = match servers {
        Some((_, Val::Dict(servers))) => servers
            .iter()
            .position(|(name, _)| name == "memtomem")
            .map(|at| (servers, at)),
        _ => None,
    };
    let Some((servers, at)) = found else {
        let text = format!("{shown} has no \"memtomem\" entry any more, so nothing was changed");
        return (true, text);
    };
    if !servers[at].1.py_eq(entry) {
        let text = format!(
            "the \"memtomem\" entry in {shown} was edited since, so it was left. Remove it by hand"
        );
        return (false, text);
    }
    servers.remove(at);
    match write(&path, data, raw.as_deref(), meanwhile) {
        Ok(()) => (true, format!("removed the \"memtomem\" entry from {shown}")),
        Err(Unwritten::Changed) => left("another program changed it at the same time"),
        Err(Unwritten::Failed(error)) => left(&error.to_string()),
    }
}

/// The length of the JSON string that `text` starts with, quotes included.
fn string(text: &str) -> usize {
    let mut escaped = false;
    for (at, c) in text.char_indices().skip(1) {
        match c {
            _ if escaped => escaped = false,
            '\\' => escaped = true,
            '"' => return at + 1,
            _ => {}
        }
    }
    text.len()
}

/// `text` without its comments and its commas before a closing bracket (JSONC).
pub fn plain(text: &str) -> String {
    let strip = |text: &str, drop: &dyn Fn(&str) -> Option<usize>| {
        let (mut out, mut rest) = (String::with_capacity(text.len()), text);
        while let Some(c) = rest.chars().next() {
            let mut length = c.len_utf8();
            if c == '"' {
                length = string(rest);
            } else if let Some(dropped) = drop(rest) {
                out.push(' ');
                rest = &rest[dropped..];
                continue;
            }
            out.push_str(&rest[..length]);
            rest = &rest[length..];
        }
        out
    };
    let without_comments = strip(text, &|rest| {
        if rest.starts_with("//") {
            Some(rest.find('\n').unwrap_or(rest.len()))
        } else {
            let inside = rest.strip_prefix("/*")?;
            inside.find("*/").map(|at| at + 4)
        }
    });
    strip(&without_comments, &|rest| {
        let after = rest.strip_prefix(',')?.trim_start();
        after.starts_with(['}', ']']).then_some(1)
    })
}

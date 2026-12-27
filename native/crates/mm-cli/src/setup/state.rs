//! `~/.memtomem/setup.json`: what setup connected. The Python `mm setup` reads and
//! writes the same file.

use std::path::{Path, PathBuf};

use mm_core::paths::{Env, expanduser_in};
use mm_core::pyjson::{self, Val};

use super::jsonfile;

pub type Dict = Vec<(String, Val)>;

fn path(env: &Env) -> Result<PathBuf, String> {
    expanduser_in(env, Path::new("~/.memtomem/setup.json")).map_err(|error| error.to_string())
}

/// The saved state, or an empty one when the file is absent or unusable.
pub fn read(env: &Env) -> Dict {
    let found = path(env).ok().and_then(|path| jsonfile::read(&path).ok());
    found.map(|(data, _)| data).unwrap_or_default()
}

/// Sets `key`; `None` removes it, and the file with its last key.
pub fn update(env: &Env, key: &str, value: Option<Val>) -> Result<(), String> {
    let mut state = read(env);
    match value {
        Some(value) => pyjson::set(&mut state, key, value),
        None => state.retain(|(name, _)| name != key),
    }
    let path = path(env)?;
    let shown = |error: std::io::Error| format!("{}: {error}", path.display());
    if state.is_empty() {
        return match std::fs::remove_file(&path) {
            Err(error) if error.kind() != std::io::ErrorKind::NotFound => Err(shown(error)),
            _ => Ok(()),
        };
    }
    if let Some(parent) = path.parent() {
        std::fs::create_dir_all(parent).map_err(shown)?;
    }
    let text = pyjson::dumps(&Val::Dict(state), Some(2), true) + "\n";
    jsonfile::replace(&path, text.as_bytes(), 0o600, || Ok(())).map_err(shown)
}

/// What setup connected, by agent.
pub fn agents(env: &Env) -> Dict {
    let state = read(env);
    let found = pyjson::get(&state, "agents").and_then(Val::as_dict);
    found.unwrap_or_default().to_vec()
}

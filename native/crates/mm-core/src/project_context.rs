//! Which registered project a directory or a stored path belongs to
//! (`memtomem.runtime.project_context`, `classify_scope` of `memtomem.config` and the worktree
//! lookup of `memtomem.indexing.dir_stats`).
//!
//! The answer is a security boundary: a read that names a project tier with no project context
//! sees every project's rows. So where the project cannot be told, these raise.

use std::io::ErrorKind;
use std::path::{Path, PathBuf};

use crate::error::{Class, CoreError, Result};
use crate::filter::ScopeFilter;
use crate::paths::{Env, expanduser_in, is_link_loop, py_path, realpath, resolve};

const DIR_UNAVAILABLE: &str = "An indexing.project_memory_dirs entry is a symbolic link loop, \
    so which project memory belongs to cannot be judged. Repair the link, or remove the entry from \
    indexing.project_memory_dirs.";

const CONTEXT_UNRESOLVED: &str = "The working directory cannot be resolved, so the project this \
    call belongs to is unknown and a project-tier scope cannot be limited to it. Leave the project \
    tiers out of scope (omit it, or pass \"user\"), or restart memtomem, or the client connected to \
    it, from a directory that exists. On a stdio MCP server, mem_do(action=\"project_bind\", \
    params={\"project_root\": \"<absolute path>\"}) names the project instead.";

pub const WORKTREES_UNREADABLE: &str = "A registered project's list of git worktrees could not be \
    read, so whether the working directory is one of that project's worktrees is unknown and a \
    project-tier scope cannot be limited to it. Leave the project tiers out of scope (omit it, or \
    pass \"user\"), or make the .git directory of every registered project, and each linked \
    worktree it lists with the .git file in it, readable to memtomem and try again.";

pub const WORKTREE_OWNER_AMBIGUOUS: &str = "Two registered projects list the same git worktree, so \
    which of them the working directory belongs to is unknown and a project-tier scope cannot be \
    limited to it. Leave the project tiers out of scope (omit it, or pass \"user\"). Keep one of \
    those projects in indexing.project_memory_dirs and try again.";

fn unresolved(message: &str) -> CoreError {
    CoreError::raised(Class::ProjectContextUnresolved, message)
}

/// `resolve_registered_project_dir`. Refuses an entry that is a symlink loop: which project it
/// belonged to is not known, and leaving it out could answer "no project".
pub fn resolve_registered_project_dir(env: &Env, dir: &str) -> Result<PathBuf> {
    let unavailable = || CoreError::raised(Class::ProjectDirUnavailable, DIR_UNAVAILABLE);
    let spelled = expanduser_in(env, Path::new(&py_path(dir)))?;
    if is_link_loop(&spelled) {
        return Err(unavailable());
    }
    let resolved = resolve(&spelled)?;
    // Again: a link that starts to loop meanwhile can vanish from the result behind a `..`.
    if is_link_loop(&spelled) || is_link_loop(&resolved) {
        return Err(unavailable());
    }
    Ok(resolved)
}

/// `resolve_project_memory_dirs`.
pub fn resolve_project_memory_dirs(env: &Env, dirs: &[String]) -> Result<Vec<PathBuf>> {
    dirs.iter()
        .map(|dir| resolve_registered_project_dir(env, dir))
        .collect()
}

/// Every `/.memtomem/memories` or `/.memtomem/memories.local` in `s` that ends a path component,
/// with where it starts. One at 0 has no project above it.
fn project_markers(s: &str) -> Vec<(usize, &'static str)> {
    let mut found = Vec::new();
    let mut from = 0;
    while let Some(at) = s[from..].find("/.memtomem/memories").map(|at| from + at) {
        let rest = &s[at + "/.memtomem/memories".len()..];
        let ends = |rest: &str| rest.is_empty() || rest == "\n" || rest.starts_with('/');
        let scope = match rest.strip_prefix(".local") {
            Some(rest) if ends(rest) => Some("project_local"),
            _ => ends(rest).then_some("project_shared"),
        };
        if let Some(scope) = scope {
            found.push((at, scope));
        }
        from = at + 1;
    }
    found
}

fn slashed(path: &str) -> String {
    path.replace('\\', "/").trim_end_matches('/').to_owned()
}

/// `classify_scope`: the tier `path` belongs to and the root of its project, `None` for `user`.
///
/// `registered` is [`resolve_project_memory_dirs`] of the configuration, or `None` where
/// registration is not enforced. `resolved` says `path` is already the resolution it is judged
/// under, and a leaf replaced by a symlink since is not followed.
pub fn classify_scope(
    env: &Env,
    path: &str,
    registered: Option<&[PathBuf]>,
    resolved: bool,
) -> Result<(&'static str, Option<String>)> {
    const USER: (&str, Option<String>) = ("user", None);
    let innermost = |path: &str| {
        let markers = project_markers(&slashed(path));
        let &(at, scope) = markers.iter().rev().find(|(at, _)| *at > 0)?;
        Some((scope, Some(py_path(&path[..at]))))
    };
    let markers = slashed(path);
    let markers = project_markers(&markers);
    if markers.iter().all(|(at, _)| *at == 0) {
        return Ok(USER);
    }
    let Some(registered) = registered else {
        return Ok(innermost(path).unwrap_or(USER));
    };
    let given = PathBuf::from(py_path(path));
    let judged = if resolved {
        given
    } else {
        match resolve(&expanduser_in(env, &given)?) {
            Err(CoreError::Raised {
                class: Class::Os, ..
            }) => given,
            other => other?,
        }
    };
    // Component for component: a case or Unicode alias stays `user`, so that it cannot key one
    // file twice.
    let owner = registered
        .iter()
        .filter(|root| judged.starts_with(root))
        .max_by_key(|root| root.components().count());
    let Some(owner) = owner else { return Ok(USER) };
    if let Some(owned) = innermost(&owner.to_string_lossy()) {
        return Ok(owned);
    }
    let leftmost = |tier| {
        markers
            .iter()
            .find(|(_, scope)| *scope == tier)
            .filter(|(at, _)| *at > 0)
    };
    Ok(
        match leftmost("project_local").or_else(|| leftmost("project_shared")) {
            Some(&(at, scope)) => (scope, Some(py_path(&path[..at]))),
            None => USER,
        },
    )
}

/// Who asks for a project context, and how much it may leave unanswered.
#[derive(Debug, Clone, Copy, Default)]
pub struct Lookup<'a> {
    /// The path a registered root must contain, instead of the working directory.
    pub anchor: Option<&'a Path>,
    /// The filter the caller will read with, validated.
    pub scope: Option<&'a str>,
    /// Refuse when a registered repository's worktrees cannot be read, whatever the scope.
    pub strict_worktrees: bool,
    /// Containment only.
    pub ignore_worktrees: bool,
}

/// `_resolve_project_context_root` for a caller with no bound project: the registered project
/// root that contains the working directory, for the scope the caller will read with.
pub fn resolve_project_context_root(
    env: &Env,
    project_memory_dirs: &[String],
    scope: Option<&str>,
) -> Result<Option<PathBuf>> {
    resolve_project_context_from_dirs(
        env,
        project_memory_dirs,
        Lookup {
            scope,
            ..Lookup::default()
        },
    )
}

/// `_resolve_project_context_from_dirs`.
pub fn resolve_project_context_from_dirs(
    env: &Env,
    project_memory_dirs: &[String],
    lookup: Lookup<'_>,
) -> Result<Option<PathBuf>> {
    if project_memory_dirs.is_empty() {
        return Ok(None);
    }
    let mut registered = Vec::new();
    for dir in project_memory_dirs {
        match resolve_registered_project_dir(env, dir) {
            Ok(resolved) => registered.push(resolved),
            Err(CoreError::Raised {
                class: Class::Os, ..
            }) => {}
            Err(other) => return Err(other),
        }
    }
    let scope = ScopeFilter::parse(lookup.scope)
        .map_err(|error| CoreError::raised(Class::Value, error.0))?;
    let names_project_tier = scope.is_some_and(|scope| scope.reaches_project_tier());
    let start = match lookup.anchor {
        Some(anchor) => Ok(anchor.to_owned()),
        None => std::env::current_dir(),
    };
    let here = match start.and_then(|start| realpath(&start, names_project_tier)) {
        Ok(here) => here,
        Err(_) if names_project_tier => return Err(unresolved(CONTEXT_UNRESOLVED)),
        Err(_) => return Ok(None),
    };
    let roots: Vec<&Path> = registered
        .iter()
        .filter_map(|dir| {
            dir.parent()
                .filter(|parent| parent.ends_with(".memtomem"))?
                .parent()
        })
        .collect();
    let mut best: Option<&Path> = None;
    let depth = |path: &Path| path.components().count();
    for root in roots.iter().filter(|root| here.starts_with(root)) {
        if best.is_none_or(|best| depth(root) > depth(best)) {
            best = Some(root);
        }
    }
    if best.is_some() || lookup.ignore_worktrees || roots.is_empty() {
        return Ok(best.map(Path::to_owned));
    }
    match linked_worktree_owner(&here, &roots) {
        Ok(found) => Ok(found.map(|(root, _)| root)),
        Err(unknown) if names_project_tier || lookup.strict_worktrees => {
            Err(unresolved(match unknown {
                WorktreeOwnerUnknown::Unreadable => WORKTREES_UNREADABLE,
                WorktreeOwnerUnknown::Ambiguous => WORKTREE_OWNER_AMBIGUOUS,
            }))
        }
        Err(_) => Ok(None),
    }
}

/// Why the owner of a directory cannot be told.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum WorktreeOwnerUnknown {
    Unreadable,
    Ambiguous,
}

/// `linked_worktree_owner`: the root among `main_roots` whose repository lists a linked worktree
/// holding `path`, and that worktree's top. `path` must be resolved.
///
/// Only a registered repository can claim the directory; a `.git` file in the directory counts
/// where that repository already lists it.
pub fn linked_worktree_owner(
    path: &Path,
    main_roots: &[&Path],
) -> Result<Option<(PathBuf, PathBuf)>, WorktreeOwnerUnknown> {
    let mut best: Option<(PathBuf, PathBuf)> = None;
    let mut best_depth = 0;
    let mut unplaced = false;
    let mut unreadable_depth = 0;
    let mut contested = false;
    let mut seen: Vec<&Path> = Vec::new();
    for &root in main_roots {
        if seen.contains(&root) {
            continue;
        }
        seen.push(root);
        let worktrees = root.join(".git/worktrees");
        let own = match is_own_directory(&root.join(".git")) {
            Some(true) => is_own_directory(&worktrees),
            other => other,
        };
        match own {
            Some(true) => {}
            Some(false) => continue,
            None => {
                unplaced = true;
                continue;
            }
        }
        let names = match record_names(&worktrees) {
            Ok(names) => names,
            Err(error) => {
                unplaced |= !is_absent(&error);
                continue;
            }
        };
        for name in names {
            let admin = worktrees.join(name);
            let backlink = admin.join("gitdir");
            let Some(raw) = read_git_marker(&backlink) else {
                unplaced |= !is_no_marker(&backlink);
                continue;
            };
            let marker = marker_path(&raw, &admin, b"");
            let Some(checkout) = marker
                .as_deref()
                .filter(|marker| marker.file_name().is_some_and(|name| name == ".git"))
                .and_then(Path::parent)
            else {
                continue;
            };
            let top = match realpath(checkout, true) {
                Ok(top) => top,
                Err(error) => {
                    unplaced |= !is_absent(&error);
                    continue;
                }
            };
            if !path.starts_with(&top) {
                continue;
            }
            let depth = top.components().count();
            match worktree_names_admin(&top, &admin) {
                None => unreadable_depth = unreadable_depth.max(depth),
                Some(true) if depth > best_depth => {
                    best = Some((root.to_owned(), top));
                    best_depth = depth;
                    contested = false;
                }
                Some(true) if depth == best_depth => {
                    contested |= best.as_ref().is_some_and(|(owner, _)| owner != root);
                }
                Some(_) => {}
            }
        }
    }
    if unplaced || unreadable_depth > best_depth {
        Err(WorktreeOwnerUnknown::Unreadable)
    } else if contested {
        Err(WorktreeOwnerUnknown::Ambiguous)
    } else {
        Ok(best)
    }
}

/// `FileNotFoundError` or `NotADirectoryError`, or a name the system cannot hold.
fn is_absent(error: &std::io::Error) -> bool {
    matches!(
        error.kind(),
        ErrorKind::NotFound | ErrorKind::NotADirectory | ErrorKind::InvalidInput
    )
}

fn record_names(worktrees: &Path) -> std::io::Result<Vec<std::ffi::OsString>> {
    let mut names = Vec::new();
    for entry in std::fs::read_dir(worktrees)? {
        let entry = entry?;
        if !entry.file_type()?.is_symlink() {
            names.push(entry.file_name());
        }
    }
    names.sort();
    Ok(names)
}

/// Whether `path` is a directory and not a link to one. `None` when it cannot be examined.
fn is_own_directory(path: &Path) -> Option<bool> {
    match std::fs::symlink_metadata(path) {
        Ok(found) => Some(found.is_dir()),
        Err(error) if is_absent(&error) => Some(false),
        Err(_) => None,
    }
}

const GIT_MARKER_LIMIT: u64 = 4096;

/// The bytes of a one-line git metadata file. `None` for anything that is not a readable regular
/// file of a plausible size; one descriptor answers all of it.
fn read_git_marker(path: &Path) -> Option<Vec<u8>> {
    use std::io::Read;
    let mut options = std::fs::OpenOptions::new();
    options.read(true);
    // Without this, a FIFO at the name would block the open for ever.
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::custom_flags(&mut options, libc::O_NONBLOCK);
    let file = options.open(path).ok()?;
    if !file.metadata().ok()?.is_file() {
        return None;
    }
    let mut raw = Vec::new();
    file.take(GIT_MARKER_LIMIT + 1).read_to_end(&mut raw).ok()?;
    (raw.len() as u64 <= GIT_MARKER_LIMIT).then_some(raw)
}

/// Whether `path`, which [`read_git_marker`] gave nothing for, certainly holds no marker.
fn is_no_marker(path: &Path) -> bool {
    match std::fs::metadata(path) {
        Ok(found) => !found.is_file() || found.len() > GIT_MARKER_LIMIT,
        Err(error) => is_absent(&error),
    }
}

/// The one path a git metadata file names, byte for byte, relative to `base`.
fn marker_path(raw: &[u8], base: &Path, prefix: &[u8]) -> Option<PathBuf> {
    let end = raw
        .iter()
        .rposition(|b| !matches!(b, b'\r' | b'\n'))
        .map_or(0, |at| at + 1);
    let body = raw[..end].strip_prefix(prefix)?;
    if body.is_empty() || body.iter().any(|b| matches!(b, b'\n' | b'\r' | 0)) {
        return None;
    }
    #[cfg(unix)]
    let named = Path::new(<std::ffi::OsStr as std::os::unix::ffi::OsStrExt>::from_bytes(body));
    #[cfg(windows)]
    let named = Path::new(std::str::from_utf8(body).ok()?);
    Some(base.join(named))
}

/// Whether `top/.git` is a git file naming `admin`, compared as files. `None` when it cannot be
/// told.
fn worktree_names_admin(top: &Path, admin: &Path) -> Option<bool> {
    let marker = top.join(".git");
    let Some(raw) = read_git_marker(&marker) else {
        return if is_no_marker(&marker) {
            Some(false)
        } else {
            None
        };
    };
    let Some(forward) = marker_path(&raw, top, b"gitdir: ") else {
        return Some(false);
    };
    match same_file(&forward, admin) {
        Ok(same) => Some(same),
        Err(error) if is_absent(&error) => Some(false),
        Err(_) => None,
    }
}

#[cfg(unix)]
fn same_file(a: &Path, b: &Path) -> std::io::Result<bool> {
    use std::os::unix::fs::MetadataExt;
    let (a, b) = (std::fs::metadata(a)?, std::fs::metadata(b)?);
    Ok((a.dev(), a.ino()) == (b.dev(), b.ino()))
}

#[cfg(windows)]
fn same_file(a: &Path, b: &Path) -> std::io::Result<bool> {
    Ok(std::fs::canonicalize(a)? == std::fs::canonicalize(b)?)
}

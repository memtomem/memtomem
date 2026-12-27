//! The configured index roots, what they exclude, and which files a walk visits.

use super::gitignore::ExcludeSpec;
use crate::chunking::{ChunkOptions, is_active};
use crate::text::FileName;
use mm_core::error::{Class, CoreError, Result};
use mm_core::paths::{
    Env, NotLinks, expanduser_in, fold_path_form, means_absent, norm_dir_prefix,
    prefix_of_resolved, resolve, resolve_among,
};
use mm_core::py;
use std::cell::RefCell;
use std::collections::HashMap;
use std::path::{MAIN_SEPARATOR, Path, PathBuf};
use std::sync::OnceLock;

/// `_BUILTIN_SECRET_PATTERNS` and `_BUILTIN_NOISE_PATTERNS`. Users cannot turn these off.
const BUILTIN_PATTERNS: [&str; 10] = [
    "**/oauth_creds.json",
    "**/credentials*",
    "**/id_rsa*",
    "**/*.pem",
    "**/*.key",
    "**/.ssh/**",
    "**/.aws/**",
    "**/.gnupg/**",
    "**/.claude/**/*.meta.json",
    "**/subagents/*.meta.json",
];

const EXCLUDED_DIRS: [&str; 17] = [
    ".venv",
    "venv",
    ".git",
    "node_modules",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    "dist",
    "build",
    ".tox",
    ".eggs",
    ".idea",
    ".vscode",
    ".aws",
    ".ssh",
    ".gnupg",
];

fn builtin_spec() -> std::result::Result<&'static ExcludeSpec, CoreError> {
    static SPEC: OnceLock<std::result::Result<ExcludeSpec, String>> = OnceLock::new();
    // A denylist that cannot be read stops indexing instead of letting everything through.
    SPEC.get_or_init(|| ExcludeSpec::new(BUILTIN_PATTERNS))
        .as_ref()
        .map_err(|e| CoreError::unsupported(e.clone()))
}

fn excluded_part(name: &str) -> bool {
    EXCLUDED_DIRS.contains(&name) || name.ends_with(".egg-info")
}

/// `index_excluded_filenames(categorize_memory_dir(root))`: a provider's own index files.
fn provider_index_file(root: &str, name: &str) -> bool {
    let root = root.replace('\\', "/");
    let mut parts = root.trim_end_matches('/').rsplit('/');
    let tail: Vec<&str> = parts.by_ref().take(4).collect();
    match tail.as_slice() {
        ["memory", project, "projects", ".claude"]
            if !project.is_empty() && parts.next().is_some() =>
        {
            matches!(name, "MEMORY.md" | "README.md")
        }
        ["memories", ".codex", _, ..] => name == "README.md",
        _ => false,
    }
}

/// `resolve_path`.
pub fn resolve_path(p: &Path) -> Result<PathBuf> {
    resolve(p)
}

/// The key of a resolved path.
pub fn key_of(resolved: &Path) -> String {
    fold_path_form(&resolved.to_string_lossy()).into_owned()
}

/// Refuses a name that is not Unicode: its stored spelling differs between the two programs.
pub fn unicode(path: &Path) -> Result<&str> {
    path.to_str()
        .ok_or_else(|| CoreError::unsupported("a file name that is not Unicode"))
}

fn is_os_error(e: &CoreError) -> bool {
    matches!(
        e,
        CoreError::Raised {
            class: Class::Os,
            ..
        }
    )
}

/// One run's roots, each resolved at most once.
pub struct Roots<'e> {
    env: &'e Env,
    /// `all_index_roots()`: memory, project and read-only directories, as configured.
    dirs: Vec<String>,
    user_spec: &'e ExcludeSpec,
    prefixes: RefCell<HashMap<usize, String>>,
    resolved: RefCell<HashMap<usize, PathBuf>>,
    not_links: RefCell<NotLinks>,
    worktrees: RefCell<HashMap<PathBuf, bool>>,
    checkouts: RefCell<HashMap<PathBuf, bool>>,
}

impl<'e> Roots<'e> {
    pub fn new(env: &'e Env, dirs: Vec<String>, user_spec: &'e ExcludeSpec) -> Self {
        Self {
            env,
            dirs,
            user_spec,
            prefixes: RefCell::default(),
            resolved: RefCell::default(),
            not_links: RefCell::default(),
            worktrees: RefCell::default(),
            checkouts: RefCell::default(),
        }
    }

    fn prefix(&self, i: usize) -> Result<String> {
        if let Some(known) = self.prefixes.borrow().get(&i) {
            return Ok(known.clone());
        }
        let expanded = expanduser_in(self.env, Path::new(&self.dirs[i]))?;
        let prefix = prefix_of_resolved(&expanded, self.root(i))?;
        self.prefixes.borrow_mut().insert(i, prefix.clone());
        Ok(prefix)
    }

    fn root(&self, i: usize) -> Result<PathBuf> {
        if let Some(known) = self.resolved.borrow().get(&i) {
            return Ok(known.clone());
        }
        let root = resolve_among(
            &expanduser_in(self.env, Path::new(&self.dirs[i]))?,
            &mut self.not_links.borrow_mut(),
        )?;
        self.resolved.borrow_mut().insert(i, root.clone());
        Ok(root)
    }

    /// Every root, resolved.
    pub fn all(&self) -> Result<Vec<PathBuf>> {
        (0..self.dirs.len()).map(|i| self.root(i)).collect()
    }

    /// `_is_within_memory_dirs`, for a resolved path.
    pub fn contains(&self, path: &Path) -> Result<bool> {
        for i in 0..self.dirs.len() {
            if path.starts_with(self.root(i)?) {
                return Ok(true);
            }
        }
        Ok(false)
    }

    /// `resolve_owning_memory_dir`: the root with the longest prefix, the first of equals.
    fn owner(&self, path: &Path) -> Result<Option<usize>> {
        let key = key_of(path);
        let mut best: Option<(usize, usize)> = None;
        for i in 0..self.dirs.len() {
            let prefix = self.prefix(i)?;
            if key.starts_with(&prefix) && best.is_none_or(|(len, _)| prefix.len() > len) {
                best = Some((prefix.len(), i));
            }
        }
        Ok(best.map(|b| b.1))
    }

    /// `_path_is_excluded`. `path` keeps the name as found, `resolved` is its resolution. A
    /// failure to resolve a root is an error, never "not excluded".
    pub fn excludes(&self, path: &Path, resolved: &Path, walk_root: Option<&Path>) -> Result<bool> {
        let owner = self.owner(resolved)?;
        if let Some(i) = owner {
            let root = expanduser_in(self.env, Path::new(&self.dirs[i]))?;
            let name = path
                .file_name()
                .map(|n| n.to_string_lossy())
                .unwrap_or_default();
            if provider_index_file(&root.to_string_lossy(), &name) {
                return Ok(true);
            }
        }
        let builtin = builtin_spec()?;
        let matches = |p: &Path| {
            let posix = p.to_string_lossy().replace(MAIN_SEPARATOR, "/");
            let key = py::lower(&posix);
            builtin.matches(&key) || self.user_spec.matches(&key)
        };
        if matches(resolved) {
            return Ok(true);
        }
        for i in 0..self.dirs.len() {
            if let Ok(rel) = resolved.strip_prefix(self.root(i)?)
                && matches(if rel.as_os_str().is_empty() {
                    Path::new(".")
                } else {
                    rel
                })
            {
                return Ok(true);
            }
        }
        Ok(self.under_nested_worktree(resolved, owner, walk_root))
    }

    /// `_under_nested_worktree`: a linked git worktree lies between the file and its bound.
    fn under_nested_worktree(
        &self,
        path: &Path,
        owner: Option<usize>,
        walk_root: Option<&Path>,
    ) -> bool {
        let bound = match (owner, walk_root) {
            (Some(i), _) => match self.root(i) {
                Ok(root) if path.starts_with(&root) => Some(root),
                _ => return false,
            },
            (None, Some(walk)) if path.starts_with(walk) => Some(walk.to_owned()),
            _ => None,
        };
        let above = path.ancestors().skip(1);
        let between: Vec<&Path> = match &bound {
            Some(bound) => above.take_while(|p| p != bound).collect(),
            None => {
                let mut between = Vec::new();
                let mut found = false;
                for dir in above {
                    if memo(&self.checkouts, dir, is_main_checkout) {
                        found = true;
                        break;
                    }
                    between.push(dir);
                }
                if !found {
                    return false;
                }
                between
            }
        };
        between
            .into_iter()
            .any(|dir| memo(&self.worktrees, dir, is_worktree))
    }

    /// `discover_indexable_files` for a resolved path that is a file or a directory.
    pub fn discover(
        &self,
        path: &Path,
        recursive: bool,
        options: &ChunkOptions,
    ) -> Result<Vec<PathBuf>> {
        let raise = |e: &std::io::Error, p: &Path| Err(CoreError::os(e, p));
        let found = match std::fs::metadata(path) {
            Ok(found) => found,
            Err(e) if means_absent(&e) => return Ok(Vec::new()),
            Err(e) => return raise(&e, path),
        };
        if found.is_file() {
            unicode(path)?;
            return Ok(if self.excludes(path, path, None)? {
                Vec::new()
            } else {
                vec![path.to_owned()]
            });
        }
        if !found.is_dir() {
            return Ok(Vec::new());
        }
        let mut files = Vec::new();
        if !recursive {
            for entry in std::fs::read_dir(path)
                .map_err(|e| CoreError::os(&e, path))?
                .flatten()
            {
                let (at, name) = (entry.path(), entry.file_name());
                if is_active(&FileName::of(&name.to_string_lossy()).suffix, options) {
                    self.take(at, path, &mut files)?;
                }
            }
            files.sort();
            return Ok(files);
        }
        // The order of `rglob`, which decides what is named when an entry cannot be checked.
        let mut walked = vec![self.children(path, false, path, options, &mut files)?];
        while let Some(dirs) = walked.pop() {
            for (dir, excluded) in dirs {
                walked.push(self.children(&dir, excluded, path, options, &mut files)?);
            }
        }
        files.sort();
        Ok(files)
    }

    fn take(&self, at: PathBuf, walk_root: &Path, files: &mut Vec<PathBuf>) -> Result<()> {
        unicode(&at)?;
        if !self.excludes(&at, &resolve_path(&at)?, Some(walk_root))? {
            files.push(at);
        }
        Ok(())
    }

    /// One directory of a recursive walk: its files that are wanted go to `files`, and its own
    /// directories are returned, each with whether everything under it is excluded.
    ///
    /// Python asks of every entry whether it is a file, the excluded ones included, and an entry
    /// that cannot be checked ends the walk. The kind of an entry is known from the listing, so
    /// only two can be such: a link, and the first entry of a directory that may be listed and
    /// not searched.
    fn children(
        &self,
        dir: &Path,
        excluded: bool,
        walk_root: &Path,
        options: &ChunkOptions,
        files: &mut Vec<PathBuf>,
    ) -> Result<Vec<(PathBuf, bool)>> {
        let mut dirs = Vec::new();
        // `rglob` passes over a directory it cannot list.
        let Ok(entries) = std::fs::read_dir(dir) else {
            return Ok(dirs);
        };
        for (i, entry) in entries.flatten().enumerate() {
            let (at, kind) = (entry.path(), entry.file_type());
            let is_link = kind.as_ref().map_or(true, |k| k.is_symlink());
            let mut is_file = kind.as_ref().is_ok_and(|k| k.is_file());
            if i == 0 || is_link {
                is_file = match std::fs::metadata(&at) {
                    Ok(found) => found.is_file(),
                    Err(e) if means_absent(&e) => false,
                    Err(e) => return Err(CoreError::os(&e, &at)),
                };
            }
            let name = entry.file_name();
            let name = name.to_string_lossy();
            let excluded = excluded || excluded_part(&name);
            // A linked directory is not walked into.
            if kind.is_ok_and(|k| k.is_dir()) {
                dirs.push((at, excluded));
            } else if is_file && !excluded && is_active(&FileName::of(&name).suffix, options) {
                self.take(at, walk_root, files)?;
            }
        }
        Ok(dirs)
    }
}

fn memo(known: &RefCell<HashMap<PathBuf, bool>>, dir: &Path, probe: fn(&Path) -> bool) -> bool {
    if let Some(answer) = known.borrow().get(dir) {
        return *answer;
    }
    let answer = probe(dir);
    known.borrow_mut().insert(dir.to_owned(), answer);
    answer
}

fn is_main_checkout(dir: &Path) -> bool {
    std::fs::metadata(dir.join(".git")).is_ok_and(|m| m.is_dir())
}

/// `_read_git_marker`: the text of a small regular file, read without waiting on a pipe.
fn read_marker(path: &Path) -> Option<String> {
    use std::io::Read;
    const LIMIT: u64 = 4096;
    let mut open = std::fs::OpenOptions::new();
    open.read(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::custom_flags(&mut open, libc::O_NONBLOCK);
    let file = open.open(path).ok()?;
    if !file.metadata().ok()?.is_file() {
        return None;
    }
    let mut raw = Vec::new();
    file.take(LIMIT + 1).read_to_end(&mut raw).ok()?;
    (raw.len() as u64 <= LIMIT).then(|| String::from_utf8_lossy(&raw).into_owned())
}

fn first_line(text: &str) -> Option<&str> {
    py::splitlines(text)
        .into_iter()
        .map(py::strip)
        .find(|l| !l.is_empty())
}

/// `_gitdir_target`: the git directory a `.git` file points at.
fn gitdir_target(dir: &Path) -> Option<PathBuf> {
    let text = read_marker(&dir.join(".git"))?;
    let line = first_line(&text)?;
    let head = line
        .get(..7)
        .filter(|h| h.eq_ignore_ascii_case("gitdir:"))?;
    let target = py::strip(&line[head.len()..]);
    (!target.is_empty()).then(|| dir.join(target))
}

/// `_is_worktree_checkout`: git's backlink names this checkout, or the administration directory
/// is absent and shaped like a worktree's.
fn is_worktree(dir: &Path) -> bool {
    let Some(admin) = gitdir_target(dir) else {
        return false;
    };
    if let Some(text) = read_marker(&admin.join("gitdir"))
        && let Some(link) = first_line(&text)
        && let (Ok(a), Ok(b)) = (
            resolve_path(&admin.join(link)),
            resolve_path(&dir.join(".git")),
        )
        && a == b
    {
        return true;
    }
    let absent = std::fs::symlink_metadata(&admin).is_err_and(|e| {
        matches!(
            e.kind(),
            std::io::ErrorKind::NotFound | std::io::ErrorKind::NotADirectory
        )
    });
    let named =
        |p: Option<&Path>, name: &str| p.and_then(Path::file_name).is_some_and(|n| n == name);
    absent
        && named(admin.parent(), "worktrees")
        && named(admin.parent().and_then(Path::parent), ".git")
}

/// `_identity_match`: the directory at the root's depth is the root itself, whatever its case.
fn same_directory(spelling: &str, root: &str, known_identity: bool) -> bool {
    #[cfg(unix)]
    fn identity(p: &Path) -> Option<(u64, u64)> {
        use std::os::unix::fs::MetadataExt;
        std::fs::metadata(p).ok().map(|m| (m.dev(), m.ino()))
    }
    #[cfg(windows)]
    fn identity(p: &Path) -> Option<(u64, u64)> {
        // Stable Rust reads no file index here. The canonical spelling has one case, so its
        // hash stands for the directory.
        use std::hash::{DefaultHasher, Hash, Hasher};
        let mut hasher = DefaultHasher::new();
        std::fs::canonicalize(p).ok()?.hash(&mut hasher);
        Some((1, hasher.finish() | 1))
    }
    let root = Path::new(root);
    let Some(own) = identity(root) else {
        return false;
    };
    if known_identity && own.1 == 0 {
        return false;
    }
    let depth = root.components().count();
    let at_depth: PathBuf = Path::new(spelling).components().take(depth).collect();
    at_depth.components().count() == depth && identity(&at_depth) == Some(own)
}

fn spelling_under(env: &Env, spelling: &str, root: &str, known_identity: bool) -> Result<bool> {
    let prefix = norm_dir_prefix(env, root)?;
    let bare = prefix.trim_end_matches(MAIN_SEPARATOR);
    Ok(spelling == bare
        || spelling.starts_with(&prefix)
        || same_directory(spelling, bare, known_identity))
}

/// `is_under_any_root`: the refusing rule, on the resolved path and on the directory entry.
pub fn protected_by(env: &Env, path: &Path, roots: &[String]) -> Result<bool> {
    if roots.is_empty() {
        return Ok(false);
    }
    let full = mm_core::paths::norm_path(path)?;
    let mut spellings = vec![full];
    if let (Some(parent), Some(name)) = (path.parent(), path.file_name()) {
        let parent = mm_core::paths::norm_path(parent)?;
        let parent = parent.trim_end_matches(MAIN_SEPARATOR);
        let entry = format!("{parent}{MAIN_SEPARATOR}{}", name.to_string_lossy());
        if entry != spellings[0] {
            spellings.push(entry);
        }
    }
    for root in roots {
        for s in &spellings {
            if spelling_under(env, s, root, false)? {
                return Ok(true);
            }
        }
    }
    Ok(false)
}

/// `resolves_under_any_root`: the permitting rule, on the resolved path alone.
pub fn resolves_under(env: &Env, path: &Path, roots: &[String]) -> Result<bool> {
    let resolved = match resolve_path(path) {
        Ok(resolved) => key_of(&resolved),
        Err(e) if is_os_error(&e) => return Ok(false),
        Err(e) => return Err(e),
    };
    for root in roots {
        if spelling_under(env, &resolved, root, true)? {
            return Ok(true);
        }
    }
    Ok(false)
}

/// `project_tier_is_relinked`: the tier directory or the `.memtomem` holding it is a link, or
/// cannot be looked at.
pub fn tier_is_relinked(env: &Env, tier: &str) -> Result<bool> {
    let tier = expanduser_in(env, Path::new(tier))?;
    let linked = |p: &Path| match std::fs::symlink_metadata(p) {
        Ok(found) => found.file_type().is_symlink(),
        Err(e) => !matches!(
            e.kind(),
            std::io::ErrorKind::NotFound | std::io::ErrorKind::NotADirectory
        ),
    };
    Ok(linked(&tier) || tier.parent().is_some_and(linked))
}

/// `RetainRule`: a missing source stays searchable when a retain directory and an index root
/// both hold its key.
pub fn retains(env: &Env, key: &str, retain: &[String], roots: &[String]) -> Result<bool> {
    let any = |dirs: &[String]| -> Result<bool> {
        for d in dirs {
            if key.starts_with(&norm_dir_prefix(env, d)?) {
                return Ok(true);
            }
        }
        Ok(false)
    };
    Ok(any(retain)? && any(roots)?)
}

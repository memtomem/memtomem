//! Where an entry may go: `memory_scope.py`, `resolve_target_scope` and `_validate_path`.
//!
//! A registered directory that cannot be resolved leaves the tier of a target unknown. Those
//! refusals are left to Python, before anything is written.

use super::Halt;
use crate::engine::roots::{tier_is_relinked, unicode};
use mm_core::config::IndexingConfig;
use mm_core::error::{CoreError, Result as CoreResult};
use mm_core::paths::{Env, expanduser_in, py_path, resolve};
use mm_core::project_context::{classify_scope, resolve_project_memory_dirs};
use mm_core::py;
use std::path::{Path, PathBuf};

type Step<T> = Result<T, Halt>;

const MARKER: &str = ".memtomem";

fn leaf_tier(leaf: &str) -> Option<&'static str> {
    match leaf {
        "memories" => Some("project_shared"),
        "memories.local" => Some("project_local"),
        _ => None,
    }
}

fn fold(part: &str) -> String {
    py::casefold(&py::nfc(part))
}

fn parts(path: &Path) -> CoreResult<Vec<&str>> {
    unicode(path)?;
    Ok(path
        .components()
        .filter_map(|part| part.as_os_str().to_str())
        .collect())
}

fn folded(path: &Path) -> CoreResult<Vec<String>> {
    Ok(parts(path)?.into_iter().map(fold).collect())
}

/// Which registered tier owns a target could not be established (`TargetTierUnknown`).
pub struct Unknown {
    pub cause: &'static str,
    pub remedy: &'static str,
}

impl Unknown {
    pub fn text(&self) -> String {
        if self.remedy.is_empty() {
            self.cause.to_owned()
        } else {
            format!("{} {}", self.cause, self.remedy)
        }
    }
}

type Owned<T> = Result<T, Unknown>;

fn root_tier(parts: &[&str]) -> Owned<Option<&'static str>> {
    for i in (3..parts.len()).rev() {
        let (above, leaf) = (parts[i - 1], parts[i]);
        if leaf_tier(&fold(leaf)).is_none() || fold(above) != MARKER {
            continue;
        }
        return match leaf_tier(leaf) {
            Some(tier) if above == MARKER => Ok(Some(tier)),
            _ => Err(Unknown {
                cause: "A registered indexing.project_memory_dirs entry is spelled as a memory \
                        tier only in another case or Unicode form. Register the tier at its \
                        <project>/.memtomem/memories or memories.local path.",
                remedy: "",
            }),
        };
    }
    Ok(None)
}

fn has_tier_marker(parts: &[String]) -> bool {
    (3..parts.len()).any(|i| leaf_tier(&parts[i]).is_some() && parts[i - 1] == MARKER)
}

#[cfg(unix)]
fn identity(found: &std::fs::Metadata) -> Option<(u64, u64)> {
    use std::os::unix::fs::MetadataExt;
    (found.ino() != 0).then(|| (found.dev(), found.ino()))
}

#[cfg(not(unix))]
fn identity(_: &std::fs::Metadata) -> Option<(u64, u64)> {
    None
}

/// `_same_directory`: `None` where the filesystem proves neither answer.
fn same_directory(a: &Path, b: &Path) -> Option<bool> {
    let look = |p: &Path| match std::fs::metadata(p) {
        Ok(found) => Ok(Some(found)),
        Err(e)
            if matches!(
                e.kind(),
                std::io::ErrorKind::NotFound | std::io::ErrorKind::NotADirectory
            ) =>
        {
            Ok(None)
        }
        Err(_) => Err(()),
    };
    match (look(a).ok()?, look(b).ok()?) {
        (None, None) => None,
        (Some(a), Some(b)) => Some(identity(&a)? == identity(&b)?),
        _ => Some(false),
    }
}

/// The configured directories, with the registered ones resolved when first asked for.
pub struct Tiers<'a> {
    env: &'a Env,
    config: &'a IndexingConfig,
    registered: std::cell::OnceCell<Vec<PathBuf>>,
}

/// The tier a target is written in: its scope, and its project.
pub type Tier = (&'static str, Option<String>);

impl<'a> Tiers<'a> {
    pub fn new(env: &'a Env, config: &'a IndexingConfig) -> Self {
        Self {
            env,
            config,
            registered: std::cell::OnceCell::new(),
        }
    }

    fn registered(&self) -> CoreResult<&[PathBuf]> {
        if let Some(known) = self.registered.get() {
            return Ok(known);
        }
        let found = resolve_project_memory_dirs(self.env, &self.config.project_memory_dirs)?;
        Ok(self.registered.get_or_init(|| found))
    }

    /// `classify_scope` of a resolved path. Registered directories are looked at only for a
    /// path shaped like a project tier.
    pub fn classify(&self, path: &Path) -> CoreResult<Tier> {
        let text = unicode(path)?;
        let shaped = classify_scope(self.env, text, None, true)?;
        if shaped.0 == "user" {
            return Ok(shaped);
        }
        classify_scope(self.env, text, Some(self.registered()?), true)
    }

    /// `project_tier_owning`: the deepest registered directory over `path` decides.
    pub fn owner(&self, path: &Path) -> Step<Owned<Option<&'static str>>> {
        let mut roots = Vec::new();
        for root in self.registered()? {
            roots.push((root, parts(root)?, folded(root)?));
        }
        for ancestor in path.ancestors() {
            let (spelled, alike) = (parts(ancestor)?, folded(ancestor)?);
            let mut tiers = Vec::new();
            for (root, root_parts, root_alike) in &roots {
                let owns = if spelled == *root_parts {
                    true
                } else if alike == *root_alike {
                    match same_directory(ancestor, root) {
                        Some(same) => same,
                        None => {
                            return Ok(Err(Unknown {
                                cause: "The target is spelled like a registered memory tier in \
                                        another case or Unicode form, and whether they are one \
                                        directory could not be told.",
                                remedy: "Spell the target as the tier is registered.",
                            }));
                        }
                    }
                } else {
                    false
                };
                if owns {
                    match root_tier(root_parts) {
                        Ok(Some(tier)) if !tiers.contains(&tier) => tiers.push(tier),
                        Ok(_) => {}
                        Err(unknown) => return Ok(Err(unknown)),
                    }
                }
            }
            match tiers.as_slice() {
                [] => {}
                [tier] => return Ok(Ok(Some(tier))),
                _ => {
                    return Ok(Err(Unknown {
                        cause: "Registered memory tiers of different kinds name the same \
                                directory.",
                        remedy: "",
                    }));
                }
            }
        }
        Ok(Ok(None))
    }

    /// `require_user_base`.
    pub fn user_base(&self) -> Step<PathBuf> {
        let Some(first) = self.config.memory_dirs.first() else {
            return Err(Halt::refuse(EMPTY));
        };
        let base = resolve(&expanduser_in(self.env, Path::new(&py_path(first)))?)?;
        let mut scope = self.classify(&base)?.0;
        if has_tier_marker(&folded(&base)?) && scope == "user" {
            scope = match self.owner(&base)? {
                Ok(owner) => owner.unwrap_or("user"),
                Err(unknown) => {
                    return Err(Halt::refuse(format!(
                        "indexing.memory_dirs[0] is spelled like a project memory tier: {}. {} \
                         Derived writes are refused until it is known.\nPut a user-tier \
                         directory first in indexing.memory_dirs, or repair the \
                         indexing.project_memory_dirs entry.",
                        base.display(),
                        unknown.cause
                    )));
                }
            };
        }
        if scope == "user" {
            return Ok(base);
        }
        let why = if scope == "project_shared" {
            "Writes that derive their destination from the user-tier base would land in the \
             git-tracked tier without the explicit confirmation ADR-0011 §5 requires, so they \
             are refused."
                .to_owned()
        } else {
            format!(
                "Writes that derive their destination from the user-tier base would be filed \
                 under scope='{scope}' — a tier their caller never asked for and a default \
                 user-scope read does not see — so they are refused."
            )
        };
        Err(Halt::refuse(format!(
            "indexing.memory_dirs[0] resolves to a registered {scope} tier: {}. {why}\nPut a \
             user-tier directory first in indexing.memory_dirs, or remove the \
             indexing.project_memory_dirs entry that registers it. (To write to the project tier \
             deliberately, use a surface that takes a scope, e.g. `mm add --scope={scope}`.)",
            base.display()
        )))
    }

    /// `resolve_project_tier_write_dir`.
    pub fn project_base(&self, scope: &str, project: Option<&Path>) -> Step<PathBuf> {
        let Some(project) = project else {
            return Err(Halt::refuse(format!(
                "scope='{scope}' requires a registered project context (no project_memory_dirs \
                 entry covers the current cwd)."
            )));
        };
        let leaf = if scope == "project_shared" {
            "memories"
        } else {
            "memories.local"
        };
        let tier = project.join(MARKER).join(leaf);
        let linked = tier_is_relinked(self.env, unicode(&tier)?)?;
        match resolve(&tier) {
            Ok(base) if !linked => Ok(base),
            _ => Err(Halt::refuse(format!(
                ".memtomem/{leaf}, or the .memtomem directory holding it, is a symbolic link or \
                 junction, or could not be inspected; nothing was written. Replace a link with a \
                 regular directory, or make the entry readable."
            ))),
        }
    }

    /// `is_project_tier_registered`, as the refusal of an unregistered one.
    pub fn require_registered(&self, base: &Path, scope: &str) -> Step<()> {
        if self.registered()?.iter().any(|dir| dir == base) {
            return Ok(());
        }
        let base = base.display();
        Err(Halt::refuse(format!(
            "Target tier {base} is not registered in IndexingConfig.project_memory_dirs. Writing \
             without registration would persist a row with the requested scope but the read \
             surface and indexing watcher would not see it.\nRun `mm mem init --scope={scope}` \
             in a terminal from the project root, then retry with scope=\"{scope}\". \
             (Registration is CLI-only by design; alternatively edit ~/.memtomem/config.json and \
             add {base} to indexing.project_memory_dirs.)"
        )))
    }

    /// `resolve_scope_target`: a link must not carry a derived name out of its tier.
    pub fn scope_target(&self, base: &Path, name: &str, scope: &str) -> Step<PathBuf> {
        let resolved_base = resolve(base)?;
        let target = resolve(&base.join(name))?;
        unicode(&target)?;
        let inside = target.starts_with(&resolved_base)
            && self.classify(&target)?.0 == scope
            && (scope == "user" && target == resolved_base.join(name)
                || match self.owner(&target)? {
                    Ok(owner) => owner.unwrap_or("user") == scope,
                    Err(unknown) => {
                        return Err(Halt::refuse(format!(
                            "{} Nothing was written.",
                            unknown.text()
                        )));
                    }
                });
        if inside {
            return Ok(target);
        }
        Err(Halt::refuse(format!(
            "{} resolves to {}, which is not in the {scope} memory directory {}; nothing was \
             written. Remove the link on that path, or replace it with a regular file or \
             directory.",
            base.join(name).display(),
            target.display(),
            base.display()
        )))
    }

    /// `resolve_target_scope`, for a resolved target.
    pub fn target_scope(&self, target: &Path) -> Step<Result<&'static str, NoTier>> {
        let owned = match self.owner(target)? {
            Err(unknown) => return Ok(Err(NoTier::Unknown(unknown.text()))),
            Ok(Some(tier)) => tier,
            Ok(None) => {
                let mut covered = false;
                for dir in &self.config.memory_dirs {
                    let base = resolve(&expanduser_in(self.env, Path::new(&py_path(dir)))?)?;
                    covered |= target.starts_with(base);
                }
                let shape = classify_scope(self.env, unicode(target)?, None, true)?.0;
                if !covered && shape != "user" {
                    return Ok(Err(NoTier::Unregistered(format!(
                        "{} is a project-canonical path, but no indexing.project_memory_dirs \
                         entry covers it. Register the tier or choose a target inside a \
                         configured memory directory.",
                        target.display()
                    ))));
                }
                "user"
            }
        };
        let indexed = self.classify(target)?.0;
        if owned == indexed {
            return Ok(Ok(owned));
        }
        Ok(Err(NoTier::Mismatch(format!(
            "{} would be gated as '{owned}' but stored as '{indexed}', so the gates and every \
             later edit or delete would disagree about which tier it is in. Choose a target that \
             is not nested inside another .memtomem directory, spell it as its tier is \
             registered (not in another case or Unicode form), and register project tiers at \
             their canonical memories or memories.local directory.",
            target.display()
        ))))
    }

    /// `_validate_path(..., require_resolved_spelling=True)` and the tier checks after it.
    pub fn explicit_file(
        &self,
        file: &str,
        scope: &str,
        project: Option<&Path>,
    ) -> Step<(PathBuf, Tier)> {
        let refuse = |text: &str| Err(Halt::refuse(text));
        let raw = match expanduser_in(self.env, Path::new(&py_path(file))) {
            Ok(raw) => raw,
            Err(CoreError::Unsupported(why)) => return Err(Halt::NeedsPython(why)),
            Err(_) => return refuse(UNRESOLVABLE_FILE),
        };
        let raw_parts = parts(&raw)?;
        match raw_parts.last() {
            Some(name) if raw.has_root() && raw_parts.len() == 1 || *name == "." => {
                return refuse(NO_FILE);
            }
            None => return refuse(NO_FILE),
            Some(_) => {}
        }
        if raw_parts.contains(&"..") {
            return refuse(UNRESOLVED_SPELLING);
        }
        let mut bases = Vec::new();
        let config = self.config;
        for dir in config.memory_dirs.iter().chain(&config.project_memory_dirs) {
            let base = expanduser_in(self.env, Path::new(&py_path(dir))).and_then(|d| resolve(&d));
            match base {
                Ok(base) => bases.push(base),
                Err(CoreError::Unsupported(why)) => return Err(Halt::NeedsPython(why)),
                Err(_) => return refuse(UNRESOLVABLE_ROOTS),
            }
        }
        let spelled = if raw.is_absolute() {
            raw
        } else if scope != "user" {
            if project.is_none() {
                return Err(Halt::refuse(format!(
                    "scope='{scope}' with a relative file path requires a registered project \
                     context (no project_memory_dirs entry covers the current cwd)."
                )));
            }
            self.project_base(scope, project)?.join(raw)
        } else if config.memory_dirs.is_empty() {
            return refuse(EMPTY);
        } else {
            bases[0].join(raw)
        };
        let Ok(target) = resolve(&spelled) else {
            return refuse(UNRESOLVABLE_FILE);
        };
        let entries = target.ancestors().filter(|p| p.file_name().is_some());
        if !same_spelling(unicode(&spelled)?, unicode(&target)?) || entries.into_iter().any(is_link)
        {
            return refuse(UNRESOLVED_SPELLING);
        }
        if !bases.iter().any(|base| target.starts_with(base)) {
            return refuse("path is outside configured memory directories.");
        }
        let tier = self.classify(&target)?;
        match self.target_scope(&target)? {
            Ok(_) => Ok((target, tier)),
            Err(NoTier::Mismatch(_)) => refuse(TIER_MISMATCH),
            Err(NoTier::Unregistered(_)) => refuse(UNREGISTERED_TIER),
            Err(NoTier::Unknown(_)) => refuse(UNKNOWN_TIER),
        }
    }
}

/// Why a target has no tier a write could be gated on.
pub enum NoTier {
    Mismatch(String),
    Unregistered(String),
    Unknown(String),
}

/// `_same_spelling`: only the case of a drive letter is let go.
fn same_spelling(spelled: &str, resolved: &str) -> bool {
    let drive = |p: &str| {
        let bytes = p.as_bytes();
        cfg!(windows) && bytes.len() > 1 && bytes[1] == b':' && bytes[0].is_ascii_alphabetic()
    };
    if drive(spelled) && drive(resolved) {
        return spelled[..1].eq_ignore_ascii_case(&resolved[..1]) && spelled[1..] == resolved[1..];
    }
    spelled == resolved
}

/// `entry_is_link`: an entry that cannot be looked at counts as one.
fn is_link(entry: &Path) -> bool {
    match std::fs::symlink_metadata(entry) {
        // On Windows this is true of a junction as well.
        Ok(found) => found.file_type().is_symlink(),
        Err(e) => !matches!(
            e.kind(),
            std::io::ErrorKind::NotFound | std::io::ErrorKind::NotADirectory
        ),
    }
}

pub const EMPTY: &str = "indexing.memory_dirs is empty — no memory directories configured. Run 'mm \
    init' first or add a directory to ~/.memtomem/config.json.";
const NO_FILE: &str = "file= names no file; nothing was written.";
const UNRESOLVED_SPELLING: &str = "file= must be spelled as the path it resolves to, with no \
    symbolic link, junction or '..' on it; nothing was written. Spell the target directly.";
const UNRESOLVABLE_FILE: &str = "file= could not be resolved; nothing was written.";
pub const UNRESOLVABLE_ROOTS: &str =
    "a configured memory directory could not be resolved; nothing was written.";
const TIER_MISMATCH: &str = "file= lies in a memory tier other than the one its path would be \
    indexed as, so the gates and later edits would disagree about it; nothing was written. A path \
    spelled in another case or Unicode form than its tier's registration, or a tier registered \
    inside another tier, can cause this.";
const UNREGISTERED_TIER: &str = "file= is shaped as a project memory tier, but no registered tier \
    directory owns it, so its tier is unknown; nothing was written. indexing.project_memory_dirs \
    takes a tier's own <project>/.memtomem/memories or memories.local directory, or a \
    subdirectory of it that contains file=; a project directory listed there is not a tier.";
const UNKNOWN_TIER: &str = "could not tell which memory tier file= is in; nothing was written. \
    Spell the target as its tier is registered, and check indexing.project_memory_dirs.";

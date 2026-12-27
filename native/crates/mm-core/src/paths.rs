//! Path semantics of `pathlib` and `memtomem.storage.sqlite_helpers`.
//!
//! A configured path is kept as the text `str(Path(...))` gives, and turned into a `Path` where
//! the filesystem is asked.

use std::borrow::Cow;
use std::ffi::{OsStr, OsString};
use std::path::{Path, PathBuf};

use crate::error::{Class, CoreError, Result};
use crate::py;

/// The environment a program reads: `os.environ`, in its order.
#[derive(Debug, Clone, Default)]
pub struct Env(pub Vec<(OsString, OsString)>);

impl Env {
    pub fn process() -> Self {
        Env(std::env::vars_os().collect())
    }

    /// `os.environ.get(name)`.
    pub fn get(&self, name: &str) -> Option<&OsStr> {
        let same = |k: &OsStr| {
            if cfg!(windows) {
                k.eq_ignore_ascii_case(name)
            } else {
                k == OsStr::new(name)
            }
        };
        self.0
            .iter()
            .rev()
            .find(|(k, _)| same(k))
            .map(|(_, v)| v.as_os_str())
    }
}

/// `str(Path(text))`.
#[cfg(unix)]
pub fn py_path(text: &str) -> String {
    let root = match text.bytes().take_while(|&b| b == b'/').count() {
        0 => "",
        2 => "//",
        _ => "/",
    };
    let parts: Vec<&str> = text
        .split('/')
        .filter(|part| !matches!(*part, "" | "."))
        .collect();
    match (root, parts.is_empty()) {
        ("", true) => ".".into(),
        _ => format!("{root}{}", parts.join("/")),
    }
}

/// `str(Path(text))`.
#[cfg(windows)]
pub fn py_path(text: &str) -> String {
    let path: PathBuf = Path::new(&text.replace('/', "\\"))
        .components()
        .filter(|part| !matches!(part, std::path::Component::CurDir))
        .collect();
    let text = path.to_string_lossy().into_owned();
    if text.is_empty() { ".".into() } else { text }
}

/// `p.parts`.
pub fn parts(p: &Path) -> Vec<&OsStr> {
    p.components().map(|part| part.as_os_str()).collect()
}

/// `Path.expanduser()`, with `env` for `os.environ`.
pub fn expanduser_in(env: &Env, p: &Path) -> Result<PathBuf> {
    let mut components = p.components();
    let Some(std::path::Component::Normal(first)) = components.next() else {
        return Ok(p.to_owned());
    };
    if !first.as_encoded_bytes().starts_with(b"~") {
        return Ok(p.to_owned());
    }
    let user = first.to_str().map(|first| &first[1..]);
    let home = match user {
        Some("") => home_dir(env),
        Some(user) => user_dir(env, user),
        None => None,
    };
    let unknown = || CoreError::raised(Class::Runtime, "Could not determine home directory.");
    let home = home
        .filter(|home| !home.as_encoded_bytes().starts_with(b"~"))
        .ok_or_else(unknown)?;
    let mut expanded = if home.is_empty() {
        PathBuf::from("/")
    } else {
        PathBuf::from(home)
    };
    expanded.extend(components);
    Ok(expanded)
}

/// `Path.expanduser()`.
pub fn expanduser(p: &Path) -> Result<PathBuf> {
    expanduser_in(&Env::process(), p)
}

#[cfg(unix)]
fn home_dir(env: &Env) -> Option<OsString> {
    match env.get("HOME") {
        Some(home) => Some(home.to_owned()),
        // SAFETY: no other thread reads the password database before a command starts.
        None => passwd_dir(unsafe { libc::getpwuid(libc::getuid()) }),
    }
}

#[cfg(unix)]
fn user_dir(_env: &Env, user: &str) -> Option<OsString> {
    let name = std::ffi::CString::new(user).ok()?;
    // SAFETY: `name` is a C string that outlives the call.
    passwd_dir(unsafe { libc::getpwnam(name.as_ptr()) })
}

#[cfg(unix)]
fn passwd_dir(entry: *const libc::passwd) -> Option<OsString> {
    use std::os::unix::ffi::OsStrExt;
    // SAFETY: a non-null entry points at a static `passwd` whose `pw_dir` is a C string, and it
    // is copied before any other call that could overwrite it.
    let dir = unsafe { std::ffi::CStr::from_ptr(entry.as_ref()?.pw_dir) };
    Some(OsStr::from_bytes(dir.to_bytes()).to_owned())
}

#[cfg(windows)]
fn home_dir(env: &Env) -> Option<OsString> {
    if let Some(profile) = env.get("USERPROFILE") {
        return Some(profile.to_owned());
    }
    let mut home = env.get("HOMEDRIVE").unwrap_or_default().to_owned();
    home.push(env.get("HOMEPATH")?);
    Some(home)
}

#[cfg(windows)]
fn user_dir(env: &Env, user: &str) -> Option<OsString> {
    let home = PathBuf::from(home_dir(env)?);
    let current = env.get("USERNAME")?;
    if current.eq_ignore_ascii_case(user) {
        return Some(home.into());
    }
    // As `ntpath.expanduser`: a sibling, when the profile is named after the user.
    (home.file_name()? == current).then(|| home.with_file_name(user).into())
}

/// Names that were found not to be links, for resolving many paths of one tree at one moment.
/// It must not outlive that moment: any name can become a link later.
#[derive(Debug, Default)]
pub struct NotLinks(#[cfg_attr(windows, expect(dead_code))] std::collections::HashSet<OsString>);

/// `os.path.realpath(p, strict=strict)`.
#[cfg(unix)]
pub fn realpath(p: &Path, strict: bool) -> std::io::Result<PathBuf> {
    walk(p, strict, None)
}

#[cfg(unix)]
fn walk(p: &Path, strict: bool, mut plain: Option<&mut NotLinks>) -> std::io::Result<PathBuf> {
    use std::collections::HashMap;
    use std::os::unix::ffi::OsStrExt;

    enum Todo {
        Name(OsString),
        /// The target of the symlink at this path has been walked.
        Resolved(PathBuf),
    }
    let names = |p: &OsStr| -> Vec<Todo> {
        p.as_bytes()
            .rsplit(|&b| b == b'/')
            .map(|name| Todo::Name(OsStr::from_bytes(name).to_owned()))
            .collect()
    };
    let mut rest = names(p.as_os_str());
    let mut names_left = rest.len();
    let mut path = if p.is_absolute() {
        PathBuf::from("/")
    } else {
        std::env::current_dir()?
    };
    let mut seen: HashMap<PathBuf, Option<PathBuf>> = HashMap::new();
    while names_left > 0 {
        let name = match rest.pop() {
            Some(Todo::Name(name)) => name,
            Some(Todo::Resolved(link)) => {
                seen.insert(link, Some(path.clone()));
                continue;
            }
            None => break,
        };
        names_left -= 1;
        if name.is_empty() || name == "." {
            continue;
        }
        if name == ".." {
            path.pop();
            continue;
        }
        let next = path.join(&name);
        if let Some(NotLinks(names)) = &plain
            && names.contains(next.as_os_str())
        {
            path = next;
            continue;
        }
        let target = std::fs::symlink_metadata(&next).and_then(|found| {
            if !found.is_symlink() {
                if strict && names_left > 0 && !found.is_dir() {
                    return Err(std::io::Error::from_raw_os_error(libc::ENOTDIR));
                }
                return Ok(None);
            }
            if seen.contains_key(&next) {
                return Ok(None);
            }
            std::fs::read_link(&next).map(Some)
        });
        match target {
            Ok(None) => match seen.get(&next) {
                None => {
                    if let Some(NotLinks(names)) = &mut plain {
                        names.insert(next.clone().into_os_string());
                    }
                    path = next;
                }
                Some(Some(done)) => path = done.clone(),
                Some(None) => {
                    if strict {
                        std::fs::metadata(&next)?;
                    }
                    path = next;
                }
            },
            Ok(Some(target)) => {
                if target.is_absolute() {
                    path = PathBuf::from("/");
                }
                seen.insert(next.clone(), None);
                rest.push(Todo::Resolved(next));
                let target = names(target.as_os_str());
                names_left += target.len();
                rest.extend(target);
            }
            Err(error) if strict || error.kind() == std::io::ErrorKind::InvalidInput => {
                return Err(error);
            }
            Err(_) => path = next,
        }
    }
    Ok(path)
}

/// `os.path.realpath(p, strict=strict)`.
#[cfg(windows)]
pub fn realpath(p: &Path, strict: bool) -> std::io::Result<PathBuf> {
    let absolute = std::path::absolute(p)?;
    let mut missing = Vec::new();
    let mut known = absolute.as_path();
    loop {
        match std::fs::canonicalize(known) {
            Ok(found) => {
                let text = found.to_string_lossy();
                let plain = match text.strip_prefix(r"\\?\UNC\") {
                    Some(share) => PathBuf::from(format!(r"\\{share}")),
                    None => PathBuf::from(text.strip_prefix(r"\\?\").unwrap_or(&text)),
                };
                return Ok(missing
                    .iter()
                    .rev()
                    .fold(plain, |path, name| path.join(name)));
            }
            Err(error) if strict => return Err(error),
            Err(_) => match (known.parent(), known.file_name()) {
                (Some(parent), Some(name)) => {
                    missing.push(name.to_owned());
                    known = parent;
                }
                _ => return Ok(absolute),
            },
        }
    }
}

/// `p.resolve()`.
pub fn resolve(p: &Path) -> Result<PathBuf> {
    realpath(p, false).map_err(|error| unresolved(&error, p))
}

/// [`resolve`] for one of many paths that are resolved together.
pub fn resolve_among(p: &Path, plain: &mut NotLinks) -> Result<PathBuf> {
    #[cfg(unix)]
    let resolved = walk(p, false, Some(plain));
    #[cfg(windows)]
    let resolved = {
        let _ = plain;
        realpath(p, false)
    };
    resolved.map_err(|error| unresolved(&error, p))
}

fn unresolved(error: &std::io::Error, p: &Path) -> CoreError {
    match error.kind() {
        std::io::ErrorKind::InvalidInput => {
            CoreError::raised(Class::Value, "lstat: embedded null character in path")
        }
        _ => CoreError::os(error, p),
    }
}

/// macOS volumes treat the NFC and NFD spellings of a name as one.
pub const FOLDS_UNICODE_FORMS: bool = cfg!(target_os = "macos");

/// `fold_path_form`.
pub fn fold_path_form(path: &str) -> Cow<'_, str> {
    if FOLDS_UNICODE_FORMS {
        py::nfc(path)
    } else {
        Cow::Borrowed(path)
    }
}

/// `norm_path`. A name that is not Unicode is spelled with replacement characters.
pub fn norm_path(p: &Path) -> Result<String> {
    norm_resolved(p, resolve(p))
}

/// [`norm_path`] of `p`, whose [`resolve`] is `resolved`.
fn norm_resolved(p: &Path, resolved: Result<PathBuf>) -> Result<String> {
    let resolved = match resolved {
        Err(CoreError::Raised {
            class: Class::Os, ..
        }) => p.to_owned(),
        other => other?,
    };
    Ok(fold_path_form(&resolved.to_string_lossy()).into_owned())
}

/// `norm_dir_prefix`, for the text of a configured directory.
pub fn norm_dir_prefix(env: &Env, d: &str) -> Result<String> {
    let expanded = expanduser_in(env, Path::new(d))?;
    prefix_of_resolved(&expanded, resolve(&expanded))
}

/// `norm_dir_prefix` of a directory without `~`, whose [`resolve`] is `resolved`.
pub fn prefix_of_resolved(expanded: &Path, resolved: Result<PathBuf>) -> Result<String> {
    let mut base = norm_resolved(expanded, resolved)?;
    if !base.ends_with(std::path::MAIN_SEPARATOR) {
        base.push(std::path::MAIN_SEPARATOR);
    }
    Ok(base)
}

/// `is_link_loop`.
pub fn is_link_loop(path: &Path) -> bool {
    #[cfg(unix)]
    const LOOP: i32 = libc::ELOOP;
    /// `ERROR_CANT_RESOLVE_FILENAME`.
    #[cfg(windows)]
    const LOOP: i32 = 1921;
    std::fs::metadata(path).is_err_and(|error| error.raw_os_error() == Some(LOOP))
}

/// The errors `Path.exists()`, `is_dir()` and `is_file()` answer `False` for; they raise others.
pub fn means_absent(error: &std::io::Error) -> bool {
    #[cfg(unix)]
    const ABSENT: &[i32] = &[libc::ENOENT, libc::ENOTDIR, libc::EBADF, libc::ELOOP];
    #[cfg(windows)]
    const ABSENT: &[i32] = &[2, 3, 6, 20, 21, 53, 67, 123, 267, 1921];
    match error.raw_os_error() {
        Some(code) => ABSENT.contains(&code),
        // A NUL in the path: `ValueError`, which answers `False` too.
        None => true,
    }
}

/// `path.stat()`, or `None` where `Path.exists()` answers `False`.
pub fn stat_if_present(path: &Path) -> Result<Option<std::fs::Metadata>> {
    match std::fs::metadata(path) {
        Ok(found) => Ok(Some(found)),
        Err(error) if means_absent(&error) => Ok(None),
        Err(error) => Err(CoreError::os(&error, path)),
    }
}

#[cfg(all(test, unix))]
mod tests {
    use super::{NotLinks, resolve, resolve_among};
    use std::os::unix::fs::{PermissionsExt, symlink};
    use std::path::PathBuf;

    #[test]
    fn paths_resolved_together_resolve_as_alone() {
        let root = std::env::temp_dir().join(format!("mm-paths-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&root);
        std::fs::create_dir_all(root.join("a/b/c")).unwrap();
        std::fs::create_dir_all(root.join("shut/in")).unwrap();
        std::fs::write(root.join("a/file"), "").unwrap();
        for (link, target) in [
            ("up", ".."),
            ("a/b/back", "../.."),
            ("a/over", "b/c"),
            ("loop", "loop"),
            ("one", "two"),
            ("two", "one/x"),
            ("gone", "nowhere/at/all"),
            ("a/shut", "../shut/in"),
            ("abs", root.to_str().unwrap()),
        ] {
            symlink(target, root.join(link)).unwrap();
        }
        let shut = std::fs::Permissions::from_mode(0o000);
        std::fs::set_permissions(root.join("shut"), shut).unwrap();
        let names = [
            "", ".", "..", "a", "b", "c", "over", "back", "up", "loop", "one", "two", "gone",
            "shut", "in", "abs", "file", "new",
        ];
        let mut paths: Vec<PathBuf> = Vec::new();
        for first in names {
            for second in names {
                for third in names {
                    paths.push(root.join(format!("{first}/{second}/{third}")));
                }
            }
        }
        // Each order fills the memory differently.
        for _ in 0..2 {
            let mut plain = NotLinks::default();
            for path in &paths {
                let together = resolve_among(path, &mut plain).unwrap();
                assert_eq!(together, resolve(path).unwrap(), "{}", path.display());
            }
            paths.reverse();
        }
        let open = std::fs::Permissions::from_mode(0o700);
        std::fs::set_permissions(root.join("shut"), open).unwrap();
        std::fs::remove_dir_all(&root).unwrap();
    }
}

//! Path semantics of `pathlib` and `memtomem.storage.sqlite_helpers`.
//!
//! A configured path is kept as the text `str(Path(...))` gives, and turned into a `Path` where
//! the filesystem is asked.

use std::borrow::Cow;
use std::ffi::{OsStr, OsString};
use std::path::{Path, PathBuf};

use crate::error::{Class, CoreError, Result};
#[cfg(windows)]
use crate::ntpath;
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
    ntpath::pure_path(text)
}

/// `Path(text).anchor`, for the text [`py_path`] gives.
pub fn anchor(text: &str) -> String {
    #[cfg(unix)]
    return text[..text.bytes().take_while(|&b| b == b'/').count()].to_owned();
    #[cfg(windows)]
    return ntpath::anchor(text);
}

/// `Path(text).absolute()`, for the text [`py_path`] gives. `..` is kept.
pub fn absolute(text: &str) -> std::io::Result<String> {
    #[cfg(unix)]
    let base = std::env::current_dir;
    // Each drive has a current directory of its own.
    #[cfg(windows)]
    let base = || match ntpath::splitroot(text) {
        ("", ..) => std::env::current_dir(),
        (drive, ..) => std::path::absolute(drive),
    };
    if Path::new(text).is_absolute() {
        return Ok(text.to_owned());
    }
    let base = base()?;
    #[cfg(unix)]
    let joined = base.join(text).to_string_lossy().into_owned();
    #[cfg(windows)]
    let joined = ntpath::join(&base.to_string_lossy(), text);
    Ok(py_path(&joined))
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
    #[cfg(unix)]
    let mut expanded = if home.is_empty() {
        PathBuf::from("/")
    } else {
        PathBuf::from(home)
    };
    #[cfg(windows)]
    let mut expanded = PathBuf::from(py_path(&home.to_string_lossy()));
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
    let path = env.get("HOMEPATH")?.to_string_lossy();
    let drive = env.get("HOMEDRIVE").unwrap_or_default().to_string_lossy();
    Some(ntpath::join(&drive, &path).into())
}

/// Another user's home is a sibling, when the own one is named after its user. Names are compared
/// with their case, as `ntpath.expanduser` does.
#[cfg(windows)]
fn user_dir(env: &Env, user: &str) -> Option<OsString> {
    let home = home_dir(env)?;
    let current = env.get("USERNAME");
    if current.is_some_and(|current| current == user) {
        return Some(home);
    }
    let home = home.to_string_lossy();
    let (above, name) = ntpath::split(&home);
    (current? == name).then(|| ntpath::join(above, user).into())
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

/// `os.path.realpath(p, strict=strict)`. A name that is not Unicode is not looked up.
#[cfg(windows)]
pub fn realpath(p: &Path, strict: bool) -> std::io::Result<PathBuf> {
    match p.to_str() {
        Some(text) => real::realpath(text, strict).map(PathBuf::from),
        None => std::path::absolute(p),
    }
}

/// `ntpath.realpath`. What does not exist keeps the case it was spelled with; the rest gets the
/// name the filesystem holds.
#[cfg(windows)]
mod real {
    use super::ntpath::{isabs, join, normcase, normpath, split};
    use crate::instance::platform;
    use std::io::{Error, ErrorKind, Result};

    const PREFIX: &str = r"\\?\";
    const UNC_PREFIX: &str = r"\\?\UNC\";

    /// The errors after which the rest of a path is taken as spelled.
    const UNRESOLVED: &[i32] = &[1, 2, 3, 5, 21, 32, 50, 53, 65, 67, 87, 123, 161, 1920, 1921];
    /// The errors that end a chain of links.
    const LAST_LINK: &[i32] = &[1, 2, 3, 5, 21, 32, 50, 67, 87, 4390, 4392, 4393];

    fn among(error: &Error, codes: &[i32]) -> bool {
        error
            .raw_os_error()
            .is_some_and(|code| codes.contains(&code))
    }

    fn not_unicode() -> Error {
        Error::new(ErrorKind::InvalidData, "a name on the path is not Unicode")
    }

    /// `_getfinalpathname`.
    fn final_path(path: &str) -> Result<String> {
        let found = platform::final_path(&platform::open_to_ask(path.as_ref(), true)?)?;
        found.into_string().map_err(|_| not_unicode())
    }

    /// `_readlink_deep`.
    fn read_link_deep(path: &str) -> Result<String> {
        let mut path = path.to_owned();
        let mut seen = std::collections::HashSet::new();
        while seen.insert(normcase(&path)) {
            let target = match std::fs::read_link(&path) {
                Ok(target) => target.into_os_string(),
                // A reparse point that is not a link has no code.
                Err(e) if e.raw_os_error().is_none() || among(&e, LAST_LINK) => break,
                Err(e) => return Err(e),
            };
            let target = target.into_string().map_err(|_| not_unicode())?;
            if isabs(&target) {
                path = target;
                continue;
            }
            if !std::fs::symlink_metadata(&path).is_ok_and(|m| m.is_symlink()) {
                break;
            }
            path = normpath(&join(split(&path).0, &target));
        }
        Ok(path)
    }

    /// `_getfinalpathname_nonstrict`: as much of the path as exists, and the rest as spelled.
    fn final_path_of_known(path: &str) -> Result<String> {
        let mut path = path.to_owned();
        let mut tail = String::new();
        let with = |head: String, tail: &str| {
            if tail.is_empty() {
                head
            } else {
                join(&head, tail)
            }
        };
        while !path.is_empty() {
            match final_path(&path) {
                Ok(found) => return Ok(with(found, &tail)),
                Err(e) if among(&e, UNRESOLVED) => {}
                Err(e) => return Err(e),
            }
            if let Ok(target) = read_link_deep(&path)
                && target != path
            {
                return Ok(with(target, &tail));
            }
            let (head, name) = split(&path);
            if !head.is_empty() && name.is_empty() {
                return Ok(format!("{head}{tail}"));
            }
            tail = with(name.to_owned(), &tail);
            path = head.to_owned();
        }
        Ok(tail)
    }

    pub fn realpath(path: &str, strict: bool) -> Result<String> {
        let mut path = normpath(path);
        if path.eq_ignore_ascii_case("nul") {
            return Ok(r"\\.\NUL".into());
        }
        let prefixed = path.starts_with(PREFIX);
        if !prefixed && !isabs(&path) {
            let cwd = std::env::current_dir()?.into_os_string();
            path = join(&cwd.into_string().map_err(|_| not_unicode())?, &path);
        }
        let mut failure = 0;
        path = match final_path(&path) {
            Ok(found) => found,
            Err(error) if strict => return Err(error),
            // A NUL: Python has the absolute path already.
            Err(error) if error.kind() == ErrorKind::InvalidInput => return Ok(normpath(&path)),
            Err(error) => {
                failure = error.raw_os_error().unwrap_or(0);
                final_path_of_known(&path)?
            }
        };
        if prefixed || !path.starts_with(PREFIX) {
            return Ok(path);
        }
        let plain = match path.strip_prefix(UNC_PREFIX) {
            Some(share) => format!(r"\\{share}"),
            None => path[PREFIX.len()..].to_owned(),
        };
        // A name that only the prefixed form can spell, such as one with a dot at its end, keeps
        // the prefix.
        let same = match final_path(&plain) {
            Ok(found) => found == path,
            Err(error) => error.raw_os_error() == Some(failure),
        };
        Ok(if same { plain } else { path })
    }
}

/// `resolve_path(p)`.
#[cfg(windows)]
pub fn resolve(p: &Path) -> Result<PathBuf> {
    let found = realpath(p, false).map_err(|error| unresolved(&error, p))?;
    Ok(match found.to_str() {
        Some(text) => py_path(text).into(),
        None => found,
    })
}

/// `resolve_path(p)`.
#[cfg(unix)]
pub fn resolve(p: &Path) -> Result<PathBuf> {
    realpath(p, false).map_err(|error| unresolved(&error, p))
}

/// [`resolve`] for one of many paths that are resolved together.
pub fn resolve_among(p: &Path, plain: &mut NotLinks) -> Result<PathBuf> {
    #[cfg(unix)]
    return walk(p, false, Some(plain)).map_err(|error| unresolved(&error, p));
    #[cfg(windows)]
    {
        let _ = plain;
        resolve(p)
    }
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

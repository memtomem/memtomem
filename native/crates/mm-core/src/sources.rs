//! Which sources a search keeps: the exclusion-root helpers of `search/pipeline.py`, and the
//! source matcher and bound helpers of `storage/sqlite_helpers.py`.

use std::path::{Path, PathBuf};

use crate::isotime::{IsoDateTime, utc_isoformat};
use crate::paths::{self, expanduser, fold_path_form, is_link_loop, py_path};
use crate::py;

/// `norm_path(Path(path))`: the key a source is stored under.
pub fn norm_path(path: &str) -> String {
    let path = py_path(path);
    // An OSError keeps the spelling, as does a path no system call can take.
    paths::norm_path(Path::new(&path)).unwrap_or_else(|_| fold_path_form(&path).into_owned())
}

fn text(path: PathBuf) -> String {
    path.to_string_lossy().into_owned()
}

fn resolve(path: &str) -> Option<String> {
    paths::resolve(Path::new(path)).ok().map(text)
}

fn absolute(path: &str) -> Option<String> {
    paths::absolute(path).ok()
}

fn parts(path: &str) -> impl Iterator<Item = &str> {
    path.split(std::path::MAIN_SEPARATOR)
        .filter(|p| !p.is_empty())
}

fn joined(base: &str, tail: &[&str]) -> String {
    let sep = std::path::MAIN_SEPARATOR_STR;
    let mut out = base.trim_end_matches(std::path::MAIN_SEPARATOR).to_owned();
    for part in tail {
        out.push_str(sep);
        out.push_str(part);
    }
    if out.is_empty() { sep.to_owned() } else { out }
}

/// `path == root or path.is_relative_to(root)` for two normalized absolute paths.
pub fn is_within(path: &str, root: &str) -> bool {
    let mut own = parts(path);
    let mut want = parts(root);
    path.starts_with(std::path::MAIN_SEPARATOR) == root.starts_with(std::path::MAIN_SEPARATOR)
        && want.all(|part| own.next().is_some_and(|p| same_part(p, part)))
}

fn same_part(a: &str, b: &str) -> bool {
    if cfg!(windows) {
        py::lower(a) == py::lower(b)
    } else {
        a == b
    }
}

/// `_resolve_up_to_loop_once`: a loop whose target adds a component is expanded at most once.
fn resolve_up_to_loop_once(path: &str) -> String {
    let Some(absolute) = absolute(path) else {
        return path.to_owned();
    };
    let mut cur = paths::anchor(&absolute);
    let names: Vec<&str> = parts(absolute.get(cur.len()..).unwrap_or_default()).collect();
    for (idx, part) in names.iter().enumerate() {
        let candidate = joined(&cur, &[part]);
        if *part != ".." && is_link_loop(Path::new(&candidate)) {
            let Some(expanded) = resolve(&candidate) else {
                return absolute;
            };
            let tail = &names[idx + 1..];
            if tail.is_empty() {
                return expanded;
            }
            let after = joined(&candidate, tail);
            if tail.contains(&"..") {
                return resolve(&after).unwrap_or(absolute);
            }
            if expanded != candidate
                && is_within(&fold_path_form(&after), &fold_path_form(&expanded))
            {
                return after;
            }
            return joined(&expanded, tail);
        }
        match resolve(&candidate) {
            Some(next) => cur = next,
            None => return absolute,
        }
    }
    cur
}

/// Windows answers for a name below a loop that there is no such file.
fn leads_through_a_loop(path: &Path) -> bool {
    is_link_loop(path)
        || cfg!(windows)
            && std::fs::metadata(path).is_err_and(|e| e.kind() == std::io::ErrorKind::NotFound)
            && path.ancestors().skip(1).any(is_link_loop)
}

/// `_comparison_path`: `path` as an exclusion root or a source is compared.
pub fn comparison_path(path: &str) -> String {
    let path = py_path(path);
    let p = expanduser(Path::new(&path)).map_or(path, text);
    let resolved = match resolve(&p) {
        Some(resolved) if leads_through_a_loop(Path::new(&resolved)) => resolve_up_to_loop_once(&p),
        Some(resolved) => resolved,
        None => absolute(&p).unwrap_or(p),
    };
    fold_path_form(&resolved).into_owned()
}

/// `_normalize_source_roots`.
pub fn normalize_source_roots(roots: &[String]) -> Vec<String> {
    let mut out: Vec<String> = roots.iter().map(|r| comparison_path(r)).collect();
    out.sort();
    out.dedup();
    out
}

/// `_source_is_excluded`.
pub fn source_is_excluded(source_file: &str, roots: &[String]) -> bool {
    if roots.is_empty() {
        return false;
    }
    let source = comparison_path(source_file);
    roots.iter().any(|root| is_within(&source, root))
}

/// `match_source_filter_value`: a glob when the filter has `*`, `?` or `[`, else a substring.
pub fn match_source_filter_value(filter: &str, source_path: &str) -> bool {
    let filter = filter.replace('\\', "/");
    let source = source_path.replace('\\', "/");
    if filter.contains(['*', '?', '[']) {
        fnmatch(&source, &filter)
    } else {
        source.contains(&filter)
    }
}

enum Glob {
    Any,
    One,
    Lit(char),
    Set {
        negated: bool,
        items: Vec<(char, char)>,
    },
    Never,
}

/// `fnmatch.fnmatch`.
pub fn fnmatch(name: &str, pattern: &str) -> bool {
    let normcase = |s: &str| -> Vec<char> {
        if cfg!(windows) {
            crate::ntpath::normcase(s).chars().collect()
        } else {
            s.chars().collect()
        }
    };
    let name = normcase(name);
    let glob = parse_glob(&normcase(pattern));
    let one = |g: &Glob, c: char| match g {
        Glob::Any | Glob::Never => false,
        Glob::One => true,
        Glob::Lit(l) => *l == c,
        Glob::Set { negated, items } => {
            items.iter().any(|(lo, hi)| (*lo..=*hi).contains(&c)) != *negated
        }
    };
    let (mut g, mut n) = (0, 0);
    let mut star: Option<(usize, usize)> = None;
    while n < name.len() {
        if g < glob.len() && one(&glob[g], name[n]) {
            g += 1;
            n += 1;
        } else if g < glob.len() && matches!(glob[g], Glob::Any) {
            star = Some((g, n));
            g += 1;
        } else if let Some((at, from)) = star {
            star = Some((at, from + 1));
            g = at + 1;
            n = from + 1;
        } else {
            return false;
        }
    }
    glob[g..].iter().all(|t| matches!(t, Glob::Any))
}

/// The token list `fnmatch.translate` compiles to, set quirks included.
fn parse_glob(pat: &[char]) -> Vec<Glob> {
    let mut out = Vec::new();
    let n = pat.len();
    let mut i = 0;
    while i < n {
        let c = pat[i];
        i += 1;
        match c {
            '*' => out.push(Glob::Any),
            '?' => out.push(Glob::One),
            '[' => {
                let mut j = i;
                if j < n && pat[j] == '!' {
                    j += 1;
                }
                if j < n && pat[j] == ']' {
                    j += 1;
                }
                while j < n && pat[j] != ']' {
                    j += 1;
                }
                if j >= n {
                    out.push(Glob::Lit('['));
                } else {
                    out.push(parse_set(&pat[i..j]));
                    i = j + 1;
                }
            }
            c => out.push(Glob::Lit(c)),
        }
    }
    out
}

fn parse_set(body: &[char]) -> Glob {
    let mut chunks: Vec<Vec<char>> = Vec::new();
    let mut i = 0;
    let mut k = if body[0] == '!' { 2 } else { 1 };
    while let Some(at) = (k..body.len()).find(|p| body[*p] == '-') {
        chunks.push(body[i..at].to_vec());
        i = at + 1;
        k = at + 3;
    }
    if i < body.len() || chunks.is_empty() {
        chunks.push(body[i..].to_vec());
    } else if let Some(last) = chunks.last_mut() {
        last.push('-');
    }
    // A reversed range matches nothing: both of its ends go.
    for k in (1..chunks.len()).rev() {
        let (Some(&lo), Some(&hi)) = (chunks[k - 1].last(), chunks[k].first()) else {
            continue;
        };
        if lo > hi {
            let right = chunks.remove(k);
            chunks[k - 1].pop();
            chunks[k - 1].extend_from_slice(&right[1..]);
        }
    }
    let empty = chunks.len() == 1 && chunks[0].is_empty();
    if empty {
        return Glob::Never;
    }
    let negated = chunks[0].first() == Some(&'!');
    if negated {
        chunks[0].remove(0);
        if chunks.len() == 1 && chunks[0].is_empty() {
            return Glob::One;
        }
    }
    let mut items: Vec<(char, char)> = Vec::new();
    for (idx, chunk) in chunks.iter().enumerate() {
        for (pos, c) in chunk.iter().enumerate() {
            if idx > 0
                && pos == 0
                && let Some(range) = items.last_mut()
            {
                range.1 = *c;
                continue;
            }
            items.push((*c, *c));
        }
    }
    Glob::Set { negated, items }
}

/// `escape_like`.
pub fn escape_like(value: &str) -> String {
    value
        .replace('\\', "\\\\")
        .replace('%', "\\%")
        .replace('_', "\\_")
}

/// `utc_bound`: a bound that compares lexically with a stored timestamp.
pub fn utc_bound(value: IsoDateTime) -> String {
    utc_isoformat(value.utc_us)
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;

    #[test]
    fn glob_sets() {
        for (name, pat, want) in [
            ("abc", "a[b-d]c", true),
            ("aec", "a[!b-d]c", true),
            ("a]c", "a[]]c", true),
            ("a[c", "a[c", true),
            ("a-c", "a[x-]c", true),
            ("abc", "a[z-a]c", false),
            ("a\nb", "a*b", true),
            ("aXbXc", "a*b*c", true),
            ("abd", "a*c", false),
        ] {
            assert_eq!(fnmatch(name, pat), want, "{name} {pat}");
        }
    }

    #[test]
    fn a_looping_root_still_excludes_what_was_indexed_under_it() {
        let dir = std::env::temp_dir().join(format!("mm-sources-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        std::os::unix::fs::symlink("loop/extra", dir.join("loop")).unwrap();
        let base = resolve(dir.to_str().unwrap()).unwrap();
        let root = comparison_path(&format!("{base}/loop"));
        assert!(source_is_excluded(
            &format!("{base}/loop/extra/a.md"),
            &[root]
        ));
        std::fs::remove_dir_all(&dir).unwrap();
    }

    #[test]
    fn components_not_text_decide_containment() {
        assert!(is_within("/a/b/c", "/a/b"));
        assert!(!is_within("/a/bc", "/a/b"));
        assert!(is_within("/a", "/"));
    }
}

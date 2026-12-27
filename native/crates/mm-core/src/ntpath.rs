//! `ntpath` and `PureWindowsPath` of Python 3.12 for text. No function here asks the system, so
//! that every platform tests them.

#![cfg_attr(not(windows), allow(dead_code))]

const SEPS: [char; 2] = ['\\', '/'];

fn is_sep(c: Option<char>) -> bool {
    matches!(c, Some('\\' | '/'))
}

/// `splitroot`: drive, root and the rest.
pub fn splitroot(p: &str) -> (&str, &str, &str) {
    let mut chars = p.chars();
    let (first, second, third) = (chars.next(), chars.next(), chars.next());
    if is_sep(first) {
        if !is_sep(second) {
            return ("", &p[..1], &p[1..]);
        }
        let head: String = p.chars().take(8).collect();
        let start = if head.replace('/', "\\").eq_ignore_ascii_case(r"\\?\UNC\") {
            8
        } else {
            2
        };
        let next = |from: usize| p[from..].find(SEPS).map(|at| from + at);
        return match next(start).and_then(|at| next(at + 1)) {
            Some(at) => (&p[..at], &p[at..=at], &p[at + 1..]),
            None => (p, "", ""),
        };
    }
    if second == Some(':') {
        let drive = first.map_or(0, char::len_utf8) + 1;
        let root = drive + usize::from(is_sep(third));
        return (&p[..drive], &p[drive..root], &p[root..]);
    }
    ("", "", p)
}

/// `isabs` of 3.12, for which a root without a drive is enough.
pub fn isabs(p: &str) -> bool {
    let mut chars = p.chars();
    is_sep(chars.next()) || chars.next() == Some(':') && is_sep(chars.next())
}

/// `join(base, p)`.
pub fn join(base: &str, p: &str) -> String {
    let (mut drive, root, path) = splitroot(base);
    let (p_drive, p_root, p_path) = splitroot(p);
    if !p_root.is_empty() {
        if !p_drive.is_empty() || drive.is_empty() {
            drive = p_drive;
        }
        return format!("{drive}{p_root}{p_path}");
    }
    if !p_drive.is_empty() && p_drive != drive {
        if crate::py::lower(p_drive) != crate::py::lower(drive) {
            return p.to_owned();
        }
        drive = p_drive;
    }
    let mut path = path.to_owned();
    if !path.is_empty() && !path.ends_with(SEPS) {
        path.push('\\');
    }
    path.push_str(p_path);
    let between = !path.is_empty()
        && root.is_empty()
        && !drive.is_empty()
        && !drive.ends_with([':', '\\', '/']);
    format!("{drive}{root}{}{path}", if between { "\\" } else { "" })
}

/// `split`.
pub fn split(p: &str) -> (&str, &str) {
    let (drive, root, path) = splitroot(p);
    let before = drive.len() + root.len();
    let name = path.rfind(SEPS).map_or(0, |at| at + 1);
    let head = path[..name].trim_end_matches(SEPS);
    (&p[..before + head.len()], &path[name..])
}

/// `normpath`.
pub fn normpath(p: &str) -> String {
    let p = p.replace('/', "\\");
    let (drive, root, path) = splitroot(&p);
    let mut out: Vec<&str> = Vec::new();
    for name in path.split('\\') {
        match name {
            "" | "." => {}
            ".." => match out.last() {
                Some(&last) if last != ".." => {
                    out.pop();
                }
                None if !root.is_empty() => {}
                _ => out.push(name),
            },
            _ => out.push(name),
        }
    }
    let all = format!("{drive}{root}{}", out.join("\\"));
    if all.is_empty() { ".".into() } else { all }
}

/// `normcase`: each character is mapped alone, whatever follows it.
pub fn normcase(p: &str) -> String {
    p.chars()
        .map(|c| match c {
            '/' => '\\',
            c => {
                let mut lower = c.to_lowercase();
                match (lower.next(), lower.next()) {
                    (Some(one), None) => one,
                    _ => c,
                }
            }
        })
        .collect()
}

/// `(drive + root, names)` of `PureWindowsPath(p)`.
fn parse(p: &str) -> (String, Vec<String>) {
    let p = p.replace('/', "\\");
    let (drive, root, rest) = splitroot(&p);
    let mut anchor = format!("{drive}{root}");
    if root.is_empty() && drive.starts_with('\\') && !drive.ends_with('\\') {
        let names: Vec<&str> = drive.split('\\').collect();
        if names.len() == 4 && !"?.".contains(names[2]) || names.len() == 6 {
            anchor.push('\\');
        }
    }
    let names = rest.split('\\').filter(|name| !matches!(*name, "" | "."));
    (anchor, names.map(str::to_owned).collect())
}

/// `str(PureWindowsPath(p))`.
pub fn pure_path(p: &str) -> String {
    let (anchor, names) = parse(p);
    if !anchor.is_empty() {
        return anchor + &names.join("\\");
    }
    match names.first() {
        None => ".".into(),
        // `./c:x` must not be read back as a drive.
        Some(first) if !splitroot(first).0.is_empty() => format!(".\\{}", names.join("\\")),
        Some(_) => names.join("\\"),
    }
}

/// `PureWindowsPath(p).anchor`.
pub fn anchor(p: &str) -> String {
    parse(p).0
}

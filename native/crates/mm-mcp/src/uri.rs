//! Matching a resource address against the two templates the server has, and the path checks on
//! what they capture (`mcp.shared.uri_template`, `mcp.shared.path_security`).

use std::fmt::Write;

const MAX_LENGTH: usize = 65_536;

#[derive(Debug, Default, PartialEq)]
pub struct SourcesQuery {
    pub cursor: Option<String>,
    pub limit: Option<String>,
    pub namespace: Option<String>,
}

/// `memtomem://sources{?cursor,limit,namespace}` after its fixed part. Order is free, a repeated
/// name keeps its first value, and other names are ignored.
pub fn sources_query(rest: &str) -> Option<SourcesQuery> {
    if rest.chars().count() > MAX_LENGTH {
        return None;
    }
    let rest = rest.split('#').next().unwrap_or_default();
    let query = match rest.strip_prefix('?') {
        Some(query) => query,
        None if rest.is_empty() => "",
        None => return None,
    };
    let mut found = SourcesQuery::default();
    for pair in query.split('&') {
        let (name, value) = pair.split_once('=').unwrap_or((pair, ""));
        let slot = match name {
            "cursor" => &mut found.cursor,
            "limit" => &mut found.limit,
            "namespace" => &mut found.namespace,
            _ => continue,
        };
        slot.get_or_insert_with(|| unquote(value));
    }
    Some(found)
}

/// The value of a simple `{name}` that ends the address.
pub fn segment(rest: &str) -> Option<String> {
    let stops = ['/', '?', '#', '&', ','];
    (rest.chars().count() <= MAX_LENGTH && !rest.contains(stops)).then(|| unquote(rest))
}

/// `urllib.parse.unquote`.
fn unquote(text: &str) -> String {
    let bytes = text.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut at = 0;
    let hex = |b: Option<&u8>| b.and_then(|b| char::from(*b).to_digit(16)).map(|d| d as u8);
    while let Some(&b) = bytes.get(at) {
        if b == b'%'
            && let (Some(high), Some(low)) = (hex(bytes.get(at + 1)), hex(bytes.get(at + 2)))
        {
            out.push(high << 4 | low);
            at += 3;
        } else {
            out.push(b);
            at += 1;
        }
    }
    String::from_utf8_lossy(&out).into_owned()
}

/// Everything except unreserved characters as `%XX`.
pub fn encode(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    for b in text.bytes() {
        if b.is_ascii_alphanumeric() || matches!(b, b'-' | b'.' | b'_' | b'~') {
            out.push(b.into());
        } else {
            let _ = write!(out, "%{b:02X}");
        }
    }
    out
}

/// Whether a captured value holds a NUL, climbs above its start, or is an absolute path.
pub fn is_unsafe(value: &str) -> bool {
    let bytes = value.as_bytes();
    let drive = bytes.len() >= 2 && bytes[1] == b':' && bytes[0].is_ascii_alphabetic();
    if value.contains('\0') || value.starts_with(['/', '\\']) || drive {
        return true;
    }
    let mut depth = 0;
    for part in value.split(['/', '\\']) {
        match part {
            ".." => depth -= 1,
            "" | "." => {}
            _ => depth += 1,
        }
        if depth < 0 {
            return true;
        }
    }
    false
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn queries() {
        let q = sources_query("?limit=3&cursor=%2Fa%20b&limit=9&x=1#f").unwrap();
        assert_eq!(
            (q.cursor.as_deref(), q.limit.as_deref()),
            (Some("/a b"), Some("3"))
        );
        assert_eq!(sources_query("/x"), None);
        assert_eq!(
            sources_query("?cursor").unwrap().cursor.as_deref(),
            Some("")
        );
    }

    #[test]
    fn climbing_is_unsafe() {
        for bad in ["..", "a/../../b", "/etc", "C:x", "a\0", "\\x"] {
            assert!(is_unsafe(bad), "{bad:?}");
        }
        assert!(!is_unsafe("a/../b") && !is_unsafe("1..2") && !is_unsafe("ab:"));
    }
}

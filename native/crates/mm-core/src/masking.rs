//! `secret_masking.py`: what a surface that shows the configuration may print.

use crate::py;
use crate::pyjson::Val;

const MASK: &str = "***";

/// Settings that hold a URL, and whether a usual API path in it may be shown.
const URL_SETTINGS: [(&str, bool); 5] = [
    ("embedding.base_url", true),
    ("llm.base_url", true),
    ("session_trace.langfuse_host", true),
    ("webhook.url", false),
    ("webhook.proxy", false),
];
/// Half of a key pair.
const ALSO_MASKED: &str = "session_trace.langfuse_public_key";

fn is_secret_key(key: &str) -> bool {
    let key = py::casefold(key);
    matches!(key.as_str(), "api_key" | "secret") || key.ends_with("_secret_key")
}

/// How `re.IGNORECASE` reads a letter next to an ASCII pattern.
fn fold(c: char) -> char {
    match c {
        '\u{17f}' => 's',
        '\u{212a}' => 'k',
        other => other.to_ascii_lowercase(),
    }
}

/// The text after the scheme and `://`, and where it starts.
fn scheme_end(url: &str) -> Option<usize> {
    let at = url.find("://")?;
    let scheme: String = url[..at].chars().map(fold).collect();
    let known = [
        "http", "https", "socks4", "socks4a", "socks4h", "socks5", "socks5a", "socks5h",
    ];
    known.contains(&scheme.as_str()).then_some(at + 3)
}

fn is_port(text: &str) -> bool {
    (1..=5).contains(&text.len()) && text.bytes().all(|b| b.is_ascii_digit())
}

/// `host` with an optional `:port`.
fn is_host(text: &str) -> bool {
    if let Some(inner) = text.strip_prefix('[') {
        let Some((address, port)) = inner.split_once(']') else {
            return false;
        };
        let known = |c: char| matches!(fold(c), '0'..='9' | 'a'..='f' | ':' | '.');
        return !address.is_empty()
            && address.chars().all(known)
            && (port.is_empty() || port.strip_prefix(':').is_some_and(is_port));
    }
    let (host, port) = match text.split_once(':') {
        Some((host, port)) => (host, Some(port)),
        None => (text, None),
    };
    host.chars().next().is_some_and(py::is_word)
        && host
            .chars()
            .all(|c| py::is_word(c) || matches!(c, '.' | '-'))
        && port.is_none_or(is_port)
}

fn is_local_host(url: &str) -> bool {
    let url = url.strip_suffix('/').unwrap_or(url);
    let (host, port) = match url.split_once(':') {
        Some((host, port)) => (host, Some(port)),
        None => (url, None),
    };
    let host: String = host.chars().map(fold).collect();
    matches!(host.as_str(), "localhost" | "127.0.0.1") && port.is_none_or(is_port)
}

/// `(?:/(?:api|openai|v[0-9](?:beta)?))*/?`.
fn is_api_path(path: &str) -> bool {
    let path = path.strip_suffix('/').unwrap_or(path);
    let known = |part: &str| {
        let version = part.strip_prefix('v').map(str::as_bytes);
        matches!(part, "api" | "openai")
            || version.is_some_and(|v| {
                v.first().is_some_and(u8::is_ascii_digit) && matches!(&v[1..], b"" | b"beta")
            })
    };
    path.is_empty()
        || path
            .strip_prefix('/')
            .is_some_and(|p| p.split('/').all(known))
}

/// `url` with its user info, query and path masked, or masked as a whole unless every part is
/// where it belongs.
fn shown_url(url: &str, api_path: bool) -> String {
    let Some(start) = scheme_end(url) else {
        let shown = if api_path && is_local_host(url) {
            url
        } else {
            MASK
        };
        return shown.to_owned();
    };
    let (scheme, tail) = url.split_at(start);
    let (place, tail) = tail.split_at(tail.find(['/', '?', '#']).unwrap_or(tail.len()));
    let (path, rest) = tail.split_at(tail.find(['?', '#']).unwrap_or(tail.len()));
    let (user, host) = match place.rsplit_once('@') {
        Some((user, host)) => (Some(user), host),
        None => (None, place),
    };
    let unfit = |c: char| c == '\\' || py::is_space(c);
    if user.is_some_and(|user| user.contains(unfit)) || !is_host(host) || tail.contains('@') {
        return MASK.into();
    }
    let path = match path {
        "" | "/" => path,
        path if api_path && is_api_path(path) => path,
        _ => "/***",
    };
    let user = if user.is_some() { "***@" } else { "" };
    let rest = if rest.is_empty() { "" } else { "?***" };
    format!("{scheme}{user}{host}{path}{rest}")
}

fn is_under(setting: &str, parent: &str) -> bool {
    py::lower(setting)
        .strip_prefix(parent)
        .is_some_and(|rest| rest.is_empty() || rest.starts_with('.'))
}

/// `value` without the credentials in it, in the same shape. `setting` is the dotted name it
/// belongs to, empty for a whole configuration.
pub fn mask_secrets(value: &Val, setting: &str) -> Val {
    if matches!(value, Val::None) || matches!(value, Val::Str(text) if text.is_empty()) {
        return value.clone();
    }
    if setting.split('.').any(is_secret_key) || is_under(setting, ALSO_MASKED) {
        return Val::Str(MASK.into());
    }
    if let Some((url, api_path)) = URL_SETTINGS.iter().find(|(u, _)| is_under(setting, u)) {
        return Val::Str(match value {
            Val::Str(text) if py::lower(setting) == *url => shown_url(text, *api_path),
            _ => MASK.into(),
        });
    }
    match value {
        Val::Dict(items) => {
            let named = |key: &str| match setting {
                "" => key.to_owned(),
                _ => format!("{setting}.{key}"),
            };
            let items = items.iter();
            Val::Dict(
                items
                    .map(|(key, child)| (key.clone(), mask_secrets(child, &named(key))))
                    .collect(),
            )
        }
        Val::List(items) => Val::List(items.iter().map(|i| mask_secrets(i, setting)).collect()),
        other => other.clone(),
    }
}

#[cfg(test)]
mod tests {
    use super::{mask_secrets, shown_url};
    use crate::pyjson::Val;

    #[test]
    fn a_url_shows_only_what_names_its_endpoint() {
        for (url, api_path, shown) in [
            (
                "https://u:p@example.org:8/hook?t=1",
                false,
                "https://***@example.org:8/***?***",
            ),
            (
                "http://localhost:11434/v1beta/",
                true,
                "http://localhost:11434/v1beta/",
            ),
            ("http://h/v1/token", true, "http://h/***"),
            ("localhost:11434", true, "localhost:11434"),
            ("user:1234", true, "***"),
            ("https://host\\token", true, "***"),
            ("https://u:p/w@h/x", true, "***"),
            ("ftp://h", true, "***"),
        ] {
            assert_eq!(shown_url(url, api_path), shown, "{url}");
        }
    }

    #[test]
    fn credentials_are_masked_whatever_holds_them() {
        let text = |s: &str| Val::Str(s.into());
        let dict = |items: &[(&str, Val)]| {
            Val::Dict(
                items
                    .iter()
                    .map(|(k, v)| ((*k).into(), v.clone()))
                    .collect(),
            )
        };
        let config = dict(&[
            ("llm", dict(&[("api_key", text("k")), ("model", text("m"))])),
            (
                "webhook",
                dict(&[("secret", text("")), ("url", Val::List(vec![text("x")]))]),
            ),
        ]);
        let shown = mask_secrets(&config, "");
        assert_eq!(
            shown.py_repr(),
            "{'llm': {'api_key': '***', 'model': 'm'}, 'webhook': {'secret': '', 'url': '***'}}"
        );
    }
}

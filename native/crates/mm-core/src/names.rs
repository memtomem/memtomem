//! The names a caller may give an agent or a namespace (`context/_names.py`, `constants.py`).
//! `Err` holds the text of the `InvalidNameError`.

use crate::filter::NamespaceFilter;
use crate::py;
use crate::py::repr_str as str_repr;

pub const AGENT_PREFIX: &str = "agent-runtime:";
/// The agent id that means that no agent is bound.
pub const UNBOUND: &str = "default";

type Checked = Result<(), String>;

fn len(text: &str) -> usize {
    text.chars().count()
}

fn plain(text: &str) -> bool {
    !text.is_empty()
        && text
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
}

/// `.staging-<name>-<pid>-<6 hex>.tmp` and its siblings, which discovery hides.
fn is_internal_artifact(name: &str) -> bool {
    let Some(rest) = name.strip_suffix(".tmp") else {
        return false;
    };
    let kinds = [(".staging-", 6), (".old-", 6), (".migrate-", 8)];
    kinds.iter().any(|(prefix, width)| {
        let Some((rest, random)) = rest
            .strip_prefix(prefix)
            .and_then(|rest| rest.rsplit_once('-'))
        else {
            return false;
        };
        let hex = |b: u8| matches!(b, b'0'..=b'9' | b'a'..=b'f');
        random.len() == *width
            && random.bytes().all(hex)
            && rest.rsplit_once('-').is_some_and(|(owner, pid)| {
                !owner.is_empty() && !pid.is_empty() && pid.bytes().all(|b| b.is_ascii_digit())
            })
    })
}

/// `validate_agent_id`.
pub fn agent_id(id: &str) -> Checked {
    let refuse = |why: String| Err(format!("invalid agent-id {}: {why}", str_repr(id)));
    if py::strip(id).is_empty() {
        return refuse("empty".into());
    }
    if len(id) > 64 {
        return refuse(format!("length {} exceeds 64", len(id)));
    }
    if matches!(id, "." | "..") {
        return refuse("reserved path token".into());
    }
    if id.starts_with('-') {
        return refuse("leading dash".into());
    }
    if !plain(id) {
        return refuse(
            "must match [A-Za-z0-9._-]+ (no slash / backslash / whitespace / control chars)".into(),
        );
    }
    if is_internal_artifact(id) {
        return refuse(
            "has the shape of an internal staging or move-aside directory, which every \
             discovery walk skips — an artifact created under it would be invisible to listing \
             and unaddressable for read or delete"
                .into(),
        );
    }
    Ok(())
}

/// `validate_namespace`.
pub fn namespace(name: &str) -> Checked {
    let refuse = |why: String| Err(format!("invalid namespace {}: {why}", str_repr(name)));
    if py::strip(name).is_empty() {
        return refuse("empty".into());
    }
    if len(name) > 256 {
        return refuse(format!("length {} exceeds 256", len(name)));
    }
    let segments: Vec<&str> = name.split(':').collect();
    for segment in &segments {
        let shown = str_repr(segment);
        if segment.is_empty() {
            return refuse("empty segment (leading / trailing / consecutive ':')".into());
        }
        if matches!(*segment, "." | "..") {
            return refuse(format!("segment {shown} is a reserved path token"));
        }
        if segment.starts_with('-') {
            return refuse(format!("segment {shown} has a leading dash"));
        }
        if !plain(segment) {
            return refuse(format!(
                "segment {shown} must match [A-Za-z0-9._-]+ (no slash / backslash / whitespace / \
                 control chars)"
            ));
        }
    }
    if segments[0] == "agent-runtime" {
        if segments.len() != 2 {
            return refuse(format!(
                "``agent-runtime:`` prefix requires exactly one trailing segment \
                 (``agent-runtime:<agent_id>``); got {}",
                segments.len() - 1
            ));
        }
        if let Err(why) = agent_id(segments[1]) {
            return refuse(format!(
                "agent-runtime segment {} failed agent-id contract — {why}",
                str_repr(segments[1])
            ));
        }
    }
    Ok(())
}

/// `validate_writable_namespace`.
pub fn writable(name: &str) -> Checked {
    let refuse = |why: String| Err(format!("invalid namespace {}: {why}", str_repr(name)));
    if py::strip(name).is_empty() {
        return refuse("empty".into());
    }
    if let Some((head, _)) = name.split_once('\0') {
        return refuse(format!(
            "contains a NUL character. SQLite's LIKE reads a value only up to its first NUL, so \
             the default-search exclusion and namespace globs would compare this name as {}.",
            str_repr(head)
        ));
    }
    if name.split(':').next() == Some("agent-runtime") {
        return namespace(name);
    }
    let parsed = match NamespaceFilter::parse(Some(name), &[]) {
        Ok(parsed) => parsed,
        Err(error) => return refuse(error.0),
    };
    let same = NamespaceFilter {
        namespaces: vec![name.to_owned()],
        ..NamespaceFilter::default()
    };
    if parsed.as_ref() == Some(&same) {
        return Ok(());
    }
    let reading = match &parsed {
        _ if name == crate::filter::NON_SYSTEM_NAMESPACES => {
            "the selector for every non-system namespace"
        }
        Some(parsed) if parsed.pattern.is_some() => "a glob pattern",
        Some(parsed) if parsed.namespaces.len() > 1 => "a comma-separated list of namespaces",
        _ => "something other than this exact name",
    };
    refuse(format!(
        "a search or recall would read it as {reading}, so nothing stored under it could be found \
         by name. Choose a name without ',' or '*' that is not '!system'."
    ))
}

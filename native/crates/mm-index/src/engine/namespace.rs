//! Which namespace a file's chunks are stored under (`IndexEngine._namespace_decision`).

use super::gitignore::ExcludeSpec;
use crate::text::{is_blank, sha256_hex};
use mm_core::py;
use std::collections::BTreeMap;
use std::path::Path;

/// The namespace of a chunk nothing chose one for.
pub const UNTAGGED: &str = "default";

#[derive(Debug, Clone, Default)]
pub struct NamespaceOptions {
    pub default_namespace: String,
    pub enable_auto_ns: bool,
    /// `(path_glob, namespace)`, in order.
    pub rules: Vec<(String, String)>,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Reason {
    Explicit,
    Preserved,
    PreservedAgainstRules,
    Resolved,
    Reassigned,
    MixedForceRefused,
    BoundNewSource,
    DeclaredByName,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Decision {
    /// `None` is the untagged carve-out.
    pub target: Option<String>,
    pub stored: Vec<String>,
    pub reason: Reason,
    /// Named like a day file, but the name did not decode.
    pub undecoded_name: bool,
}

/// What the caller asked for.
#[derive(Debug, Clone, Default)]
pub struct Request {
    pub explicit: Option<String>,
    pub force: bool,
    pub reassign: bool,
    pub new_source: Option<String>,
}

pub fn stored_spelling(namespace: Option<&str>) -> &str {
    namespace.unwrap_or(UNTAGGED)
}

/// `validate_writable_namespace` as a yes or no.
pub fn is_writable(namespace: &str) -> bool {
    if is_blank(namespace) || namespace.contains('\0') {
        return false;
    }
    let mut segments = namespace.split(':');
    if segments.next() == Some("agent-runtime") {
        let fits = |s: &str| {
            !s.is_empty()
                && !s.contains("..")
                && s.chars()
                    .all(|c| c.is_ascii_alphanumeric() || "._-".contains(c))
        };
        return namespace.len() <= 256
            && segments.next().is_some_and(fits)
            && segments.next().is_none();
    }
    !namespace.contains([',', '*']) && namespace != "!system"
}

pub struct Resolver {
    options: NamespaceOptions,
    globs: Vec<ExcludeSpec>,
}

impl Resolver {
    pub fn new(options: NamespaceOptions) -> Result<Self, String> {
        let globs = options
            .rules
            .iter()
            .map(|(glob, _)| ExcludeSpec::new([glob]))
            .collect::<Result<_, _>>()?;
        Ok(Self { options, globs })
    }

    pub fn wants_roots(&self) -> bool {
        self.options.enable_auto_ns
    }

    /// `_resolve_namespace_directed` without an explicit name: the answer, and whether a rule or
    /// folder chose it. `roots` are the resolved index roots.
    fn by_rules(&self, path: &Path, roots: &[std::path::PathBuf]) -> (Option<String>, bool) {
        let posix = path
            .to_string_lossy()
            .replace(std::path::MAIN_SEPARATOR, "/");
        let candidate = py::lower(&posix);
        let candidate = candidate.trim_start_matches('/');
        for (spec, (_, template)) in self.globs.iter().zip(&self.options.rules) {
            if spec.matches(candidate)
                && let Some(ns) = fill_template(template, path)
                && is_writable(&ns)
            {
                return (Some(ns), true);
            }
        }
        if self.options.enable_auto_ns
            && let Some(parent) = path.parent()
            && !roots.iter().any(|r| r == parent)
        {
            let name = parent
                .file_name()
                .map(|n| n.to_string_lossy())
                .unwrap_or_default();
            if !name.is_empty() && is_writable(&name) {
                return (Some(name.into_owned()), true);
            }
        }
        let default = &self.options.default_namespace;
        if !default.is_empty() && default != UNTAGGED && is_writable(default) {
            return (Some(default.clone()), false);
        }
        (None, false)
    }

    fn carve_out(&self, namespace: &str) -> Option<String> {
        let untagged = namespace == UNTAGGED && self.options.default_namespace == UNTAGGED;
        (!untagged).then(|| namespace.to_string())
    }

    /// `path` is resolved; `stored` are the source's distinct namespaces, sorted.
    pub fn decide(
        &self,
        path: &Path,
        roots: &[std::path::PathBuf],
        stored: Vec<String>,
        request: &Request,
    ) -> Decision {
        let plain = |target, stored, reason| Decision {
            target,
            stored,
            reason,
            undecoded_name: false,
        };
        if let Some(ns) = &request.explicit {
            return plain(Some(ns.clone()), Vec::new(), Reason::Explicit);
        }
        let (ruled, directed) = self.by_rules(path, roots);
        let ruled_name = stored_spelling(ruled.as_deref()).to_string();
        if request.reassign {
            let moved = stored.iter().any(|s| *s != ruled_name);
            let reason = if moved {
                Reason::Reassigned
            } else {
                Reason::Resolved
            };
            return plain(ruled, stored, reason);
        }
        if let [only] = stored.as_slice() {
            let target = self.carve_out(only);
            let overruled = directed && stored_spelling(target.as_deref()) != ruled_name;
            let reason = if overruled {
                Reason::PreservedAgainstRules
            } else {
                Reason::Preserved
            };
            return plain(target, stored, reason);
        }
        if stored.len() > 1 {
            let reason = if request.force {
                Reason::MixedForceRefused
            } else {
                Reason::Resolved
            };
            return plain(ruled, stored, reason);
        }
        let name = path
            .file_name()
            .map(|n| n.to_string_lossy())
            .unwrap_or_default();
        let (declared, shaped) = day_file_declaration(&name);
        if let Some(ns) = declared {
            return plain(self.carve_out(&ns), stored, Reason::DeclaredByName);
        }
        let (target, reason) = match &request.new_source {
            Some(ns) => (Some(ns.clone()), Reason::BoundNewSource),
            None => (ruled, Reason::Resolved),
        };
        Decision {
            target,
            stored,
            reason,
            undecoded_name: shaped,
        }
    }
}

/// `_format_namespace`: `{parent}` and `{ancestor:N}`, or `None` when one names nothing.
fn fill_template(template: &str, path: &Path) -> Option<String> {
    let mut out = String::new();
    let mut rest = template;
    while let Some(i) = rest.find(['{', '}']) {
        out.push_str(&rest[..i]);
        let tail = &rest[i..];
        if tail.starts_with("{{") || tail.starts_with("}}") {
            out.push_str(&tail[..1]);
            rest = &tail[2..];
            continue;
        }
        let end = tail.find('}')?;
        let field = &tail[1..end];
        let (name, spec) = field.split_once(':').unwrap_or((field, ""));
        // `string.Formatter` splits off a `!r` conversion, which nothing here reads.
        let name = name.split('!').next().unwrap_or(name);
        let up = match name {
            "parent" => 0,
            "ancestor" if spec.is_empty() => 0,
            "ancestor" => py::int_from_str(spec)
                .ok()
                .and_then(|n| usize::try_from(n).ok())?,
            _ => return None,
        };
        let folder = path.ancestors().nth(up + 1)?.file_name()?.to_string_lossy();
        out.push_str(&folder);
        rest = &tail[end + 1..];
    }
    out.push_str(rest);
    Some(out)
}

const DIGEST_LEN: usize = 16;
const SLUG_MAX_BYTES: usize = 60;
const SHARE_TOKEN_LEN: usize = 12;
const DECODE_BUDGET: usize = 1 << 16;

fn is_hex(s: &str) -> bool {
    s.bytes().all(|b| matches!(b, b'0'..=b'9' | b'a'..=b'f'))
}

/// `(slug, digest)` of `{date}--{slug}-{digest}.md`. `\d` in the date is any decimal digit.
fn day_file_parts(name: &str) -> Option<(&str, &str)> {
    let stem = name.strip_suffix(".md")?;
    let mut at = 0;
    for (i, c) in stem.chars().take(10).enumerate() {
        let fits = if i == 4 || i == 7 {
            c == '-'
        } else {
            py::decimal_digit(c).is_some()
        };
        if !fits {
            return None;
        }
        at += c.len_utf8();
    }
    let rest = stem.get(at..)?.strip_prefix("--")?;
    let cut = rest.len().checked_sub(DIGEST_LEN)?;
    let (slug, digest) = (rest.get(..cut)?.strip_suffix('-')?, rest.get(cut..)?);
    (!slug.is_empty() && !slug.contains('\n') && is_hex(digest)).then_some((slug, digest))
}

fn digest_of(namespace: &str) -> String {
    let mut hex = sha256_hex(namespace.as_bytes());
    hex.truncate(DIGEST_LEN);
    hex
}

/// The slug `day_file_name` writes for a namespace.
fn slug_of(namespace: &str) -> String {
    let safe: String = namespace
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || "._-".contains(c) {
                c
            } else {
                '-'
            }
        })
        .collect();
    let trimmed = safe.trim_matches('-');
    trimmed[..trimmed.len().min(SLUG_MAX_BYTES)]
        .trim_matches('-')
        .to_string()
}

/// `_decode_slug`: turns dashes back into colons, fewest first, until the digest matches.
fn decode_slug(slug: &str, digest: &str) -> Option<String> {
    const LEADS: [&str; 3] = ["", "-", ":"];
    const TRAILS: [&str; 7] = ["", "-", ":", "--", "-:", ":-", "::"];
    let dashes: Vec<usize> = slug.match_indices('-').map(|m| m.0).collect();
    let mut tried = 0;
    for turns in 0..=dashes.len() {
        let mut pick: Vec<usize> = (0..turns).collect();
        loop {
            let mut core = slug.as_bytes().to_vec();
            for &i in &pick {
                core[dashes[i]] = b':';
            }
            let core = String::from_utf8(core).ok()?;
            for lead in LEADS {
                for trail in TRAILS {
                    tried += 1;
                    if tried > DECODE_BUDGET {
                        return None;
                    }
                    let candidate = format!("{lead}{core}{trail}");
                    if digest_of(&candidate) == digest {
                        return Some(candidate);
                    }
                }
            }
            // The next combination in lexicographic order.
            let Some(i) = (0..turns)
                .rev()
                .find(|&i| pick[i] < dashes.len() - turns + i)
            else {
                break;
            };
            pick[i] += 1;
            for j in i + 1..turns {
                pick[j] = pick[j - 1] + 1;
            }
        }
    }
    None
}

/// `day_file_declaration`: the namespace a file's name declares, and whether it has the shape.
pub fn day_file_declaration(name: &str) -> (Option<String>, bool) {
    let mut owned = None;
    if let Some(stem) = name.strip_suffix(".md")
        && let Some(cut) = stem.len().checked_sub(SHARE_TOKEN_LEN)
        && let (Some(head), Some(token)) = (stem.get(..cut), stem.get(cut..))
        && is_hex(token)
        && let Some(day) = head.strip_suffix('-')
        && !day.is_empty()
        && !day.contains('\n')
    {
        owned = Some(format!("{day}.md"));
    }
    let name = owned.as_deref().unwrap_or(name);
    let Some((slug, digest)) = day_file_parts(name) else {
        return (None, false);
    };
    let decoded = decode_slug(slug, digest).filter(|ns| slug_of(ns) == slug && is_writable(ns));
    (decoded, true)
}

/// `is_consolidation_summary_file`.
pub fn is_consolidation_summary(name: &str) -> bool {
    let inner = || {
        let stem = name.strip_suffix(".md")?;
        let cut = stem.len().checked_sub(SHARE_TOKEN_LEN)?;
        let token = stem.get(cut..)?;
        let head = stem.get(..cut)?.strip_suffix('-')?;
        let run = head.trim_end_matches(|c| py::decimal_digit(c).is_some());
        let before = (run.len() < head.len()).then(|| run.strip_suffix("run"))??;
        let mut chars = before.chars();
        for i in 0..11 {
            let c = chars.next()?;
            let dash = i == 4 || i == 7 || i == 10;
            if if dash {
                c != '-'
            } else {
                py::decimal_digit(c).is_none()
            } {
                return None;
            }
        }
        let slug = chars.as_str();
        let safe = |c: char| c.is_ascii_alphanumeric() || "._-".contains(c);
        let fits =
            slug.is_empty() || (slug.len() > 1 && slug.ends_with('-') && slug.chars().all(safe));
        (is_hex(token) && fits).then_some(())
    };
    inner().is_some()
}

/// `_NamespaceTally`: what a run did to namespaces.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Tally {
    pub preserved_against_rules: usize,
    pub reassigned: usize,
    pub restored_from_name: usize,
    pub undecoded_names: usize,
    /// Files moved, by `(from, to)`.
    pub moves: BTreeMap<(String, String), usize>,
}

impl Tally {
    pub fn record(&mut self, decision: &Decision, written: bool) {
        if decision.undecoded_name {
            self.undecoded_names += usize::from(written);
            return;
        }
        match decision.reason {
            Reason::DeclaredByName => self.restored_from_name += usize::from(written),
            Reason::PreservedAgainstRules => self.preserved_against_rules += 1,
            Reason::Reassigned if written => {
                self.reassigned += 1;
                let target = stored_spelling(decision.target.as_deref());
                for old in decision.stored.iter().filter(|s| *s != target) {
                    *self
                        .moves
                        .entry((old.clone(), target.to_string()))
                        .or_default() += 1;
                }
            }
            _ => {}
        }
    }
}

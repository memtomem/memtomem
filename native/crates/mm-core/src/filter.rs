//! `NamespaceFilter`, `ScopeFilter` (memtomem.models), `SearchMetadataFilter` and
//! `parse_tag_filter` (memtomem.storage.base), and the argument checks of
//! `memtomem.services.search_service`. Parsing and matching live here; SQL lives in mm-store.

use std::collections::BTreeSet;
use std::fmt;

use crate::py;

/// `memtomem.constants.NON_SYSTEM_NAMESPACES`.
pub const NON_SYSTEM_NAMESPACES: &str = "!system";

/// The tiers of `TargetScope`, sorted.
pub const SCOPE_TIERS: [&str; 3] = ["project_local", "project_shared", "user"];

/// `InvalidNamespaceFilterError`, `InvalidScopeFilterError` or `InvalidTemporalBoundError`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct InvalidFilter(pub String);

impl fmt::Display for InvalidFilter {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for InvalidFilter {}

#[derive(Debug, Clone, Default, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct NamespaceFilter {
    pub namespaces: Vec<String>,
    pub pattern: Option<String>,
    pub exclude_prefixes: Vec<String>,
}

#[derive(Debug, Clone, Default, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct ScopeFilter {
    pub scopes: Vec<String>,
    pub pattern: Option<String>,
}

#[derive(Debug, Clone, Default, PartialEq, serde::Serialize, serde::Deserialize)]
pub struct SearchMetadataFilter {
    pub source_exact: Vec<String>,
    pub chunk_types: Vec<String>,
    /// UTC instants in the text form `utc_bound` produces.
    pub created_from: Option<String>,
    pub created_before: Option<String>,
    pub tags_any: Vec<String>,
}

fn comma_list(value: &str) -> Vec<String> {
    value
        .split(',')
        .map(|item| py::strip(item).to_owned())
        .collect()
}

fn listed_selector(shown: &str) -> InvalidFilter {
    InvalidFilter(format!(
        "namespace {shown} puts the '!system' selector in a list. Pass '!system' on its own to \
         select every non-system namespace, or list exact namespace names without it."
    ))
}

impl NamespaceFilter {
    fn default_search(system_prefixes: &[String]) -> Option<Self> {
        (!system_prefixes.is_empty()).then(|| NamespaceFilter {
            exclude_prefixes: system_prefixes.to_vec(),
            ..Self::default()
        })
    }

    /// `NamespaceFilter.parse` for a string or `None`.
    pub fn parse(
        value: Option<&str>,
        system_prefixes: &[String],
    ) -> Result<Option<Self>, InvalidFilter> {
        let Some(value) = value.filter(|&value| value != NON_SYSTEM_NAMESPACES) else {
            return Ok(Self::default_search(system_prefixes));
        };
        let listed = value.contains(',');
        let globbed = value.contains('*');
        if listed
            && comma_list(value)
                .iter()
                .any(|item| item == NON_SYSTEM_NAMESPACES)
        {
            return Err(listed_selector(&py::repr_str(value)));
        }
        if listed && globbed {
            return Err(InvalidFilter(format!(
                "namespace {} mixes a comma list with a glob, which cannot be expressed as one \
                 filter. Use either a comma list of exact names (\"work,personal\") or a single \
                 glob (\"proj:*\"), and issue one query per pattern when you need several.",
                py::repr_str(value)
            )));
        }
        Ok(Some(if globbed {
            NamespaceFilter {
                pattern: Some(value.to_owned()),
                ..Self::default()
            }
        } else if listed {
            NamespaceFilter {
                namespaces: comma_list(value),
                ..Self::default()
            }
        } else {
            NamespaceFilter {
                namespaces: vec![value.to_owned()],
                ..Self::default()
            }
        }))
    }

    /// `NamespaceFilter.parse` for a list of names.
    pub fn parse_list(
        value: &[String],
        system_prefixes: &[String],
    ) -> Result<Option<Self>, InvalidFilter> {
        if value.is_empty() {
            return Ok(Self::default_search(system_prefixes));
        }
        if value
            .iter()
            .any(|item| py::strip(item) == NON_SYSTEM_NAMESPACES)
        {
            return Err(listed_selector(&py::repr_str_list(value)));
        }
        Ok(Some(NamespaceFilter {
            namespaces: value.to_vec(),
            ..Self::default()
        }))
    }

    pub fn matches(&self, namespace: &str) -> bool {
        if !self.namespaces.is_empty() {
            return self.namespaces.iter().any(|name| name == namespace);
        }
        match self.pattern.as_deref() {
            Some(pattern) if !pattern.is_empty() => like_glob_matches(pattern, namespace),
            _ => !has_namespace_prefix(namespace, &self.exclude_prefixes),
        }
    }
}

impl ScopeFilter {
    /// `ScopeFilter.parse` for a string or `None`.
    pub fn parse(value: Option<&str>) -> Result<Option<Self>, InvalidFilter> {
        let Some(value) = value else { return Ok(None) };
        let listed = value.contains(',');
        let globbed = value.contains('*');
        if listed && globbed {
            return Err(InvalidFilter(format!(
                "scope {} mixes a comma list with a glob, which cannot be expressed as one \
                 filter. Use either a comma list (\"user,project_local\") or a single glob \
                 (\"project_*\").",
                py::repr_str(value)
            )));
        }
        Ok(Some(if globbed {
            ScopeFilter {
                pattern: Some(value.to_owned()),
                ..Self::default()
            }
        } else if listed {
            ScopeFilter {
                scopes: comma_list(value),
                ..Self::default()
            }
        } else {
            ScopeFilter {
                scopes: vec![value.to_owned()],
                ..Self::default()
            }
        }))
    }

    /// The filter's own clause only, not the project boundary the SQL wraps it in.
    pub fn matches(&self, scope: &str) -> bool {
        if !self.scopes.is_empty() {
            return self.scopes.iter().any(|name| name == scope);
        }
        match self.pattern.as_deref() {
            Some(pattern) if !pattern.is_empty() => like_glob_matches(pattern, scope),
            _ => true,
        }
    }

    pub fn reaches_project_tier(&self) -> bool {
        let empty = self.scopes.is_empty() && self.pattern.as_deref().unwrap_or("").is_empty();
        !empty
            && ["project_shared", "project_local"]
                .iter()
                .any(|tier| self.matches(tier))
    }
}

/// `has_namespace_prefix`.
pub fn has_namespace_prefix<S: AsRef<str>>(namespace: &str, prefixes: &[S]) -> bool {
    let name = namespace.as_bytes();
    prefixes.iter().any(|prefix| {
        let prefix = prefix.as_ref().as_bytes();
        name.get(..prefix.len())
            .is_some_and(|start| start.eq_ignore_ascii_case(prefix))
    })
}

/// `_like_glob_matches`: a user glob, compared as SQLite's `LIKE ? ESCAPE '\'` compares it once
/// `_` is escaped and `*` is `%`. A `%` the user typed is a wildcard too.
pub fn like_glob_matches(pattern: &str, value: &str) -> bool {
    enum Token {
        Any,
        One,
        Literal(char),
    }
    fn until_nul(s: &str) -> &str {
        s.split('\0').next().unwrap_or("")
    }
    let sql = until_nul(pattern)
        .replace('_', "\\_")
        .replace('*', "%")
        .to_ascii_lowercase();
    let mut tokens = Vec::new();
    let mut chars = sql.chars();
    while let Some(c) = chars.next() {
        tokens.push(match c {
            '\\' => match chars.next() {
                Some(escaped) => Token::Literal(escaped),
                None => return false,
            },
            '%' => Token::Any,
            '_' => Token::One,
            c => Token::Literal(c),
        });
    }
    let value: Vec<char> = until_nul(value)
        .chars()
        .map(|c| c.to_ascii_lowercase())
        .collect();
    // The last wildcard, and the value position it was first credited with: a dead end gives
    // that one wildcard one more character, so no input backtracks exponentially.
    let mut star = None;
    let (mut t, mut v) = (0, 0);
    while v < value.len() {
        match tokens.get(t) {
            Some(Token::One) => {
                t += 1;
                v += 1;
            }
            Some(Token::Literal(c)) if *c == value[v] => {
                t += 1;
                v += 1;
            }
            Some(Token::Any) => {
                star = Some((t, v));
                t += 1;
            }
            _ => {
                let Some((at, mark)) = star else { return false };
                star = Some((at, mark + 1));
                t = at + 1;
                v = mark + 1;
            }
        }
    }
    tokens[t..].iter().all(|token| matches!(token, Token::Any))
}

/// `parse_tag_filter`: sorted, without duplicates or empty segments.
pub fn parse_tag_filter(tag_filter: Option<&str>) -> Vec<String> {
    let tags: BTreeSet<&str> = tag_filter
        .unwrap_or("")
        .split(',')
        .map(py::strip)
        .filter(|tag| !tag.is_empty())
        .collect();
    tags.into_iter().map(str::to_owned).collect()
}

/// `validate_scope_vocabulary`: the value to search with, stripped, or `None` for no filter.
pub fn validate_scope_vocabulary(scope: Option<&str>) -> Result<Option<&str>, InvalidFilter> {
    let Some(scope) = scope.map(py::strip).filter(|scope| !scope.is_empty()) else {
        return Ok(None);
    };
    let parsed = ScopeFilter::parse(Some(scope))?.unwrap_or_default();
    let tiers = SCOPE_TIERS.join(", ");
    if scope.contains('\0') {
        return Err(InvalidFilter(format!(
            "scope {} contains a NUL character, which no scope tier does. Use one or more of \
             {tiers}, or a glob (\"project_*\").",
            py::repr_str(scope)
        )));
    }
    if parsed.pattern.is_some() {
        if !SCOPE_TIERS.iter().any(|tier| parsed.matches(tier)) {
            return Err(InvalidFilter(format!(
                "scope {} matches no scope tier. Patterns are matched against {tiers}.",
                py::repr_str(scope)
            )));
        }
        return Ok(Some(scope));
    }
    let unknown: BTreeSet<&str> = parsed
        .scopes
        .iter()
        .map(String::as_str)
        .filter(|value| !SCOPE_TIERS.contains(value))
        .collect();
    if !unknown.is_empty() {
        let unknown: Vec<_> = unknown.into_iter().map(py::repr_str).collect();
        return Err(InvalidFilter(format!(
            "scope {} is not a scope tier. Use one or more of {tiers}, or a glob (\"project_*\").",
            unknown.join(", ")
        )));
    }
    Ok(Some(scope))
}

/// `parse_as_of_bound`: a `YYYY-MM-DD` or `YYYY-QN` bound as unix seconds.
pub fn parse_as_of_bound(as_of: Option<&str>) -> Result<Option<i64>, InvalidFilter> {
    let Some(as_of) = as_of else { return Ok(None) };
    match parse_validity_bound(as_of, false) {
        Some(bound) => Ok(Some(bound)),
        None => Err(InvalidFilter(format!(
            "invalid as_of value '{as_of}'. Accepted formats: 'YYYY-MM-DD' (date) or 'YYYY-QN' \
             (quarter, N in 1-4)."
        ))),
    }
}

/// `memtomem.chunking.markdown._parse_validity_bound`: the first second of the day or quarter,
/// or with `upper` its last.
pub fn parse_validity_bound(value: &str, upper: bool) -> Option<i64> {
    // `$` also matches before one newline at the end, and `\d` reads digits of any script.
    let value: Vec<char> = value.strip_suffix('\n').unwrap_or(value).chars().collect();
    let number = |digits: &[char]| {
        digits
            .iter()
            .try_fold(0, |n, &c| Some(n * 10 + i64::from(py::decimal_digit(c)?)))
    };
    let (first, next) = match value.as_slice() {
        [y @ .., '-', m1, m2, '-', d1, d2] if y.len() == 4 => {
            let (year, month, day) = (number(y)?, number(&[*m1, *m2])?, number(&[*d1, *d2])?);
            if !(1..=12).contains(&month) || day < 1 {
                return None;
            }
            let after = if month == 12 {
                days(year + 1, 1)
            } else {
                days(year, month + 1)
            };
            let first = days(year, month) + day - 1;
            if first >= after {
                return None;
            }
            (first, first + 1)
        }
        [y @ .., '-', 'Q', quarter @ '1'..='4'] if y.len() == 4 => {
            let year = number(y)?;
            let month = i64::from(*quarter as u32 - '1' as u32) * 3 + 1;
            let next = if month == 10 {
                days(year + 1, 1)
            } else {
                days(year, month + 3)
            };
            (days(year, month), next)
        }
        _ => return None,
    };
    if first < days(1, 1) {
        return None;
    }
    Some(if upper {
        next * 86_400 - 1
    } else {
        first * 86_400
    })
}

/// Days from 1970-01-01 to the first of the month in the proleptic Gregorian calendar.
fn days(year: i64, month: i64) -> i64 {
    let year = if month <= 2 { year - 1 } else { year };
    let era = year.div_euclid(400);
    let year_of_era = year.rem_euclid(400);
    let day_of_year = (153 * ((month + 9) % 12) + 2) / 5;
    let day_of_era = year_of_era * 365 + year_of_era / 4 - year_of_era / 100 + day_of_year;
    era * 146_097 + day_of_era - 719_468
}

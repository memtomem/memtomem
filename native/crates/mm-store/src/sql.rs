//! WHERE fragments: `sqlite_scope.py`, `sqlite_visibility.py`, `namespace_sql` and the metadata
//! filter. The scope-context, source-hold and withheld fragments are the security boundary: every
//! statement that returns a chunk to a search carries them.

use mm_core::filter::{NamespaceFilter, ScopeFilter, SearchMetadataFilter};
use mm_core::py;
use mm_core::sources::{escape_like, norm_path};
use rusqlite::types::{Assign, ToSql, Value};
use rusqlite::vtab::array::Array;

/// A fragment and its parameters, in order.
#[derive(Debug, Clone, Default, PartialEq)]
pub struct Frag {
    pub sql: String,
    pub params: Vec<Value>,
}

impl Frag {
    fn new(sql: impl Into<String>, params: Vec<Value>) -> Self {
        Self {
            sql: sql.into(),
            params,
        }
    }
}

/// What a retrieval is restricted to. The scope context applies even when every field is empty.
#[derive(Debug, Clone, Copy, Default)]
pub struct Filters<'a> {
    pub namespace: Option<&'a NamespaceFilter>,
    pub scope: Option<&'a ScopeFilter>,
    /// `str(project_context_root)`; `None` means outside every project.
    pub project_root: Option<&'a str>,
    pub metadata: Option<&'a SearchMetadataFilter>,
    pub source_filter: Option<&'a str>,
}

/// A bound value or a list for `rarray(?)`, which can only be bound by value.
pub(crate) enum Arg<'a> {
    One(&'a Value),
    Many(Array),
}

impl ToSql for Arg<'_> {
    fn to_sql(&self, to: Assign) -> rusqlite::Result<()> {
        match self {
            Self::One(value) => value.to_sql(to),
            Self::Many(list) => list.to_sql(to),
        }
    }

    fn into_sql(self, to: Assign) -> rusqlite::Result<()> {
        match self {
            Self::One(value) => value.to_sql(to),
            Self::Many(list) => list.into_sql(to),
        }
    }
}

/// `list` for a leading `rarray(?)`, then the values.
pub(crate) fn args<'a>(
    list: Array,
    values: &'a [Value],
) -> rusqlite::ParamsFromIter<impl Iterator<Item = Arg<'a>>> {
    rusqlite::params_from_iter(std::iter::once(Arg::Many(list)).chain(values.iter().map(Arg::One)))
}

fn texts(values: &[String]) -> Vec<Value> {
    values.iter().cloned().map(Value::Text).collect()
}

/// `placeholders`.
pub(crate) fn marks(n: usize) -> String {
    vec!["?"; n].join(",")
}

/// A JSON array of strings, for `json_each(?)`.
pub(crate) fn json_list(values: &[String]) -> Value {
    let mut out = String::from("[");
    for (i, value) in values.iter().enumerate() {
        if i > 0 {
            out.push(',');
        }
        py::push_json_str(&mut out, value, false);
    }
    out.push(']');
    Value::Text(out)
}

fn like_glob(pattern: &str) -> Value {
    Value::Text(pattern.replace('_', "\\_").replace('*', "%"))
}

/// `namespace_sql`; empty when the filter selects nothing in particular.
pub fn namespace(ns: &NamespaceFilter, alias: &str) -> Frag {
    let col = format!("{alias}namespace");
    if !ns.namespaces.is_empty() {
        return Frag::new(
            format!("{col} IN ({})", marks(ns.namespaces.len())),
            texts(&ns.namespaces),
        );
    }
    if let Some(pattern) = ns.pattern.as_deref().filter(|p| !p.is_empty()) {
        return Frag::new(
            format!("{col} LIKE ? ESCAPE '\\'"),
            vec![like_glob(pattern)],
        );
    }
    not_prefixed(&ns.exclude_prefixes, &col)
}

fn not_prefixed(prefixes: &[String], col: &str) -> Frag {
    Frag::new(
        vec![format!("{col} NOT LIKE ? ESCAPE '\\'"); prefixes.len()].join(" AND "),
        prefixes.iter().map(|p| prefix_pattern(p)).collect(),
    )
}

pub(crate) fn prefix_pattern(prefix: &str) -> Value {
    Value::Text(format!("{}%", escape_like(prefix)))
}

fn scope_clause(filter: &ScopeFilter, a: &str) -> Option<Frag> {
    if !filter.scopes.is_empty() {
        return Some(Frag::new(
            format!("{a}scope IN ({})", marks(filter.scopes.len())),
            texts(&filter.scopes),
        ));
    }
    let pattern = filter.pattern.as_deref().filter(|p| !p.is_empty())?;
    Some(Frag::new(
        format!("{a}scope LIKE ? ESCAPE '\\'"),
        vec![like_glob(pattern)],
    ))
}

/// `scope_context_sql`: never empty.
pub fn scope_context(filter: Option<&ScopeFilter>, project_root: Option<&str>, a: &str) -> Frag {
    let boundary = match project_root {
        Some(root) => Frag::new(
            format!("({a}scope = 'user' OR {a}project_root = ?)"),
            vec![Value::Text(root.to_owned())],
        ),
        None => Frag::new(format!("{a}scope = 'user'"), vec![]),
    };
    let Some(mut chosen) = filter.and_then(|f| scope_clause(f, a)) else {
        return boundary;
    };
    if project_root.is_none() {
        return chosen;
    }
    chosen.sql = format!("({} AND {})", chosen.sql, boundary.sql);
    chosen.params.extend(boundary.params);
    chosen
}

/// `scope_sort_priority_case`.
pub fn scope_priority(a: &str) -> String {
    format!("CASE {a}scope WHEN 'project_local' THEN 0 WHEN 'project_shared' THEN 1 ELSE 2 END")
}

pub(crate) fn policy_parent(path: &str) -> String {
    format!("substr({path}, 1, length({path}) - length('.consolidated.md'))")
}

/// `_visible_source_sql`: rows of a held or pending source, and summaries of one, are hidden.
pub fn visible_source(alias: &str) -> String {
    let unheld = |path: &str| {
        format!(
            "NOT EXISTS (SELECT 1 FROM held_sources h WHERE h.source_file={path}) \
             AND NOT EXISTS (SELECT 1 FROM pending_source_checks p WHERE p.source_file={path})"
        )
    };
    let source = format!("{alias}source_file");
    format!(
        "({} AND ({alias}origin IS NULL OR {alias}origin <> 'consolidation_policy' OR ({})))",
        unheld(&source),
        unheld(&policy_parent(&source))
    )
}

/// `visible_path_sql`: whether the Sources tree lists the path the SQL expression gives.
pub fn visible_path(path: &str) -> String {
    let parent = policy_parent(path);
    format!(
        "(NOT EXISTS (SELECT 1 FROM held_sources h WHERE h.source_file={path}) \
         AND NOT EXISTS (SELECT 1 FROM pending_source_checks p WHERE p.source_file={path}) \
         AND NOT (EXISTS (SELECT 1 FROM chunks o WHERE o.source_file={path} \
         AND o.origin='consolidation_policy') \
         AND (EXISTS (SELECT 1 FROM held_sources h WHERE h.source_file={parent}) \
         OR EXISTS (SELECT 1 FROM pending_source_checks p WHERE p.source_file={parent}))))"
    )
}

/// `_not_withheld_sql`: rows whose source a redaction hold covers.
pub fn not_withheld(alias: &str) -> String {
    let withheld = |path: &str| {
        format!(
            "EXISTS (SELECT 1 FROM held_sources w WHERE w.source_file={path} \
             AND w.reason='redaction_blocked')"
        )
    };
    let source = format!("{alias}source_file");
    format!(
        "(NOT {} AND ({alias}origin IS NULL OR {alias}origin <> 'consolidation_policy' \
         OR NOT {}))",
        withheld(&source),
        withheld(&policy_parent(&source))
    )
}

/// `_tags_any_sql`, for one bound JSON array.
pub fn tags_any(a: &str) -> String {
    format!(
        "CASE WHEN json_valid({a}tags) THEN json_type({a}tags) = 'array' AND EXISTS (\
         SELECT 1 FROM json_each({a}tags) AS ct \
         WHERE ct.value IN (SELECT wt.value FROM json_each(?) AS wt)) ELSE 0 END"
    )
}

/// `_metadata_filter_sql`; `with_tags` is off where tags are matched after the read.
pub fn metadata(filter: &SearchMetadataFilter, a: &str, with_tags: bool) -> Frag {
    let mut terms: Vec<String> = Vec::new();
    let mut params: Vec<Value> = Vec::new();
    if with_tags && !filter.tags_any.is_empty() {
        terms.push(format!("({})", tags_any(a)));
        params.push(json_list(&filter.tags_any));
    }
    if !filter.source_exact.is_empty() {
        terms.push(format!(
            "{a}source_file IN (SELECT value FROM json_each(?))"
        ));
        let sources: Vec<String> = filter.source_exact.iter().map(|s| norm_path(s)).collect();
        params.push(json_list(&sources));
    }
    if !filter.chunk_types.is_empty() {
        terms.push(format!(
            "{a}chunk_type IN ({})",
            marks(filter.chunk_types.len())
        ));
        params.extend(texts(&filter.chunk_types));
    }
    if let Some(from) = &filter.created_from {
        terms.push(format!("{a}created_at >= ?"));
        params.push(Value::Text(from.clone()));
    }
    if let Some(before) = &filter.created_before {
        terms.push(format!("{a}created_at < ?"));
        params.push(Value::Text(before.clone()));
    }
    Frag::new(terms.join(" AND "), params)
}

/// The predicate every ranked row passes, on `chunks c`. The source filter and the tags are
/// terms of BM25 only: in the dense leg they would shorten a KNN attempt and drive a larger one.
pub fn ranked_predicate(f: &Filters, lexical: bool) -> Frag {
    let mut terms: Vec<String> = Vec::new();
    let mut params: Vec<Value> = Vec::new();
    let mut push = |frag: Frag, wrap: bool| {
        if !frag.sql.is_empty() {
            terms.push(if wrap {
                format!("({})", frag.sql)
            } else {
                frag.sql
            });
            params.extend(frag.params);
        }
    };
    if let Some(ns) = f.namespace {
        push(namespace(ns, "c."), false);
    }
    push(scope_context(f.scope, f.project_root, "c."), true);
    if let Some(meta) = f.metadata {
        push(metadata(meta, "c.", lexical), true);
    }
    if let Some(source) = f.source_filter.filter(|s| lexical && !s.is_empty()) {
        push(
            Frag::new(
                "memtomem_source_match(?, c.source_file) = 1",
                vec![Value::Text(source.to_owned())],
            ),
            false,
        );
    }
    push(Frag::new(visible_source("c."), vec![]), false);
    Frag::new(terms.join(" AND "), params)
}

/// `neighbor_visibility_sql`: which rows of a file count towards a hit's position and total.
pub fn neighbor_visibility(
    ns: Option<&NamespaceFilter>,
    system_prefixes: &[String],
    scope: Option<&ScopeFilter>,
    project_root: Option<&str>,
    as_of_unix: Option<i64>,
) -> Frag {
    let mut terms: Vec<String> = Vec::new();
    let mut params: Vec<Value> = Vec::new();
    if !system_prefixes.is_empty() {
        let plain = not_prefixed(system_prefixes, "namespace");
        params.extend(plain.params);
        match ns {
            None => terms.push(format!("({})", plain.sql)),
            Some(ns) => {
                let named = namespace(ns, "");
                let named_sql = if named.sql.is_empty() {
                    "1 = 1".to_owned()
                } else {
                    format!("({})", named.sql)
                };
                terms.push(format!("(({}) OR {named_sql})", plain.sql));
                params.extend(named.params);
            }
        }
    }
    let boundary = scope_context(None, project_root, "");
    match scope
        .and_then(|f| scope_clause(f, ""))
        .filter(|_| project_root.is_none())
    {
        Some(widened) => {
            terms.push(format!("({} OR {})", boundary.sql, widened.sql));
            params.extend(widened.params);
        }
        None => {
            terms.push(boundary.sql);
            params.extend(boundary.params);
        }
    }
    if let Some(at) = as_of_unix {
        terms.push(
            "((valid_from_unix IS NULL OR valid_from_unix <= ?) \
             AND (valid_to_unix IS NULL OR valid_to_unix >= ?))"
                .into(),
        );
        params.extend([Value::Integer(at), Value::Integer(at)]);
    }
    Frag::new(terms.join(" AND "), params)
}

//! `memtomem.search.visibility`: which chunks reached by adjacency a caller may see.

use mm_core::filter::{NamespaceFilter, ScopeFilter, has_namespace_prefix};
use mm_core::model::{Chunk, ChunkMetadata};

/// `chunk_valid_at`: inclusive on both ends; an absent bound does not limit.
pub(crate) fn valid_at(meta: &ChunkMetadata, at: i64) -> bool {
    meta.valid_from_unix.is_none_or(|from| from <= at)
        && meta.valid_to_unix.is_none_or(|to| at <= to)
}

/// `chunk_in_scope_boundary`.
fn in_boundary(meta: &ChunkMetadata, project_root: Option<&str>) -> bool {
    meta.scope == "user" || (project_root.is_some() && meta.project_root.as_deref() == project_root)
}

/// `_scope_visible`: an explicit filter admits other projects' rows only outside every project.
fn scope_visible(
    meta: &ChunkMetadata,
    filter: Option<&ScopeFilter>,
    project_root: Option<&str>,
) -> bool {
    if in_boundary(meta, project_root) {
        return true;
    }
    let named = filter
        .filter(|f| !f.scopes.is_empty() || f.pattern.as_ref().is_some_and(|p| !p.is_empty()));
    named.is_some_and(|f| f.matches(&meta.scope)) && project_root.is_none()
}

/// `neighbor_visible`: naming a namespace or a scope shows its neighbours, and hides none.
pub(crate) fn neighbor_visible(
    chunk: &Chunk,
    ns: Option<&NamespaceFilter>,
    system_prefixes: &[String],
    scope: Option<&ScopeFilter>,
    project_root: Option<&str>,
    as_of_unix: i64,
) -> bool {
    let meta = &chunk.metadata;
    let system = has_namespace_prefix(&meta.namespace, system_prefixes);
    (!system || ns.is_some_and(|f| f.matches(&meta.namespace)))
        && scope_visible(meta, scope, project_root)
        && valid_at(meta, as_of_unix)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn chunk(scope: &str, root: Option<&str>, namespace: &str) -> Chunk {
        Chunk {
            metadata: ChunkMetadata {
                scope: scope.into(),
                project_root: root.map(String::from),
                namespace: namespace.into(),
                valid_to_unix: Some(10),
                ..Default::default()
            },
            ..Default::default()
        }
    }

    #[test]
    fn each_axis_hides_on_its_own() {
        let system = ["archive:".to_owned()];
        let see = |c: &Chunk, root, at| neighbor_visible(c, None, &system, None, root, at);
        assert!(see(&chunk("user", None, "notes"), None, 10));
        assert!(!see(&chunk("user", None, "Archive:x"), None, 10));
        assert!(!see(&chunk("user", None, "notes"), None, 11));
        assert!(!see(
            &chunk("project_shared", Some("/a"), "notes"),
            None,
            10
        ));
        assert!(!see(
            &chunk("project_shared", Some("/a"), "notes"),
            Some("/b"),
            10
        ));
        assert!(see(
            &chunk("project_shared", Some("/a"), "notes"),
            Some("/a"),
            10
        ));
    }

    #[test]
    fn a_scope_filter_opens_other_projects_only_from_outside() {
        let filter = ScopeFilter {
            pattern: Some("project_*".into()),
            ..Default::default()
        };
        let other = chunk("project_local", Some("/a"), "notes");
        assert!(neighbor_visible(&other, None, &[], Some(&filter), None, 0));
        assert!(!neighbor_visible(
            &other,
            None,
            &[],
            Some(&filter),
            Some("/b"),
            0
        ));
        let empty = ScopeFilter::default();
        assert!(!neighbor_visible(&other, None, &[], Some(&empty), None, 0));
    }
}

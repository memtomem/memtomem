//! The near-duplicate warning (`nearest_stored_neighbours` and `_is_repost`).

use super::Adder;
use super::entry::{after_untagged_header, split_leading_h2};
use mm_core::filter::NamespaceFilter;
use mm_core::isotime::now_unix;
use mm_core::model::{Chunk, SearchResult};
use mm_core::py;
use mm_store::{Filters, KnnRequest, StoreResult};
use std::path::Path;

/// On the store's dense score, `1/(1+L2)`: a cosine of about 0.984 between unit vectors.
const NEAR_COPY: f64 = 0.85;
/// At most this many of the write's own chunks look for neighbours.
const PROBES: usize = 8;
const PER_PROBE: usize = 3;
const POOL_CAP: usize = 200;
const SHOWN: usize = 3;

impl Adder<'_> {
    /// Up to three stored chunks that say what `content` says, best first.
    pub(super) fn similar(
        &self,
        content: &str,
        own: &[String],
        project: Option<&Path>,
    ) -> Result<Vec<(f64, String)>, String> {
        let neighbours = self
            .neighbours(own, project)
            .map_err(|error| error.to_string())?;
        let mut body = py::strip(content);
        if body.starts_with("## ") {
            body = split_leading_h2(body).1;
        }
        let mut out = Vec::new();
        for found in neighbours {
            if found.score >= NEAR_COPY
                || self
                    .is_repost(&found.chunk, body)
                    .map_err(|error| error.to_string())?
            {
                out.push((found.score, found.chunk.content));
                if out.len() == SHOWN {
                    break;
                }
            }
        }
        Ok(out)
    }

    fn neighbours(&self, own: &[String], project: Option<&Path>) -> StoreResult<Vec<SearchResult>> {
        if own.is_empty() || !self.store.dense_enabled() {
            return Ok(Vec::new());
        }
        let probes = &own[..own.len().min(PROBES)];
        let vectors = self.store.embeddings(probes)?;
        let namespaces = NamespaceFilter {
            exclude_prefixes: self.config.search.system_namespace_prefixes.clone(),
            ..NamespaceFilter::default()
        };
        let project = project.map(|root| root.to_string_lossy());
        let now = now_unix();
        let mut best: Vec<SearchResult> = Vec::new();
        for probe in probes {
            let Some(embedding) = vectors.get(probe) else {
                continue;
            };
            let pool = PER_PROBE + own.len();
            let wider = Some((pool * 4).min(POOL_CAP)).filter(|wider| *wider > pool);
            let mut eligible = Vec::new();
            for top_k in [Some(pool), wider].into_iter().flatten() {
                let found = self.store.dense_search(&KnnRequest {
                    embedding,
                    top_k,
                    filters: Filters {
                        namespace: Some(&namespaces),
                        project_root: project.as_deref(),
                        ..Filters::default()
                    },
                    exhaustive: false,
                    escalate: true,
                    probe: None,
                })?;
                let full = found.len() >= top_k;
                eligible = found;
                eligible.retain(|r| !own.contains(&r.chunk.id) && valid_at(&r.chunk, now));
                if !full || eligible.len() >= PER_PROBE {
                    break;
                }
            }
            for found in eligible.into_iter().take(PER_PROBE) {
                match best.iter_mut().find(|b| b.chunk.id == found.chunk.id) {
                    Some(seen) if found.score > seen.score => *seen = found,
                    Some(_) => {}
                    None => best.push(found),
                }
            }
        }
        best.sort_by(|a, b| b.score.total_cmp(&a.score));
        Ok(best)
    }

    /// `_is_repost`: the same body as one whole entry, whatever its title.
    fn is_repost(&self, chunk: &Chunk, body: &str) -> StoreResult<bool> {
        if body.is_empty() || after_untagged_header(&chunk.content) != Some(body) {
            return Ok(false);
        }
        let source = &chunk.metadata.source_file;
        let windows = self.store.context_windows(
            source,
            std::slice::from_ref(&chunk.id),
            1,
            None,
            &[],
            None,
            None,
            None,
            true,
        )?;
        let Some(Some(window)) = windows.get(&chunk.id) else {
            return Ok(false);
        };
        let Some(next) = window.after.first() else {
            return Ok(true);
        };
        let headings = &next.metadata.heading_hierarchy;
        let opens_entry = match headings.last_for("startswith")? {
            Some(heading) => heading.starts_with("## "),
            None => false,
        };
        if !opens_entry {
            return Ok(false);
        }
        if after_untagged_header(&next.content).is_some() {
            return Ok(true);
        }
        // A tagged entry's header is not in its chunk; a tag of its own marks where it begins.
        Ok(next.metadata.tags.adds_to(&chunk.metadata.tags)?)
    }
}

fn valid_at(chunk: &Chunk, now: i64) -> bool {
    let meta = &chunk.metadata;
    meta.valid_from_unix.is_none_or(|from| from <= now)
        && meta.valid_to_unix.is_none_or(|to| now <= to)
}

//! Which queries an English-only reranker is given (`search/reranker/language.py`).

use crate::config::RerankSettings;
use crate::scripts_table::{GREEK, OTHER};
use unicode_normalization::UnicodeNormalization;

/// Models whose publishers describe them as English. FastEmbed ids fold case; the others do not.
const ENGLISH_ONLY: &[(&str, &[&str])] = &[
    (
        "fastembed",
        &[
            "xenova/ms-marco-minilm-l-6-v2",
            "xenova/ms-marco-minilm-l-12-v2",
            "jinaai/jina-reranker-v1-tiny-en",
            "jinaai/jina-reranker-v1-turbo-en",
        ],
    ),
    (
        "local",
        &[
            "cross-encoder/ms-marco-MiniLM-L-6-v2",
            "cross-encoder/ms-marco-MiniLM-L-12-v2",
        ],
    ),
    ("cohere", &["rerank-english-v3.0"]),
];

pub fn is_english_only(settings: &RerankSettings) -> bool {
    let provider = settings.provider.to_lowercase();
    let folded = settings.model.to_lowercase();
    let model = if provider == "fastembed" {
        folded.as_str()
    } else {
        settings.model.as_str()
    };
    ENGLISH_ONLY
        .iter()
        .any(|(name, models)| *name == provider && models.contains(&model))
}

fn within(table: &[(u32, u32)], c: char) -> bool {
    let code = u32::from(c);
    let after = table.partition_point(|(first, _)| *first <= code);
    after > 0 && code <= table[after - 1].1
}

/// Whether `text` holds a word in a script other than Latin. One Greek letter is notation in an
/// English query, so Greek counts from two in a row; any other script counts at once.
fn has_foreign_text(text: &str) -> bool {
    let mut greek = 0;
    text.nfkc().any(|c| {
        greek = if within(GREEK, c) { greek + 1 } else { 0 };
        greek >= 2 || within(OTHER, c)
    })
}

/// A model that is not known to be English-only is trusted with every query.
pub fn reranker_reads_query(settings: &RerankSettings, query: &str) -> bool {
    !(is_english_only(settings) && has_foreign_text(query))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn notation_is_not_a_language() {
        assert!(!has_foreign_text("50 µs λ don\u{2bc}t café"));
        assert!(has_foreign_text("λόγος"));
        assert!(has_foreign_text("cache 키"));
        assert!(has_foreign_text("ｶ"));
        assert!(has_foreign_text("кэш"));
    }

    #[test]
    fn only_listed_models_skip_a_query() {
        let mut settings = RerankSettings::default();
        assert!(!reranker_reads_query(&settings, "검색"));
        assert!(reranker_reads_query(&settings, "search"));
        settings.model = crate::catalog::GTE_RERANKER.into();
        assert!(reranker_reads_query(&settings, "검색"));
    }
}

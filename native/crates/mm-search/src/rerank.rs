//! The cross-encoder stage's interface, implemented by mm-embed, and the query-language rule of
//! `search/reranker/language.py`.

use std::time::Duration;

use mm_core::model::SearchResult;
use unicode_normalization::UnicodeNormalization;

use crate::config::RerankSection;
use crate::letter_tables::{GREEK, LATIN};

#[derive(Debug)]
pub enum RerankError {
    /// No answer within the time given.
    Timeout,
    /// Any other failure; the search keeps the fused order.
    Failed(String),
}

pub trait Reranker: Send + Sync {
    /// The results re-scored, sorted, cut to `top_k` and marked `source: "reranked"`. A provider
    /// that gives up quietly returns them unmarked, and the score scale then stays as it was.
    fn rerank(
        &self,
        query: &str,
        results: Vec<SearchResult>,
        top_k: i64,
        timeout: Duration,
    ) -> Result<Vec<SearchResult>, RerankError>;
}

/// `is_english_only`.
fn english_only(cfg: &RerankSection) -> bool {
    let provider = cfg.provider.to_lowercase();
    match provider.as_str() {
        "fastembed" => matches!(
            cfg.model.to_lowercase().as_str(),
            "xenova/ms-marco-minilm-l-6-v2"
                | "xenova/ms-marco-minilm-l-12-v2"
                | "jinaai/jina-reranker-v1-tiny-en"
                | "jinaai/jina-reranker-v1-turbo-en"
        ),
        "local" => matches!(
            cfg.model.as_str(),
            "cross-encoder/ms-marco-MiniLM-L-6-v2" | "cross-encoder/ms-marco-MiniLM-L-12-v2"
        ),
        "cohere" => cfg.model == "rerank-english-v3.0",
        _ => false,
    }
}

fn within(table: &[(u32, u32)], c: char) -> bool {
    let c = c as u32;
    let after = table.partition_point(|(lo, _)| *lo <= c);
    after > 0 && c <= table[after - 1].1
}

/// `_has_foreign_text`: a word in a script other than Latin. One Greek letter is notation.
fn has_foreign_text(text: &str) -> bool {
    let mut greek = 0;
    for c in text.nfkc() {
        if c.is_ascii() || within(&LATIN, c) || !is_plain_letter(c) {
            greek = 0;
        } else if within(&GREEK, c) {
            greek += 1;
            if greek >= 2 {
                return true;
            }
        } else {
            return true;
        }
    }
    false
}

/// `c.isalpha()` outside category Lm.
fn is_plain_letter(c: char) -> bool {
    use fancy_regex::Regex;
    use std::sync::LazyLock;
    static LETTER: LazyLock<Option<Regex>> =
        LazyLock::new(|| Regex::new(r"[\p{Ll}\p{Lu}\p{Lt}\p{Lo}&&\p{age:15.1}]").ok());
    LETTER
        .as_ref()
        .is_some_and(|re| re.is_match(&c.to_string()).unwrap_or(false))
}

/// `reranker_reads_query`: an English-only model is not given a query in another script.
pub fn reads_query(cfg: &RerankSection, query: &str) -> bool {
    !(english_only(cfg) && has_foreign_text(query))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scripts() {
        for (text, foreign) in [
            ("cache λ 50 µs", false),
            ("λόγος", true),
            ("naïve café", false),
            ("캐시", true),
            ("cache 無", true),
            ("don\u{2bc}t", false),
            ("12:30 – ok", false),
        ] {
            assert_eq!(has_foreign_text(text), foreign, "{text}");
        }
    }
}

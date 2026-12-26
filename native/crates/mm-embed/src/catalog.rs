//! The local models the native program loads: which files, how they are pinned, and how the
//! output becomes a vector or a score.
//!
//! Python source: `embedding/{aliases,profiles,embeddinggemma,gte_reranker}.py` and the FastEmbed
//! 0.9.1 catalogs. A FastEmbed model that is not listed here is handed to the Python program.

use crate::pool::Pooling;

pub const E5_MODEL: &str = "intfloat/multilingual-e5-small";
pub const E5_REVISION: &str = "614241f622f53c4eeff9890bdc4f31cfecc418b3";
pub const E5_TOKENIZER_SHA256: &str =
    "0b44a9d7b51c3c62626640cda0e2c2f70fdacdc25bbbd68038369d14ebdf4c39"; // gitleaks:allow
pub const BGE_M3_MODEL: &str = "BAAI/bge-m3";
pub const EMBEDDINGGEMMA2_MODEL: &str = "onnx-community/embeddinggemma-2-ONNX";
pub const EMBEDDINGGEMMA2_REVISION: &str = "daa72c51243991dfcaf9f9137d2c573d8f7790c0";
pub const EMBEDDINGGEMMA2_TOKENIZER_SHA256: &str =
    "4d777ef5bdc1aa36227abdfb77c3e49e7b9c892d16e1b6bda41c393504828be4"; // gitleaks:allow
pub const GTE_RERANKER: &str = "onnx-community/gte-multilingual-reranker-base";

/// One file of a model repository, with its SHA-256 when memtomem pins it.
pub type File = (&'static str, Option<&'static str>);

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct ModelFiles {
    pub repo: &'static str,
    /// `None` follows the repository's `main`, as FastEmbed does for its own catalog.
    pub revision: Option<&'static str>,
    pub graph: &'static str,
    /// Weights stored outside the graph file.
    pub external: Option<&'static str>,
    pub files: &'static [File],
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct EmbedderSpec {
    pub id: &'static str,
    pub dimension: usize,
    pub files: ModelFiles,
    pub pooling: Pooling,
    /// `None` reads the graph's first output.
    pub output: Option<&'static str>,
    pub query_prefix: &'static str,
    pub document_prefix: &'static str,
    /// Empty image, video and audio inputs the graph requires.
    pub modalities: bool,
    pub tokenizer: TokenizerSource,
}

/// Where the length limit and padding come from.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TokenizerSource {
    /// FastEmbed's `load_tokenizer`: `tokenizer_config.json` decides.
    Config,
    /// EmbeddingGemma 2 declares no usable limit.
    Fixed {
        max_length: usize,
        pad_token: &'static str,
    },
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub struct RerankerSpec {
    pub id: &'static str,
    pub files: ModelFiles,
}

/// Files a model may do without: FastEmbed reads them only when they exist.
pub fn is_optional(name: &str) -> bool {
    matches!(name, "config.json" | "special_tokens_map.json")
}

const E5: EmbedderSpec = EmbedderSpec {
    id: E5_MODEL,
    dimension: 384,
    files: ModelFiles {
        repo: E5_MODEL,
        revision: Some(E5_REVISION),
        graph: "onnx/model.onnx",
        external: None,
        files: &[
            (
                "onnx/model.onnx",
                Some("ca456c06b3a9505ddfd9131408916dd79290368331e7d76bb621f1cba6bc8665"),
            ),
            (
                "config.json",
                Some("69137736cab8b8903a07fe8afaafdda25aac55415a12a55d1bffa9f581abf959"),
            ),
            ("tokenizer.json", Some(E5_TOKENIZER_SHA256)),
            (
                "tokenizer_config.json",
                Some("a1d6bc8734a6f635dc158508bef000f8e2e5a759c7d92f984b2c86e5ff53425b"),
            ), // gitleaks:allow
            (
                "special_tokens_map.json",
                Some("d05497f1da52c5e09554c0cd874037a083e1dc1b9cfd48034d1c717f1afc07a7"),
            ), // gitleaks:allow
        ],
    },
    pooling: Pooling::Mean,
    output: None,
    query_prefix: "query: ",
    document_prefix: "passage: ",
    modalities: false,
    tokenizer: TokenizerSource::Config,
};

const MINILM: EmbedderSpec = EmbedderSpec {
    id: "sentence-transformers/all-MiniLM-L6-v2",
    files: ModelFiles {
        repo: "qdrant/all-MiniLM-L6-v2-onnx",
        revision: Some("5f1b8cd78bc4fb444dd171e59b18f3a3af89a079"),
        graph: "model.onnx",
        external: None,
        files: &[
            (
                "model.onnx",
                Some("bbd7b466f6d58e646fdc2bd5fd67b2f5e93c0b687011bd4548c420f7bd46f0c5"),
            ),
            (
                "config.json",
                Some("1b4d8e2a3988377ed8b519a31d8d31025a25f1c5f8606998e8014111438efcd7"),
            ),
            (
                "tokenizer.json",
                Some("da0e79933b9ed51798a3ae27893d3c5fa4a201126cef75586296df9b4d2c62a0"),
            ), // gitleaks:allow
            (
                "tokenizer_config.json",
                Some("bd2e06a5b20fd1b13ca988bedc8763d332d242381b4fbc98f8fead4524158f79"),
            ), // gitleaks:allow
            (
                "special_tokens_map.json",
                Some("5d5b662e421ea9fac075174bb0688ee0d9431699900b90662acd44b2a350503a"),
            ), // gitleaks:allow
        ],
    },
    query_prefix: "",
    document_prefix: "",
    ..E5
};

const BGE_SMALL: EmbedderSpec = EmbedderSpec {
    id: "BAAI/bge-small-en-v1.5",
    files: ModelFiles {
        repo: "Qdrant/bge-small-en-v1.5-onnx-Q",
        revision: None,
        graph: "model_optimized.onnx",
        external: None,
        files: &[
            ("model_optimized.onnx", None),
            ("config.json", None),
            ("tokenizer.json", None),
            ("tokenizer_config.json", None),
            ("special_tokens_map.json", None),
        ],
    },
    pooling: Pooling::Cls,
    query_prefix: "",
    document_prefix: "",
    ..E5
};

const BGE_M3: EmbedderSpec = EmbedderSpec {
    id: BGE_M3_MODEL,
    dimension: 1024,
    files: ModelFiles {
        repo: BGE_M3_MODEL,
        revision: None,
        graph: "onnx/model.onnx",
        external: Some("onnx/model.onnx_data"),
        files: &[
            ("onnx/model.onnx", None),
            ("onnx/model.onnx_data", None),
            ("config.json", None),
            ("tokenizer.json", None),
            ("tokenizer_config.json", None),
            ("special_tokens_map.json", None),
        ],
    },
    pooling: Pooling::Cls,
    query_prefix: "",
    document_prefix: "",
    ..E5
};

const EMBEDDINGGEMMA2: EmbedderSpec = EmbedderSpec {
    id: EMBEDDINGGEMMA2_MODEL,
    dimension: 768,
    files: ModelFiles {
        repo: EMBEDDINGGEMMA2_MODEL,
        revision: Some(EMBEDDINGGEMMA2_REVISION),
        graph: "onnx/model.onnx",
        external: Some("onnx/model.onnx_data"),
        files: &[
            (
                "onnx/model.onnx",
                Some("bc47de15f81208a5c99e5ab10f746d5e33b51ea228b7dc0bef9c133a94f1c1c3"),
            ),
            (
                "onnx/model.onnx_data",
                Some("9fd452bfc6916e5a92f080f8dada35598ca4512b21c65897d4c5974d5f9630a2"),
            ),
            (
                "config.json",
                Some("8d011bfe08b5e345bbe0b81e5c6fd02c381920b345b986047bc2a33ce7b90d1d"),
            ),
            ("tokenizer.json", Some(EMBEDDINGGEMMA2_TOKENIZER_SHA256)),
            (
                "tokenizer_config.json",
                Some("17bd5d6e9364ca49a534e1502076593317c298d4a663623091ed45388f004874"),
            ), // gitleaks:allow
        ],
    },
    pooling: Pooling::Sentence,
    output: Some("sentence_embedding"),
    query_prefix: "task: search result | query: ",
    document_prefix: "title: none | text: ",
    modalities: true,
    tokenizer: TokenizerSource::Fixed {
        max_length: 8192,
        pad_token: "<pad>",
    },
};

const EMBEDDERS: &[(&str, EmbedderSpec)] = &[
    ("multilingual-e5-small", E5),
    ("all-MiniLM-L6-v2", MINILM),
    ("bge-small-en-v1.5", BGE_SMALL),
    ("bge-m3", BGE_M3),
    ("embeddinggemma-2", EMBEDDINGGEMMA2),
];

const fn plain_reranker(id: &'static str, repo: &'static str) -> RerankerSpec {
    RerankerSpec {
        id,
        files: ModelFiles {
            repo,
            revision: None,
            graph: "onnx/model.onnx",
            external: None,
            files: &[
                ("onnx/model.onnx", None),
                ("config.json", None),
                ("tokenizer.json", None),
                ("tokenizer_config.json", None),
                ("special_tokens_map.json", None),
            ],
        },
    }
}

const RERANKERS: &[RerankerSpec] = &[
    RerankerSpec {
        id: GTE_RERANKER,
        files: ModelFiles {
            repo: GTE_RERANKER,
            revision: Some("ee64367e35a2db0da46bb6497e13a18f8bd585cb"),
            graph: "onnx/model_int8.onnx",
            external: None,
            files: &[
                (
                    "onnx/model_int8.onnx",
                    Some("ccf51dba7f8aa9205753761cfaa68c55f741792501463a3bf25d7e5bcdac7c35"),
                ),
                (
                    "config.json",
                    Some("dfa5713436ecb4616eaa576795c8d3efd1f03122031a1ad4973d0b6b7e7edfd3"),
                ),
                (
                    "tokenizer.json",
                    Some("3ffb37461c391f096759f4a9bbbc329da0f36952f88bab061fcf84940c022e98"),
                ), // gitleaks:allow
                (
                    "tokenizer_config.json",
                    Some("6f00514620aff01ba8b7291b2394e98daca5be264cb743805232d9ae27494b2a"),
                ), // gitleaks:allow
                (
                    "special_tokens_map.json",
                    Some("8c785abebea9ae3257b61681b4e6fd8365ceafde980c21970d001e834cf10835"),
                ), // gitleaks:allow
            ],
        },
    },
    plain_reranker(
        "Xenova/ms-marco-MiniLM-L-6-v2",
        "Xenova/ms-marco-MiniLM-L-6-v2",
    ),
    plain_reranker(
        "Xenova/ms-marco-MiniLM-L-12-v2",
        "Xenova/ms-marco-MiniLM-L-12-v2",
    ),
    plain_reranker("BAAI/bge-reranker-base", "BAAI/bge-reranker-base"),
    plain_reranker(
        "jinaai/jina-reranker-v1-tiny-en",
        "jinaai/jina-reranker-v1-tiny-en",
    ),
    plain_reranker(
        "jinaai/jina-reranker-v1-turbo-en",
        "jinaai/jina-reranker-v1-turbo-en",
    ),
    plain_reranker(
        "jinaai/jina-reranker-v2-base-multilingual",
        "jinaai/jina-reranker-v2-base-multilingual",
    ),
    RerankerSpec {
        id: "BAAI/bge-reranker-v2-m3",
        files: ModelFiles {
            repo: "onnx-community/bge-reranker-v2-m3-ONNX",
            revision: None,
            graph: "onnx/model.onnx",
            external: Some("onnx/model.onnx_data"),
            files: &[
                ("onnx/model.onnx", None),
                ("onnx/model.onnx_data", None),
                ("config.json", None),
                ("tokenizer.json", None),
                ("tokenizer_config.json", None),
                ("special_tokens_map.json", None),
            ],
        },
    },
    RerankerSpec {
        id: "BAAI/bge-reranker-v2-m3-int8",
        files: ModelFiles {
            repo: "onnx-community/bge-reranker-v2-m3-ONNX",
            revision: None,
            graph: "onnx/model_int8.onnx",
            external: None,
            files: &[
                ("onnx/model_int8.onnx", None),
                ("config.json", None),
                ("tokenizer.json", None),
                ("tokenizer_config.json", None),
                ("special_tokens_map.json", None),
            ],
        },
    },
];

/// `resolve_embedder_id`: a short name or full id in any case, else the text as given.
pub fn resolve_embedder_id(model: &str) -> &str {
    embedder(model).map_or(model, |spec| spec.id)
}

pub fn embedder(model: &str) -> Option<&'static EmbedderSpec> {
    let wanted = model.to_lowercase();
    EMBEDDERS
        .iter()
        .find(|(alias, spec)| alias.to_lowercase() == wanted || spec.id.to_lowercase() == wanted)
        .map(|(_, spec)| spec)
}

pub fn reranker(model: &str) -> Option<&'static RerankerSpec> {
    let wanted = model.to_lowercase();
    RERANKERS
        .iter()
        .find(|spec| spec.id.to_lowercase() == wanted)
}

pub fn is_e5(model: &str) -> bool {
    resolve_embedder_id(model) == E5_MODEL
}

pub fn embedders() -> impl Iterator<Item = &'static EmbedderSpec> {
    EMBEDDERS.iter().map(|(_, spec)| spec)
}

pub fn rerankers() -> impl Iterator<Item = &'static RerankerSpec> {
    RERANKERS.iter()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn names_fold_as_python_folds_them() {
        assert_eq!(resolve_embedder_id("BGE-M3"), "BAAI/bge-m3");
        assert_eq!(
            resolve_embedder_id("INTFLOAT/multilingual-e5-small"),
            E5_MODEL
        );
        assert_eq!(resolve_embedder_id("Nomic-ai/x"), "Nomic-ai/x");
        assert!(reranker("xenova/MS-marco-minilm-l-6-v2").is_some());
    }

    #[test]
    fn every_model_lists_its_graph_and_weights() {
        let files = embedders()
            .map(|s| s.files)
            .chain(rerankers().map(|s| s.files));
        for f in files {
            let has = |name: &str| f.files.iter().any(|(n, _)| *n == name);
            assert!(has(f.graph) && has("tokenizer.json"), "{}", f.repo);
            assert!(f.external.is_none_or(has), "{}", f.repo);
            // A pinned revision has every file checked, and only then.
            assert!(
                f.files
                    .iter()
                    .all(|(_, sha)| sha.is_some() == f.revision.is_some()),
                "{}",
                f.repo
            );
        }
    }
}

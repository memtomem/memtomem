//! The config sections a pipeline reads, with the defaults of `memtomem.config`. Values are
//! taken as validated.

use mm_core::embed::EmbeddingIdentity;

#[derive(Debug, Clone)]
pub struct SearchSection {
    pub default_top_k: i64,
    pub bm25_candidates: i64,
    pub dense_candidates: i64,
    pub rrf_k: i64,
    pub enable_bm25: bool,
    pub enable_dense: bool,
    pub rrf_weights: Vec<f64>,
    pub system_namespace_prefixes: Vec<String>,
}

#[derive(Debug, Clone)]
pub struct DecaySection {
    pub enabled: bool,
    pub half_life_days: f64,
}

#[derive(Debug, Clone)]
pub struct MmrSection {
    pub enabled: bool,
    pub lambda_param: f64,
}

/// The `access` and `importance` sections.
#[derive(Debug, Clone)]
pub struct BoostSection {
    pub enabled: bool,
    pub max_boost: f64,
}

#[derive(Debug, Clone)]
pub struct EntityBoostSection {
    pub enabled: bool,
    pub max_boost: f64,
    pub query_entity_types: Vec<String>,
    pub min_confidence: f64,
}

#[derive(Debug, Clone)]
pub struct RerankSection {
    pub enabled: bool,
    pub provider: String,
    pub model: String,
    pub timeout_s: f64,
    pub oversample: f64,
    pub min_pool: i64,
    pub max_pool: i64,
}

#[derive(Debug, Clone)]
pub struct ExpansionSection {
    pub enabled: bool,
    pub max_terms: i64,
    /// "tags", "headings", "both" or "llm".
    pub strategy: String,
}

#[derive(Debug, Clone)]
pub struct ContextWindowSection {
    pub enabled: bool,
    pub window_size: i64,
}

/// The rescue settings of `session_summary`.
#[derive(Debug, Clone)]
pub struct RescueSection {
    pub expansion_lookup_top_k: i64,
    pub expansion_score_threshold: f64,
    pub expansion_rescue_weight: f64,
}

#[derive(Debug, Clone)]
pub struct PipelineConfig {
    pub search: SearchSection,
    pub decay: DecaySection,
    pub mmr: MmrSection,
    pub access: BoostSection,
    pub importance: BoostSection,
    pub entity_boost: EntityBoostSection,
    pub rerank: RerankSection,
    pub expansion: ExpansionSection,
    pub context_window: ContextWindowSection,
    pub rescue: RescueSection,
    /// `llm.enabled`: whether the "llm" expansion strategy has a provider to ask.
    pub llm_enabled: bool,
}

impl Default for PipelineConfig {
    fn default() -> Self {
        let boost = BoostSection {
            enabled: false,
            max_boost: 1.5,
        };
        Self {
            search: SearchSection {
                default_top_k: 10,
                bm25_candidates: 50,
                dense_candidates: 50,
                rrf_k: 60,
                enable_bm25: true,
                enable_dense: true,
                rrf_weights: vec![1.0, 1.0],
                system_namespace_prefixes: vec!["archive:".into(), "agent-runtime:".into()],
            },
            decay: DecaySection {
                enabled: false,
                half_life_days: 30.0,
            },
            mmr: MmrSection {
                enabled: false,
                lambda_param: 0.7,
            },
            access: boost.clone(),
            importance: boost,
            entity_boost: EntityBoostSection {
                enabled: false,
                max_boost: 1.5,
                query_entity_types: ["date", "person", "technology"].map(String::from).to_vec(),
                min_confidence: 0.0,
            },
            rerank: RerankSection {
                enabled: false,
                provider: "fastembed".into(),
                model: "Xenova/ms-marco-MiniLM-L-6-v2".into(),
                timeout_s: 30.0,
                oversample: 2.0,
                min_pool: 20,
                max_pool: 200,
            },
            expansion: ExpansionSection {
                enabled: false,
                max_terms: 3,
                strategy: "tags".into(),
            },
            context_window: ContextWindowSection {
                enabled: false,
                window_size: 2,
            },
            rescue: RescueSection {
                expansion_lookup_top_k: 3,
                expansion_score_threshold: 0.3,
                expansion_rescue_weight: 0.5,
            },
            llm_enabled: false,
        }
    }
}

/// How a recorded search names its embedder.
#[derive(Debug, Clone)]
pub struct EmbedderInfo {
    /// The Python class of the provider.
    pub class_name: &'static str,
    pub model_name: String,
    pub dimension: usize,
}

impl EmbedderInfo {
    pub fn of(identity: &EmbeddingIdentity) -> Self {
        let class_name = match identity.provider.to_lowercase().as_str() {
            "onnx" => "OnnxEmbedder",
            "ollama" => "OllamaEmbedder",
            "openai" => "OpenAIEmbedder",
            _ => {
                return Self {
                    class_name: "NoopEmbedder",
                    model_name: "none".into(),
                    dimension: 0,
                };
            }
        };
        Self {
            class_name,
            model_name: identity.model.clone(),
            dimension: identity.dimension,
        }
    }
}

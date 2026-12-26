//! `fastembed.common.preprocessor_utils.load_tokenizer` over the `tokenizers` release the Python
//! package uses.

use crate::catalog::TokenizerSource;
use serde_json::Value;
use std::path::Path;
use tokenizers::{
    AddedToken, EncodeInput, Encoding, PaddingDirection, PaddingParams, PaddingStrategy, Tokenizer,
    TruncationDirection, TruncationParams, pad_encodings,
};

pub struct TextTokenizer {
    inner: Tokenizer,
    padding: PaddingParams,
    limit: Option<usize>,
}

/// Encodings of one batch, padded to its longest member.
pub struct Batch {
    pub rows: usize,
    pub cols: usize,
    pub ids: Vec<i64>,
    pub mask: Vec<i64>,
    pub type_ids: Vec<i64>,
}

fn read_json(path: &Path) -> Result<Value, String> {
    let text = std::fs::read_to_string(path).map_err(|e| format!("{}: {e}", path.display()))?;
    serde_json::from_str(&text).map_err(|e| format!("{}: {e}", path.display()))
}

/// `value or None`: Python treats an empty string as unset here.
fn text<'a>(value: &'a Value, key: &str) -> Option<&'a str> {
    value
        .get(key)
        .and_then(Value::as_str)
        .filter(|s| !s.is_empty())
}

/// `_valid_context`: a positive integer that fits, which excludes transformers' 1e30.
fn context(config: &Value, key: &str) -> Option<usize> {
    let limit = config.get(key).filter(|v| v.is_u64())?.as_u64()?;
    if limit == 0 || limit > i64::MAX as u64 {
        None
    } else {
        usize::try_from(limit).ok()
    }
}

/// One entry of the special tokens map as `add_special_tokens` reads it: always special, and a
/// special token is not normalized unless the entry says so.
fn added_token(value: &Value) -> Option<AddedToken> {
    let mut token = match value {
        Value::String(content) => return Some(AddedToken::from(content.clone(), true)),
        Value::Object(_) => AddedToken::from(value.get("content")?.as_str()?.to_owned(), true),
        _ => return None,
    };
    let flag = |key: &str| value.get(key).and_then(Value::as_bool);
    token.single_word = flag("single_word").unwrap_or(token.single_word);
    token.lstrip = flag("lstrip").unwrap_or(token.lstrip);
    token.rstrip = flag("rstrip").unwrap_or(token.rstrip);
    token.normalized = flag("normalized").unwrap_or(token.normalized);
    Some(token)
}

impl TextTokenizer {
    /// `cap` is `embedding.max_sequence_tokens`; 0 keeps the model's own limit.
    pub fn load(dir: &Path, source: TokenizerSource, cap: usize) -> Result<Self, String> {
        let mut inner =
            Tokenizer::from_file(dir.join("tokenizer.json")).map_err(|e| e.to_string())?;
        let (limit, direction, padding) = match source {
            TokenizerSource::Config => Self::from_config(&mut inner, dir)?,
            TokenizerSource::Fixed {
                max_length,
                pad_token,
            } => {
                let pad_id = inner
                    .token_to_id(pad_token)
                    .ok_or_else(|| format!("{pad_token} is not in the tokenizer"))?;
                let padding = PaddingParams {
                    pad_id,
                    pad_token: pad_token.into(),
                    ..PaddingParams::default()
                };
                (max_length, TruncationDirection::Right, padding)
            }
        };
        let limit = if cap == 0 { limit } else { limit.min(cap) };
        inner
            .with_truncation(Some(TruncationParams {
                max_length: limit,
                direction,
                ..TruncationParams::default()
            }))
            .map_err(|e| e.to_string())?;
        // Padding is applied per batch below, after the overflow of each text has been read.
        inner.with_padding(None);
        Ok(Self {
            inner,
            padding,
            limit: Some(limit),
        })
    }

    fn from_config(
        inner: &mut Tokenizer,
        dir: &Path,
    ) -> Result<(usize, TruncationDirection, PaddingParams), String> {
        let tokenizer_config = read_json(&dir.join("tokenizer_config.json"))?;
        let optional = |name: &str| -> Result<Value, String> {
            let path = dir.join(name);
            if path.exists() {
                read_json(&path)
            } else {
                Ok(Value::Object(Default::default()))
            }
        };
        let config = optional("config.json")?;
        let special = optional("special_tokens_map.json")?;

        let limit = [
            context(&tokenizer_config, "model_max_length"),
            context(&tokenizer_config, "max_length"),
        ]
        .into_iter()
        .flatten()
        .min()
        .ok_or_else(|| {
            format!(
                "Could not determine the maximum context length for {}",
                dir.display()
            )
        })?;
        let direction = match text(&tokenizer_config, "truncation_side") {
            Some("left") => TruncationDirection::Left,
            Some(_) => TruncationDirection::Right,
            None => inner
                .get_truncation()
                .map_or(TruncationDirection::Right, |t| t.direction),
        };

        for value in special.as_object().into_iter().flat_map(|m| m.values()) {
            let tokens = match value {
                Value::Array(items) => items.iter().filter_map(added_token).collect::<Vec<_>>(),
                other => added_token(other).into_iter().collect(),
            };
            for token in tokens {
                inner
                    .add_special_tokens([token])
                    .map_err(|e| e.to_string())?;
            }
        }

        let serialized = inner.get_padding().cloned();
        let pad_token = serialized
            .as_ref()
            .map(|p| p.pad_token.clone())
            .filter(|t| !t.is_empty())
            .or_else(|| text(&tokenizer_config, "pad_token").map(str::to_owned))
            .or_else(|| {
                let content = tokenizer_config.get("pad_token")?.get("content")?;
                content.as_str().map(str::to_owned)
            })
            .ok_or_else(|| format!("Could not find a pad token for {}", dir.display()))?;
        let pad_id = serialized
            .as_ref()
            .map(|p| p.pad_id)
            .or_else(|| config.get("pad_token_id")?.as_u64()?.try_into().ok())
            .or_else(|| inner.token_to_id(&pad_token))
            .ok_or_else(|| format!("Could not resolve an id for the pad token {pad_token:?}"))?;
        let direction_of_padding = match text(&tokenizer_config, "padding_side") {
            Some("left") => PaddingDirection::Left,
            Some(_) => PaddingDirection::Right,
            None => serialized
                .as_ref()
                .map_or(PaddingDirection::Right, |p| p.direction),
        };
        let padding = PaddingParams {
            strategy: PaddingStrategy::BatchLongest,
            direction: direction_of_padding,
            pad_to_multiple_of: serialized.as_ref().and_then(|p| p.pad_to_multiple_of),
            pad_id,
            pad_type_id: serialized.as_ref().map_or(0, |p| p.pad_type_id),
            pad_token,
        };
        Ok((limit, direction, padding))
    }

    pub fn limit(&self) -> Option<usize> {
        self.limit
    }

    /// `encode`. The second value says whether the text was longer than the limit.
    pub fn encode<'s>(
        &self,
        input: impl Into<EncodeInput<'s>>,
    ) -> Result<(Encoding, bool), String> {
        let encoding = self.inner.encode(input, true).map_err(|e| e.to_string())?;
        let truncated = !encoding.get_overflowing().is_empty();
        Ok((encoding, truncated))
    }

    pub fn batch(&self, encodings: &mut [Encoding]) -> Result<Batch, String> {
        pad_encodings(encodings, &self.padding).map_err(|e| e.to_string())?;
        let cols = encodings.first().map_or(0, Encoding::len);
        let flat = |field: fn(&Encoding) -> &[u32]| -> Vec<i64> {
            encodings
                .iter()
                .flat_map(|e| field(e).iter().map(|v| i64::from(*v)))
                .collect()
        };
        let batch = Batch {
            rows: encodings.len(),
            cols,
            ids: flat(Encoding::get_ids),
            mask: flat(Encoding::get_attention_mask),
            type_ids: flat(Encoding::get_type_ids),
        };
        if batch.ids.len() != batch.rows * cols {
            return Err("the tokenizer produced rows of different lengths".into());
        }
        Ok(batch)
    }
}

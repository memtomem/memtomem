//! The file that holds a tokenizer with a compiled vocabulary:
//!
//! | Bytes | Holds |
//! |---|---|
//! | 32 | the SHA-256 of everything after them |
//! | 4 | the length of the head, little-endian |
//! | the head | [`Head`] as JSON |
//! | the rest | the arrays of [`Unigram`] |

use std::path::Path;

use serde::{Deserialize, Serialize};
use serde_json::{Map, Value};
use tokenizers::{AddedToken, TokenizerBuilder};

use crate::{Tokenizer, Unigram, Vocabulary, cache};

/// Raised with every change of what [`compile`] writes.
const FORMAT: u32 = 1;
/// Below this many tokens parsing the original is as quick.
const WORTHWHILE: usize = 20_000;

#[derive(Serialize, Deserialize)]
struct Head {
    /// The SHA-256 of the `tokenizer.json`.
    source: String,
    size: usize,
    nodes: usize,
    unknown: Option<u32>,
    /// The `tokenizer.json` without its model.
    rest: Map<String, Value>,
}

#[derive(Deserialize)]
struct Model {
    vocab: Vec<(String, f64)>,
    unk_id: Option<u32>,
    #[serde(default)]
    byte_fallback: bool,
}

pub fn name(digest: &str) -> String {
    format!("{digest}.tokens{FORMAT}")
}

/// `None` for a tokenizer that is left to the library.
pub fn compile(source: &[u8]) -> Option<Vec<u8>> {
    let mut rest: Map<String, Value> = serde_json::from_slice(source).ok()?;
    let model = rest.remove("model")?;
    let known = ["type", "vocab", "unk_id", "byte_fallback"];
    if model.get("type")? != "Unigram"
        || !model
            .as_object()?
            .keys()
            .all(|k| known.contains(&k.as_str()))
    {
        return None;
    }
    let model: Model = serde_json::from_value(model).ok()?;
    if model.byte_fallback || model.vocab.len() < WORTHWHILE {
        return None;
    }
    let (arrays, nodes) = Unigram::arrays(&model.vocab)?;
    let head = Head {
        source: cache::sha256(source),
        size: model.vocab.len(),
        nodes,
        unknown: model.unk_id,
        rest,
    };
    // What cannot be read back is not worth a file.
    let form = pack(&head, &arrays)?;
    unpack(&form, &head.source)?;
    Some(form)
}

fn pack(head: &Head, arrays: &[u8]) -> Option<Vec<u8>> {
    let head = serde_json::to_vec(head).ok()?;
    let mut body = u32::try_from(head.len()).ok()?.to_le_bytes().to_vec();
    body.extend(head);
    body.extend(arrays);
    let mut form = cache::sha256_raw(&body).to_vec();
    form.extend(body);
    Some(form)
}

pub fn read(dir: &Path, digest: &str) -> Option<Tokenizer> {
    unpack(&cache::read(dir, &name(digest))?, digest)
}

fn unpack(form: &[u8], digest: &str) -> Option<Tokenizer> {
    let (sum, body) = form.split_at_checked(32)?;
    if cache::sha256_raw(body) != sum {
        return None;
    }
    let (length, body) = body.split_at_checked(4)?;
    let length = u32::from_le_bytes(length.try_into().ok()?);
    let (head, arrays) = body.split_at_checked(usize::try_from(length).ok()?)?;
    let head: Head = serde_json::from_slice(head).ok()?;
    if head.source != digest {
        return None;
    }
    let model = Unigram::new(arrays.to_vec(), head.size, head.nodes, head.unknown)?;
    assemble(model, head.rest)
}

/// What the library's own reader of a `tokenizer.json` does after it has the model.
fn assemble(model: Unigram, mut rest: Map<String, Value>) -> Option<Tokenizer> {
    let version = rest.remove("version");
    if version.is_some_and(|v| v != "1.0") {
        return None;
    }
    let mut part = |name: &str| rest.remove(name).unwrap_or(Value::Null);
    let mut tokenizer: Tokenizer = TokenizerBuilder::new()
        .with_model(Vocabulary::Compiled(model))
        .with_normalizer(serde_json::from_value(part("normalizer")).ok()?)
        .with_pre_tokenizer(serde_json::from_value(part("pre_tokenizer")).ok()?)
        .with_post_processor(serde_json::from_value(part("post_processor")).ok()?)
        .with_decoder(serde_json::from_value(part("decoder")).ok()?)
        .with_truncation(serde_json::from_value(part("truncation")).ok()?)
        .with_padding(serde_json::from_value(part("padding")).ok()?)
        .build()
        .ok()?;
    let added: Option<Vec<AddedToken>> = serde_json::from_value(part("added_tokens")).ok()?;
    tokenizer.add_tokens(added.unwrap_or_default()).ok()?;
    Some(tokenizer)
}

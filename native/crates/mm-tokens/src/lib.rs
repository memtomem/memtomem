//! Reading a `tokenizer.json` quickly: a large unigram vocabulary is kept in a compiled form,
//! and the digest of a file that has not changed is remembered.

pub mod cache;
mod compiled;
mod unigram;

use std::collections::HashMap;
use std::path::{Path, PathBuf};

use serde::Deserialize;
use tokenizers::models::{ModelWrapper, TrainerWrapper};
use tokenizers::{
    DecoderWrapper, Model, NormalizerWrapper, PostProcessorWrapper, PreTokenizedString,
    PreTokenizerWrapper, Result, Token, TokenizerImpl,
};

pub use unigram::Unigram;

/// The vocabulary of a tokenizer: the library's own model, or its compiled form.
#[derive(Deserialize)]
#[serde(untagged)]
pub enum Vocabulary {
    #[serde(skip)]
    Compiled(Unigram),
    Library(Box<ModelWrapper>),
}

pub type Tokenizer = TokenizerImpl<
    Vocabulary,
    NormalizerWrapper,
    PreTokenizerWrapper,
    PostProcessorWrapper,
    DecoderWrapper,
>;

impl Model for Vocabulary {
    type Trainer = TrainerWrapper;

    fn tokenize(&self, sequence: &str) -> Result<Vec<Token>> {
        match self {
            Self::Compiled(m) => m.tokenize(sequence),
            Self::Library(m) => m.tokenize(sequence),
        }
    }

    fn token_to_id(&self, token: &str) -> Option<u32> {
        match self {
            Self::Compiled(m) => m.id(token.as_bytes()),
            Self::Library(m) => m.token_to_id(token),
        }
    }

    fn id_to_token(&self, id: u32) -> Option<String> {
        match self {
            Self::Compiled(m) => m.entries().find(|(_, i)| *i == id).map(|(token, _)| token),
            Self::Library(m) => m.id_to_token(id),
        }
    }

    fn get_vocab(&self) -> HashMap<String, u32> {
        match self {
            Self::Compiled(m) => m.entries().collect(),
            Self::Library(m) => m.get_vocab(),
        }
    }

    fn get_vocab_size(&self) -> usize {
        match self {
            Self::Compiled(m) => m.len(),
            Self::Library(m) => m.get_vocab_size(),
        }
    }

    fn save(&self, folder: &Path, prefix: Option<&str>) -> Result<Vec<PathBuf>> {
        match self {
            Self::Compiled(_) => Err("a compiled vocabulary is not saved".into()),
            Self::Library(m) => m.save(folder, prefix),
        }
    }

    fn get_trainer(&self) -> TrainerWrapper {
        match self {
            Self::Compiled(_) => ModelWrapper::Unigram(Default::default()).get_trainer(),
            Self::Library(m) => m.get_trainer(),
        }
    }

    fn tokenize_in_pretokenized(&self, pretokenized: &mut PreTokenizedString) -> Result<()> {
        match self {
            Self::Compiled(m) => pretokenized.tokenize(|part| m.tokenize(part.get())),
            Self::Library(m) => m.tokenize_in_pretokenized(pretokenized),
        }
    }
}

/// The tokenizer in the file at `path`, and the SHA-256 of that file.
///
/// The compiled form is used only when its own digest is right and it was made from a file with
/// this digest; it is made again otherwise. Without a usable cache directory the file is parsed.
pub fn load(path: &Path) -> std::result::Result<(Tokenizer, String), String> {
    load_with(path, cache::directory().as_deref())
}

/// [`load`] with the cache directory named; `None` reads and keeps nothing.
pub fn load_with(
    path: &Path,
    cache: Option<&Path>,
) -> std::result::Result<(Tokenizer, String), String> {
    let failed = |e: &dyn std::fmt::Display| format!("{}: {e}", path.display());
    if let Some(dir) = cache
        && let Some(digest) = cache::remembered(path, dir)
        && let Some(tokenizer) = compiled::read(dir, &digest)
    {
        return Ok((tokenizer, digest));
    }
    let bytes = std::fs::read(path).map_err(|e| failed(&e))?;
    // The digest names the bytes that were parsed, whatever happens to the file meanwhile.
    let digest = cache::sha256(&bytes);
    if let Some(dir) = cache {
        if let Some(tokenizer) = compiled::read(dir, &digest) {
            // Remembered for the next call; this one already has the answer.
            let _ = cache::digest(path, Some(dir));
            return Ok((tokenizer, digest));
        }
        if let Some(form) = compiled::compile(&bytes)
            && cache::write(dir, &compiled::name(&digest), &form).is_ok()
        {
            let _ = cache::digest(path, Some(dir));
        }
    }
    let tokenizer = Tokenizer::from_bytes(&bytes).map_err(|e| failed(&e))?;
    Ok((tokenizer, digest))
}

//! Errors with the two texts Python keeps apart: the full message for the log, and the vetted
//! one a caller may be shown.

use std::fmt;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Kind {
    /// `EmbeddingError`.
    Embedding,
    /// `RetryableEmbeddingError`.
    Retryable,
    /// `ConfigError` or `ValueError`: the settings cannot work.
    Config,
    /// `SearchDeadlineExceeded`.
    Deadline,
    /// The Python program serves this configuration; the native one does not.
    NotSupportedNatively,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct EmbedError {
    pub kind: Kind,
    pub message: String,
    pub public_message: Option<String>,
}

impl EmbedError {
    pub fn new(kind: Kind, message: impl Into<String>) -> Self {
        Self {
            kind,
            message: message.into(),
            public_message: None,
        }
    }

    /// `Mem2MemError.vetted`: the whole message is fit for callers to see.
    pub fn vetted(kind: Kind, message: impl Into<String>) -> Self {
        let message = message.into();
        Self {
            kind,
            public_message: Some(message.clone()),
            message,
        }
    }

    pub fn with_public(mut self, public: impl Into<String>) -> Self {
        self.public_message = Some(public.into());
        self
    }

    pub fn embedding(message: impl Into<String>) -> Self {
        Self::new(Kind::Embedding, message)
    }

    pub fn unsupported(message: impl Into<String>) -> Self {
        Self::vetted(Kind::NotSupportedNatively, message)
    }

    /// The Python exception class, which some surfaces print.
    pub fn class_name(&self) -> &'static str {
        match self.kind {
            Kind::Embedding => "EmbeddingError",
            Kind::Retryable => "RetryableEmbeddingError",
            Kind::Config => "ConfigError",
            Kind::Deadline => "SearchDeadlineExceeded",
            Kind::NotSupportedNatively => "NotSupportedNatively",
        }
    }

    /// `search.pipeline._leg_error_text`: the `dense_error` a search reports.
    pub fn leg_text(&self) -> String {
        match &self.public_message {
            Some(text) if !text.is_empty() => text.clone(),
            _ if self.kind == Kind::Retryable => format!(
                "a transient failure ({}) — retry shortly; details are in the server log",
                self.class_name()
            ),
            _ => format!("{} — details are in the server log", self.class_name()),
        }
    }
}

impl fmt::Display for EmbedError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for EmbedError {}

pub type Result<T> = std::result::Result<T, EmbedError>;

use std::fmt;
use std::time::{Duration, Instant};

use mm_core::filter::InvalidFilter;
use mm_store::StoreError;

pub type SearchResultOf<T> = Result<T, SearchError>;

#[derive(Debug)]
pub enum SearchError {
    /// `InvalidFilterSyntaxError` or `InvalidTemporalBoundError`.
    Filter(InvalidFilter),
    /// `InvalidRrfWeightError`.
    Weight(String),
    /// A `ValueError` for an argument combination.
    Argument(String),
    /// `SearchDeadlineExceeded`.
    Deadline(String),
    /// Only the Python program can answer this search; the text says why.
    NeedsPython(String),
    Store(StoreError),
}

impl fmt::Display for SearchError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Filter(e) => write!(f, "{e}"),
            Self::Weight(m) | Self::Argument(m) | Self::Deadline(m) | Self::NeedsPython(m) => {
                f.write_str(m)
            }
            Self::Store(e) => write!(f, "{e}"),
        }
    }
}

impl std::error::Error for SearchError {}

impl From<InvalidFilter> for SearchError {
    fn from(e: InvalidFilter) -> Self {
        Self::Filter(e)
    }
}

impl From<StoreError> for SearchError {
    fn from(e: StoreError) -> Self {
        match e {
            StoreError::NeedsPython(why) => Self::NeedsPython(why),
            other => Self::Store(other),
        }
    }
}

/// `SearchDeadline`: a budget checked between stages.
#[derive(Debug, Clone, Copy)]
pub struct Deadline {
    at: Instant,
    budget_ms: u64,
}

impl Deadline {
    pub fn from_ms(budget_ms: u64) -> Self {
        Self {
            at: Instant::now() + Duration::from_millis(budget_ms),
            budget_ms,
        }
    }

    pub fn remaining(&self) -> Duration {
        self.at.saturating_duration_since(Instant::now())
    }

    pub(crate) fn exceeded(&self, stage: &str) -> SearchError {
        SearchError::Deadline(format!(
            "deadline of {} ms exceeded at {stage}; no results were returned",
            self.budget_ms
        ))
    }
}

pub(crate) fn check(deadline: Option<&Deadline>, stage: &str) -> SearchResultOf<()> {
    match deadline {
        Some(d) if d.remaining().is_zero() => Err(d.exceeded(stage)),
        _ => Ok(()),
    }
}

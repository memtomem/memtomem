//! The tags or the headings of a stored chunk: text, save in a store that something else wrote.

use serde::{Deserialize, Serialize};

use crate::pyjson::{JsonError, Val, loads_replacing};

/// `ChunkMetadata.tags` and `.heading_hierarchy`: the tuple Python makes of the stored JSON.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
#[serde(untagged)]
pub enum Labels {
    Texts(Vec<String>),
    /// Values that are not all text, by the JSON they were read from.
    Mixed(Mixed),
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(try_from = "String", into = "String")]
pub struct Mixed {
    json: String,
    items: Vec<Val>,
    /// A part Python holds and `Val` does not: half a surrogate pair, or a very large integer.
    replaced: Option<Replaced>,
}

/// What the replaced part is. A type of its own, for the derive takes a `&'static str` field for
/// one to borrow from its input.
#[derive(Debug, Clone, Copy)]
struct Replaced(&'static str);

/// What Python raises, or that only Python can tell.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum LabelError {
    /// The exception's class and text.
    Raised(&'static str, String),
    NeedsPython(String),
}

/// Text that is no JSON.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Corrupt;

impl Labels {
    /// `tuple(json.loads(json))`: a string gives its characters and an object its keys.
    pub fn read(json: &str) -> Result<Result<Self, Corrupt>, LabelError> {
        Self::decode(json, |value| match value {
            Val::List(items) => Some(items),
            Val::Str(text) => Some(text.chars().map(|c| Val::Str(c.into())).collect()),
            Val::Dict(items) => Some(items.into_iter().map(|(key, _)| Val::Str(key)).collect()),
            _ => None,
        })
    }

    /// `decode_tags_column`: only an array holds tags.
    pub fn read_array(json: &str) -> Result<Result<Self, Corrupt>, LabelError> {
        Self::decode(json, |value| match value {
            Val::List(items) => Some(items),
            _ => None,
        })
    }

    fn decode(
        json: &str,
        items: impl Fn(Val) -> Option<Vec<Val>>,
    ) -> Result<Result<Self, Corrupt>, LabelError> {
        if let Ok(texts) = serde_json::from_str(json) {
            return Ok(Ok(Self::Texts(texts)));
        }
        let (value, replaced) = match loads_replacing(json) {
            Ok(read) => read,
            Err(JsonError::Decode(_)) => return Ok(Err(Corrupt)),
            Err(JsonError::Unsupported(what)) => return Err(only_python(what)),
        };
        Ok(items(value).ok_or(Corrupt).map(|items| {
            Self::texts_of(&items, replaced).unwrap_or(Self::Mixed(Mixed {
                json: json.to_owned(),
                items,
                replaced: replaced.map(Replaced),
            }))
        }))
    }

    fn texts_of(items: &[Val], replaced: Option<&str>) -> Option<Self> {
        if replaced.is_some() {
            return None;
        }
        let texts: Option<Vec<_>> = items
            .iter()
            .map(|v| v.as_str().map(str::to_owned))
            .collect();
        texts.map(Self::Texts)
    }

    pub fn len(&self) -> usize {
        match self {
            Self::Texts(texts) => texts.len(),
            Self::Mixed(mixed) => mixed.items.len(),
        }
    }

    pub fn is_empty(&self) -> bool {
        self.len() == 0
    }

    pub fn contains(&self, text: &str) -> bool {
        match self {
            Self::Texts(texts) => texts.iter().any(|t| t == text),
            Self::Mixed(mixed) => mixed.items.iter().any(|v| v.as_str() == Some(text)),
        }
    }

    /// `sep.join(labels)`.
    pub fn join(&self, sep: &str) -> Result<String, LabelError> {
        match self {
            Self::Texts(texts) => Ok(texts.join(sep)),
            Self::Mixed(mixed) => {
                let mut texts = Vec::with_capacity(mixed.items.len());
                for (at, item) in mixed.items.iter().enumerate() {
                    texts.push(item.as_str().ok_or_else(|| {
                        let kind = item.type_name();
                        let text =
                            format!("sequence item {at}: expected str instance, {kind} found");
                        LabelError::Raised("TypeError", text)
                    })?);
                }
                mixed.whole()?;
                Ok(texts.join(sep))
            }
        }
    }

    /// The labels as text, for a use that calls the string method `method` on each in turn. Half
    /// a surrogate pair is a [`crate::pyjson::HALF_PAIR`] there; [`only_python`] is for a use it would show in.
    pub fn texts_for(&self, method: &str) -> Result<Vec<&str>, LabelError> {
        match self {
            Self::Texts(texts) => Ok(texts.iter().map(String::as_str).collect()),
            Self::Mixed(mixed) => {
                let texts = mixed.items.iter().map(|v| text_for(v, method));
                texts.collect()
            }
        }
    }

    /// `labels[-1]`, if there is one, for a call of its string method `method`.
    pub fn last_for(&self, method: &str) -> Result<Option<&str>, LabelError> {
        match self {
            Self::Texts(texts) => Ok(texts.last().map(String::as_str)),
            Self::Mixed(mixed) => {
                let last = mixed.items.last().map(|v| text_for(v, method));
                mixed.whole()?;
                last.transpose()
            }
        }
    }

    /// `labels == tuple(texts)`.
    pub fn are(&self, texts: &[String]) -> bool {
        matches!(self, Self::Texts(own) if own == texts)
    }

    /// `bool(set(labels).difference(other))`.
    pub fn adds_to(&self, other: &Self) -> Result<bool, LabelError> {
        self.check_set()?;
        other.check_set()?;
        let known = other.values()?;
        Ok(self
            .values()?
            .iter()
            .any(|value| !known.iter().any(|k| k.py_eq(value))))
    }

    /// `set(labels) == set(other)`, where both sets can be made and `other` is all text.
    pub fn same_set(&self, other: &Self) -> bool {
        match (self, other) {
            (Self::Texts(a), Self::Texts(b)) => {
                a.iter().all(|t| b.contains(t)) && b.iter().all(|t| a.contains(t))
            }
            _ => false,
        }
    }

    /// Whether `set(labels)` can be made.
    pub fn check_set(&self) -> Result<(), LabelError> {
        let Self::Mixed(mixed) = self else {
            return Ok(());
        };
        let bad = |v: &&Val| matches!(v, Val::List(_) | Val::Dict(_));
        mixed.items.iter().find(bad).map_or(Ok(()), |v| {
            let text = format!("unhashable type: '{}'", v.type_name());
            Err(LabelError::Raised("TypeError", text))
        })
    }

    /// `list(labels)`, to be written as JSON.
    pub fn values(&self) -> Result<Vec<Val>, LabelError> {
        match self {
            Self::Texts(texts) => Ok(texts.iter().cloned().map(Val::Str).collect()),
            Self::Mixed(mixed) => mixed.whole().map(|()| mixed.items.clone()),
        }
    }
}

/// `value`, for a call of the string method `method`.
pub fn text_for<'a>(value: &'a Val, method: &str) -> Result<&'a str, LabelError> {
    value.as_str().ok_or_else(|| {
        let text = format!("'{}' object has no attribute '{method}'", value.type_name());
        LabelError::Raised("AttributeError", text)
    })
}

pub fn only_python(what: &str) -> LabelError {
    LabelError::NeedsPython(format!(
        "a stored chunk has tags or headings with {what}, which only the Python program reads"
    ))
}

impl Mixed {
    fn whole(&self) -> Result<(), LabelError> {
        self.replaced
            .map_or(Ok(()), |what| Err(only_python(what.0)))
    }
}

/// By the JSON, which holds what `Val` cannot compare: NaN and the replaced parts.
impl PartialEq for Mixed {
    fn eq(&self, other: &Self) -> bool {
        self.json == other.json
    }
}

impl From<Mixed> for String {
    fn from(mixed: Mixed) -> Self {
        mixed.json
    }
}

impl TryFrom<String> for Mixed {
    type Error = &'static str;

    fn try_from(json: String) -> Result<Self, Self::Error> {
        match Labels::read(&json) {
            Ok(Ok(Labels::Mixed(mixed))) => Ok(mixed),
            _ => Err("not the JSON of labels that are not all text"),
        }
    }
}

impl Default for Labels {
    fn default() -> Self {
        Self::Texts(Vec::new())
    }
}

impl From<Vec<String>> for Labels {
    fn from(texts: Vec<String>) -> Self {
        Self::Texts(texts)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::pyjson::HALF_PAIR;

    fn read(json: &str) -> Labels {
        Labels::read(json).unwrap().unwrap()
    }

    #[test]
    fn values_that_are_not_text_fail_where_python_fails() {
        let labels = read(r#"["a", 1, [2]]"#);
        let raised = |class, text: &str| LabelError::Raised(class, text.into());
        assert_eq!(
            labels.join(", "),
            Err(raised(
                "TypeError",
                "sequence item 1: expected str instance, int found"
            ))
        );
        assert_eq!(
            labels.check_set(),
            Err(raised("TypeError", "unhashable type: 'list'"))
        );
        assert_eq!(
            labels.texts_for("lstrip"),
            Err(raised(
                "AttributeError",
                "'int' object has no attribute 'lstrip'"
            ))
        );
        assert!(labels.contains("a") && !labels.contains("1"));
        assert_eq!(read(r#"{"b": 1, "a": 2}"#).join("").unwrap(), "ba");
        assert_eq!(read(r#""한글""#).join("-").unwrap(), "한-글");
        assert_eq!(Labels::read("5"), Ok(Err(Corrupt)));
        assert_eq!(Labels::read_array("{}"), Ok(Err(Corrupt)));
    }

    #[test]
    fn what_only_python_holds_stops_a_use_that_needs_it() {
        let labels = read(r#"["\ud800", "a"]"#);
        assert!(matches!(labels.join(""), Err(LabelError::NeedsPython(_))));
        assert!(labels.values().is_err());
        assert_eq!(labels.len(), 2);
        assert_eq!(
            labels.texts_for("x").unwrap(),
            [&*HALF_PAIR.to_string(), "a"]
        );
        assert_eq!(
            labels.texts_for("x").unwrap(),
            [&*HALF_PAIR.to_string(), "a"]
        );
        assert!(labels.contains("a") && labels.check_set().is_ok());
        assert_eq!(read("[NaN, 1e400]").values().unwrap().len(), 2);
    }

    #[test]
    fn labels_travel_as_json() {
        for json in [r#"["a"]"#, "[NaN, null]", r#"["\ud800"]"#, r#"{"a": 1}"#] {
            let labels = read(json);
            let sent = serde_json::to_string(&labels).unwrap();
            assert_eq!(serde_json::from_str::<Labels>(&sent).unwrap(), labels);
        }
    }
}

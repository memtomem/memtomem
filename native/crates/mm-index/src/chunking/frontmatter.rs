//! `memtomem._frontmatter.flat_yaml`.

use crate::text::is_word;
use crate::text::pyval::{ParseError, Parsed};
use crate::text::yaml::{self, NodeValue, Style};

#[derive(Debug, Clone, PartialEq)]
pub enum Flat {
    Null,
    Scalar(String),
    List(Vec<String>),
}

/// Top-level plain keys, last one wins. `None` when the text is not valid YAML.
pub fn flat_yaml(text: &str) -> Parsed<Option<Vec<(String, Flat)>>> {
    let (graph, root) = match yaml::compose(text) {
        Ok(found) => found,
        Err(ParseError::Invalid) => return Ok(None),
        Err(e) => return Err(e),
    };
    let mut out: Vec<(String, Flat)> = Vec::new();
    let Some(root) = root else {
        return Ok(Some(out));
    };
    let NodeValue::Mapping(items) = &graph.nodes[root].value else {
        return Ok(Some(out));
    };
    let chars: Vec<char> = text.chars().collect();
    for (k, v) in items {
        let key = &graph.nodes[*k];
        let NodeValue::Scalar {
            value: name,
            style: Style::Plain,
        } = &key.value
        else {
            continue;
        };
        if key.start.column != 0 || !is_key(name) || !spelled_as(&chars[key.start.index..], name) {
            continue;
        }
        let value = &graph.nodes[*v];
        let flat = match &value.value {
            NodeValue::Scalar { value: s, .. } => {
                if s.is_empty() && value.tag == "tag:yaml.org,2002:null" {
                    Flat::Null
                } else {
                    Flat::Scalar(s.to_string())
                }
            }
            NodeValue::Sequence(items) => {
                let strings: Option<Vec<String>> = items
                    .iter()
                    .map(|i| match &graph.nodes[*i].value {
                        NodeValue::Scalar { value, .. } => Some(value.to_string()),
                        _ => None,
                    })
                    .collect();
                match strings {
                    Some(list) => Flat::List(list),
                    None => continue,
                }
            }
            NodeValue::Mapping(_) => continue,
        };
        match out.iter_mut().find(|(n, _)| n.as_str() == &**name) {
            Some(slot) => slot.1 = flat,
            None => out.push((name.to_string(), flat)),
        }
    }
    Ok(Some(out))
}

fn key_char(c: char, first: bool) -> bool {
    if first {
        c.is_ascii_alphabetic() || c == '_'
    } else {
        is_word(c) || c == '-'
    }
}

/// `[A-Za-z_][\w-]*\Z`.
fn is_key(name: &str) -> bool {
    !name.is_empty() && name.chars().enumerate().all(|(i, c)| key_char(c, i == 0))
}

/// The source at the key reads `name`, optional whitespace, then `:`.
fn spelled_as(source: &[char], name: &str) -> bool {
    let n = source
        .iter()
        .enumerate()
        .take_while(|(i, c)| key_char(**c, *i == 0))
        .count();
    source[..n].iter().copied().eq(name.chars())
        && source[n..].iter().find(|c| !crate::text::is_space(**c)) == Some(&':')
}

pub fn get<'f>(flat: &'f [(String, Flat)], key: &str) -> Option<&'f Flat> {
    flat.iter().find(|(n, _)| n == key).map(|(_, v)| v)
}

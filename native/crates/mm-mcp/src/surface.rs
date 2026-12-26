//! The tools, resources, instructions and action catalogue the Python server registers, embedded
//! by `native/tools/mcp_surface.py`.

use crate::json::{Json, Reader};
use std::collections::BTreeSet;
use std::fmt::Write;
use std::sync::OnceLock;

const TEXT: &str = include_str!("surface.json");

#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
pub enum Pack {
    Core,
    Standard,
    Full,
}

pub struct Tool {
    pub name: String,
    pub pack: Pack,
    annotations: Json,
    description: String,
    pub properties: Vec<(String, Json)>,
    pub required: Vec<String>,
}

pub struct Param {
    pub name: String,
    pub kind: String,
    pub doc: String,
}

pub struct Action {
    pub name: String,
    pub category: String,
    pub description: String,
    pub params: Vec<Param>,
}

pub struct Surface {
    pub version: String,
    instructions: Vec<(String, Json)>,
    pub tools: Vec<Tool>,
    pub resources: String,
    pub templates: String,
    /// In registration order.
    pub actions: Vec<Action>,
    pub aliases: Vec<(String, String)>,
    pub notes: Vec<(String, String)>,
    /// category, the action it points to, why.
    pub see_also: Vec<(String, String, String)>,
}

fn text(value: Option<&Json>) -> String {
    value.and_then(Json::as_str).unwrap_or_default().to_owned()
}

fn list(value: Option<Json>) -> Vec<Json> {
    match value {
        Some(Json::List(items)) => items,
        _ => Vec::new(),
    }
}

fn dict(value: Option<Json>) -> Vec<(String, Json)> {
    match value {
        Some(Json::Dict(items)) => items,
        _ => Vec::new(),
    }
}

fn load() -> Surface {
    let mut top = dict(Reader::PYTHON.parse(TEXT));
    let mut take = |key: &str| {
        let at = top.iter().position(|(k, _)| k == key)?;
        Some(top.swap_remove(at).1)
    };
    let tools = list(take("tools")).into_iter().map(|entry| {
        let mut parts = list(Some(entry)).into_iter();
        let name = text(parts.next().as_ref());
        let pack = match text(parts.next().as_ref()).as_str() {
            "core" => Pack::Core,
            "standard" => Pack::Standard,
            _ => Pack::Full,
        };
        Tool {
            name,
            pack,
            annotations: parts.next().unwrap_or(Json::Null),
            description: text(parts.next().as_ref()),
            properties: dict(parts.next()),
            required: list(parts.next()).iter().map(|r| text(Some(r))).collect(),
        }
    });
    let actions = list(take("actions")).into_iter().map(|entry| {
        let mut parts = list(Some(entry)).into_iter();
        Action {
            name: text(parts.next().as_ref()),
            category: text(parts.next().as_ref()),
            description: text(parts.next().as_ref()),
            params: list(parts.next())
                .into_iter()
                .map(|p| {
                    let p = list(Some(p));
                    Param {
                        name: text(p.first()),
                        kind: text(p.get(1)),
                        doc: text(p.get(2)),
                    }
                })
                .collect(),
        }
    });
    Surface {
        tools: tools.collect(),
        actions: actions.collect(),
        version: text(take("version").as_ref()),
        instructions: dict(take("instructions")),
        resources: take("resources").unwrap_or(Json::Null).compact(),
        templates: take("resourceTemplates").unwrap_or(Json::Null).compact(),
        aliases: list(take("aliases"))
            .into_iter()
            .map(|p| {
                let p = list(Some(p));
                (text(p.first()), text(p.get(1)))
            })
            .collect(),
        notes: dict(take("notes"))
            .into_iter()
            .map(|(k, v)| (k, text(Some(&v))))
            .collect(),
        see_also: dict(take("see_also"))
            .into_iter()
            .map(|(k, v)| {
                let v = list(Some(v));
                (k, text(v.first()), text(v.get(1)))
            })
            .collect(),
    }
}

pub fn surface() -> &'static Surface {
    static SURFACE: OnceLock<Surface> = OnceLock::new();
    SURFACE.get_or_init(load)
}

impl Surface {
    pub fn instructions(&self, mode: &str) -> &str {
        let find = |m: &str| {
            self.instructions
                .iter()
                .find(|(k, _)| k == m)
                .map(|(_, v)| v)
        };
        find(mode)
            .or_else(|| find("core"))
            .and_then(Json::as_str)
            .unwrap_or_default()
    }

    pub fn tool(&self, name: &str) -> Option<&Tool> {
        self.tools.iter().find(|t| t.name == name)
    }

    pub fn action(&self, name: &str) -> Option<&Action> {
        self.actions.iter().find(|a| a.name == name)
    }
}

/// The tools one server exposes: `MEMTOMEM_TOOL_MODE` and `MEMTOMEM_EXTRA_TOOLS`.
pub struct Exposure {
    pub mode: String,
    names: BTreeSet<&'static str>,
}

impl Exposure {
    pub fn new(mode: Option<&str>, extra: Option<&str>) -> Exposure {
        let mode = mode.unwrap_or("core").to_lowercase();
        let widest = match mode.as_str() {
            "full" => Pack::Full,
            "standard" => Pack::Standard,
            _ => Pack::Core,
        };
        let asked: BTreeSet<&str> = extra
            .unwrap_or_default()
            .split(',')
            .map(mm_core::py::strip)
            .filter(|t| !t.is_empty())
            .collect();
        let tools = &surface().tools;
        if widest != Pack::Full {
            let unknown: Vec<&str> = asked
                .iter()
                .copied()
                .filter(|t| surface().tool(t).is_none())
                .collect();
            if !unknown.is_empty() {
                eprintln!(
                    "memtomem: MEMTOMEM_EXTRA_TOOLS names tools this server does not register and \
                     ignores them: {}",
                    unknown.join(", ")
                );
            }
        }
        let names = tools
            .iter()
            .filter(|t| t.pack <= widest || asked.contains(t.name.as_str()))
            .map(|t| t.name.as_str())
            .collect();
        Exposure { mode, names }
    }

    pub fn tool(&self, name: &str) -> Option<&'static Tool> {
        self.names
            .contains(name)
            .then(|| surface().tool(name))
            .flatten()
    }

    /// The `tools` array of `tools/list`. The two protocol eras order schema keys differently.
    pub fn list(&self, modern: bool) -> String {
        let mut out = String::from("[");
        for tool in surface()
            .tools
            .iter()
            .filter(|t| self.names.contains(t.name.as_str()))
        {
            if out.len() > 1 {
                out.push(',');
            }
            write_tool(&mut out, tool, modern);
        }
        out.push(']');
        out
    }
}

fn write_tool(out: &mut String, tool: &Tool, modern: bool) {
    out.push('{');
    if !tool.annotations.is_null() {
        let _ = write!(out, "\"annotations\":{},", tool.annotations.compact());
    }
    let quoted = |s: &str| crate::json::string(s, false);
    let properties = Json::Dict(tool.properties.clone()).compact();
    let mut schema = format!("\"properties\":{properties}");
    if !tool.required.is_empty() {
        let required = Json::List(tool.required.iter().map(Json::str).collect());
        let _ = write!(schema, ",\"required\":{}", required.compact());
    }
    let kind = "\"type\":\"object\"";
    let schema = if modern {
        format!("{kind},{schema}")
    } else {
        format!("{schema},{kind}")
    };
    let result = "\"properties\":{\"result\":{\"title\":\"Result\",\"type\":\"string\"}},\"required\":[\"result\"]";
    let title = format!("\"title\":\"{}Output\"", tool.name);
    let output = if modern {
        format!("{title},{kind}")
    } else {
        format!("{kind},{title}")
    };
    let _ = write!(
        out,
        "\"description\":{},\"inputSchema\":{{{schema},\"title\":\"{name}Arguments\"}},\
         \"name\":\"{name}\",\"outputSchema\":{{{result},{output}}}}}",
        quoted(&tool.description),
        name = tool.name,
    );
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn modes() {
        let count = |mode, extra| Exposure::new(mode, extra).names.len();
        assert_eq!(count(None, None), 9);
        assert_eq!(count(Some("CORE"), Some("mem_update_coverage, nope")), 10);
        assert_eq!(count(Some("standard"), None), 39);
        assert_eq!(count(Some("full"), None), surface().tools.len());
        assert_eq!(count(Some("typo"), None), 9);
    }

    #[test]
    fn every_text_is_present() {
        let s = surface();
        assert!(!s.version.is_empty() && s.resources.len() > 100 && s.templates.len() > 100);
        assert!(s.actions.iter().all(|a| !a.category.is_empty()));
        assert!(s.notes.iter().all(|(_, n)| !n.is_empty()) && !s.see_also.is_empty());
        for mode in ["core", "standard", "full"] {
            assert!(s.instructions(mode).starts_with("memtomem"));
        }
    }
}

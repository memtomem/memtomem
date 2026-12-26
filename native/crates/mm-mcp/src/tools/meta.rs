//! `mem_do`: the help pages, name resolution and near spellings (server/tools/meta.py). Running
//! an action is the server's part.

use crate::args::Args;
use crate::json::Json;
use crate::surface::{Action, Pack, surface};
use crate::text::len;
use mm_core::py;
use std::collections::HashMap;

const MAX_NAME: usize = 64;
const MAX_LISTED: usize = 5;
const LIST_ALL: &str = "Use action='help' to list all.";

#[derive(Debug, PartialEq)]
pub enum Do {
    /// Answered here.
    Reply(String),
    /// A registered action, under its registered name.
    Run(&'static str),
}

fn too_long(name: &str) -> String {
    format!(
        "(name is {} characters; registered names are at most {MAX_NAME}).",
        len(name)
    )
}

/// `strip().lower().replace("-", "_")`.
fn normalize(name: &str) -> String {
    py::strip(name).to_lowercase().replace('-', "_")
}

/// The registered action a name means. A `mem_` prefix is dropped only from a registered action.
fn resolve(name: &str) -> Option<&'static Action> {
    let s = surface();
    let normal = normalize(name);
    for name in [name, &normal] {
        if let Some(action) = s.action(name) {
            return Some(action);
        }
        if let Some((_, target)) = s.aliases.iter().find(|(alias, _)| alias == name) {
            return s.action(target);
        }
    }
    s.action(normal.strip_prefix("mem_").unwrap_or(&normal))
}

pub fn mem_do(args: &Args) -> Do {
    let action = args.string("action");
    if len(&action) > MAX_NAME {
        return Do::Reply(format!(
            "Error: unknown action {} {LIST_ALL}",
            too_long(&action)
        ));
    }
    if py::strip(&action).is_empty() {
        let text = "Error: action name cannot be empty. Use action='help' to list all.";
        return Do::Reply(text.into());
    }
    if normalize(&action) == "help" {
        return Do::Reply(help(args.dict("params").unwrap_or_default()));
    }
    match resolve(&action) {
        Some(found) => Do::Run(&found.name),
        None => Do::Reply(format!(
            "Error: unknown action '{action}'.{} {LIST_ALL}",
            unknown_hint(&action)
        )),
    }
}

fn listed(names: &[&str]) -> String {
    let shown: Vec<String> = names
        .iter()
        .take(MAX_LISTED)
        .map(|n| match len(n) {
            count if count > MAX_NAME => format!("<a name of {count} characters>"),
            _ => (*n).to_owned(),
        })
        .collect();
    let rest = names.len() - shown.len();
    let more = if rest > 0 {
        format!(" and {rest} more")
    } else {
        String::new()
    };
    shown.join(", ") + &more
}

fn help(params: &[(String, Json)]) -> String {
    let mut unknown: Vec<&str> = params
        .iter()
        .map(|(k, _)| k.as_str())
        .filter(|k| !["action", "category"].contains(k))
        .collect();
    unknown.sort_unstable();
    if !unknown.is_empty() {
        return format!(
            "Error: help takes only 'action' or 'category', not {}. {LIST_ALL}",
            listed(&unknown)
        );
    }
    let mut chosen = [None, None];
    for (slot, key) in chosen.iter_mut().zip(["action", "category"]) {
        match params.iter().find(|(k, _)| k == key).map(|(_, v)| v) {
            None | Some(Json::Null) => {}
            Some(Json::Str(name)) => *slot = Some(name.as_str()).filter(|n| !n.is_empty()),
            Some(_) => return format!("Error: help '{key}' must be a string. {LIST_ALL}"),
        }
    }
    match chosen {
        [Some(action), _] => action_page(action),
        [None, Some(category)] => category_page(category),
        [None, None] => overview(),
    }
}

fn param_lines(action: &Action, lines: &mut Vec<String>) {
    lines.push(format!("**{}**: {}", action.name, action.description));
    for p in &action.params {
        let doc = if p.doc.is_empty() {
            String::new()
        } else {
            format!(" — {}", p.doc)
        };
        lines.push(format!("  - {}: {}{doc}", p.name, p.kind));
    }
}

fn action_page(name: &str) -> String {
    if len(name) > MAX_NAME {
        return format!("Unknown action {} {LIST_ALL}", too_long(name));
    }
    let Some(action) = resolve(name) else {
        return format!("Unknown action '{name}'.{} {LIST_ALL}", unknown_hint(name));
    };
    let mut lines = vec![format!(
        "## {} (category: {})\n",
        action.name, action.category
    )];
    param_lines(action, &mut lines);
    lines.join("\n")
}

fn categories() -> Vec<&'static str> {
    let mut found: Vec<&str> = surface()
        .actions
        .iter()
        .map(|a| a.category.as_str())
        .collect();
    found.sort_unstable();
    found.dedup();
    found
}

fn members(category: &str) -> Vec<&'static Action> {
    let mut found: Vec<&Action> = surface()
        .actions
        .iter()
        .filter(|a| a.category == category)
        .collect();
    found.sort_unstable_by_key(|a| a.name.as_str());
    found
}

fn category_page(category: &str) -> String {
    if len(category) > MAX_NAME {
        return format!("Unknown category {} {LIST_ALL}", too_long(category));
    }
    let name = normalize(category);
    let actions = members(&name);
    if actions.is_empty() {
        let known = categories().join(", ");
        return format!("Unknown category '{category}'. Available: {known}");
    }
    let s = surface();
    let mut lines = vec![format!("## {name} ({} actions)\n", actions.len())];
    if let Some((_, target, why)) = s.see_also.iter().find(|(k, _, _)| *k == name) {
        let home = s.action(target).map_or("", |a| &a.category);
        lines.push(format!("See also: {target} (category: {home}) {why}.\n"));
    }
    lines.extend(
        s.notes
            .iter()
            .find(|(k, _)| *k == name)
            .map(|(_, note)| note.clone()),
    );
    for action in actions {
        param_lines(action, &mut lines);
        lines.push(String::new());
    }
    lines.join("\n")
}

fn overview() -> String {
    let mut lines = vec![format!(
        "# Available Actions ({} total)\n",
        surface().actions.len()
    )];
    for category in categories() {
        let names: Vec<&str> = members(category).iter().map(|a| a.name.as_str()).collect();
        lines.push(format!(
            "**{category}** ({}): {}",
            names.len(),
            names.join(", ")
        ));
    }
    lines.push(
        "\nUse params={\"action\": \"<name>\"} for one action's parameters, \
         or params={\"category\": \"<name>\"} for a whole category."
            .into(),
    );
    lines.join("\n")
}

fn unknown_hint(name: &str) -> String {
    let normal = normalize(name);
    let name = normal.strip_prefix("mem_").unwrap_or(&normal);
    let mut notes = String::new();
    let tool = surface().tool(&format!("mem_{name}"));
    if name != "do" && tool.is_some_and(|t| t.pack == Pack::Core) {
        notes += &format!(" mem_{name} is a core tool: call it directly, not through mem_do.");
    }
    if surface().actions.iter().any(|a| a.category == name) {
        notes += &format!(
            " '{name}' is a category: use action='help' with params={{\"category\": \"{name}\"}} \
             to see its actions."
        );
    }
    if !notes.is_empty() || name.is_empty() {
        return notes;
    }
    let near = similar(name);
    if near.is_empty() {
        String::new()
    } else {
        format!(" Did you mean: {}?", near.join(", "))
    }
}

/// Up to three actions near `name`: a shared prefix, then containment, then close spellings. An
/// alias counts as its action, after the registered names of its tier.
fn similar(name: &str) -> Vec<&'static str> {
    const LIMIT: usize = 3;
    let s = surface();
    // Python builds one dict from both, so a key's place is that of its first appearance.
    let names: Vec<(&str, &str, bool)> = s
        .actions
        .iter()
        .map(|a| (a.name.as_str(), a.name.as_str(), false))
        .chain(
            s.aliases
                .iter()
                .map(|(k, v)| (k.as_str(), v.as_str(), true)),
        )
        .collect();
    let mut found: Vec<&str> = Vec::new();
    let mut take = |keys: Vec<(&'static str, &'static str, bool)>| {
        for (_, target, _) in keys {
            if !found.contains(&target) {
                found.push(target);
            }
        }
        found.len()
    };
    let tier = |near: &dyn Fn(&str) -> bool| {
        let mut keys: Vec<_> = names.iter().copied().filter(|(k, _, _)| near(k)).collect();
        keys.sort_unstable_by_key(|(k, _, alias)| (*alias, *k));
        keys
    };
    take(tier(&|k| k.starts_with(name) || name.starts_with(k)));
    if take(tier(&|k| k.contains(name) || name.contains(k))) < LIMIT {
        let mut close: Vec<(f64, usize)> = names
            .iter()
            .enumerate()
            .map(|(i, (k, _, _))| (ratio(k, name), i))
            .filter(|(score, _)| *score >= 0.75)
            .collect();
        // `heapq.nlargest` over (score, name) pairs.
        close.sort_by(|a, b| {
            b.0.total_cmp(&a.0)
                .then_with(|| names[b.1].0.cmp(names[a.1].0))
        });
        take(
            close
                .into_iter()
                .take(LIMIT)
                .map(|(_, i)| names[i])
                .collect(),
        );
    }
    found.truncate(LIMIT);
    found
}

/// `difflib.SequenceMatcher(None, a, b).ratio()` for strings under 200 characters, where its
/// popularity heuristic does not apply.
fn ratio(a: &str, b: &str) -> f64 {
    let (a, b): (Vec<char>, Vec<char>) = (a.chars().collect(), b.chars().collect());
    let total = a.len() + b.len();
    if total == 0 {
        return 1.0;
    }
    let mut places: HashMap<char, Vec<usize>> = HashMap::new();
    for (j, c) in b.iter().enumerate() {
        places.entry(*c).or_default().push(j);
    }
    let mut matched = 0;
    let mut spans = vec![(0, a.len(), 0, b.len())];
    while let Some((alo, ahi, blo, bhi)) = spans.pop() {
        let (mut besti, mut bestj, mut best) = (alo, blo, 0);
        let mut lengths: HashMap<usize, usize> = HashMap::new();
        for (i, c) in a.iter().enumerate().take(ahi).skip(alo) {
            let mut next = HashMap::new();
            for &j in places
                .get(c)
                .into_iter()
                .flatten()
                .filter(|j| (blo..bhi).contains(j))
            {
                let before = j
                    .checked_sub(1)
                    .and_then(|j| lengths.get(&j))
                    .copied()
                    .unwrap_or(0);
                let size = before + 1;
                next.insert(j, size);
                if size > best {
                    (besti, bestj, best) = (i + 1 - size, j + 1 - size, size);
                }
            }
            lengths = next;
        }
        if best > 0 {
            matched += best;
            spans.push((alo, besti, blo, bestj));
            spans.push((besti + best, ahi, bestj + best, bhi));
        }
    }
    2.0 * matched as f64 / total as f64
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn names() {
        let name = |n| resolve(n).map(|a| a.name.as_str());
        assert_eq!(name("Tag-List "), Some("tag_list"));
        assert_eq!(name("mem_tag_list"), Some("tag_list"));
        assert_eq!(name("orphans"), Some("cleanup_orphans"));
        assert_eq!(name("mem_health"), None);
    }

    #[test]
    fn ratios() {
        assert_eq!(ratio("abcd", "bcde"), 0.75);
        assert_eq!(ratio("session_strat", "session_start"), 2.0 * 12.0 / 26.0);
    }
}

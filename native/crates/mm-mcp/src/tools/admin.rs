//! What the server says about itself, and which commits a project has reviewed (status_config.py,
//! update_coverage.py).

use super::Context;
use super::session::storage;
use crate::args::Args;
use crate::backend::{Answer, Failure};
use crate::json::Json;
use crate::surface::surface;
use crate::text::str_repr;
use mm_core::masking::mask_secrets;
use mm_core::py;
use mm_core::pyjson::{Val, dumps, get};

/// `mem_config`.
pub fn config(args: &Args, cx: &Context) -> Answer<String> {
    (cx.open)()?;
    let key = args.optional("key").filter(|key| !key.is_empty());
    let value = args.given("value");
    if let Some(key) = key.as_ref().filter(|_| !value.is_null()) {
        let value = plain(value)?;
        return cx.backend.set_config(key, &value, args.flag("persist"));
    }
    let shown = mask_secrets(&cx.backend.settings()?, "");
    let Some(key) = key else {
        return Ok(dumps(&shown, Some(2), true));
    };
    let found = key.split('.').try_fold(&shown, |node, part| match node {
        Val::Dict(items) => get(items, part),
        _ => None,
    });
    Ok(match found {
        Some(node) => format!(
            "{} = {}",
            py::scrub_text(&key),
            py::scrub_text(&node.py_str())
        ),
        None => format!("Key '{key}' not found in configuration."),
    })
}

fn plain(value: &Json) -> Answer<Val> {
    let huge = || Failure::NotServed("a number of more than 38 digits".into());
    Ok(match value {
        Json::Null | Json::Raw(_) => Val::None,
        Json::Bool(b) => Val::Bool(*b),
        Json::Int(n) => Val::Int(i128::from(*n)),
        Json::Big(digits) => Val::Int(digits.parse().map_err(|_| huge())?),
        Json::Float(f) => Val::Float(*f),
        Json::Str(text) => Val::Str(text.clone()),
        Json::List(items) => Val::List(items.iter().map(plain).collect::<Answer<_>>()?),
        Json::Dict(items) => {
            let item = |(name, value): &(String, Json)| Ok((name.clone(), plain(value)?));
            Val::Dict(items.iter().map(item).collect::<Answer<_>>()?)
        }
    })
}

pub fn version(cx: &Context) -> Answer<String> {
    let versions = |n| Json::dict([("schema_version", Json::Int(n))]);
    let formats = ["compact", "verbose", "structured"].map(Json::str);
    let selectors = vec![Json::str(mm_core::filter::NON_SYSTEM_NAMESPACES)];
    let capabilities = Json::dict([
        ("search_formats", Json::List(formats.into())),
        ("context_compose", versions(4)),
        ("candidate_propose", versions(1)),
        ("runtime_profile", versions(1)),
        ("hermes_mirror", versions(1)),
        ("search_deadline_ms", Json::Bool(true)),
        ("namespace_selectors", Json::List(selectors)),
    ]);
    let answer = Json::dict([
        ("version", Json::str(&surface().version)),
        ("capabilities", capabilities),
        ("runtime_profile", cx.backend.runtime_profile()?),
    ]);
    Ok(answer.dumps(false))
}

/// A commit's name: forty digits, in lower case.
fn is_sha(text: &str) -> bool {
    text.len() == 40 && text.bytes().all(is_hex)
}

fn is_hex(b: u8) -> bool {
    matches!(b, b'0'..=b'9' | b'a'..=b'f')
}

fn is_run_id(text: &str) -> bool {
    let parts: Vec<&str> = text.split('-').collect();
    let sizes: Vec<usize> = parts.iter().map(|part| part.len()).collect();
    sizes == [8, 4, 4, 4, 12] && parts.iter().all(|part| part.bytes().all(is_hex))
}

pub fn update_coverage(args: &Args, cx: &Context) -> Answer<String> {
    /// The harvest workflow reads that many commits.
    const MOST: usize = 10;
    let shas = args.strings("shas").unwrap_or_default();
    if shas.is_empty() {
        return Ok("Error: shas must not be empty.".into());
    }
    if shas.len() > MOST {
        return Ok(format!(
            "Error: shas holds {} entries; the update window is at most {MOST}.",
            shas.len()
        ));
    }
    if let Some(bad) = shas.iter().find(|sha| !is_sha(sha)) {
        return Ok(format!(
            "Error: not a full lowercase hexadecimal commit SHA: {}.",
            str_repr(bad)
        ));
    }
    if (1..shas.len()).any(|at| shas[..at].contains(&shas[at])) {
        return Ok("Error: shas contains a duplicate.".into());
    }
    let run = args.optional("run_id");
    if run.as_deref().is_some_and(|run| !is_run_id(run)) {
        return Ok("Error: run_id must be a canonical lowercase UUID (8-4-4-4-12).".into());
    }
    let record = args.flag("record");
    if record && run.is_none() {
        return Ok(
            "Error: record=true needs run_id, a canonical lowercase UUID (8-4-4-4-12).".into(),
        );
    }
    (cx.open)()?;
    let Some(root) = cx.backend.boundary()? else {
        return Ok(
            "Error: no project context. Coverage is per registered project; run from inside a \
             project with a registered .memtomem tier, or bind one with project_bind."
                .into(),
        );
    };
    let store = cx.backend.store()?;
    if let Some(run) = run.filter(|_| record) {
        let recorded = store.record_reviewed(&root, &shas, &run).map_err(storage)?;
        let already = shas.len() - recorded;
        return Ok(format!(
            "project_root: {root}\nrecorded: {recorded}\nalready_recorded: {already}"
        ));
    }
    let left = store.unreviewed(&root, &shas).map_err(storage)?;
    let mut lines = vec![
        format!("project_root: {root}"),
        format!("reviewed: {}", shas.len() - left.len()),
        format!("unreviewed: {}", left.len()),
    ];
    if !left.is_empty() {
        lines.push("unreviewed_shas:".into());
        lines.extend(left);
    }
    Ok(lines.join("\n"))
}

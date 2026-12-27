//! Reads and deletes of what the store holds beside chunks: entities, policies and schedules.

use super::session::storage;
use super::{Context, within};
use crate::args::Args;
use crate::backend::{Answer, EntityRequest, Failure};
use crate::json::{Json, Reader};
use crate::text::{head, str_repr};
use mm_core::py;

pub fn entity_search(args: &Args, cx: &Context) -> Answer<String> {
    let limit = match within(args.int("limit"), 1, 500) {
        Ok(limit) => limit,
        Err(given) => {
            return Ok(format!(
                "Error: limit must be between 1 and 500, got {given}."
            ));
        }
    };
    let given = args.optional("namespace");
    let mut request = EntityRequest {
        kind: args.optional("entity_type"),
        value: args.optional("value"),
        namespace: given.clone(),
        scope: args.optional("scope"),
        limit,
    };
    cx.backend
        .check_filters(given.as_deref(), request.scope.as_deref())?;
    (cx.open)()?;
    request.namespace = given
        .filter(|name| !name.is_empty())
        .or_else(|| cx.ambient.namespace.clone());
    let found = cx.backend.entities(&request)?;
    let text = |value: &Option<String>| value.clone().filter(|value| !value.is_empty());
    if found.is_empty() {
        let kind = text(&request.kind).map(|kind| format!("type={kind}"));
        let value = text(&request.value).map(|value| format!("value='{value}'"));
        let parts: Vec<String> = kind.into_iter().chain(value).collect();
        return Ok(match parts.is_empty() {
            true => "No entities found.".into(),
            false => format!("No entities found for {}.", parts.join(", ")),
        });
    }
    let mut lines = vec![format!("Found {} entities:", found.len())];
    for entity in found {
        let badge = match entity.namespace.as_str() {
            "default" => String::new(),
            name => format!(" [{name}]"),
        };
        lines.push(format!(
            "\n- **{}**: {} (confidence={}%){badge}",
            entity.kind,
            entity.value,
            py::fixed(entity.confidence * 100.0, 0)
        ));
        lines.push(format!("  Source: {}", entity.source_file));
        if !entity.content.is_empty() {
            lines.push(format!("  Context: {}...", head(&entity.content, 120)));
        }
    }
    Ok(lines.join("\n"))
}

pub fn policy_list(args: &Args, cx: &Context) -> Answer<String> {
    (cx.open)()?;
    if args.int("runs").as_i64().is_none_or(|runs| runs > 0) {
        return Err(Failure::NotServed("the history of policy runs".into()));
    }
    let policies = cx.backend.store()?.policies();
    let policies = policies.map_err(|e| Failure::NotServed(e.to_string()))?;
    if policies.is_empty() {
        return Ok("No policies configured. Use mem_policy_add to create one.".into());
    }
    let mut lines = vec![format!("Memory Policies ({}):", policies.len())];
    for policy in policies {
        let status = if policy.enabled {
            "enabled"
        } else {
            "disabled"
        };
        let part = |name: &str, value: Option<String>, end: &str| match value {
            Some(value) if !value.is_empty() => format!(" {name}{value}{end}"),
            _ => String::new(),
        };
        lines.push(format!(
            "\n- **{}** ({}, {status}){}{}",
            policy.name,
            policy.kind,
            part("[ns=", policy.namespace_filter, "]"),
            part("(last run: ", policy.last_run_at, ")")
        ));
        let config = match policy.config.filter(|config| !config.is_empty()) {
            None => Json::Dict(Vec::new()),
            Some(text) => Reader::PYTHON
                .parse(&text)
                .ok_or_else(|| Failure::NotServed("a policy's configuration".into()))?,
        };
        lines.push(format!("  Config: {}", config.dumps(true)));
    }
    Ok(lines.join("\n"))
}

pub fn policy_delete(args: &Args, cx: &Context) -> Answer<String> {
    (cx.open)()?;
    let name = args.string("name");
    let deleted = cx.backend.store()?.delete_policy(&name).map_err(storage)?;
    Ok(match deleted {
        true => format!("Policy '{name}' deleted."),
        false => format!("Error: policy '{name}' not found."),
    })
}

/// A schedule is shown with what its cron line means, which only Python tells.
pub fn schedule_list(cx: &Context) -> Answer<String> {
    (cx.open)()?;
    match cx.backend.store()?.has_schedules().map_err(storage)? {
        true => Err(Failure::NotServed("the state of a schedule".into())),
        false => Ok(r#"{"schedules": []}"#.into()),
    }
}

pub fn schedule_delete(args: &Args, cx: &Context) -> Answer<String> {
    (cx.open)()?;
    let id = args.string("id");
    let deleted = cx.backend.store()?.delete_schedule(&id).map_err(storage)?;
    let reason = match deleted {
        true => "deleted".to_owned(),
        false => format!("schedule {} not found", str_repr(&id)),
    };
    Ok(Json::dict([("ok", Json::Bool(deleted)), ("reason", Json::str(reason))]).dumps(true))
}

pub fn importance_scan(args: &Args, cx: &Context) -> Answer<String> {
    (cx.open)()?;
    let project = cx.backend.boundary()?;
    let weights = cx.backend.importance_weights()?;
    let namespace = args.optional("namespace");
    let scored =
        cx.backend
            .store()?
            .score_importance(namespace.as_deref(), project.as_deref(), weights);
    // Nothing is written when it fails, and Python words the failure.
    let scored = scored.map_err(|e| Failure::NotServed(e.to_string()))?;
    Ok(format!("Updated importance scores for {scored} chunks."))
}

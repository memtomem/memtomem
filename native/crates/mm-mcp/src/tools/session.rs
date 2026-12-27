//! The actions about the state of this process: the session, its working memory, the current
//! namespace and the bound project (server/tools/session.py, scratch.py, namespace.py).

use super::{Context, within};
use crate::args::Args;
use crate::backend::{Answer, Failure, SummaryJob};
use crate::dates;
use crate::names::{self, AGENT_PREFIX, UNBOUND};
use crate::state::{Session, end_metadata};
use crate::text::head;
use mm_core::labels::LabelError;
use mm_core::py;
use mm_core::pyjson::Val;
use mm_store::sessions::PROVENANCE_KIND;
use mm_store::write::WriteError;

/// What reached the caller of a storage method: SQLite's own exception.
pub fn storage(error: WriteError) -> Failure {
    match error {
        WriteError::StampChanged(text) => Failure::Known(text),
        WriteError::Raised(class, text) => LabelError::Raised(class, text).into(),
        WriteError::NeedsPython(why) => Failure::NotServed(why),
        other => Failure::Internal("OperationalError".into(), other.to_string()),
    }
}

/// `str(uuid4())`.
fn uuid4() -> Answer<String> {
    let mut b = [0u8; 16];
    getrandom::fill(&mut b).map_err(|e| Failure::Internal("OSError".into(), e.to_string()))?;
    b[6] = b[6] & 0x0f | 0x40;
    b[8] = b[8] & 0x3f | 0x80;
    let hex: String = b.iter().map(|b| format!("{b:02x}")).collect();
    let parts = [
        &hex[..8],
        &hex[8..12],
        &hex[12..16],
        &hex[16..20],
        &hex[20..],
    ];
    Ok(parts.join("-"))
}

fn given(value: Option<String>) -> Option<String> {
    value.filter(|text| !text.is_empty())
}

pub fn start(args: &Args, cx: &Context) -> Answer<String> {
    let agent = args.optional("agent_id");
    if let Some(agent) = &agent {
        names::agent_id(agent).map_err(Failure::Known)?;
    }
    let bound = agent.clone().filter(|agent| agent != UNBOUND);
    let namespace = args.optional("namespace");
    if let Some(namespace) = &namespace {
        names::namespace(namespace).map_err(Failure::Known)?;
    }
    (cx.open)()?;
    // A session that ends with a model's summary has to be Python's from its start.
    cx.backend.auto_summary()?;
    let store = cx.backend.store()?;
    let id = uuid4()?;
    let namespace = namespace
        .or_else(|| bound.as_ref().map(|agent| format!("{AGENT_PREFIX}{agent}")))
        .or_else(|| cx.state.namespace())
        .unwrap_or_else(|| "default".into());

    let mut lines = vec![format!("Session started: {id}")];
    if let Some(before) = cx.state.session() {
        let drained = cx.state.drained();
        let kinds = store.session_event_kinds(&before.id).map_err(storage)?;
        let complete = drained && !cx.state.has_gap(&before.id);
        let (_, mut metadata) = end_metadata(&kinds, true);
        metadata.push(("auto_ended".into(), Val::Bool(true)));
        if !complete {
            metadata.push(("provenance_incomplete".into(), Val::Bool(true)));
        }
        const REASON: &str = "superseded by new mem_session_start";
        store
            .end_session(
                &before.id,
                Some(&format!("[auto-ended: {REASON}]")),
                metadata,
            )
            .map_err(storage)?;
        cx.state.forget_flag(&before.id);
        store.scratch_cleanup(&before.id).map_err(storage)?;
        lines.push(format!(
            "(auto-ended previous session {}... — {REASON})",
            head(&before.id, 8)
        ));
        if !drained {
            lines.push(
                "(warning: writes still in flight — the superseded session's event counts may be \
                 short)"
                    .into(),
            );
        }
    }
    let title = given(args.optional("title"));
    let mut metadata = vec![("provenance".to_owned(), Val::Str(PROVENANCE_KIND.into()))];
    metadata.extend(
        title
            .clone()
            .map(|title| ("title".to_owned(), Val::Str(title))),
    );
    let recorded = agent.as_deref().unwrap_or(UNBOUND);
    store
        .create_session(&id, recorded, &namespace, metadata)
        .map_err(storage)?;
    cx.state.set_session(Some(Session {
        id,
        agent: bound.clone(),
    }));

    lines.extend(title.map(|title| format!("- Title: {title}")));
    lines.push(match bound {
        Some(agent) => format!("- Agent: {agent}"),
        None => "- Agent: (none — no agent bound)".into(),
    });
    lines.push(format!("- Namespace: {namespace}"));
    Ok(lines.join("\n"))
}

pub fn end(args: &Args, cx: &Context) -> Answer<String> {
    (cx.open)()?;
    let Some(session) = cx.state.session() else {
        return Ok("No active session.".into());
    };
    let done = close(args, cx, &session);
    if let Err(Failure::NotServed(_)) = done {
        return done;
    }
    // An end that failed is not tried again, so nothing may be left bound to the session.
    cx.state.set_session(None);
    cx.state.forget_flag(&session.id);
    done
}

fn close(args: &Args, cx: &Context, session: &Session) -> Answer<String> {
    let store = cx.backend.store()?;
    let drained = cx.state.drained();
    let kinds = store.session_event_kinds(&session.id).map_err(storage)?;
    let (counts, mut metadata) = end_metadata(&kinds, drained);
    let summary = given(args.optional("summary"));
    let force_unsafe = args.flag("force_unsafe");
    let guard = |summary| {
        cx.backend.guard_summary(&SummaryJob {
            session: &session.id,
            agent: session.agent.as_deref(),
            summary,
            events: kinds.len(),
            force_unsafe,
        })
    };
    // Nothing is written before the last answer that can leave the session open.
    let guarded = summary.as_deref().map(guard).transpose()?;
    let skipped = match &summary {
        Some(_) => None,
        None => Some(cx.backend.auto_summary()?),
    };
    let kept = match &guarded {
        Some(guarded) if !guarded.blocked => {
            let manual = Val::Str("manual".into());
            metadata.push(("summary_provenance".into(), manual));
            summary.as_deref()
        }
        _ => None,
    };
    if drained && cx.state.has_gap(&session.id) {
        metadata.push(("provenance_incomplete".into(), Val::Bool(true)));
    }
    store
        .end_session(&session.id, kept, metadata)
        .map_err(storage)?;
    let archived = match &guarded {
        Some(guarded) if guarded.blocked => {
            Some("Session summary blocked by the redaction guard; no file was written.".to_owned())
        }
        Some(guarded) => guarded.archive.as_ref().and_then(|archive| {
            match cx.backend.write_summary(archive, force_unsafe) {
                Ok(chunks) => chunks.map(|chunks| {
                    format!("- Summary chunk: {} ({chunks} chunks)", archive.namespace)
                }),
                Err(error) => {
                    eprintln!(
                        "memtomem: session_summary_chunk_persist_failed session_id={}: {error:?}",
                        session.id
                    );
                    None
                }
            }
        }),
        None => None,
    };
    let cleaned = store.scratch_cleanup(&session.id).map_err(storage)?;

    let counted: Vec<String> = counts.iter().map(|(k, n)| format!("{k}:{n}")).collect();
    let mut lines = vec![
        format!("Session ended: {}", session.id),
        format!("- Events: {} ({})", kinds.len(), counted.join(", ")),
    ];
    if !drained {
        lines.push("- Warning: writes still in flight — event counts may be short".into());
    }
    if let Some(summary) = kept {
        lines.push(format!("- Summary: {}...", head(summary, 100)));
    } else if let Some(why) = skipped {
        lines.push(format!("- Auto summary: skipped ({why})"));
    }
    lines.extend(archived);
    if cleaned > 0 {
        lines.push(format!("- Working memory cleaned: {cleaned} entries"));
    }
    Ok(lines.join("\n"))
}

pub fn list(args: &Args, cx: &Context) -> Answer<String> {
    let limit = match within(args.int("limit"), 1, 200) {
        Ok(limit) => limit,
        Err(given) => {
            return Ok(format!(
                "Error: limit must be between 1 and 200, got {given}."
            ));
        }
    };
    (cx.open)()?;
    let (agent, since) = (args.optional("agent_id"), args.optional("since"));
    let store = cx.backend.store()?;
    let rows = store
        .list_sessions(agent.as_deref(), since.as_deref(), limit)
        .map_err(storage)?;
    if rows.is_empty() {
        return Ok("No sessions found.".into());
    }
    let mut lines = vec![format!("Sessions: {}\n", rows.len())];
    for row in rows {
        let status = if row.ended_at.is_none() {
            "active"
        } else {
            "ended"
        };
        let title = match mm_core::pyjson::get(&row.metadata, "title") {
            None => String::new(),
            Some(Val::Str(title)) if title.is_empty() => String::new(),
            Some(Val::Str(title)) => format!(" \"{title}\""),
            Some(_) => return Err(Failure::NotServed("a session title is not text".into())),
        };
        let summary = match given(row.summary) {
            Some(summary) => format!(" — {}...", head(&summary, 60)),
            None => String::new(),
        };
        lines.push(format!(
            "  [{status}] {}...{title} ({}) {}{summary}",
            head(&row.id, 8),
            row.agent_id,
            row.started_at
        ));
    }
    Ok(lines.join("\n"))
}

pub fn scratch_set(args: &Args, cx: &Context) -> Answer<String> {
    let ttl = args.int("ttl_minutes").as_i64();
    if let Some(ttl) = ttl.filter(|ttl| *ttl <= 0) {
        return Ok(format!(
            "Error: ttl_minutes must be a positive number, got {ttl}."
        ));
    }
    (cx.open)()?;
    let expires = match ttl {
        None => None,
        Some(minutes) => Some(
            dates::minutes_from_now(minutes)
                .ok_or_else(|| Failure::NotServed("ttl_minutes is past the last year".into()))?,
        ),
    };
    let key = args.string("key");
    let session = cx.ambient.session_id();
    let store = cx.backend.store()?;
    store
        .scratch_set(&key, &args.string("value"), session, expires.as_deref())
        .map_err(storage)?;
    let mut out = format!("Stored: {key}");
    if let Some(minutes) = ttl {
        out += &format!(" (expires in {minutes}m)");
    }
    if let Some(session) = session {
        out += &format!(" [session: {}...]", head(session, 8));
    }
    Ok(out)
}

pub fn scratch_get(args: &Args, cx: &Context) -> Answer<String> {
    (cx.open)()?;
    let store = cx.backend.store()?;
    let Some(key) = args.optional("key") else {
        let rows = store
            .scratch_list(cx.ambient.session_id())
            .map_err(storage)?;
        if rows.is_empty() {
            return Ok("Working memory is empty.".into());
        }
        let mut lines = vec![format!("Working memory: {} entries\n", rows.len())];
        for row in rows {
            let expires = given(row.expires_at).map(|at| format!(" (expires: {at})"));
            let promoted = if row.promoted { " [promoted]" } else { "" };
            lines.push(format!(
                "  {}: {}...{}{promoted}",
                row.key,
                head(&row.value, 60).replace('\n', " "),
                expires.unwrap_or_default()
            ));
        }
        return Ok(lines.join("\n"));
    };
    let Some(row) = store.scratch_get(&key).map_err(storage)? else {
        return Ok(format!("Key '{key}' not found in working memory."));
    };
    let mut parts = vec![format!("**{}**: {}", row.key, row.value)];
    parts.extend(given(row.expires_at).map(|at| format!("\nExpires: {at}")));
    if row.promoted {
        parts.push("\n(promoted to long-term memory)".into());
    }
    Ok(parts.join("\n"))
}

pub fn namespace_set(args: &Args, cx: &Context) -> Answer<String> {
    let namespace = args.string("namespace");
    names::namespace(&namespace).map_err(Failure::Known)?;
    (cx.open)()?;
    cx.state.set_namespace(&namespace);
    Ok(format!("Session namespace set to '{namespace}'"))
}

pub fn namespace_get(cx: &Context) -> Answer<String> {
    (cx.open)()?;
    Ok(match &cx.ambient.namespace {
        None => "No session namespace set (using global default)".into(),
        Some(namespace) => format!("Current session namespace: '{namespace}'"),
    })
}

pub fn namespace_list(cx: &Context) -> Answer<String> {
    (cx.open)()?;
    let rows = cx.backend.namespaces()?;
    if rows.is_empty() {
        return Ok("No namespaces have chunks listed under the Sources visibility rule.".into());
    }
    let mut lines = vec![format!("Namespaces ({} total):\n", rows.len())];
    lines.extend(rows.iter().map(|(name, n)| format!("  {name}: {n} chunks")));
    Ok(lines.join("\n"))
}

pub fn project_bind(args: &Args, cx: &Context) -> Answer<String> {
    let root = args.string("project_root");
    if py::strip(&root).is_empty() {
        return Ok("Error: project_root must be a non-empty absolute path.".into());
    }
    cx.backend.check_directory(&root, "project_root")?;
    (cx.open)()?;
    cx.backend.bind_project(&root)
}

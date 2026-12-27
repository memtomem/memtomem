//! The file that keeps a session's summary (`server/tools/session.py`): one redaction decision
//! over its exact bytes, then the write and its index under one hold of the file's lock.

use super::file::{self, LockFailure};
use super::tier::Tiers;
use super::{Adder, Halt};
use crate::engine::{RunOptions, Written, namespace::Request};
use crate::privacy::{Decision, enforce_write_guard};
use mm_core::isotime::utc_isoformat_seconds;
use mm_core::py;
use std::io::{self, Write};
use std::path::{Path, PathBuf};

pub struct Summary<'a> {
    pub session: &'a str,
    pub agent: Option<&'a str>,
    pub text: &'a str,
    /// How many events the session has.
    pub events: usize,
}

#[derive(Debug, Clone, PartialEq)]
pub struct Archive {
    pub content: String,
    pub target: PathBuf,
    pub namespace: String,
}

/// `_format_session_summary`.
fn render(summary: &Summary, ended_at: &str) -> String {
    let Summary {
        session,
        agent,
        text,
        events,
    } = summary;
    let agent = agent.filter(|agent| !agent.is_empty());
    let tag = agent.map_or(String::new(), |agent| format!(", \"agent={agent}\""));
    format!(
        "---\nsession_id: {session}\nagent_id: {}\nended_at: {ended_at}\nevent_count: {events}\n\
         ---\n\n## Session summary: {session}\n\n> tags: [\"session-summary\"{tag}]\n\n{}\n",
        agent.unwrap_or("null"),
        py::strip(text)
    )
}

/// `atomic_write_bytes`: a new file takes the place of whatever is at `path`.
fn replace(path: &Path, data: &[u8], unique: &str) -> io::Result<Option<(u64, u64)>> {
    let parent = path.parent().unwrap_or(Path::new("."));
    std::fs::create_dir_all(parent)?;
    let name = path.file_name().unwrap_or_default().to_string_lossy();
    let aside = parent.join(format!(".{name}.{unique}.tmp"));
    let mut options = std::fs::OpenOptions::new();
    options.write(true).create_new(true);
    #[cfg(unix)]
    std::os::unix::fs::OpenOptionsExt::mode(&mut options, 0o600);
    let mut file = options.open(&aside)?;
    let written = file.write_all(data).and_then(|()| file.sync_all());
    let placed = written
        .and_then(|()| file.metadata())
        .and_then(|found| std::fs::rename(&aside, path).map(|()| found));
    if placed.is_err() {
        // The first failure is the one to report.
        let _ = std::fs::remove_file(&aside);
    }
    #[cfg(unix)]
    let identity = |found: std::fs::Metadata| {
        use std::os::unix::fs::MetadataExt;
        Some((found.dev(), found.ino()))
    };
    #[cfg(not(unix))]
    let identity = |_: std::fs::Metadata| None;
    placed.map(identity)
}

impl Adder<'_> {
    /// `_prepare_summary_archive`: `None` when there is no directory it may go to.
    fn archive(&self, summary: &Summary, log: &mut Vec<String>) -> Result<Option<Archive>, Halt> {
        if self.config.indexing.memory_dirs.is_empty() {
            return Ok(None);
        }
        let tiers = Tiers::new(self.env, &self.config.indexing);
        let ended_at = utc_isoformat_seconds((self.sources.now_us)().div_euclid(1_000_000));
        let name = format!("sessions/{}/{}.md", &ended_at[..7], summary.session);
        let target = tiers
            .user_base()
            .and_then(|base| tiers.scope_target(&base, &name, "user"));
        match target {
            Ok(target) => Ok(Some(Archive {
                content: render(summary, &ended_at),
                target,
                namespace: format!("archive:session:{}", summary.session),
            })),
            Err(Halt::Refuse { text, .. }) => {
                log.push(format!(
                    "session_summary_archive_declined session_id={} reason={text}",
                    summary.session
                ));
                Ok(None)
            }
            Err(other) => Err(other),
        }
    }

    /// `_guard_and_prepare_summary`: whether the summary may be kept nowhere, and its file.
    pub fn guard_summary(
        &self,
        summary: &Summary,
        force_unsafe: bool,
        log: &mut Vec<String>,
    ) -> (bool, Option<Archive>) {
        let judged = self.archive(summary, log).and_then(|archive| {
            let scope = match &archive {
                Some(archive) => {
                    let tiers = Tiers::new(self.env, &self.config.indexing);
                    tiers.classify(&archive.target)?.0
                }
                None => "user",
            };
            Ok((archive, scope))
        });
        // What cannot be judged is not known to be safe.
        let Ok((archive, scope)) = judged else {
            log.push(format!(
                "session_summary_guard_errored_failing_closed session_id={}",
                summary.session
            ));
            return (true, None);
        };
        let text = archive.as_ref().map_or(summary.text, |a| &a.content);
        let context = [("session_id", summary.session)];
        let verdict = enforce_write_guard(
            text,
            "mcp_session_end",
            force_unsafe,
            scope,
            false,
            &context,
        );
        log.extend(verdict.audit);
        let blocked = matches!(
            verdict.decision,
            Decision::Blocked | Decision::BlockedProjectShared
        );
        (blocked, archive)
    }

    /// `_write_summary_archive`: the chunks the file became; `None` when it was not written or
    /// not indexed.
    pub fn write_summary(
        &self,
        archive: &Archive,
        force_unsafe: bool,
        log: &mut Vec<String>,
    ) -> Result<Option<usize>, String> {
        let target = &archive.target;
        let link = std::fs::symlink_metadata(target).is_ok_and(|found| found.is_symlink());
        let refused = if link {
            Some("symlink")
        } else if self.engine.is_excluded(target).map_err(|e| e.to_string())? {
            Some("excluded")
        } else if self
            .engine
            .is_read_only_source(target)
            .map_err(|e| e.to_string())?
        {
            Some("read_only")
        } else {
            None
        };
        if let Some(reason) = refused {
            log.push(format!(
                "session_summary_target_refused reason={reason} path={}",
                target.display()
            ));
            return Ok(None);
        }
        let unique = (self.sources.unique)()?;
        let stats = file::lock(target, |_| {
            let identity = replace(target, archive.content.as_bytes(), &unique)
                .map_err(|error| error.to_string())?;
            // The parent resolved and the name as given: a link that took the name since must
            // not say which file's chunks these are.
            let parent = target.parent().unwrap_or(Path::new("."));
            let parent = mm_core::paths::resolve(parent).map_err(|error| error.to_string())?;
            let written = Written {
                source_path: parent.join(target.file_name().unwrap_or_default()),
                identity,
                append_region: None,
                valve_text: Some(archive.content.clone()),
            };
            let run = RunOptions {
                request: Request {
                    explicit: Some(archive.namespace.clone()),
                    ..Request::default()
                },
                force_unsafe,
                ..RunOptions::default()
            };
            self.engine
                .index_written(&written, &run)
                .map_err(|error| error.to_string())
        });
        let stats = match stats {
            Ok(stats) => stats?,
            Err(LockFailure::Timeout) => return Err("the file's lock was not given up".into()),
            Err(LockFailure::Refused(why)) => return Err(why.into()),
            Err(LockFailure::Other(why)) => return Err(why),
        };
        log.extend(stats.warnings);
        if let Some(raised) = stats.raised {
            return Err(raised.message);
        }
        if let Some((_, why)) = stats.unsupported.first() {
            return Err(why.clone());
        }
        if stats.indexed_chunks == 0 {
            log.push(format!(
                "session_summary_chunk_indexed_zero path={} relinked={}",
                target.display(),
                stats.relinked_files
            ));
            return Ok(None);
        }
        Ok(Some(stats.indexed_chunks))
    }
}

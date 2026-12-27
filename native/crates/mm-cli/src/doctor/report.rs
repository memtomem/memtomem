//! What an inspection of an agent's settings found (`Report` in `_claude_mcp.py`).

use super::{Dict, dict, text};
use crate::click::Client;
use mm_core::pyjson::{Val, dumps, get};
use std::path::{Path, PathBuf};

#[derive(Default)]
pub struct Report {
    pub findings: Vec<Dict>,
    pub incomplete: bool,
    pub current_risk: bool,
    pub install_risk: bool,
    pub reusable: bool,
    /// Where each registration can be edited.
    pub manual_sources: Vec<(PathBuf, Vec<String>)>,
    pub shadowed_manual: bool,
    pub plugin_paths: Vec<PathBuf>,
    /// The files as they were read. An edit is refused when one is another since.
    pub snapshots: Vec<(PathBuf, Option<Vec<u8>>)>,
}

impl Report {
    pub fn exit_code(&self) -> i32 {
        if self.incomplete {
            2
        } else {
            i32::from(self.current_risk || self.install_risk)
        }
    }

    fn status(&self) -> &'static str {
        match self.exit_code() {
            2 => "incomplete",
            1 => "risk",
            _ => "pass",
        }
    }

    pub fn add<const N: usize>(&mut self, code: &str, message: &str, detail: [(&str, Val); N]) {
        let mut finding = dict([("code", text(code)), ("message", text(message))]);
        finding.extend(dict(detail));
        self.findings.push(finding);
    }

    pub fn unknown(&mut self, message: &str) {
        self.incomplete = true;
        self.add("incomplete", message, []);
    }

    pub fn has(&self, code: &str) -> bool {
        self.findings
            .iter()
            .any(|f| string(f, "code") == Some(code))
    }

    /// Registrations found in this state.
    pub fn manual(&self, state: &str) -> usize {
        let named = |finding: &&Dict| {
            string(finding, "code") == Some("manual_registration")
                && string(finding, "state") == Some(state)
        };
        self.findings.iter().filter(named).count()
    }

    /// Drops the advice to remove a manual registration.
    pub fn keep_manual(&mut self) {
        for finding in &mut self.findings {
            finding.retain(|(name, _)| name != "remediation");
        }
    }

    pub fn snapshot(&mut self, path: &Path, raw: Option<Vec<u8>>) {
        match self.snapshots.iter_mut().find(|(known, _)| known == path) {
            Some((_, slot)) => *slot = raw,
            None => self.snapshots.push((path.to_owned(), raw)),
        }
    }

    /// What a partial inspection found, and whether it was whole.
    pub fn take(&mut self, part: Report) -> bool {
        for (path, raw) in part.snapshots {
            self.snapshot(&path, raw);
        }
        self.findings.extend(part.findings);
        self.incomplete |= part.incomplete;
        !part.incomplete
    }

    pub fn shown(&self, client: Client, json: bool) -> String {
        if json {
            let findings = self.findings.iter().cloned().map(Val::Dict).collect();
            let payload = dict([
                ("status", text(self.status())),
                ("complete", Val::Bool(!self.incomplete)),
                ("current_risk", Val::Bool(self.current_risk)),
                ("plugin_install_risk", Val::Bool(self.install_risk)),
                ("reusable_registration", Val::Bool(self.reusable)),
                ("findings", Val::List(findings)),
            ]);
            return dumps(&Val::Dict(payload), Some(2), true) + "\n";
        }
        let (label, name) = match client {
            Client::Claude => ("Claude", "claude"),
            Client::Agy => ("Antigravity", "agy"),
            Client::Codex => ("Codex", "codex"),
        };
        let mut out = format!("{label} MCP: {}\n", self.status());
        for finding in &self.findings {
            let of = |name| string(finding, name).unwrap_or_default();
            out += &format!("  {}", of("message"));
            if get(finding, "name").is_some() {
                out += &format!(" [{}: {}; {}]", of("scope"), of("name"), of("state"));
            }
            out += "\n";
            if let Some(warning) = string(finding, "coverage_warning") {
                out += &format!("    Warning: {warning}\n");
            }
            for detail in ["path", "backup"] {
                if let Some(value) = string(finding, detail) {
                    out += &format!("    {detail}: {value}\n");
                }
            }
            if let Some(remedy) = string(finding, "remediation") {
                out += &format!(
                    "    To keep the plugin, remove only this manual registration: {remedy}\n"
                );
            }
        }
        if self.current_risk {
            if !self.incomplete
                && !self.shadowed_manual
                && self.manual("configured") == 1
                && self.manual_sources.len() == 1
                && self.plugin_paths.len() == 1
            {
                out += &format!(
                    "  To retain manual MCP and plugin skills: mm doctor --mcp-client {name} \
                     --reconcile keep-manual (preview; add --apply to write).\n"
                );
            }
            for finding in &self.findings {
                if let Some(command) = string(finding, "uninstall_command") {
                    out += &format!("  To keep the manual setup instead: {command}\n");
                }
            }
        }
        out
    }
}

pub fn string<'a>(finding: &'a Dict, name: &str) -> Option<&'a str> {
    match get(finding, name)? {
        Val::Str(text) => Some(text),
        _ => None,
    }
}

//! What a finished run prints.

use super::{Console, DrainResult, RunStats};
use crate::engine::debounce::MAX_DRAIN_ATTEMPTS;
use mm_core::filter::has_namespace_prefix;
use mm_core::py::{self, push_json_str, scrub_text};

/// `click.style`.
pub fn yellow(text: impl AsRef<str>) -> String {
    format!("\x1b[33m{}\x1b[0m", text.as_ref())
}

pub fn red(text: impl AsRef<str>) -> String {
    format!("\x1b[31m{}\x1b[0m", text.as_ref())
}

pub fn secho(console: &mut dyn Console, text: String) {
    console.out(&(text + "\n"));
}

/// `json.dumps(text)`.
pub fn dumps_str(text: &str) -> String {
    let mut out = String::with_capacity(text.len() + 2);
    push_json_str(&mut out, text, true);
    out
}

pub fn run(console: &mut dyn Console, s: &RunStats, path: &str, system_prefixes: &[String]) {
    console.out(&format!(
        "Indexed {} file(s): {} new, {} unchanged, {} deleted ({}ms)\n",
        s.total_files,
        s.indexed_chunks,
        s.skipped_chunks,
        s.deleted_chunks,
        py::fixed(py::round(s.duration_ms, 1), 0)
    ));
    blocked(console, s);
    if !s.exempted_paths.is_empty() {
        secho(
            console,
            yellow(format!(
                "  {} file(s) indexed under a declared redaction exemption (frontmatter \
                 `redaction: documents-patterns`, audit-logged):",
                s.exempted_paths.len()
            )),
        );
        for p in &s.exempted_paths {
            secho(console, yellow(format!("    {}", scrub_text(p))));
        }
    }
    namespaces(console, s, path, system_prefixes);
    if s.namespaces.restored_from_name > 0 {
        let n = s.namespaces.restored_from_name;
        console.out(&format!(
            "  {n} file(s) took their namespace from their day-file name.\n"
        ));
    }
    if s.namespaces.undecoded_names > 0 {
        let n = s.namespaces.undecoded_names;
        secho(
            console,
            yellow(format!(
                "  {n} day file(s) are named for a namespace that could not be read from the \
                 name, and were indexed into the rules' or session's namespace."
            )),
        );
        secho(
            console,
            yellow("  → To put one back: mm index --force --namespace <namespace> <file>"),
        );
    }
    if s.chunks_missing_vectors > 0 {
        let n = s.chunks_missing_vectors;
        secho(
            console,
            yellow(format!(
                "  {n} unchanged chunk(s) have no embedding; dense search will not find them."
            )),
        );
        secho(
            console,
            yellow(format!("  → To re-embed: mm index --force {path}")),
        );
    }
    errors(console, s);
}

fn blocked(console: &mut dyn Console, s: &RunStats) {
    let total = s.blocked_paths.len();
    if total == 0 {
        return;
    }
    secho(
        console,
        yellow(format!("  {total} file(s) blocked by redaction guard:")),
    );
    for p in &s.blocked_paths {
        secho(console, yellow(format!("    {}", scrub_text(p))));
    }
    if total > s.blocked_project_shared {
        secho(
            console,
            yellow(
                "  → re-run with --force-unsafe to index the non-project_shared files anyway \
                 (audit-logged).",
            ),
        );
        let markdown = |p: &String| {
            let p = py::lower(p);
            p.ends_with(".md") || p.ends_with(".markdown")
        };
        if s.blocked_paths.iter().any(markdown) {
            secho(
                console,
                yellow(
                    "  → for a Markdown note that documents the patterns, declare `redaction: \
                     documents-patterns` in its frontmatter (audit-logged, and refused for \
                     project_shared files)",
                ),
            );
        }
    }
    if s.blocked_project_shared > 0 {
        secho(
            console,
            yellow(format!(
                "  → {} file(s) are in the project_shared tier — hard-refused; --force-unsafe \
                 does not apply. Move them to user/project_local or remove the secret.",
                s.blocked_project_shared
            )),
        );
    }
}

fn namespaces(console: &mut dyn Console, s: &RunStats, path: &str, system_prefixes: &[String]) {
    let tally = &s.namespaces;
    if tally.preserved_against_rules > 0 {
        let n = tally.preserved_against_rules;
        secho(
            console,
            yellow(format!(
                "  {n} file(s) kept their stored namespace; current rules would assign \
                 differently."
            )),
        );
        secho(
            console,
            yellow(format!(
                "  → To apply the rules: mm index --reassign-namespaces {path}"
            )),
        );
    }
    if tally.reassigned == 0 {
        return;
    }
    let n = tally.reassigned;
    secho(
        console,
        yellow(format!(
            "  {n} file(s) reassigned to a rule-resolved namespace:"
        )),
    );
    for ((from, to), files) in &tally.moves {
        secho(
            console,
            yellow(format!("    {from} → {to}: {files} file(s)")),
        );
    }
    let system = |ns: &str| has_namespace_prefix(ns, system_prefixes);
    let exposed = tally
        .moves
        .keys()
        .filter(|(from, to)| system(from) && !system(to))
        .count();
    if exposed > 0 {
        secho(
            console,
            red(format!(
                "  → {exposed} of these moves take rows out of a system-scoped namespace (agent \
                 session or archive scope). Those chunks are now visible to a default search."
            )),
        );
    }
}

/// `_REDACTION_BLOCKED_RE`: the errors the blocked summary stands for.
fn is_redaction_line(line: &str) -> bool {
    let Some(at) = line.rfind(": redaction_blocked (hits=") else {
        return false;
    };
    let rest = &line[at + ": redaction_blocked (hits=".len()..];
    let Some((hits, rest)) = rest.split_once(", scope=") else {
        return false;
    };
    let Some((scope, decision)) = rest.split_once(", decision=") else {
        return false;
    };
    !hits.is_empty()
        && hits.chars().all(|c| py::decimal_digit(c).is_some())
        && !scope.is_empty()
        && !scope.contains(',')
        && decision.strip_suffix(')').is_some_and(|d| !d.contains(')'))
}

fn errors(console: &mut dyn Console, s: &RunStats) {
    let mut any_retryable = false;
    for e in s.errors.iter().filter(|e| !is_redaction_line(e)) {
        let shown = scrub_text(e);
        if s.retryable_errors.contains(e) {
            secho(console, yellow(format!("  ERROR (retryable): {shown}")));
            any_retryable = true;
        } else {
            secho(console, red(format!("  ERROR: {shown}")));
        }
    }
    if any_retryable {
        secho(
            console,
            yellow("  → re-run the same `mm index` command once the chunk store is reachable."),
        );
    }
}

fn json_list<T>(items: &[T], item: impl Fn(&T) -> String) -> String {
    let items: Vec<String> = items.iter().map(item).collect();
    format!("[{}]", items.join(", "))
}

pub fn drained(console: &mut dyn Console, r: &DrainResult, as_json: bool, label: &str) {
    if as_json {
        let path = |p: &String| dumps_str(p);
        let failure = |(p, m): &(String, String)| {
            format!(
                "{{\"path\": {}, \"message\": {}}}",
                dumps_str(p),
                dumps_str(m)
            )
        };
        console.out(&format!(
            "{{\"indexed\": {}, \"skipped\": {}, \"errors\": {}, \"retryable_errors\": {}, \
             \"dropped\": {}, \"retryable_dropped\": {}, \"remaining\": {}}}\n",
            json_list(&r.indexed, path),
            json_list(&r.skipped, path),
            json_list(&r.errors, failure),
            json_list(&r.errors, failure),
            json_list(&r.dropped, failure),
            json_list(&r.retryable_dropped, failure),
            r.remaining
        ));
        return;
    }
    console.out(&format!(
        "{label}\n  Indexed: {}\n  Skipped: {}\n",
        r.indexed.len(),
        r.skipped.len()
    ));
    if !r.errors.is_empty() {
        console.out(&format!("  Errors: {}\n", r.errors.len()));
        for (p, m) in &r.errors {
            secho(console, yellow(format!("    ERROR (retryable): {p}: {m}")));
        }
        secho(
            console,
            yellow("  → Retry once the chunk store is reachable; queued entries will drain later."),
        );
    }
    let (spent, permanent): (Vec<_>, Vec<_>) = r
        .dropped
        .iter()
        .partition(|item| r.retryable_dropped.contains(item));
    if !permanent.is_empty() {
        console.out(&format!("  Dropped (permanent): {}\n", permanent.len()));
        for (p, m) in permanent {
            secho(
                console,
                red(format!("    {p}: {m} — fix the cause, then: mm index {p}")),
            );
        }
    }
    if !spent.is_empty() {
        console.out(&format!(
            "  Dropped after {MAX_DRAIN_ATTEMPTS} retryable attempts: {}\n",
            spent.len()
        ));
        for (p, m) in spent {
            secho(
                console,
                yellow(format!(
                    "    ERROR (retryable): {p}: {m} — once the chunk store is reachable: mm \
                     index {p}"
                )),
            );
        }
    }
    console.out(&format!("  Remaining in queue: {}\n", r.remaining));
}

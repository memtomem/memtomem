//! `mm doctor`: the memtomem processes of this machine and the directory they meet in, and with
//! an option what the agents of this user start as memtomem.

mod clients;
mod report;

use crate::click::DoctorArgs;
use crate::output;
use mm_core::instance::report::{Found, Snapshot, is_running, snapshot};
use mm_core::py;
use mm_core::pyjson::{Val, dumps};
use std::collections::BTreeMap;
use std::time::SystemTime;

const BUSY: usize = 10;
const HOUR: f64 = 3600.0;
const DAY: f64 = 86400.0;

type Dict = Vec<(String, Val)>;

pub(crate) fn dict<const N: usize>(items: [(&str, Val); N]) -> Dict {
    items.map(|(name, value)| (name.to_owned(), value)).into()
}

pub(crate) fn text(value: impl Into<String>) -> Val {
    Val::Str(value.into())
}

fn number(value: usize) -> Val {
    Val::Int(value as i128)
}

/// `CheckResult`.
struct Check {
    name: &'static str,
    status: &'static str,
    message: String,
    detail: Option<String>,
    data: Option<Dict>,
}

/// `InstanceRow`.
struct Row {
    pid: u64,
    procid: String,
    ppid: u64,
    digest: String,
    age: Option<f64>,
    parent: &'static str,
    presence: bool,
}

/// `Err` is why the Python program has to run it.
pub fn run(args: &DoctorArgs) -> Result<i32, String> {
    if let Some(client) = args.client {
        let report = clients::examine(client, args.reconcile, args.apply)?;
        let shown = report.shown(client, args.json);
        let told = output::stdout(&shown);
        return Ok(if told.is_err() { 1 } else { report.exit_code() });
    }
    let found = snapshot().map_err(|error| error.to_string())?;
    if found.refused_legacy {
        return Err("a directory of an older memtomem is not private".into());
    }
    if found.daemons {
        return Err("a shared daemon has left its lock file".into());
    }
    let rows = rows(&found);
    let mut checks = vec![
        runtime_dir(&found),
        processes(&found, &rows),
        hygiene(&found),
        daemons(&found),
    ];
    let warnings = clients::registration_warnings()?;
    if !warnings.is_empty() {
        checks.push(Check {
            name: "mcp-update-coverage",
            status: "warn",
            message: "Check MCP registration settings for mem_update_coverage.".into(),
            detail: Some(warnings.join("\n")),
            data: None,
        });
    }
    let has = |status| checks.iter().any(|check| check.status == status);
    let status = match (has("fail"), has("warn")) {
        (true, _) => "fail",
        (_, true) => "warn",
        _ => "pass",
    };
    let shown = if args.json {
        json(status, &checks, &rows, &found)
    } else {
        table(&checks, &rows)
    };
    let told = output::stdout(&shown);
    Ok(i32::from(status == "fail" || told.is_err()))
}

fn optional(value: Option<&String>) -> Val {
    value.map_or(Val::None, text)
}

fn json(status: &str, checks: &[Check], rows: &[Row], found: &Snapshot) -> String {
    let check = |check: &Check| {
        Val::Dict(dict([
            ("name", text(check.name)),
            ("status", text(check.status)),
            ("message", text(check.message.clone())),
            ("detail", optional(check.detail.as_ref())),
            ("data", check.data.clone().map_or(Val::None, Val::Dict)),
        ]))
    };
    let row = |row: &Row| {
        Val::Dict(dict([
            ("pid", Val::Int(row.pid.into())),
            ("procid", text(row.procid.clone())),
            ("recorded_ppid", Val::Int(row.ppid.into())),
            ("store_digest", text(row.digest.clone())),
            ("age_seconds", row.age.map_or(Val::None, Val::Float)),
            ("recorded_parent", text(row.parent)),
            ("recorded_ppid_is_one", Val::Bool(row.ppid == 1)),
            ("kind", text(row.kind())),
        ]))
    };
    let whole = dict([
        ("status", text(status)),
        ("checks", Val::List(checks.iter().map(check).collect())),
        ("instances", Val::List(rows.iter().map(row).collect())),
        ("complete", Val::Bool(complete(found))),
    ]);
    dumps(&Val::Dict(whole), Some(2), true) + "\n"
}

fn table(checks: &[Check], rows: &[Row]) -> String {
    let mut out = String::new();
    for check in checks {
        let (glyph, colour) = match check.status {
            "pass" => ("✓", "\x1b[32m"),
            "fail" => ("✗", "\x1b[31m"),
            "warn" => ("!", "\x1b[33m"),
            _ => ("·", ""),
        };
        out += &format!("{colour}{glyph} {}\x1b[0m\n", check.message);
        for line in check.detail.as_deref().map_or(vec![], py::splitlines) {
            out += &format!("  {line}\n");
        }
    }
    if rows.is_empty() {
        return out;
    }
    out += &format!(
        "\n\x1b[1m{:>8}  {:>8}  {:<10}  {:<10}  {:>7}  PARENT STATE\x1b[0m\n",
        "PID", "PARENT", "RECORD", "STORE", "AGE"
    );
    let mut sorted: Vec<&Row> = rows.iter().collect();
    sorted.sort_by(|a, b| {
        let age = |row: &Row| row.age.unwrap_or(0.0);
        age(b).total_cmp(&age(a)).then(a.pid.cmp(&b.pid))
    });
    for row in sorted {
        out += &format!(
            "{:>8}  {:>8}  {:<10}  {:<10}  {:>7}  {}{}\n",
            row.pid,
            row.ppid,
            row.kind(),
            if row.presence { "-" } else { &row.digest[..10] },
            age_text(row.age),
            row.parent,
            if row.ppid == 1 { " (ppid 1)" } else { "" }
        );
    }
    out
}

fn age_text(age: Option<f64>) -> String {
    match age {
        None => "unknown".into(),
        Some(age) if age < HOUR => format!("{:.0}m", age / 60.0),
        Some(age) if age < DAY => format!("{:.1}h", age / HOUR),
        Some(age) => format!("{:.1}d", age / DAY),
    }
}

fn complete(found: &Snapshot) -> bool {
    found.stores.complete && found.presence.complete
}

impl Row {
    fn kind(&self) -> &'static str {
        if self.presence {
            "presence"
        } else {
            "sentinel"
        }
    }

    fn process(&self) -> (u64, &str) {
        (self.pid, &self.procid)
    }
}

fn rows(found: &Snapshot) -> Vec<Row> {
    let mut probed: BTreeMap<(String, u64), &'static str> = BTreeMap::new();
    let mut row = |found: &Found, presence| {
        let written = found.path.metadata().and_then(|m| m.modified()).ok();
        let age = written.map(|written| {
            let age = SystemTime::now().duration_since(written);
            age.unwrap_or_default().as_secs_f64()
        });
        let entry = &found.entry;
        let parent = probed
            .entry((entry.procid.clone(), entry.ppid))
            .or_insert_with(|| match is_running(entry.ppid) {
                Some(true) => "alive",
                Some(false) => "missing",
                None => "unknown",
            });
        Row {
            pid: entry.pid,
            procid: entry.procid.clone(),
            ppid: entry.ppid,
            digest: entry.digest.clone(),
            age,
            parent,
            presence,
        }
    };
    let stores: Vec<Row> = found.stores.live.iter().map(|f| row(f, false)).collect();
    let presence = found.presence.live.iter().map(|f| row(f, true));
    stores.into_iter().chain(presence).collect()
}

fn runtime_dir(found: &Snapshot) -> Check {
    let check = |status, message, detail, data| Check {
        name: "runtime-dir",
        status,
        message,
        detail,
        data,
    };
    if let Some(refusal) = &found.refusal {
        let detail = py::scrub_text(refusal).into_owned();
        let message = "runtime directory is unusable".into();
        return check("fail", message, Some(detail), None);
    }
    let path = found.root.to_string_lossy();
    let data = dict([
        ("path", text(path.clone())),
        ("present", Val::Bool(found.present)),
    ]);
    let shown = py::scrub_text(&path);
    if found.present {
        let message = format!("runtime directory {shown}");
        return check("pass", message, None, Some(data));
    }
    let count = found.stores.live.len() + found.presence.live.len();
    let (none, detail) = if count == 0 {
        (" (no server has registered here)", None)
    } else {
        let detail = format!("{count} registration(s) found under a historical runtime directory");
        ("", Some(detail))
    };
    let message = format!("canonical runtime directory absent: {shown}{none}");
    check("pass", message, detail, Some(data))
}

/// `statistics.median` of a sorted list.
fn median(ages: &[f64]) -> f64 {
    let half = ages.len() / 2;
    if ages.len() % 2 == 1 {
        ages[half]
    } else {
        (ages[half - 1] + ages[half]) / 2.0
    }
}

/// `_check_server_instances`.
fn processes(found: &Snapshot, rows: &[Row]) -> Check {
    struct Process {
        age: Option<f64>,
        parent: &'static str,
        registered: bool,
        ppid_is_one: bool,
    }
    let rank = |parent| match parent {
        "alive" => 2,
        "unknown" => 1,
        _ => 0,
    };
    let mut all: BTreeMap<(u64, &str), Process> = BTreeMap::new();
    for row in rows {
        let process = all.entry(row.process()).or_insert(Process {
            age: None,
            parent: row.parent,
            registered: false,
            ppid_is_one: false,
        });
        process.age = match (process.age, row.age) {
            (Some(a), Some(b)) => Some(a.max(b)),
            (a, b) => a.or(b),
        };
        if rank(row.parent) > rank(process.parent) {
            process.parent = row.parent;
        }
        process.registered |= !row.presence;
        process.ppid_is_one |= row.ppid == 1;
    }
    let mut ages: Vec<f64> = all.values().filter_map(|process| process.age).collect();
    ages.sort_by(f64::total_cmp);
    let count = |keep: &dyn Fn(&Process) -> bool| all.values().filter(|p| keep(p)).count();
    let registered = count(&|p| p.registered);
    let unregistered = all.len() - registered;
    let [alive, missing, unknown] =
        ["alive", "missing", "unknown"].map(|parent| count(&|p| p.parent == parent));
    let ppid_one = count(&|p| p.ppid_is_one);
    let age_unknown = all.len() - ages.len();
    let mut stores: Vec<&str> = rows
        .iter()
        .filter(|row| !row.presence)
        .map(|row| row.digest.as_str())
        .collect();
    stores.sort_unstable();
    stores.dedup();
    let between =
        |low: f64, high: f64| number(ages.iter().filter(|age| (low..high).contains(*age)).count());
    let mut data = dict([
        ("processes", number(all.len())),
        ("registrations", number(rows.len())),
        ("stores", number(stores.len())),
        ("processes_with_store_registered", number(registered)),
        ("processes_without_store_registration", number(unregistered)),
        ("age_unknown", number(age_unknown)),
        ("alive_recorded_parents", number(alive)),
        ("missing_recorded_parents", number(missing)),
        ("unknown_recorded_parents", number(unknown)),
        ("recorded_ppid_is_one", number(ppid_one)),
        (
            "buckets",
            Val::Dict(dict([
                ("lt_1h", between(0.0, HOUR)),
                ("1h_1d", between(HOUR, DAY)),
                ("1d_7d", between(DAY, 7.0 * DAY)),
                ("gt_7d", between(7.0 * DAY, f64::INFINITY)),
            ])),
        ),
    ]);
    if let [first, .., last] | [first @ last] = ages.as_slice() {
        let spread = dict([
            ("min", Val::Float(*first)),
            ("median", Val::Float(median(&ages))),
            ("max", Val::Float(*last)),
        ]);
        data.push(("age_seconds".into(), Val::Dict(spread)));
    }
    let complete = complete(found);
    let check = |status, message: String, detail| Check {
        name: "server-instances",
        status,
        message,
        detail,
        data: Some(data),
    };
    if all.is_empty() {
        return if complete {
            check("pass", "no live memtomem processes".into(), None)
        } else {
            let why = "enumeration was incomplete — zero here is a lower bound, not an absence";
            let message = "no live memtomem processes found".into();
            check("warn", message, Some(why.into()))
        };
    }
    let plural = |n: usize, many| if n == 1 { "" } else { many };
    let mut summary = format!(
        "{} live memtomem process{} across {} store{}",
        all.len(),
        plural(all.len(), "es"),
        stores.len(),
        plural(stores.len(), "s")
    );
    if unregistered > 0 {
        summary += &format!(", {unregistered} with no store registration observed");
    }
    if let Some(oldest) = ages.last() {
        summary += &format!(
            " (median age {}, max {})",
            age_text(Some(median(&ages))),
            age_text(Some(*oldest))
        );
    }
    let mut lines = Vec::new();
    if age_unknown > 0 {
        lines.push(format!(
            "age distribution over {} of {} processes",
            ages.len(),
            all.len()
        ));
    }
    if missing + unknown > 0 {
        let mut parents = format!("recorded parents: {alive} alive");
        if missing > 0 {
            parents += &format!(", {missing} gone");
        }
        if unknown > 0 {
            parents += &format!(", {unknown} could not be probed");
        }
        lines.push(parents);
    } else {
        lines.push("all recorded parents alive".into());
    }
    if ppid_one > 0 {
        lines.push(format!(
            "{ppid_one} recorded a parent pid of 1 (daemonized or reparented)"
        ));
    }
    let mut status = "info";
    if !complete {
        status = "warn";
        lines.push("enumeration was incomplete — this count is a lower bound".into());
    } else if all.len() >= BUSY {
        status = "warn";
        lines.push(format!(
            "{} is unusually many — check which clients and services still hold one",
            all.len()
        ));
    }
    check(status, summary, Some(lines.join("\n")))
}

/// `_check_registry_hygiene`.
fn hygiene(found: &Snapshot) -> Check {
    let (stores, presence) = (&found.stores, &found.presence);
    let stale = stores.stale + presence.stale;
    let starting = stores.starting + presence.starting;
    let unnamed = stores.unnamed + presence.unnamed;
    let data = dict([
        ("stale", number(stale)),
        ("unlocked_fresh", number(starting)),
        ("unparseable", number(unnamed)),
        ("roots_consulted", number(found.roots)),
        ("presence_stale", number(presence.stale)),
        ("presence_unlocked_fresh", number(presence.starting)),
        ("presence_unparseable", number(presence.unnamed)),
    ]);
    let check = |status, message: String, detail: Option<&str>| Check {
        name: "registry-hygiene",
        status,
        message,
        detail: detail.map(str::to_owned),
        data: Some(data),
    };
    let complete = complete(found);
    if unnamed > 0 {
        return check(
            "warn",
            format!("{unnamed} held entr(ies) could not be attributed"),
            Some("the live-process count above is a lower bound"),
        );
    }
    if stale + starting > 0 {
        let mut parts = Vec::new();
        if stale > 0 {
            parts.push(format!("{stale} stale entr(ies) awaiting collection"));
        }
        if starting > 0 {
            parts.push(format!("{starting} registration(s) still starting up"));
        }
        let (status, detail) = if complete {
            ("info", None)
        } else {
            (
                "warn",
                Some("the scan did not complete; these are lower bounds"),
            )
        };
        return check(status, parts.join("; "), detail);
    }
    if !complete {
        return check(
            "warn",
            "instance registry could not be fully assessed".into(),
            Some("the scan did not complete; counts above are lower bounds"),
        );
    }
    let roots = found.roots;
    let message = format!("instance registry clean ({roots} root(s) consulted)");
    check("pass", message, None)
}

/// `_check_shared_daemons` where there is none.
fn daemons(found: &Snapshot) -> Check {
    let check = |message: &str, detail, data| Check {
        name: "shared-daemons",
        status: "info",
        message: message.into(),
        detail,
        data,
    };
    if let Some(refusal) = &found.refusal {
        let root = found.root.to_string_lossy();
        let detail = format!(
            "could not enumerate server-*.pid (runtime dir candidate {}: PermissionError: {})",
            py::scrub_text(&root),
            py::scrub_text(refusal)
        );
        let detail = py::scrub_text(&detail).into_owned();
        return check("shared daemons could not be listed", Some(detail), None);
    }
    let bridges = &found.bridges;
    let mut notes = Vec::new();
    if !bridges.live.is_empty() {
        notes.push(format!(
            "{} bridge(s) asked for a name with no matching daemon observed",
            bridges.live.len()
        ));
    }
    if !bridges.complete {
        notes.push("the bridge list could not be read completely; counts are a lower bound".into());
    }
    let data = dict([
        ("daemons", Val::List(Vec::new())),
        ("stale", number(0)),
        ("bridges_without_daemon", number(bridges.live.len())),
        ("bridges_complete", Val::Bool(bridges.complete)),
        ("warnings", Val::List(Vec::new())),
    ]);
    let detail = (!notes.is_empty()).then(|| notes.join("; "));
    check("no shared daemon running", detail, Some(data))
}

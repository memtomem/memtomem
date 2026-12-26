//! `mm_core::project_context` against `memtomem.runtime.project_context` and `classify_scope`.
#![cfg(unix)]

mod common;

use std::collections::BTreeMap;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;

use mm_core::paths::Env;
use mm_core::project_context::{
    Lookup, classify_scope, resolve_project_context_from_dirs, resolve_project_memory_dirs,
};
use serde_json::{Value, json};

fn strings(value: &Value) -> Vec<String> {
    serde_json::from_value(value.clone()).expect("strings")
}

#[test]
fn projects_are_told_apart_as_python_tells_them() {
    let home = Path::new(env!("CARGO_TARGET_TMPDIR")).join("project-home");
    std::fs::create_dir_all(&home).expect("a home directory");
    let home = home.canonicalize().expect("a real home directory");
    let Some(cases) = common::reference("project.py", &[home.to_str().expect("UTF-8")]) else {
        return;
    };
    let mut env = Env::process();
    env.0.push(("HOME".into(), home.clone().into()));
    let mut tally: BTreeMap<String, usize> = BTreeMap::new();
    let mut wrong = Vec::new();
    for line in cases.lines() {
        let [op, arguments, expected]: [Value; 3] = serde_json::from_str(line).expect("a case");
        let got = if op == "context" {
            let lookup = Lookup {
                anchor: Some(Path::new(arguments[1].as_str().expect("a path"))),
                scope: arguments[2].as_str(),
                strict_worktrees: arguments[3] == true,
                ignore_worktrees: arguments[4] == false,
            };
            resolve_project_context_from_dirs(&env, &strings(&arguments[0]), lookup)
                .map(|root| json!(root))
        } else {
            let roots = match &arguments[1] {
                Value::Null => Ok(None),
                dirs => resolve_project_memory_dirs(&env, &strings(dirs)).map(Some),
            };
            let path = arguments[0].as_str().expect("a path");
            roots
                .and_then(|roots| {
                    classify_scope(&env, path, roots.as_deref(), arguments[2] == true)
                })
                .map(|(scope, root)| json!([scope, root]))
        };
        let got = got.unwrap_or_else(|error| json!({"error": error.to_string()}));
        let kind = match &expected {
            Value::Object(error) => error["error"].to_string().chars().take(45).collect(),
            Value::Array(found) => found[0].to_string(),
            Value::Null => "no project".into(),
            _ => "a project".into(),
        };
        *tally.entry(format!("{op} {kind}")).or_default() += 1;
        if got != expected {
            wrong.push(format!(
                "{op} {arguments}\n  python {expected}\n  native {got}"
            ));
        }
    }
    for locked in ["c/.git/worktrees/locked/gitdir", "wt/d1/.git"] {
        let _ = std::fs::set_permissions(home.join(locked), std::fs::Permissions::from_mode(0o600));
    }
    let _ = std::fs::remove_dir_all(&home);
    println!("{tally:#?}");
    let shown = wrong
        .iter()
        .take(12)
        .cloned()
        .collect::<Vec<_>>()
        .join("\n");
    assert!(wrong.is_empty(), "{} wrong\n{shown}", wrong.len());
}

//! `mm_core::config::load` against `memtomem.config_signature.build_fresh_config`.
#![cfg(unix)]

mod common;

use std::collections::BTreeMap;
use std::ffi::OsString;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;

use mm_core::config::{self, Layer};
use mm_core::error::CoreError;
use mm_core::paths::Env;
use mm_core::pyjson;
use serde_json::{Value, json};

fn latin1(text: &str) -> Vec<u8> {
    text.chars()
        .map(|c| u8::try_from(c as u32).expect("latin-1"))
        .collect()
}

fn wipe(home: &Path) {
    let _ = std::fs::remove_dir_all(home);
    std::fs::create_dir_all(home).expect("a home directory");
}

fn lay_out(home: &Path, files: &Value) {
    for file in files.as_array().expect("files") {
        let path = home.join(file[0].as_str().expect("a name"));
        let content = file[1].as_str().expect("content");
        std::fs::create_dir_all(path.parent().expect("a parent")).expect("parents");
        match file[2].as_str() {
            Some("dir") => std::fs::create_dir_all(&path).expect("a directory"),
            Some(_) => std::os::unix::fs::symlink(content, &path).expect("a link"),
            None => {
                std::fs::write(&path, latin1(content)).expect("a file");
                let mode = file[2].as_u64().expect("a mode") as u32;
                std::fs::set_permissions(&path, std::fs::Permissions::from_mode(mode))
                    .expect("a mode");
            }
        }
    }
}

/// Python prints a set in hash order.
fn sort_set(text: &str) -> String {
    let marker = "must be one of {";
    let Some((before, rest)) = text.split_once(marker) else {
        return text.to_owned();
    };
    let Some((set, after)) = rest.split_once('}') else {
        return text.to_owned();
    };
    let mut items: Vec<_> = set.split(", ").collect();
    items.sort_unstable();
    format!("{before}{marker}{}}}{}", items.join(", "), sort_set(after))
}

fn normal(value: &Value) -> Value {
    match value {
        Value::String(text) => json!(sort_set(text)),
        Value::Array(items) => items.iter().map(normal).collect(),
        other => other.clone(),
    }
}

fn or_error(result: Result<String, CoreError>) -> Value {
    result.map_or_else(|error| json!({"error": error.to_string()}), Value::from)
}

#[test]
fn a_configuration_loads_as_python_loads_it() {
    let home = Path::new(env!("CARGO_TARGET_TMPDIR")).join("config-home");
    std::fs::create_dir_all(&home).expect("a home directory");
    let home = home.canonicalize().expect("a real home directory");
    let count = std::env::var("MEMTOMEM_CONFIG_CASES").unwrap_or_else(|_| "2000".into());
    let Some(cases) = common::reference("config.py", &[home.to_str().expect("UTF-8"), &count])
    else {
        return;
    };
    let process = Env::process();
    let mut tally: BTreeMap<String, usize> = BTreeMap::new();
    let mut wrong = Vec::new();
    for line in cases.lines() {
        let case: Value = serde_json::from_str(line).expect("a case");
        wipe(&home);
        lay_out(&home, &case["files"]);
        let mut env: Vec<(OsString, OsString)> = process
            .0
            .iter()
            .filter(|(name, _)| {
                let name = name.to_string_lossy().to_uppercase();
                !name.starts_with("MEMTOMEM_") && !name.starts_with("LANGFUSE_") && name != "HOME"
            })
            .cloned()
            .collect();
        env.push(("HOME".into(), home.clone().into()));
        for pair in case["env"].as_array().expect("variables") {
            let name = pair[0].as_str().expect("a name");
            let value = pair[1].as_str().expect("a value");
            env.push((name.into(), value.into()));
        }
        let env = Env(env);
        let loaded = config::load(&env, true);
        let saved = std::fs::read(home.join(".memtomem/config.json")).ok();
        let mut got = serde_json::Map::new();
        match &loaded.config {
            Err(CoreError::Unsupported(reason)) => {
                *tally.entry(format!("handed over: {reason}")).or_default() += 1;
                continue;
            }
            Err(CoreError::Raised { message, .. }) => {
                *tally.entry("refused by both".into()).or_default() += 1;
                got.insert("error".into(), json!(message));
            }
            Ok(config) => {
                *tally.entry("loaded by both".into()).or_default() += 1;
                let text = pyjson::dumps(&config.sections.to_val(), None, true);
                got.insert("config".into(), json!(text));
                let diagnostics: Vec<_> = config
                    .load_diagnostics
                    .iter()
                    .map(|d| {
                        let layer = match d.layer {
                            Layer::ConfigJson => "config.json",
                            Layer::ConfigD => "config.d",
                        };
                        json!([d.section, d.path, d.error, layer])
                    })
                    .collect();
                got.insert("diagnostics".into(), json!(diagnostics));
                let policy = config::embedding_policy_fingerprint(&env, &config.embedding);
                got.insert("policy".into(), or_error(policy));
                let relative = config::relative_config_paths(&env, &config.sections);
                got.insert(
                    "relative".into(),
                    match relative {
                        Ok(found) => json!(found),
                        Err(error) => json!({"error": error.to_string()}),
                    },
                );
            }
        }
        let saved = saved.map(|bytes| bytes.iter().map(|&b| b as char).collect::<String>());
        got.insert("warnings".into(), json!(loaded.warnings));
        got.insert("saved".into(), json!(saved));
        for (what, value) in &got {
            let expected = normal(&case[what]);
            if normal(value) != expected {
                wrong.push(format!(
                    "{what}\n  files {}\n  env {}\n  python {expected}\n  native {value}",
                    case["files"], case["env"]
                ));
                break;
            }
        }
    }
    let _ = std::fs::remove_dir_all(&home);
    println!("{tally:#?}\n{} wrong", wrong.len());
    assert!(tally.get("loaded by both").is_some_and(|&n| n > 100));
    let shown = wrong.iter().take(8).cloned().collect::<Vec<_>>().join("\n");
    assert!(wrong.is_empty(), "{} wrong\n{shown}", wrong.len());
}

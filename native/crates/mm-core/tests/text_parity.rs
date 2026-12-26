//! `mm_core::py`, `pyjson` and `filter` against CPython and memtomem's own functions.

mod common;

use std::collections::BTreeMap;

use mm_core::filter::{self, InvalidFilter, NamespaceFilter, ScopeFilter};
use mm_core::py;
use mm_core::pyjson::{self, JsonError};
use serde_json::{Value, json};

const NAMES: [&str; 15] = [
    "user",
    "project_shared",
    "project_local",
    "archive:x",
    "ARCHIVE:y",
    "a_b",
    "axb",
    "",
    "ü",
    "%",
    "\\",
    "a\0b",
    "default",
    "x",
    "_",
];

fn chars() -> impl Iterator<Item = char> {
    (0..=0x10ffff).filter_map(char::from_u32)
}

fn runs(member: impl Fn(char) -> bool) -> Value {
    let mut found: Vec<[u32; 2]> = Vec::new();
    for c in chars().filter(|&c| member(c)) {
        match found.last_mut() {
            Some([_, last]) if *last + 1 == c as u32 => *last += 1,
            _ => found.push([c as u32; 2]),
        }
    }
    json!(found)
}

fn changed(change: impl Fn(&str) -> String) -> Value {
    let found: Vec<_> = chars()
        .filter_map(|c| {
            let from = c.to_string();
            let to = change(&from);
            (to != from).then(|| json!([c as u32, to]))
        })
        .collect();
    json!(found)
}

fn or_error<T>(result: Result<T, InvalidFilter>, show: impl Fn(T) -> Value) -> Value {
    result.map_or_else(|error| json!({"error": error.0}), show)
}

fn show_namespace(found: Option<NamespaceFilter>) -> Value {
    found.map_or(Value::Null, |f| {
        let matches: Vec<_> = NAMES.iter().map(|name| f.matches(name)).collect();
        json!([f.namespaces, f.pattern, f.exclude_prefixes, matches])
    })
}

fn answer(op: &str, argument: &Value) -> Value {
    let prefixes = ["archive:", "agent-runtime:", "a_"].map(str::to_owned);
    let s = argument.as_str().unwrap_or("");
    match op {
        "unidata" => json!(py::UNIDATA_VERSION),
        "isspace" => runs(py::is_space),
        "isalnum" => runs(py::is_alnum),
        "isprintable" => runs(py::is_printable),
        "decimal" => json!(
            chars()
                .filter_map(|c| Some(json!([c as u32, py::decimal_digit(c)?])))
                .collect::<Vec<_>>()
        ),
        "lower_all" => changed(py::lower),
        "casefold_all" => changed(py::casefold),
        "nfc_all" => changed(|s| py::nfc(s).into_owned()),
        "sigma_before" => runs(|c| py::lower(&format!("a{c}Σ")).ends_with('ς')),
        "sigma_after" => runs(|c| py::lower(&format!("aΣ{c}b")).chars().nth(1) == Some('ς')),
        "repr" => json!(py::repr_str(s)),
        "strip" => json!([py::strip(s), py::lstrip(s), py::rstrip(s)]),
        "split" => json!(py::split(s).collect::<Vec<_>>()),
        "splitlines" => json!(py::splitlines(s)),
        "lower" => json!(py::lower(s)),
        "casefold" => json!(py::casefold(s)),
        "nfc" => json!(py::nfc(s)),
        "scrub" => json!(py::scrub_text(s)),
        "dumps" => json!([true, false].map(|ascii| {
            let mut out = String::new();
            py::push_json_str(&mut out, s, ascii);
            out
        })),
        "int" => json!(py::int_from_str(s).ok()),
        "float" => json!(py::float_from_str(s).map(py::repr_float)),
        "number" => {
            let x = py::float_from_str(s).expect("a float");
            let mut written = String::new();
            py::push_json_float(&mut written, x);
            json!([
                py::fixed(x, 2),
                py::fixed(x, 3),
                py::fixed(x, 4),
                py::repr_float(py::round(x, 4)),
                py::general(x),
                written
            ])
        }
        "utf8" => {
            let bytes: Vec<u8> = serde_json::from_value(argument.clone()).expect("bytes");
            py::decode_utf8(&bytes).map_or_else(|error| json!({"error": error}), |s| json!(s))
        }
        "loads" => match pyjson::loads(s) {
            Ok(value) => {
                json!([
                    pyjson::dumps(&value, Some(2), true),
                    pyjson::dumps(&value, None, false)
                ])
            }
            Err(JsonError::Decode(message)) => json!({"error": message}),
            Err(JsonError::Unsupported(_)) => json!({"unsupported": true}),
        },
        "namespace" => json!([&[][..], &prefixes[..]].map(|prefixes| {
            or_error(NamespaceFilter::parse(Some(s), prefixes), show_namespace)
        })),
        "namespace_list" => {
            let items: Vec<String> = serde_json::from_value(argument.clone()).expect("strings");
            or_error(NamespaceFilter::parse_list(&items, &prefixes), |found| {
                let f = found.expect("a filter");
                json!([f.namespaces, f.pattern, f.exclude_prefixes])
            })
        }
        "scope" => or_error(ScopeFilter::parse(Some(s)), |found| {
            let f = found.expect("a filter");
            let matches: Vec<_> = NAMES.iter().map(|name| f.matches(name)).collect();
            json!([f.scopes, f.pattern, matches, f.reaches_project_tier()])
        }),
        "vocabulary" => or_error(filter::validate_scope_vocabulary(Some(s)), |found| {
            json!(found)
        }),
        "tags" => json!(filter::parse_tag_filter(Some(s))),
        "prefixed" => json!(NAMES.map(|prefix| filter::has_namespace_prefix(s, &[prefix]))),
        "like" => json!(filter::like_glob_matches(
            argument[0].as_str().unwrap_or(""),
            argument[1].as_str().unwrap_or("")
        )),
        "as_of" => or_error(filter::parse_as_of_bound(Some(s)), |found| json!(found)),
        "upper" => json!(filter::parse_validity_bound(s, true)),
        other => panic!("unknown operation {other}"),
    }
}

#[test]
fn text_json_and_filters_answer_as_python_does() {
    let Some(cases) = common::reference("text.py", &[]) else {
        return;
    };
    let mut counts: BTreeMap<String, usize> = BTreeMap::new();
    let mut wrong = Vec::new();
    for line in cases.lines() {
        let case: [Value; 3] = serde_json::from_str(line).expect("a case");
        let [op, argument, expected] = case;
        let op = op.as_str().expect("an operation");
        let got = answer(op, &argument);
        *counts.entry(op.to_owned()).or_default() += 1;
        if got != expected && wrong.iter().filter(|w: &&String| w.starts_with(op)).count() < 5 {
            let clip = |v: &Value| v.to_string().chars().take(300).collect::<String>();
            wrong.push(format!(
                "{op} {}\n  python {}\n  native {}",
                clip(&argument),
                clip(&expected),
                clip(&got)
            ));
        }
    }
    println!("{} cases: {counts:?}", counts.values().sum::<usize>());
    assert!(counts.len() > 30, "too few operations: {counts:?}");
    assert!(wrong.is_empty(), "{}", wrong.join("\n"));
}

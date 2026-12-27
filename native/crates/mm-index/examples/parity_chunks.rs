//! The native side of native/tests/parity-index: one JSON case per input line, one JSON answer
//! per output line. Cases: `chunk`, `yaml`, `toml`, `json`, `regex`, `iso`, `tokens`, `text`.

use mm_index::chunking::bounded::TokenBudget;
use mm_index::chunking::{ChunkError, ChunkOptions, Draft, chunk_content, frontmatter, refusal};
use mm_index::text::pyval::{ParseError, PyVal, dumps_indent2, py_str};
use mm_index::text::{self, FileName, json, pyre, toml, yaml};
use serde_json::{Value, json};
use std::collections::HashMap;
use std::io::{BufRead, Write};
use std::path::Path;

fn unhex(s: &str) -> Vec<u8> {
    let digit = |b: u8| (b as char).to_digit(16).unwrap_or(0) as u8;
    s.as_bytes()
        .chunks(2)
        .map(|p| digit(p[0]) << 4 | digit(p[1]))
        .collect()
}

fn options(v: &Value) -> ChunkOptions {
    let mut o = ChunkOptions::default();
    let n = |k: &str, d: usize| v[k].as_u64().map_or(d, |n| n as usize);
    o.max_chunk_tokens = n("max_chunk_tokens", o.max_chunk_tokens);
    o.min_chunk_tokens = n("min_chunk_tokens", o.min_chunk_tokens);
    o.target_chunk_tokens = n("target_chunk_tokens", o.target_chunk_tokens);
    o.chunk_overlap_tokens = n("chunk_overlap_tokens", 0);
    o.paragraph_split_threshold = n("paragraph_split_threshold", o.paragraph_split_threshold);
    o.hard_max_chunk_tokens = n("hard_max_chunk_tokens", 0);
    o.chunk_context_tokens = n("chunk_context_tokens", o.chunk_context_tokens);
    o.chunk_model_tokens = n("chunk_model_tokens", o.chunk_model_tokens);
    o.chunk_input_prefix = v["chunk_input_prefix"].as_str().unwrap_or("").to_string();
    o.recursive_structured = v["structured_chunk_mode"] == "recursive";
    if let Some(list) = v["supported_extensions"].as_array() {
        o.supported_extensions = list
            .iter()
            .filter_map(|e| e.as_str())
            .map(String::from)
            .collect();
    }
    o
}

fn chunk_json(c: &Draft) -> Value {
    json!({
        "content": c.content, "hash": c.content_hash, "map": c.line_map,
        "headings": c.heading_hierarchy, "type": c.chunk_type,
        "start": c.start_line, "end": c.end_line, "lang": c.language, "tags": c.tags,
        "before": c.overlap_before, "after": c.overlap_after,
        "parent": c.parent_context, "file": c.file_context,
        "from": c.valid_from_unix, "to": c.valid_to_unix, "span": c.source_span_hash,
        "context": c.retrieval_context, "retrieval": c.retrieval_content(), "redactions": 0, "ro": c.source_read_only, "created": c.entry_created_at,
    })
}

fn parsed(r: Result<String, ParseError>) -> Value {
    match r {
        Ok(s) => json!({ "ok": s }),
        Err(ParseError::Unsupported(what)) => json!({ "unsupported": what }),
        Err(ParseError::Invalid) => json!({ "error": "invalid" }),
        Err(ParseError::Raised) => json!({ "error": "raised" }),
    }
}

fn answer(case: &Value, budgets: &mut HashMap<String, TokenBudget>) -> Value {
    let raw = unhex(case["hex"].as_str().unwrap_or(""));
    let content = text::indexer_text(&raw);
    match case["kind"].as_str().unwrap_or("") {
        "chunk" => {
            let config = &case["config"];
            let o = options(config);
            let key = config.to_string();
            if o.hard_max_chunk_tokens > 0 && !budgets.contains_key(&key) {
                let path = config["chunk_tokenizer_path"].as_str().unwrap_or("");
                match TokenBudget::load(Path::new(path), &o) {
                    Ok(b) => budgets.insert(key.clone(), b),
                    Err(e) => return json!({ "failed": e.to_string() }),
                };
            }
            let file = FileName::of(case["name"].as_str().unwrap_or(""));
            let read_only = config["read_only_memory_dirs"].is_array();
            let made = chunk_content(&file, &content, &o, budgets.get(&key), read_only);
            // The check of a hook has to refuse what the chunker refuses, and nothing else.
            let refused = match &made {
                Err(ChunkError::Unsupported(why)) => Some(why.clone()),
                _ => None,
            };
            let foreseen = refusal(&file, &content, &o, budgets.get(&key));
            if foreseen != refused {
                return json!({ "failed": format!("refusal() says {foreseen:?}, not {refused:?}") });
            }
            match made {
                Ok(chunks) => {
                    json!({ "chunks": chunks.iter().map(chunk_json).collect::<Vec<_>>() })
                }
                Err(ChunkError::Unsupported(e)) => json!({ "unsupported": e }),
                Err(ChunkError::Failed(e)) => json!({ "failed": e }),
            }
        }
        "yaml" => parsed(yaml::safe_load(&content).and_then(|v| dumps_indent2(&v))),
        "toml" => parsed(toml::loads(&content).and_then(|v| dumps_indent2(&v))),
        "json" => parsed(json::loads(&content).and_then(|v| dumps_indent2(&v))),
        "keys" => parsed(yaml::safe_load(&content).and_then(|v| match v {
            PyVal::Dict(d) => {
                let keys: Result<Vec<_>, _> = d.entries.iter().map(|(k, _)| py_str(k)).collect();
                keys.map(|k| k.join("\u{1}"))
            }
            _ => Ok("-".into()),
        })),
        "flat" => match frontmatter::flat_yaml(&content) {
            Ok(None) => json!({ "ok": null }),
            Ok(Some(items)) => json!({ "ok": items.iter().map(|(k, v)| json!([k, match v {
                frontmatter::Flat::Null => Value::Null,
                frontmatter::Flat::Scalar(s) => json!(s),
                frontmatter::Flat::List(l) => json!(l),
            }])).collect::<Vec<_>>() }),
            Err(e) => parsed(Err(e)),
        },
        "iso" => match mm_index::dates::iso_to_utc_micros(&content) {
            Ok(v) => json!({ "ok": v }),
            Err(e) => json!({ "unsupported": e }),
        },
        "bound" => json!({ "ok": [
            mm_index::dates::validity_bound(&content, false),
            mm_index::dates::validity_bound(&content, true),
        ], "overflow": mm_index::dates::validity_upper_overflows(&content) }),
        "regex" => {
            let flags = case["flags"].as_u64().unwrap_or(0) as u8;
            match pyre::Regex::new(case["pattern"].as_str().unwrap_or(""), flags) {
                Err(e) => json!({ "failed": e }),
                Ok(re) => {
                    let chars: Vec<char> = content.chars().collect();
                    let found: Vec<Value> = re
                        .find_iter(&chars)
                        .map(|m| json!([m.start, m.end, m.groups]))
                        .collect();
                    json!({ "ok": found })
                }
            }
        }
        "pump" => {
            // The slowest rule on `head`, `unit` repeated to a length, `tail`.
            let part = |k: &str| case[k].as_str().unwrap_or("").to_string();
            let unit = part("unit");
            let n = case["length"].as_u64().unwrap_or(0) as usize / unit.chars().count().max(1);
            let text = format!("{}{}{}", part("head"), unit.repeat(n), part("tail"));
            let chars: Vec<char> = text.chars().collect();
            let mut worst = (0, 0);
            for (i, p) in mm_index::privacy::DEFAULT_PATTERNS.iter().enumerate() {
                let Ok(re) = pyre::Regex::new(p, 0) else {
                    return json!({ "failed": "rule" });
                };
                let start = spent_micros();
                std::hint::black_box(re.find_iter(&chars).count());
                worst = worst.max((spent_micros() - start, i));
            }
            json!({ "ok": worst })
        }
        "patterns" => json!({ "ok": mm_index::privacy::DEFAULT_PATTERNS }),
        "scan" => {
            let hits = mm_index::privacy::scan_with_escape_views(&content);
            json!({ "ok": hits.iter().map(|h| json!([h.pattern_index, h.span])).collect::<Vec<_>>() })
        }
        "guard" => {
            let scope = case["scope"].as_str().unwrap_or("user");
            let force = case["force"] == true;
            match mm_index::privacy::exemption::declares(".md", &content) {
                Err(e) => parsed(Err(e)),
                Ok(declared) => {
                    let v = mm_index::privacy::enforce_write_guard(
                        &content,
                        "index",
                        force,
                        scope,
                        declared,
                        &[("path", "/n/x.md")],
                    );
                    json!({ "ok": [declared, v.decision.as_str(), v.hits.len(), v.audit] })
                }
            }
        }
        "entities" => match mm_index::entities::extract(&content) {
            Ok(found) => json!({ "ok": found.iter().map(|e| {
                json!([e.entity_type, e.value, e.confidence, e.position])
            }).collect::<Vec<_>>() }),
            Err(e) => json!({ "failed": e }),
        },
        "float" => json!({ "ok": text::float_repr(content.parse().unwrap_or(0.0)) }),
        "nfc" => json!({ "ok": text::content_hash(&content) }),
        other => json!({ "failed": format!("unknown case {other:?}") }),
    }
}

/// Time this thread spent running, which a busy machine does not stretch.
#[cfg(unix)]
fn spent_micros() -> u64 {
    let mut t = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    // SAFETY: `t` is a valid place for the answer.
    unsafe { libc::clock_gettime(libc::CLOCK_THREAD_CPUTIME_ID, &mut t) };
    t.tv_sec as u64 * 1_000_000 + t.tv_nsec as u64 / 1000
}

#[cfg(not(unix))]
fn spent_micros() -> u64 {
    use std::time::{SystemTime, UNIX_EPOCH};
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map_or(0, |d| d.as_micros() as u64)
}

fn main() {
    let mut budgets = HashMap::new();
    let mut out = std::io::BufWriter::new(std::io::stdout().lock());
    for line in std::io::stdin().lock().lines().map_while(Result::ok) {
        let case: Value = serde_json::from_str(&line).unwrap_or(Value::Null);
        let _ = writeln!(out, "{}", answer(&case, &mut budgets));
        let _ = out.flush();
    }
}

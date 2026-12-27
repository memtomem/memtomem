//! `mm add` and `mem_add` with a deterministic embedder, for tests/parity-add/run.py.
//!
//! `add ARGS` is the command, and `@add JSON` one tool call. MM_TEST_NOW_US and MM_TEST_UNIQUE
//! fix the clock and the UUID of an entry. `-` reads the JSON from stdin. `@edit`, `@delete` and `@batch_add` are the other tools.

use mm_core::config::Config;
use mm_core::embed::{Embedder, EmbeddingIdentity};
use mm_core::paths::Env;
use mm_index::add::rewrite::Edit;
use mm_index::add::{
    AddRequest, Adder, BatchRequest, Failed, Item, Outcome, Sources, cli as add_cli,
};
use mm_index::cli::{Components, Console, Fail, Models};
use sha2::{Digest, Sha256};
use std::path::PathBuf;

struct Std;

impl Console for Std {
    fn out(&mut self, text: &str) {
        print!("{text}");
    }
    fn err(&mut self, text: &str) {
        eprint!("{text}");
    }
    fn out_is_terminal(&self) -> bool {
        false
    }
    fn columns(&self) -> usize {
        80
    }
}

/// The words of a text, counted into a few buckets, so that texts alike have vectors alike.
struct Words(EmbeddingIdentity);

impl Words {
    fn vector(&self, text: &str) -> Vec<f32> {
        let mut counts = vec![0u32; self.0.dimension];
        let is_space = |c: char| matches!(c, ' ' | '\n');
        for word in text.split(is_space).filter(|word| !word.is_empty()) {
            let bucket = usize::from(Sha256::digest(word.as_bytes())[0]) % self.0.dimension;
            counts[bucket] += 1;
        }
        let length = f64::from(counts.iter().map(|n| n * n).sum::<u32>()).sqrt();
        let one = |n: u32| (f64::from(n) / length.max(1.0)) as f32;
        counts.into_iter().map(one).collect()
    }
}

impl Embedder for Words {
    fn identity(&self) -> &EmbeddingIdentity {
        &self.0
    }
    fn embed_query(&self, text: &str) -> anyhow::Result<Vec<f32>> {
        Ok(self.vector(text))
    }
    fn embed_documents(&self, texts: &[String]) -> anyhow::Result<Vec<Vec<f32>>> {
        anyhow::ensure!(
            !texts.iter().any(|t| t.contains("EMBED-FAILS")),
            "the test embedder refuses this text"
        );
        Ok(texts.iter().map(|t| self.vector(t)).collect())
    }
    fn embed_probe(&self, text: &str) -> anyhow::Result<Vec<f32>> {
        self.embed_query(text)
    }
}

struct Fakes;

impl Models for Fakes {
    fn embedder(
        &self,
        _: &Env,
        config: &Config,
        policy: &str,
    ) -> Result<Box<dyn Embedder>, String> {
        Ok(Box::new(Words(EmbeddingIdentity {
            provider: config.embedding.provider.clone(),
            model: config.embedding.model.clone(),
            dimension: usize::try_from(config.embedding.dimension).unwrap_or(0),
            policy: policy.to_owned(),
        })))
    }
    fn tokenizer(&self, _: &Env, id: &str) -> Result<PathBuf, String> {
        Err(format!("the test has no model {id}"))
    }
}

fn sources() -> Sources {
    let real = Sources::default();
    Sources {
        now_us: match std::env::var_os("MM_TEST_NOW_US") {
            Some(_) => || {
                let fixed = std::env::var("MM_TEST_NOW_US").unwrap_or_default();
                fixed.parse().unwrap_or(0)
            },
            None => real.now_us,
        },
        unique: match std::env::var_os("MM_TEST_UNIQUE") {
            Some(_) => || std::env::var("MM_TEST_UNIQUE").map_err(|e| e.to_string()),
            None => real.unique,
        },
    }
}

/// `Err(None)` when the call is Python's to answer.
fn call(tool: &str, text: &str) -> Result<String, Option<String>> {
    let v: serde_json::Value = serde_json::from_str(text).map_err(|e| Some(e.to_string()))?;
    let string = |key: &str| v[key].as_str().map(str::to_owned);
    let flag = |key: &str| v[key] == true;
    let tags = v["tags"].as_array().into_iter().flatten();
    let request = AddRequest {
        content: string("content").unwrap_or_default(),
        title: string("title"),
        tags: tags.filter_map(|t| Some(t.as_str()?.to_owned())).collect(),
        file: string("file"),
        namespace: string("namespace"),
        template: string("template"),
        force_unsafe: flag("force_unsafe"),
        scope: string("scope").unwrap_or_else(|| "user".into()),
        confirm_project_shared: flag("confirm_project_shared"),
        idempotency_key: string("idempotency_key"),
        allow_namespace_mix: flag("allow_namespace_mix"),
    };
    let env = Env::process();
    let mut log = Vec::new();
    let opened = |e: Fail| match e {
        Fail::NeedsPython(why) => {
            eprintln!("{why}");
            None
        }
        other => Some(format!("{other:?}")),
    };
    let parts = Components::open(&env, &Fakes, &mut log).map_err(opened)?;
    let engine = parts.engine(&env).map_err(opened)?;
    let adder = Adder {
        env: &env,
        config: &parts.config,
        store: &parts.store,
        engine: &engine,
        tokenizer: parts.tokenizer.as_deref(),
        sources: sources(),
        cancel: None,
        bound: None,
        appended: None,
    };
    let id = string("chunk_id").unwrap_or_default();
    let confirm = request.confirm_project_shared;
    let done = match tool {
        "@edit" => {
            let edit = Edit {
                content: v["new_content"].as_str().unwrap_or_default(),
                base_hash: v["base_hash"].as_str(),
                force_unsafe: request.force_unsafe,
            };
            let done = adder.edit(&id, &id, &edit, confirm, &mut log);
            done.map(Outcome::Refused)
        }
        "@delete" => {
            let done = match (string("source_file"), string("namespace")) {
                (Some(path), _) => adder.delete_source(&path, confirm, &mut log),
                (_, Some(name)) => adder.delete_namespace(&name, confirm, &mut log),
                _ => adder.delete_chunk(&id, &id, confirm, &mut log),
            };
            done.map(Outcome::Refused)
        }
        "@batch_add" => {
            let entries = v["entries"].as_array().into_iter().flatten();
            let batch = BatchRequest {
                items: entries
                    .map(|entry| Item {
                        title: entry["key"].as_str().map(str::to_owned),
                        content: entry["value"].as_str().unwrap_or_default().to_owned(),
                        tags: Vec::new(),
                    })
                    .collect(),
                file: request.file,
                namespace: request.namespace,
                force_unsafe: request.force_unsafe,
                scope: request.scope,
                confirm_project_shared: confirm,
                idempotency_key: request.idempotency_key,
                allow_namespace_mix: request.allow_namespace_mix,
            };
            adder.add_batch(&batch, &mut log)
        }
        _ => adder.add(&request, &mut log),
    };
    for line in &log {
        eprintln!("{line}");
    }
    match done {
        Ok(Outcome::Refused(text)) => Ok(text),
        Ok(Outcome::Replayed(text)) => Ok(
            text + "\n\n[idempotent replay] Result returned from ledger; no new write was performed."
        ),
        Ok(Outcome::Added(added)) => {
            let mut out = added.base_reply();
            if !added.similar.is_empty() {
                out += "\n\n⚠ Similar memories found:";
            }
            for (score, content) in &added.similar {
                let preview: String = content.chars().take(80).collect();
                let preview = preview.replace('\n', " ");
                out += &format!("\n  - (dense {score:.2}) {preview}...");
            }
            Ok(out)
        }
        Err(Failed::NeedsPython(why)) => {
            eprintln!("{why}");
            Err(None)
        }
        Err(Failed::Cancelled) => Err(Some("cancelled".into())),
        Err(Failed::Raised { class, message }) => Ok(format!("RAISED {class}: {message}")),
    }
}

/// The exit code for a call that is Python's.
const NEEDS_PYTHON: i32 = 70;

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    let code = match args.split_first() {
        Some((first, rest)) if first == "add" => {
            let ran = add_cli::parse(rest)
                .and_then(|args| add_cli::run(&Env::process(), &args, &Fakes, sources(), &mut Std));
            ran.unwrap_or_else(|why| {
                eprintln!("{why}");
                NEEDS_PYTHON
            })
        }
        Some((first, rest)) if first.starts_with('@') && rest.len() == 1 => {
            let given = match rest[0].as_str() {
                "-" => std::io::read_to_string(std::io::stdin()).unwrap_or_default(),
                given => given.to_owned(),
            };
            match call(first, &given) {
                Ok(reply) => {
                    println!("{}", serde_json::json!({ "reply": reply }));
                    0
                }
                Err(None) => NEEDS_PYTHON,
                Err(Some(e)) => {
                    eprintln!("{e}");
                    1
                }
            }
        }
        _ => 2,
    };
    std::process::exit(code);
}

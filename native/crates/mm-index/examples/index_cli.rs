//! `mm index` with a deterministic embedder, for the comparison with the Python command in
//! tests/parity-index/engine.py.

use mm_core::config::Config;
use mm_core::embed::{Embedder, EmbeddingIdentity};
use mm_core::paths::Env;
use mm_index::cli::{self, Console, Models, Stop};
use mm_index::engine::namespace::Request;
use mm_index::engine::{RunOptions, Written};
use sha2::{Digest, Sha256};
use std::io::{IsTerminal, Write};
use std::path::PathBuf;

struct Std;

fn plain(text: &str) -> String {
    let mut out = text.to_owned();
    for code in ["\x1b[31m", "\x1b[33m", "\x1b[0m"] {
        out = out.replace(code, "");
    }
    out
}

impl Console for Std {
    fn out(&mut self, text: &str) {
        let mut out = std::io::stdout();
        let text = if self.out_is_terminal() {
            text.to_owned()
        } else {
            plain(text)
        };
        let _ = out.write_all(text.as_bytes()).and_then(|()| out.flush());
    }

    fn err(&mut self, text: &str) {
        eprint!("{text}");
    }

    fn out_is_terminal(&self) -> bool {
        std::io::stdout().is_terminal()
    }

    fn columns(&self) -> usize {
        80
    }
}

/// The digest of a text as a vector. A text with `EMBED-FAILS` in it is refused, and one with
/// `EMBED-WAITS` takes two seconds, which start when the file MM_EMBED_MARK is written.
struct Digests {
    identity: EmbeddingIdentity,
}

impl Embedder for Digests {
    fn identity(&self) -> &EmbeddingIdentity {
        &self.identity
    }

    fn embed_query(&self, text: &str) -> anyhow::Result<Vec<f32>> {
        Ok(self.vector(text))
    }

    fn embed_documents(&self, texts: &[String]) -> anyhow::Result<Vec<Vec<f32>>> {
        if texts.iter().any(|t| t.contains("EMBED-FAILS")) {
            anyhow::bail!("the test embedder refuses this text");
        }
        if texts.iter().any(|t| t.contains("EMBED-WAITS")) {
            std::fs::write(std::env::var("MM_EMBED_MARK")?, "")?;
            std::thread::sleep(std::time::Duration::from_secs(2));
        }
        Ok(texts.iter().map(|t| self.vector(t)).collect())
    }

    fn embed_probe(&self, text: &str) -> anyhow::Result<Vec<f32>> {
        self.embed_query(text)
    }
}

impl Digests {
    fn vector(&self, text: &str) -> Vec<f32> {
        let digest = Sha256::digest(text.as_bytes());
        (0..self.identity.dimension)
            .map(|i| (f32::from(digest[i % 32]) - 127.5) / 128.0)
            .collect()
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
        Ok(Box::new(Digests {
            identity: EmbeddingIdentity {
                provider: config.embedding.provider.clone(),
                model: config.embedding.model.clone(),
                dimension: usize::try_from(config.embedding.dimension).unwrap_or(0),
                policy: policy.to_owned(),
            },
        }))
    }

    fn tokenizer(&self, _: &Env, id: &str) -> Result<PathBuf, String> {
        Err(format!("the test has no model {id}"))
    }
}

/// `@written JSON`: `Engine::index_written` with the arguments of the Python call.
fn index_written(text: &str) -> anyhow::Result<()> {
    let v: serde_json::Value = serde_json::from_str(text)?;
    let string = |key: &str| v[key].as_str().map(str::to_owned);
    // The number of a Windows file is longer than a JSON number is read here, so it can be a text.
    let number = |v: &serde_json::Value| match v.as_str() {
        Some(text) => text.parse().ok(),
        None => v.as_u64().map(u128::from),
    };
    let pair = |key: &str| Some((v[key][0].as_u64()?, number(&v[key][1])?));
    let region = v["region"].as_array().and_then(|r| {
        let start = usize::try_from(r.get(1)?.as_u64()?).ok()?;
        Some((r[0].as_str()?.to_owned(), start))
    });
    let written = Written {
        source_path: string("path").unwrap_or_default().into(),
        identity: pair("identity"),
        append_region: region,
        valve_text: string("valve"),
    };
    let run = RunOptions {
        force_unsafe: v["force_unsafe"] == true,
        request: Request {
            explicit: string("namespace"),
            force: v["force"] == true,
            ..Request::default()
        },
        ..RunOptions::default()
    };
    let env = Env::process();
    let fail = |e: cli::Fail| anyhow::anyhow!("{e:?}");
    let parts = cli::Components::open(&env, &Fakes, &mut Vec::new()).map_err(fail)?;
    let engine = parts.engine(&env).map_err(fail)?;
    let path = &written.source_path;
    let namespace = engine.effective_namespace_for(path, None)?;
    let read_only = engine.is_read_only_source(path)?;
    let s = engine.index_written(&written, &run)?;
    let mut line = serde_json::json!({
        "namespace": namespace,
        "read_only": read_only,
        "raised": s.raised.as_ref().map(|r| &r.message),
    });
    if s.raised.is_none() {
        line["stats"] = serde_json::json!([
            [
                s.total_chunks,
                s.indexed_chunks,
                s.skipped_chunks,
                s.deleted_chunks
            ],
            s.errors,
            [
                s.current_files,
                s.relinked_files,
                s.excluded_files,
                s.exempted_paths.len()
            ],
            s.new_chunk_ids,
            s.appended_chunk_ids,
            s.appended_attribution.as_str(),
            s.resolved_namespaces,
            s.mutated,
        ]);
    }
    println!("{line}");
    Ok(())
}

/// The exit code for a command that is Python's.
const NEEDS_PYTHON: i32 = 70;

fn main() {
    let args: Vec<String> = std::env::args().skip(1).collect();
    if let [flag, text] = args.as_slice()
        && flag == "@written"
    {
        if let Err(e) = index_written(text) {
            eprintln!("{e}");
            std::process::exit(1);
        }
        return;
    }
    let code = match cli::parse("mm", &args) {
        Err(Stop::Help(page)) => {
            print!("{page}");
            0
        }
        Err(Stop::Usage(message)) => {
            eprint!("{message}");
            2
        }
        Ok(args) => cli::run(&Env::process(), &args, &Fakes, &mut Std).unwrap_or_else(|why| {
            eprintln!("needs Python: {why}");
            NEEDS_PYTHON
        }),
    };
    std::process::exit(code);
}

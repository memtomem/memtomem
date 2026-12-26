//! The watcher alone, for the comparison with the Python one in tests/parity-watch. Reads
//! commands from stdin, one a line, and answers each with a line on stdout.

use mm_core::config::{self, Config};
use mm_core::embed::Embedder;
use mm_core::paths::Env;
use mm_index::cli::{Components, Models};
use mm_watch::{FileWatcher, Parts};
use std::io::BufRead;
use std::path::PathBuf;
use std::sync::Arc;

struct NoModels;

impl Models for NoModels {
    fn embedder(&self, _: &Env, _: &Config, _: &str) -> Result<Box<dyn Embedder>, String> {
        Err("no model in this program".into())
    }

    fn tokenizer(&self, _: &Env, _: &str) -> Result<PathBuf, String> {
        Err("no model in this program".into())
    }
}

fn main() {
    let env = Env::process();
    // Watches and writes whatever HOME configures, so only the scratch home of world.py will do.
    let scratch = env.get("MM_WATCH_SCRATCH_HOME");
    if scratch.is_none() || scratch != env.get("HOME") {
        println!("run this through tests/parity-watch, which sets a scratch HOME");
        std::process::exit(2);
    }
    let parts = match Components::open(&env, &NoModels, &mut Vec::new()) {
        Ok(parts) => parts,
        Err(e) => {
            println!("failed {e:?}");
            std::process::exit(1);
        }
    };
    let sections = parts.config.sections.clone();
    let watch = Parts {
        env: env.clone(),
        store: Arc::new(parts.store),
        embedder: None,
        tokenizer: None,
        cache: Box::new(mm_watch::NoCache),
        log: Box::new(|line| eprintln!("{line}")),
    };
    let mut watcher = match FileWatcher::start(watch, &sections) {
        Ok(watcher) => watcher,
        Err(e) => {
            println!("refused {e}");
            std::process::exit(1);
        }
    };
    println!("ready");
    for line in std::io::stdin().lock().lines() {
        match line.as_deref() {
            Ok("report") => println!("{:?}", watcher.report()),
            Ok("reload") => {
                let loaded = config::load(&env, false).config.map_err(|e| e.to_string());
                let done = loaded.and_then(|c| watcher.reconfigure(&c.sections));
                println!("{}", done.err().unwrap_or_else(|| "ok".into()));
            }
            _ => break,
        }
    }
    watcher.stop();
    println!("stopped");
}

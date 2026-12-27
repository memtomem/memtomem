//! `mm index`, with the models of this program.

use std::io::IsTerminal;
use std::path::PathBuf;

use mm_core::config::Config;
use mm_core::embed::Embedder;
use mm_core::paths::Env;
use mm_index::cli::{self, Console, Models, Stop};

use crate::{engine, output};

/// Why the command did not run here.
pub struct NeedsPython(pub String);

pub struct Std;

impl Console for Std {
    fn out(&mut self, text: &str) {
        let _ = output::stdout(text);
    }

    fn err(&mut self, text: &str) {
        output::stderr(text);
    }

    fn out_is_terminal(&self) -> bool {
        std::io::stdout().is_terminal()
    }

    fn columns(&self) -> usize {
        output::columns()
    }
}

/// For a hook, which reads nothing but the exit code.
struct Silent;

impl Console for Silent {
    fn out(&mut self, _: &str) {}

    fn err(&mut self, _: &str) {}

    fn out_is_terminal(&self) -> bool {
        false
    }

    fn columns(&self) -> usize {
        80
    }
}

pub struct Local;

impl Models for Local {
    fn embedder(
        &self,
        _: &Env,
        config: &Config,
        policy: &str,
    ) -> Result<Box<dyn Embedder>, String> {
        engine::document_embedder(config, policy)
    }

    fn tokenizer(&self, _: &Env, _: &str) -> Result<PathBuf, String> {
        engine::e5_tokenizer()
    }
}

/// Runs the command with `args` after its name and returns its exit code.
pub fn run(prog: &str, args: &[String], silent: bool) -> Result<i32, NeedsPython> {
    let (mut std, mut none) = (Std, Silent);
    let console: &mut dyn Console = if silent { &mut none } else { &mut std };
    match cli::parse(prog, args) {
        Err(Stop::Help(page)) => {
            console.out(&page);
            Ok(0)
        }
        Err(Stop::Usage(message)) => {
            console.err(&message);
            Ok(2)
        }
        Ok(args) => cli::run(&Env::process(), &args, &Local, console).map_err(NeedsPython),
    }
}

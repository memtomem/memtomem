//! `mm add`, with the models, the clock and the random source of this program.

use mm_core::paths::Env;
use mm_index::add::{Sources, cli};

use crate::index::{Local, NeedsPython, Std};

/// The real ones. A debug build lets a test fix them.
pub fn sources() -> Sources {
    let mut sources = Sources::default();
    if cfg!(debug_assertions) {
        if std::env::var_os("MM_TEST_NOW_US").is_some() {
            sources.now_us = || {
                let fixed = std::env::var("MM_TEST_NOW_US").unwrap_or_default();
                fixed.parse().unwrap_or(0)
            };
        }
        if std::env::var_os("MM_TEST_UNIQUE").is_some() {
            sources.unique = || std::env::var("MM_TEST_UNIQUE").map_err(|error| error.to_string());
        }
    }
    sources
}

/// Runs the command with `args` after its name and returns its exit code.
pub fn run(args: &[String]) -> Result<i32, NeedsPython> {
    let args = cli::parse(args).map_err(NeedsPython)?;
    cli::run(&Env::process(), &args, &Local, sources(), &mut Std).map_err(NeedsPython)
}

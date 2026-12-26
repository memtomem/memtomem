//! The server without a native store: the protocol, the tool list and `mem_do(action="help")`
//! are its own, and every call that reads or writes a store goes to the Python server.

use mm_mcp::backend::Unserved;
use std::sync::Arc;

fn main() -> std::process::ExitCode {
    let backend = Unserved("this build has no native store".into());
    mm_mcp::entry::main(std::env::args_os().skip(1).collect(), Arc::new(backend))
}

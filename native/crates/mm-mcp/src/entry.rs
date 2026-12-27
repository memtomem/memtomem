//! `memtomem-server`: read the options, then serve stdio or hand over to the Python server.

use crate::backend::Backend;
use crate::dates::DateTime;
use crate::server::Server;
use crate::surface::Exposure;
use crate::{forward, protocol};
use mm_core::instance;
use std::ffi::OsString;
use std::io::{BufReader, IsTerminal};
use std::process::{Command, ExitCode};
use std::sync::Arc;

const USAGE: &str = "\
usage: memtomem-server [-h] [--transport {stdio,sse,streamable-http,http}] ...

Run the memtomem MCP server.

This native server speaks MCP over stdio. The network transports (--transport sse,
streamable-http or http, with --host, --port, --url, --allowed-host, --allowed-origin and
--disable-dns-rebinding-protection) and the shared daemon (--shared, --daemon,
--idle-timeout) are run by the Python memtomem-server: the one MEMTOMEM_PYTHON_SERVER
names, or the first on PATH.

Security: sse/http transports have no first-party authentication; treat them as
trusted-network only and place an authenticated reverse proxy in front before exposing
publicly.
";

const TERMINAL_HELP: &str = "\
memtomem-server is an MCP stdio server.

This command is normally launched by an MCP client over stdin/stdout.
Do not run it directly in a terminal.

No MCP client is connected; exiting.";

/// Whether the options ask for something only the Python server does.
fn needs_python(args: &[String]) -> bool {
    let mut stdio = true;
    let mut rest = args.iter();
    while let Some(arg) = rest.next() {
        let (name, value) = match arg.split_once('=') {
            Some((name, value)) => (name, Some(value.to_owned())),
            None => (arg.as_str(), None),
        };
        if name != "--transport" {
            return true;
        }
        stdio = value.or_else(|| rest.next().cloned()).as_deref() == Some("stdio");
    }
    !stdio
}

/// Replace this process's work with the Python server's, options unchanged.
fn hand_over(args: &[OsString]) -> ExitCode {
    let Some(program) = forward::find() else {
        eprintln!(
            "memtomem-server: these options need the Python memtomem-server, and none was found. \
             Install it (uv tool install memtomem) or set {} to its path.",
            forward::SERVER_VARIABLE
        );
        return ExitCode::from(2);
    };
    let mut command = Command::new(&program);
    command
        .args(args)
        .env(forward::PARENT_VARIABLE, std::process::id().to_string());
    #[cfg(unix)]
    let ended =
        Err::<std::process::ExitStatus, _>(std::os::unix::process::CommandExt::exec(&mut command));
    #[cfg(not(unix))]
    let ended = command.status();
    match ended {
        Ok(status) => ExitCode::from(status.code().unwrap_or(1).clamp(0, 255) as u8),
        Err(e) => {
            eprintln!("memtomem-server: {} did not start: {e}", program.display());
            ExitCode::FAILURE
        }
    }
}

/// Run the server on this process's stdio. `args` are the options after the command's name.
pub fn main(args: Vec<OsString>, backend: Arc<dyn Backend>) -> ExitCode {
    let started = DateTime::now();
    let texts: Vec<String> = args
        .iter()
        .map(|a| a.to_string_lossy().into_owned())
        .collect();
    if texts.iter().any(|a| a == "-h" || a == "--help") {
        print!("{USAGE}");
        return ExitCode::SUCCESS;
    }
    if needs_python(&texts) {
        return hand_over(&args);
    }
    if std::io::stdin().is_terminal() && std::io::stdout().is_terminal() {
        eprintln!("{TERMINAL_HELP}");
        return ExitCode::from(2);
    }
    let output = match instance::claim_stdout() {
        Ok(output) => output,
        Err(e) => {
            eprintln!("memtomem-server: the output cannot be used: {e}");
            return ExitCode::FAILURE;
        }
    };
    let variable = |name| std::env::var(name).ok();
    let exposure = Exposure::new(
        variable("MEMTOMEM_TOOL_MODE").as_deref(),
        variable("MEMTOMEM_EXTRA_TOOLS").as_deref(),
    );
    instance::install_signal_handlers();
    let server = Server::new(backend, exposure, forward::find());
    if let Err(e) = server.claim(&started) {
        eprintln!("memtomem-server: {e}");
        return ExitCode::FAILURE;
    }
    protocol::serve(
        server,
        BufReader::with_capacity(1 << 16, std::io::stdin()),
        output,
    );
    ExitCode::SUCCESS
}

#[cfg(test)]
mod tests {
    use super::needs_python;

    #[test]
    fn only_plain_stdio_is_ours() {
        let ask =
            |args: &[&str]| needs_python(&args.iter().map(|a| a.to_string()).collect::<Vec<_>>());
        assert!(!ask(&[]) && !ask(&["--transport", "stdio"]) && !ask(&["--transport=stdio"]));
        assert!(ask(&["--transport", "http"]) && ask(&["--shared", "x"]) && ask(&["--port", "1"]));
    }
}

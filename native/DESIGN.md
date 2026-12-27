# Native memtomem

One executable, `mm`, that installs with one command and needs neither Python nor uv. It reads and
writes the same `~/.memtomem/config.json`, SQLite store and Markdown files as the Python package,
and both can be used on one machine during the move.

## Targets

| What | Python 0.8.0 | Native |
|---|---|---|
| `mm search`, each hook (wall clock, new process) | 2.2-2.5 s | 50 ms or less |
| Installed size without models | 511 MB (`[all]`) | 30 MB or less |
| Actions from a new machine to a first memory shown | 10 | 1 |
| Search results on 10,000 random stores | reference | identical |

"Identical" is the ordered list of chunk ids, the scores as `--format json` prints them, the
output bytes on stdout, the hints on stderr, and the exit code.

## Rules

1. The Python source in `packages/memtomem/src/memtomem` is the specification. Read the function
   you are porting in full. Where the code and its comments differ, the code's behaviour wins.
2. A store that the native program cannot serve identically is refused with a message that says
   why, or handed to the Python program. It is never answered approximately. Today's cases:
   kiwipiepy tokenizer, remote embedding providers not ported, a schema newer than we know.
3. Python text semantics go through `mm_core::py` (`strip`, `split`, `\w`, `casefold`, `repr`,
   float formatting, `json.dumps`). `str::trim`, `split_whitespace` and the regex crate's `\w`
   give different answers.
4. The scope-context filter, the source-hold screen and the redaction gate are security
   boundaries. They live in the SQL that reads the row, as in Python, and each has a test that
   fails when it is removed.
5. No `unwrap` on data that comes from a store, a file, the environment or a client.
6. Unix and Windows both compile. Put platform code behind one small module per crate.
7. Comments state a constraint the code cannot show. No history, no issue numbers.

## Crates

| Crate | Holds | Python source |
|---|---|---|
| `mm-core` | models, filters, `py`, config loading and validation, paths, project context, the registry of processes that use a store | `models.py`, `config.py`, `runtime/project_context.py`, `memory_scope.py`, `storage/sqlite_helpers.py` (paths), `_instance_registry.py` |
| `mm-store` | opening a store, SQL for reads and writes, schema and migrations, holds | `storage/` |
| `mm-search` | the pipeline stages in their fixed order, hints | `search/`, `services/search_service.py` |
| `mm-tokens` | reading a `tokenizer.json` quickly: compiled vocabularies, remembered digests | the `tokenizers` wheel |
| `mm-embed` | tokenizer, ONNX inference, model cache, the resident process that keeps a model warm | `embedding/`, `search/reranker/`, `server/daemon.py` |
| `mm-index` | chunkers, privacy gate, index engine, debounce queue | `chunking/`, `privacy.py`, `indexing/` |
| `mm-grammars` | the tree-sitter grammars with compressed tables, unpacked at first use | `chunking/code_languages.py` (grammar packages) |
| `mm-watch` | file watcher, health checks, scheduled jobs, early model loading | `indexing/watcher.py`, `server/health_*.py`, `scheduler/`, `server/warmup.py` |
| `mm-mcp` | stdio MCP server, tool registry, tools | `server/` |
| `mm-cli` | commands, hooks, installer, hand-off to Python for commands not ported | `cli/`, the automation plugin |

Crates depend downwards only: {core, grammars}, {store, tokens}, {search, index, embed}, watch, mcp, cli. `mm-watch` and `mm-mcp` do not know each other: `mm-cli` starts
`mm_watch::FileWatcher` once the store is open and gives its `gaps()` to `Backend::undone`.

## Dense search in 50 ms

A new process cannot load a model in 50 ms. A resident process holds it and answers over a local
socket (a named pipe on Windows) that only the owner can open. A caller that finds none starts one
and waits for it, so the first call after a boot is slower and never less complete. The
SessionStart hook starts one without waiting, which hides that from most sessions.

On macOS and Linux it also makes the large reads of a search (`mm-store/src/desk.rs`), because it
can keep connections and a mapping of the database. It keeps no data: each read has a transaction
of its own and runs the same code, with the same filters in the SQL, as in the caller. When it has
no answer, or the path names other files there, the caller reads the store itself.

## Output contract

- Hints on stderr match Python byte for byte. Lines that Python's `logging` prints are not
  reproduced.
- A refusal exits non-zero with an empty stdout and its reason on stderr.

## One executable, several names

| Started as | Runs |
|---|---|
| `mm`, `memtomem` | the command line; the two names never differ |
| `memtomem-server`, `mm serve-stdio` | the MCP server on stdio |
| `memtomem-hook <Event>`, `mm hook <Event>` | one Claude Code hook |
| `mm __resident` | the process that keeps a model loaded, started by the others |

`native/plugins/memtomem-automation` is the automation plugin for a machine with this executable.
It has the name of the published plugin (`packages/memtomem-claude-automation-plugin`), so that one
is replaced by the other and a prompt is never searched twice. Like the Python setup, `mm setup`
connects the server and installs no hooks. Its hooks start `memtomem-hook`, a name that the Python package does
not have: Claude Code blocks a prompt when its hook exits with 2, which is what a Python `mm` does
with a command it does not know.

A hook exits with 0 whatever happens, and says in `hook.log` what went wrong. `MEMTOMEM_PYTHON_MM`
and `MEMTOMEM_PYTHON_SERVER` name the Python programs that do what is not here yet.

## Installing

`install/install.sh` and `install/install.ps1` download the archive of `release/`, compare it with
`SHA256SUMS` of the same release, put the program and its names in one directory, and run
`mm setup`. They replace only files they wrote, listed in a receipt, and the links that uv or pipx
made to the Python program, which `--uninstall` puts back. `mm_core::python` finds a Python program
whose links were taken.

`mm setup` (`mm-cli/src/setup/`) creates a keyword store, connects the agents and shows a memory.
Only then does it download the model, load it, and name it in the settings and the store in one
step: whatever stops it earlier leaves keyword search. A registration is replaced only when
`~/.memtomem/setup.json` has it and it is still as written; undo follows the same rule. It is not in
`surface.json` until the Python program that file is taken from has the command.

## Tests and the user's home

A test never runs `mm`, the server or a hook with the home of the person who runs it. Every
spawned process gets a scratch `HOME` (and `USERPROFILE`), a scratch working directory and no
inherited `MEMTOMEM_*` variable. Start `cargo test` with a scratch `HOME` as well, with
`CARGO_HOME` and `RUSTUP_HOME` pointing at the real ones.

## Release

`release/build.sh` (macOS, Linux) and `release/build.ps1` (Windows) build one archive: the program,
its licence notices, an SBOM and checksums. `release/smoke.sh` uses a finished program once.

Linux gets one static program per architecture, linked with musl. What Python takes from glibc and
musl answers differently is carried along: the character classes of the grammar scanners
(`mm-grammars/src/ctype.rs`) and `exp`, `log` and `log1p` (`mm-store/csrc/glibc_math.c`). A new use
of a libc function whose result reaches a chunk or a score needs the same check.

The reference for the last bit of a keyword score is uv's Python. Debian's Python has a SQLite from
another compiler, and its own scores differ from those.

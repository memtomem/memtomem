# memtomem Automation for Claude Code

Optional automation for users who intentionally want prompt-time memory
retrieval and write-time indexing. Install the safe base plugin first.

```text
/plugin install memtomem@memtomem
/plugin install memtomem-automation@memtomem
```

The hooks use the memtomem CLI, pinned to the same reviewed core release:

```sh
uv tool install --python 3.12 memtomem==0.7.18
```

That command installs no extras. If your store uses a local ONNX model (the
`mm init` English and Korean presets do), install `'memtomem[onnx]==0.7.18'`
or `'memtomem[all]==0.7.18'` instead; a base-only `mm` reports the missing
ONNX dependencies rather than indexing.

The command requires a copy of Python 3.12 that uv can find or download.
If Python 3.12 is missing and you are offline or have set
`python-downloads = "never"` or `"manual"`, uv reports
`No interpreter found for Python 3.12`.

Install Python 3.12 first. The command `uv python install 3.12` can download
it with `"manual"` but not with `"never"`. You can also use your installed
Python version. Run `uv tool install --python 3.13 memtomem==0.7.18`
with your version in place of `3.13`. Keep the exact memtomem version in
either case. The dispatcher checks the `mm` version at session start.

Already have memtomem installed as a uv tool? Run `mm upgrade --version 0.7.18`
instead of reinstalling; the
[CLI reference](https://github.com/memtomem/memtomem/blob/main/docs/guides/reference/data-config-cli.md#cli-reference)
covers what it preserves and stops.

The dispatcher is launched through `uv`, so it does not depend on a
platform-specific `python3` command alias. It runs on the interpreter uv finds
first, which may be an older system Python: it needs Python 3.8 or newer, while
`mm` itself needs Python 3.12 or newer, which its install command asks uv for.

The plugin searches prompts longer than 20 characters, queues changed Write or
Edit targets for indexing, and flushes that queue when a response stops. It
does not create or close episodic sessions. Disable or uninstall this plugin
when automatic context injection or file indexing is not desired.

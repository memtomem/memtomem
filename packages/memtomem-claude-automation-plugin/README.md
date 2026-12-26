# memtomem Automation for Claude Code

Optional automation for users who intentionally want prompt-time memory
retrieval and write-time indexing. Install the safe base plugin first.

```text
/plugin install memtomem@memtomem
/plugin install memtomem-automation@memtomem
```

The hooks use the memtomem CLI, pinned to the same reviewed core release:

```sh
uv tool install --python 3.12 memtomem==0.8.0
```

That command installs no extras. If your store uses a local ONNX model (the
`mm init` English and Korean presets do), install `'memtomem[onnx]==0.8.0'`
or `'memtomem[all]==0.8.0'` instead; a base-only `mm` reports the missing
ONNX dependencies rather than indexing.

The command requires a copy of Python 3.12 that uv can find or download.
If Python 3.12 is missing and you are offline or have set
`python-downloads = "never"` or `"manual"`, uv reports
`No interpreter found for Python 3.12`.

Install Python 3.12 first. The command `uv python install 3.12` can download
it with `"manual"` but not with `"never"`. You can also use your installed
Python version. Run `uv tool install --python 3.13 memtomem==0.8.0`
with your version in place of `3.13`. Keep the exact memtomem version in
either case. The dispatcher checks the `mm` version at session start.

Already have memtomem installed as a uv tool? Run `mm upgrade --version 0.8.0`
instead of reinstalling; the
[CLI reference](https://github.com/memtomem/memtomem/blob/main/docs/guides/reference/data-config-cli.md#cli-reference)
covers what it preserves and stops.

The dispatcher is launched through `uv`, so it does not depend on a
platform-specific `python3` command alias. It runs on the interpreter uv finds
first, which may be an older system Python: it needs Python 3.8 or newer, while
`mm` itself needs Python 3.12 or newer, which its install command asks uv for.

The plugin searches prompts longer than 20 characters, queues changed Write or
Edit targets for indexing, and flushes that queue when a response stops. It
does not create or close episodic sessions. Unless you turn on quiet memory
(below), it saves no notes of its own. Disable or uninstall this plugin
when automatic context injection or file indexing is not desired.

## Quiet memory (off by default)

Quiet memory saves decisions and fixes while you code, and shows Claude one only
when it matches the current work. Installing or upgrading the plugin does not
turn it on.

Turn it on once: set **Quiet memory** when Claude Code asks for the plugin's
options, or later in `/config` (Claude Code 2.1.269 or newer). The same row turns
it off again. The option is read from your user settings, so a repository cannot
turn it on for you.

While it is on, the search on every prompt stops and this happens instead:

| When | What is saved |
| :- | :- |
| Claude runs `git commit` | One or two sentences of the commit message, unless it is routine (a merge, a version bump, a very short title), with the commit's files, the names it touched and hashes of the lines it added |
| A response ends | At most two sentences that state a cause or a decision and name a file or an identifier |
| You type a standing instruction ("always …", "never …", "앞으로는 …") as a prompt of one short line | That sentence |

Only commits that this Claude Code command made are taken, and only under the name
the repository is configured for. A commit is skipped when that is not certain.
Pasted text and prompts of several lines never become instructions. Other decisions
are missed too. If you repeat an instruction with another value ("retry 5 times"
after "retry 3 times"), the new one replaces the old one. A number that names
something, such as PR 14 or Python 3.12, is not a value, so both stay.

A note is shown when your prompt shares enough rare words, names or file names with
it. After an edit Claude made, three things count together: the note is about that
file, the edit replaces lines or uses names from that change, and your last request
pointed at the note. Among similar notes the newer change comes first. At most three
notes and 500 characters are added per event, and each note is shown once per session.
For the edits that follow, the session keeps the ids of the notes your request pointed
at, not its text, and nothing when the request holds something like a password. Notes
reach Claude labelled as reference data, not instructions.

You see one line each time something is saved or shown, with the reason. Three
commands cover the rest, and Claude cannot start them on its own:

```text
/memtomem-automation:memories   what is saved, its source, when and why it was shown
/memtomem-automation:undo       undo the last save; add session, project, all or a note's id
/memtomem-automation:restore    reverse the last undo or replacement
```

Each note is a Markdown file under `~/.memtomem/quiet-memory/<project>/`. Read,
edit or delete it like any other file; an old version is never shown. Links, files
over 64 KB and files that seem to hold a secret are ignored. Linked
worktrees share their main checkout's project. Undone notes move to
`~/.memtomem/quiet-memory-trash/` and stay there until you delete them. `mm search`
and the memtomem server do not see these notes: the folder is outside the ones `mm`
indexes by default, so a note stays in its project and is never sent to an embedding provider.
Nothing is written to your repository.

Quiet memory uses no language model and no network, and leaves no process
running. It works without `mm`. When the pinned `mm` is installed, the files Claude
edits are still indexed as before, once per response and without making Claude wait. If a commit or message contains
something that looks like a password, key or token, nothing from it is saved. That
check knows common formats, not every secret.

Uninstalling the plugin deletes its index and the session records. The
notes themselves stay.

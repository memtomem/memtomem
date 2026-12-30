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

Quiet memory saves decisions and fixes from the messages of the commits Claude makes
and what you settle in the conversation, and shows Claude one only when it matches the current work. Installing or upgrading the plugin does not
turn it on.

Turn it on once: set **Quiet memory** when Claude Code asks for the plugin's
options, or later in `/config` (Claude Code 2.1.269 or newer). The same row turns
it off again. The option is read from your user settings, so a repository cannot
turn it on for you.

While it is on, the search on every prompt stops and this happens instead:

| When | What is saved |
| :- | :- |
| Claude runs `git commit` | One or two sentences of the commit message, unless it is routine (a merge, a version bump, a very short title), with the commit's files, the names it touched and hashes of the lines it added |
| You settle something that no commit will say: a decision, a rejected approach, a rule or a correction | The line that Claude ends its reply with, `Saved for later: ...` |

Every commit that the checkout gained while Claude's command ran is taken, at most the
newest eight, when both the author and the committer are the user the repository is
configured for. The checkout is the session's own and any that the command names with
`cd` or `-C`; when it names another repository, only that one. In the project's other
worktrees a commit is taken only when the command contains its whole title or printed
its sha, so one made there with `-F file` or `--amend --no-edit` through a shell
variable can be missed. Commits that a merge, rebase, cherry-pick or pull made are
not, and neither are commits made in the background or by a command that then failed.
A commit typed `test:` or `docs:` gets a note only when its message gives a reason.

At the start of a session Claude is asked, in under 500 characters, to write that line
when you settle something. Only a line that starts with `Saved for later:` is saved, at
most three of one reply. Nothing else that you type or Claude answers becomes a note.
Claude leaves some decisions out, and a rule that it should always follow still belongs
in `CLAUDE.md`.

A note is shown when your prompt shares enough rare words, names or file names with it.
A prompt made mostly of words that none of the project's notes know needs more. When the
notes know none of its Korean words, everyday ones aside, those do not count for this:
the notes are probably in English. After an edit Claude made, three things count
together: the note is about that file, the edit replaces lines or uses names from that
change, and your last request pointed at the note. Files are often changed by a shell
command instead, which does not say what it changes. So a diff that a git command of
Claude's prints (`git diff`, `git show`, `git log -p`) is compared in the same way,
whoever made the changes, and shows notes for one file at most. Only what the command
printed is read: a change that Claude never prints as a diff is missed. An edit in
another project than the session's shows nothing. Where a diff was made is not checked,
but the notes shown are always the session's own project's. Among similar notes the
newer change comes first. The best note comes with its reason and up to five more with
title and date only. No event adds more than 500 characters, and each note is shown once
per session. For the edits that follow, the session keeps the ids of the notes your
request pointed at. The reason a note was shown is kept too, in the session record, and
`memories` prints it: it names up to three matching words of your prompt, and of an edit
or a diff only says how much matched. A request that seems to hold a password, key or
token, or is longer than 60,000 characters, is not looked up at all and leaves no
record. Notes reach Claude labelled as reference data, not instructions.

You see one line each time something is saved or shown, with the reason. Three
commands cover the rest, and Claude cannot start them on its own:

```text
/memtomem-automation:memories   what is saved, its source, when and why it was shown
/memtomem-automation:undo       undo this session's last save, or the project's if it has none; add session, project, all or a note's id
/memtomem-automation:restore    bring back what the last undo removed
```

Each note is a Markdown file under `~/.memtomem/quiet-memory/<project>/`. Read,
edit or delete it like any other file; an old version is never shown. Links, files
over 64 KB and files that seem to hold a secret are ignored. Linked worktrees share
their main checkout's project. Undone notes move to
`~/.memtomem/quiet-memory-trash/` and stay there until you delete them. `mm search`
and the memtomem server do not see these notes: the folder is outside the ones `mm`
indexes by default, so a note stays in its project and is never sent to an embedding
provider. Nothing is written to your repository.

Quiet memory uses no language model and no network, and leaves no process running.
It works without `mm`. When the pinned `mm` is installed, the files Claude edits are
still indexed, without making Claude wait. If the last edit reaches the queue after
the response has ended, the next response indexes it.

A commit is not saved when its message or a file name seems to hold a password, key or
token. When only its changed lines do, no name and no hash is stored from any file of
that commit, only its message and file names. If a name, a word with a digit or a
hyphenated word from the matching line or the line after it also stands in the message
or a file name, or if it is unclear which line matched, the commit is not saved at
all. This check runs before anything is written. It does not cover lock files and
other generated files (`package-lock.json`, `npm-shrinkwrap.json`, `go.sum`, `*.lock`,
`*-lock.yaml`, `*-lock.yml`, `*.min.js`, `*.min.css`, `*.svg`, `*.snap`, `*.map`,
`*.ipynb`), or changes beyond the first 60,000 characters. When a diff is too long to
be read whole, the file where the reading stops gives nothing. Nothing from the listed
files is stored, not even their names. From the rest only file names are stored, and
they are checked. The check knows common formats, not every secret, and a plain word
used as a password is not recognised when the message repeats it.

`undo` leaves the session records: when and why a note was shown, with up to three
matching words of a prompt. Uninstalling the plugin deletes them and its index. The
notes themselves stay.

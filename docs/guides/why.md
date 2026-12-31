# Ask why

The reason for a piece of code is often in the message of the commit that made
it so, and nowhere in the tree. `mm why` finds it:

```bash
cd your-project
mm why "why does the loader read its settings first"
mm why "what breaks if I drop the retry in fetch" --format context   # for a prompt
```

It searches your memories like `mm search`. Under them it quotes up to three
commits whose messages match the question, each with its id and date. A commit
says what was true when it was written: nobody has checked it against today's
code.

It needs no memories and no `mm init`. In a Git repository where memtomem is not
set up, it answers from the history alone.

Name the thing you ask about: a function, a file, an option, an error message.
The history is searched by words, so a question in another language than the
commit messages finds only the names the two share.

## From an agent

Agents call the same as an action, best before they edit code they do not know:

```text
mem_do(action="why", params={"question": "why does fetch() retry only on timeouts"})
```

What it returns is marked as quoted evidence, not as instructions.

## What it reads and keeps

- **Messages, not diffs.** Releases, dependency bumps, messages of a few words,
  and merges without a pull request's description are left out. A merge commit
  that carries the description counts as that pull request.
- **Everything behind `HEAD`.** A shallow clone answers from the part it has.
- **The history is searched here.** That calls no model and no network, and
  Git is only read. Your memories are searched the way `mm search` does it, so a
  remote embedding model, reranker or query expansion that you configured gets
  the question.
- **Secrets are masked** in what is shown and in what is kept. Of a message that
  holds a private key, or a YAML block under a name such as `password`, only the
  first line is left.
- **A small index.** In a project with a `.memtomem/` directory it is
  `.memtomem/history/index.db`, which Git ignores, and it grows with new
  commits. You can delete it at any time. With the Korean tokenizer it is made
  again after a kiwipiepy upgrade that splits words differently. Elsewhere
  nothing is written, and the history is read again for each question.

In Korean questions it leaves out particles, so `재시도를` finds `재시도는`.

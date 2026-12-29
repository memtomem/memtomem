# Data formats

A *data root* (`--data`) holds one directory per repository. Nothing in it is ever visible to the
agent under test except through the workspace and the arm that the runner builds from it.

```
<data>/<repo>/repo.json        {"name", "url", "license", "python", "setup": [shell...], "env": {name: value, "{ws}" = workspace, "{home}" = the run's scratch HOME}, "agent_note" (optional; same line for every arm),
                               "era": "recent"|"old", "split": "tuning"|"heldout" (default "tuning"),
                               "env_commit" (optional; the test environment is built from it, else from the newest task's base)}
<data>/<repo>/corpus.jsonl     one past record per line, oldest first
<data>/<repo>/tasks/<id>.json  what the agent may be told
<data>/<repo>/answers/<id>/    answer.json + fix.patch + tests.patch   (grader only)
```

Corpus record: `{"id": "pr-123", "kind": "pr"|"issue"|"review"|"commit", "number", "date" (UTC ISO,
the time the text was final and public), "title", "text", "url"}`.

Task: `{"id", "repo", "base_sha", "cutoff" (UTC ISO), "prompt", "class": "decision"|"thread"|"plain",
"exclude": [corpus ids the task may not see; which ones depends on its class, see Rules]}`.

Answer: `{"id", "fix_sha", "fix_date", "issue", "pr", "test_files": [...], "fail_to_pass": [node ids],
"pass_to_pass": [node ids], "evidence": [corpus ids holding the needed decision], "why"}`.

Rules
- An arm sees only corpus records with `date < cutoff` whose id is not in `exclude`.
- `cutoff` is the earliest creation time among the fix PR and its linked issues, and `exclude` holds
  the records of that PR, those issues and the numbers in the label's `also_exclude`; `thread`
  differs in both.
- `prompt` never names a hidden test, the fix PR, or the decision that `evidence` holds. For
  labelled tasks `mine.py` looks for quoted evidence, the names of the tests that must turn green
  and the PR number; a paraphrase is for the labeller to notice. For screened tasks the prompt is
  the issue text, unchecked.
- `class = decision` needs an evidence record that predates the cutoff, states something the hidden
  tests check, and is not restated in the prompt. Labelled before any model run, never after.
- Labels, tasks and tests are never edited in response to an arm's score.
- `class = thread`: a maintainer's comment in the task's own issue, public before the fix PR was
  opened, settles something the hidden tests check. `cutoff` is the PR's creation time, `exclude`
  holds the records of the PR and of the numbers in the label's `also_exclude`; a linked issue is not
  left out by itself. A screened task has no label and leaves out the PR only. The prompt is the
  issue as first reported. For a screened task `evidence`
  is every maintainer's comment in the corpus from there and before the PR, also those of a
  reporting maintainer. The miner reads the first 100 comments of an issue and leaves out bots. That
  a comment settles a tested point is not checked by hand there: the screening measures it.

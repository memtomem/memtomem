# Backfill evaluation

Does a store filled by `mm backfill` answer questions about a repository that its history
answers, and are the memories in it true? Plain Python plus the product, and `claude -p` for
writing, answering and grading.

Questions, answers and clones live outside this repository, in the folder named by
`BACKFILL_EVAL_DATA`. **`heldout/` is only for final scores. Whoever works on backfill must not
open it.** `dev/` is free to read.

## How a question is made

1. Pick a public repository and hide its newest 60 to 120 days or so.
2. For each hidden change, blame the lines it replaced. That names the older commit which put them
   there. The change is the reason somebody needed to know, and the older commit's message is
   where the answer was written.
3. One model call writes the question from the two. It must quote the older message, word for
   word, and a question without a matching quote is dropped.
4. A second call, which sees neither that quote nor the hidden change, must agree that the older
   message states the answer, that it is still true at the cutoff, and that the question does not
   give it away. What a good developer would guess is dropped, and so is what a comment next to
   the code already says.
5. `in_tree` marks a question whose answer the cutoff's own comments, docs or tests also state
   somewhere, with a quote found there. The two groups are reported apart.

No step reads the output of `mm backfill`.

## Running it

```bash
export BACKFILL_EVAL_DATA=/path/outside/the/repository
export BACKFILL_EVAL_MM=/path/to/venv/bin/mm     # the build under test
export BACKFILL_EVAL_BUDGET=15                   # dollars in total; calls stop there
cd tools/backfill-eval

# build a set (bare clones named NAME.git in CLONES)
python build_set.py prepare --split dev --clones CLONES NAME...
python build_set.py mine --split dev
python build_set.py write --split dev

# answer and grade
python arms.py run --split dev --arm code        # empty store; agent reads the cutoff's files
python arms.py commits --split dev               # index the raw commit messages, then
python arms.py run --split dev --arm commits
python arms.py run --split dev --arm git         # same agent, may also read git history
python arms.py run --split dev --arm agent:commits  # that agent, given search results first
python arms.py run --split dev --arm closed      # no evidence: what the model remembers
python arms.py room --split dev --arm backfill   # prints a clean HOME and clone; run
                                                 # `mm backfill` there for each repository, then
python arms.py run --split dev --arm backfill
python arms.py report --split dev

# check the memories themselves
python audit.py --split dev --sample 25

# planted secrets (plant prints the command to run in between)
python plant_secrets.py plant --repo CLONE --out EMPTY_DIR
python plant_secrets.py scan --out EMPTY_DIR
```

Every reply is cached by its full input, so a stopped run continues where it was. After
changing a store, only answers whose search results changed are asked again. `ledger.jsonl`
holds the cost, tokens and time of each call. At most eight calls run at once, over all
processes, or four while the machine is busy.

Any other arm name works the same way: `arms.py room --arm NAME` makes `arms/NAME/home`, and
`arms.py run --arm NAME` searches it. Use one per variant to compare variants.

## Reading the scores

- `right` needs every key fact, `partial` some of them, `wrong` gives another reason, `unknown` says
  so. The judge never learns which arm it grades.
- Search arms get the text of `mm search --top-k 5 --format context` and one short call. The `code`
  arm gets Read, Grep and Glob in the cutoff's files, without `.git`, for up to 20 turns. All
  arms use the same answering model.
- `git` and `agent:STORE` are the fair test of a memory, because a real agent can read history by
  itself. They have the same tools, limits and system prompt; only the notes in the prompt
  differ. They run in a private mount (Linux, as root) that shows the clone read-only and hides
  `/tmp`, this folder and past transcripts. Git is limited to log, show, blame, grep and diff.
- The same arm asked twice gives different verdicts on some questions. `arms.py flips` counts them;
  a gap between arms should be well above that.
- Answers are known to be in commit messages, because that is where questions come from. Scores
  say how well that knowledge is found, not how often a repository has it.
- The question writer has read the message, so questions share some words with it. That helps
  keyword search, and the `commits` arm most.
- `in_tree: false` means that a keyword search and a reader found no statement of the answer in the
  tree. It can miss one.
- Questions from one repository are alike. Compare arms question by question. On the 59
  `dev` questions, treat a gap under about 14 points as noise.
- In `audit.py`, no wrong memory among 25 still allows about 13%. Use the printed upper bound.

## Results, 2026-12-26

The answering agent is Haiku with read-only file tools and Git, the judge is Sonnet. The held-out
set was not opened while backfill was built. `mm backfill` ran on the nine held-out repositories
with at most 803 commits to read, a limit set by size before any result was seen.

| Held-out arm | Repositories, questions | Right | Wrong |
|---|---|---|---|
| `git`: the agent alone | 20, 128 | 60% | 12 |
| `agent:commits`: raw commits in a store | 20, 128 | 89% | 2 |
| `agent:why@none`: `mm why` without backfill | 20, 128 | 88% | 3 |
| `agent:why@none` | 9, 55 | 89% | 1 |
| `agent:why@bf`: after backfill | 9, 55 | 89% | 2 |
| `git`, asked in Korean | 9, 55 | 55% | 4 |
| `agent:why@none`, asked in Korean | 9, 54 | 91% | 1 |
| `agent:why@bf`, asked in Korean | 9, 55 | 87% | 3 |

- **The gain comes from searching the history, not from the memories.** With and without them the
  score is the same. The questions come from commit messages, so they cannot show what memories
  of pull requests or sessions add; neither was measured.
- **The memories are accurate.** 2 of 225 sampled were false or unsupported (0.9%, 95% upper bound
  3.2%), by a judge of the same model family as one of the checks. 165 of 225 were judged useful.
- **They take time.** 241 to 803 commits took 3 to 9 minutes; this repository's 2,717 took 58
  minutes and gave 1,930 memories.

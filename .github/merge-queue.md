# Trying a merge queue on `main`

Merge the [CI trigger](workflows/ci.yml) before enabling the queue. The workflow
alone leaves branch protection unchanged. For the pilot, edit the exact `main`
rule, enable **Require merge queue** and clear **Require branches to be up to
date before merging**. Keep required reviews and status checks in place.

[GitHub couples the required checks on PRs and merge groups][queue]. Keep all
nine GitHub Actions checks required on both.

- `lint`, `notebooks`, `security-gates`
- `test (ubuntu-latest)`, `test (macos-latest)`, `test (windows-latest)`
- `quality-gate (BM25 replay)`, `packaging-smoke (wheel + all extras)`, `golden-path (ONNX)`

This costs a CI run on the PR and another on the candidate that includes
earlier queue entries. It saves repeated branch updates as other PRs land
([#3576](https://github.com/memtomem/memtomem/issues/3576)). A failed entry
can still force a rebuild of later candidates. Keep checking CLA signatures
on the PR. [CLA Assistant](workflows/cla.yml) handles `pull_request_target`
and comments, and its PR-specific status is outside the required set.

## Suggested starting settings

| Setting | Value | Reason |
| --- | --- | --- |
| Merge method | Squash | Preserve the single-commit history per PR. |
| Build concurrency | 2 | Test the next candidate while the first runs. Limit the runner load and the work lost if the first fails. |
| Only merge non-failing pull requests | On | Require each candidate to pass. |
| Merge limits | Minimum 1, maximum 1 | Land each PR separately without waiting for a batch. These limits affect merges only, so builds can still overlap. |
| Status check timeout | 60 minutes | Allow 35 minutes for the slowest shard (including Windows), 5 for its aggregator and 20 for runner waits. |

## Verify the first two queued PRs

1. Look for a [`merge_group` run][group] on each candidate SHA with all nine
   checks. The second candidate includes the first PR. Each run needs its own
   results, so jobs use [`github.run_id`][contexts] and only PR updates cancel
   matching jobs. The four aggregators run unconditionally.
2. After each merge, check for a separate successful [`push` run][push] of
   `ci.yml` on the resulting `main` tip. Updating `main` triggers that run.
   [Release preflight](../tools/release_preflight.py) requires that exact SHA,
   branch and event. A green queue run cannot satisfy it.
3. Compare CI runs per merged PR and time from approval to merge with the
   strict rule. If checks go missing or the queue stalls, restore strict
   up-to-date checks and disable the queue in the same rule edit.

[queue]: https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue
[group]: https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#merge_group
[push]: https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#push
[contexts]: https://docs.github.com/en/actions/reference/workflows-and-actions/contexts#github-context

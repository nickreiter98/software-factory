# Dispatcher (M3 and M4)

Turns open issues labelled `factory` into pull requests, and checks them before a human merges:

1. **Spec check** (`claude-haiku-5-5`): is the issue specific enough to build? If not, it asks one question and waits for a human reply.
2. **Build** (`claude-sonnet-5-6`): runs the sandbox agent on `main`, checks the patch, pushes `factory/<issue>`, opens a PR.
3. **Review** (`claude-sonnet-5-6`, a fresh agent): checks the PR diff against the issue. A rejection triggers one fix round on the same branch. A second rejection goes to a human.
4. **CI**: the `ci` check on the PR head.
5. **Merge queue** (M4, **off by default**): squash-merges an approved, green PR only if every merge rule holds (below).

Without M4 turned on, a human merges every PR.

## What one tick does

1. If `~/.config/factory-paused` exists, do nothing (this also stops merges).
2. Sync: a human reply to a spec question puts the issue back in the spec check.
3. CI and heads: for each PR, if its head moved (a push, or the branch update from main), it is reviewed again. A completed `ci` check on an approved head sets `ci_green` or `ci_failed`.
4. Merge queue, only if `FACTORY_AUTO_MERGE=1`: at most one merge per tick (see the rules below).
5. If a usage-limit pause is active, stop here.
6. Pick up to `slots` (2) jobs and run them in parallel: review first, then builds and fixes, then spec checks. Each start counts as an attempt; a job that is started more than `max_attempts` (2) times fails.

## Statuses

| Status | Meaning |
| --- | --- |
| `queued` | needs a spec check |
| `question` | the spec check asked something; waiting for a human |
| `ready` | spec passed; needs the first build |
| `reviewing` | a PR exists for `head_sha`; review pending |
| `fixing` | review rejected once; a fix build is next |
| `pr_open` | review approved `head_sha`; waiting for CI |
| `ci_green` | CI passed on the approved head; the merge queue may take it |
| `ci_failed` | CI failed; a human decides |
| `review_failed` | rejected twice; a human decides |
| `hold` | protected paths, the `hold` label, or a merge rule blocked it; a human decides |
| `merged` | merged by the merge queue |
| `failed` | the agent changed nothing, an error happened, or the retry limit was reached |

## Merge rules (M4)

The merge queue merges only when all of these hold. Each one is a check in `dispatcher/dispatcher.py`.

1. CI green on the PR head, and the branch up to date with `main` (if behind, the branch is updated and CI runs again). GitHub's branch protection also requires this.
2. The review approved this exact head.
3. The PR touches no protected path (`.github/`, `sandbox/`, `dispatcher/`, dependency files). Such a PR is held for a human.
4. New dependencies: dependency files are protected, so rule 3 covers them.
5. The diff is at most `max_changed_lines` (400) added plus deleted lines.
6. No test removed (more `def test_` lines removed than added) and no test newly skipped.
7. The issue is not labelled `hold`.
8. The pause file is absent.

A PR that breaks rule 3, 5 or 6 is set to `hold` with the reason in a comment. A PR that breaks rule 2 or 7 is skipped and stays where it is.

## Turning the merge queue on

```bash
FACTORY_AUTO_MERGE=1   # set this in the systemd unit's environment, then restart the service
```

Leave it unset and the dispatcher never merges.

## Where things are

| What | Where |
| --- | --- |
| GitHub token | `~/.config/factory-token` (mode 600, read by the dispatcher only) |
| Pause switch | `~/.config/factory-paused` (create to pause, delete to resume) |
| Per-issue state | `~/.local/state/factory/state.db` (SQLite) |
| Scratch clones, patches, agent logs | `~/.local/state/factory/work/issue-<n>/<stage>/out/` |
| Single-instance lock | `~/.local/state/factory/dispatcher.lock` |

Override with `FACTORY_REPO` and `FACTORY_TOKEN_FILE`.

## Commands

```bash
uv run python -m dispatcher once     # one tick, then exit
uv run python -m dispatcher run      # loop every 60 s
uv run python -m dispatcher status   # table: issue, status, PR, attempts, note
touch ~/.config/factory-paused       # pause
rm ~/.config/factory-paused          # resume
```

## Restarts, reboots and usage limits

- At startup, containers left by the last process are stopped, and the single-instance lock is taken.
- Statuses are kept across restarts, so an interrupted job runs again. Each start counts as an attempt.
- If an agent's output shows a usage limit (`usage limit`, `rate limit`, `limit reached`), the job goes back to its previous status, new jobs pause for an hour, and the attempt is not counted. These markers are guesses until a real limit message has been seen.
- To survive a Pi reboot, run the loop as a user service: `dispatcher/factory-dispatcher.service`.

## Safety

- Agents never see the token. Only the dispatcher pushes, comments and merges.
- The token is sent in an HTTP header for each git command, never stored in a URL or in the clone's config.
- Worker threads only run agents and push branches; state and GitHub calls happen on the main thread.
- Nothing is retried silently: a failed job stays failed until someone clears its row.

## Tests

```bash
uv sync --locked
uv run ruff check . && uv run ruff format --check . && uv run mypy
uv run pytest
```

The tests use a real local git repository as the remote, a fake sandbox that answers by stage, and a fake GitHub API. They cover the full path to `ci_green`, spec questions and answers, one and two review rejections, empty builds, held paths, the hold label, the pause file, failed CI, a pushed commit restarting review, the retry limit, two parallel slots, the usage-limit wait, the merge queue off by default, each merge rule, and the parsing of the agents' answers.

## Not tested yet

- A live end-to-end run of the new pipeline on `black-forest-web` (spec check, build, review, fix round). The spec check was run live once and parsed correctly; the review was not run live.
- The merge queue against real GitHub. It is off, and its tests use a fake API.
- A real Pi reboot mid-run.
- The usage-limit markers against a real limit message.

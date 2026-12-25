# Dispatcher (M5)

Turns open issues labelled `factory` into pull requests: runs the sandbox agent (M1), checks each patch, pushes branch `factory/<issue>`, opens a PR, and records CI's result. Two sandbox runs at a time. **By default it never merges.** A human merges. A merge queue exists but is off until the M4 rules are built (see below).

## What one tick does

1. If `~/.config/factory-paused` exists, do nothing.
2. For each `pr_open` issue, read its `ci` check. Record `ci_green` or `ci_failed` and comment on the issue.
3. Merge queue, only if `auto_merge` is on: take the lowest-numbered `ci_green` PR and check it is not labelled `hold`, its head is the one CI passed, and its branch is up to date with `main`. If it is behind, update the branch and wait for CI. Otherwise squash-merge it, pinned to that head sha. At most one merge per tick.
4. If a usage-limit pause is active, stop here (no new runs).
5. Take up to `slots` (2) issues labelled `factory` that are new, `queued` or `waiting`, and not labelled `hold`. Run them in parallel on `main`.
6. Outcome per issue:
   - empty patch: `failed`, comment
   - agent log shows a usage limit: `waiting`, comment, and new runs pause for `usage_pause_s` (1 hour)
   - touches a protected path (`.github/`, `sandbox/`, `dispatcher/`, dependency files): `hold`, comment, no branch
   - otherwise: branch `factory/<n>`, commit, push, open PR, `pr_open`, comment

## Restarts and reboots

- At startup the dispatcher stops any `agent-*` or `factory-proxy-*` containers left by a previous process.
- A build that was running when the process stopped is re-queued once (`queued`, attempt 1). If it is interrupted again, it is `failed` and the issue is commented on.
- Only one dispatcher may run at a time; a lock file in the state directory enforces it.
- To survive a Pi reboot, run the loop as a user service: see `dispatcher/factory-dispatcher.service`.

## Where things are

| What | Where |
| --- | --- |
| GitHub token | `~/.config/factory-token` (mode 600, read by the dispatcher only) |
| Pause switch | `~/.config/factory-paused` (create to pause, delete to resume) |
| Per-issue state | `~/.local/state/factory/state.db` (SQLite) |
| Scratch clones, patches and agent logs | `~/.local/state/factory/work/issue-<n>/` |
| Single-instance lock | `~/.local/state/factory/dispatcher.lock` |

Override with `FACTORY_REPO` and `FACTORY_TOKEN_FILE`.

## Commands

```bash
uv run python -m dispatcher once     # one tick, then exit
uv run python -m dispatcher run      # loop every 60 s
uv run python -m dispatcher status   # table of issues and states
touch ~/.config/factory-paused       # pause
rm ~/.config/factory-paused          # resume
```

## Merge safety

The merge queue is off (`auto_merge = False` in `config.py`). Before turning it on, the M4 rules in the top-level README must be built. Built so far: rule 1 (CI green on the head and up to date with `main`, plus GitHub's own branch protection), rule 7 (`hold` label), and rule 8 (the pause file stops every tick, merges included). Rule 3 is only partly covered: protected paths are held at build time, but a PR changed later is not re-checked. Not built yet: rules 2 (review), 4 (new dependencies), 5 (diff size), and 6 (no test removed or skipped).

## Safety, as built

- The agent never sees the token. Only the dispatcher pushes and comments.
- The token is sent in an HTTP header for each git command, never stored in a URL or in the clone's config.
- Error messages omit the command and the headers.
- Nothing is retried silently: a failed run stays failed until someone clears its row.
- Worker threads never touch the state database or GitHub; only the main thread does.

## Tests

```bash
uv sync --locked
uv run ruff check . && uv run ruff format --check . && uv run mypy
uv run pytest
```

The tests use a real local git repository as the remote, fake sandboxes and a fake GitHub API. They cover the happy path to `ci_green`, failed CI, the hold path, empty patches, the hold label, the pause switch, restart recovery (one retry, then failed), two parallel slots, the usage-limit wait and pause, the merge queue off by default, one merge per tick with the behind-main update, the head-moved check, and the hold label blocking a merge.

## Not tested yet

- A live run against `black-forest-web` with two slots and the usage-limit path. The usage-limit markers (`usage limit`, `rate limit`, `limit reached`) are guesses until a real limit message has been seen in an agent log.
- A real Pi reboot mid-run. The unit file is written but has not been installed on the Pi.
- The merge queue against real GitHub. It is off, and its tests use a fake API.
- Whether the token's permissions are minimal. It currently has admin rights on the repo; a fine-grained token with only Contents, Pull requests and Issues should be used instead.

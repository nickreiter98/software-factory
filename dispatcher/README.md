# Dispatcher (M2)

Turns one open issue labelled `factory` into a pull request: runs the sandbox agent (M1), checks the patch, pushes branch `factory/<issue>`, opens a PR, and records CI's result. It **never merges**. A human merges.

## What one tick does

1. If `~/.config/factory-paused` exists, do nothing.
2. For each `pr_open` issue, read its `ci` check. Record `ci_green` or `ci_failed` and comment on the issue.
3. Take the lowest-numbered open issue labelled `factory` that has no state yet and is not labelled `hold`.
4. Run `sandbox/run.sh` on `main` with the issue as the task.
5. Outcome:
   - empty patch: `failed`, comment
   - touches a protected path (`.github/`, `sandbox/`, `dispatcher/`, dependency files): `hold`, comment, no branch
   - otherwise: branch `factory/<n>`, commit, push, open PR, `pr_open`, comment

One issue per tick. Two slots and the review stage come later (M3, M5).

## Where things are

| What | Where |
| --- | --- |
| GitHub token | `~/.config/factory-token` (mode 600, read by the dispatcher only) |
| Pause switch | `~/.config/factory-paused` (create to pause, delete to resume) |
| Per-issue state | `~/.local/state/factory/state.db` (SQLite) |
| Scratch clones and patches | `~/.local/state/factory/work/issue-<n>/` |

Override with `FACTORY_REPO` and `FACTORY_TOKEN_FILE`.

## Commands

```bash
uv run python -m dispatcher once     # one tick, then exit
uv run python -m dispatcher run      # loop every 60 s
uv run python -m dispatcher status   # table of issues and states
touch ~/.config/factory-paused       # pause
rm ~/.config/factory-paused          # resume
```

## Safety, as built

- The agent never sees the token. Only the dispatcher pushes and comments.
- The token is sent in an HTTP header for each git command, never stored in a URL or in the clone's config.
- Error messages omit the command and the headers.
- A restart marks any interrupted build as `failed` and tells the issue, so nothing is retried silently.
- A pull request is never merged or reopened by the dispatcher.

## Tests

```bash
uv sync --locked
uv run ruff check . && uv run ruff format --check . && uv run mypy
uv run pytest
```

The tests use a real local git repository as the remote and a fake sandbox. They cover the happy path to `ci_green`, failed CI, the hold path, empty patches, the hold label, the pause switch, and restart recovery.

## Not tested yet

- A live run against `black-forest-web`. That creates a real branch, PR and comments, so it needs a go-ahead and a test issue labelled `factory`.
- Whether the token's permissions are minimal. It currently has admin rights on the repo; a fine-grained token with only Contents, Pull requests and Issues should be used instead.

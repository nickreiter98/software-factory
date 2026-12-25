# software-factory

A factory that turns GitHub issues into reviewed, tested pull requests using Claude agents. A dispatcher on a Raspberry Pi 5 polls GitHub, runs each stage in a sandbox, and merges only when strict rules pass.

This repo holds the factory's code and documentation only. The first target project is the playground [black-forest-quest](https://github.com/nickreiter98/black-forest-quest).

## Pipeline

```
PC: spec written as an issue (label "factory")
        │
GitHub ◄── polls every minute ── Pi 5: dispatcher (Python), 2 slots in parallel
        │
        ├─ 1. Spec check   ready, or a question in a comment
        ├─ 2. Build        code + tests on branch factory/<issue>; dispatcher pushes and opens the PR
        ├─ 3. Review       fresh agent, checks the diff against the spec (max 2 rounds, then human)
        │
GitHub Actions: ci (lint, format, types, tests), runs on GitHub's servers
        │
Dispatcher merges (squash) only if review approved, ci green and safety rules pass
```

## Sandbox

Each agent run gets a new container that is deleted afterwards.

- Non-root user; no privilege escalation.
- CPU, memory (about 2.5 to 3 GB per slot) and process count capped by the container runtime.
- Network egress only through an allowlist proxy: Anthropic, GitHub, npm and PyPI.
- No GitHub token inside the sandbox. The dispatcher does all pushing, commenting and merging.
- Dependencies are installed with `--ignore-scripts`.
- The Claude login lives inside the sandbox. That is an accepted risk: it can spend the Claude allowance, not the GitHub account.

## Merge safety rules

Auto-merge happens only when all of these hold. Each rule can be adjusted, but changing one is a deliberate edit to this file.

1. Required checks (`ci`) pass on the PR head, and the branch is up to date with `main`.
2. Review approved within two rounds.
3. No changes to CI files (`.github/`), factory settings, or dependency files without a matching issue label.
4. No new dependencies unless the issue allows them.
5. Diff under the size limit.
6. No test removed, and no test newly skipped.
7. The issue is not labelled `hold`.
8. A global pause switch is off.

Branch protection on `main` enforces rule 1 even if the dispatcher has a bug.

## Merge order

One merge at a time. After each merge, the other open branches are updated from `main` and must pass `ci` again. If they conflict, the build agent resolves it. Every merge is one squash commit, so any merge can be reverted in one click.

## Milestones

| | Goal | Done when |
| --- | --- | --- |
| M0 | Playground repo with tests, CI, protected `main` | Black Forest Quest has green CI and a ruleset |
| M1 | One sandbox run produces a patch | No root, no visible GitHub token, blocked domains fail, memory cap enforced |
| M2 | Dispatcher takes one issue to a PR with CI green | A human merges |
| M3 | Spec check and review stage | Still human merge |
| M4 | Auto-merge for low-risk PRs | Kill switch and rules 1 to 8 active |
| M5 | Two slots, merge queue, usage-limit pause | Survives a Pi reboot mid-run |

## Model choice per stage

Each issue costs three to four agent runs, so the model follows the stage:

- Spec check: `claude-haiku-5-5`
- Build: `claude-sonnet-5-6`
- Review: `claude-sonnet-5-6` in a fresh context; `claude-opus-5-6` only after two failed rounds

Kept in one config table so they can change without code changes.

## Hardware notes (Pi 5)

- 8 GB RAM: start with one slot, measure, then add the second.
- Run from an SSD, not an SD card.
- Playwright is opt-in per project because its browser is large.
- The network allowlist is a proxy; no direct internet from the container.

## Open questions

- Repo visibility for future projects: free GitHub plan cannot enforce branch protection on private repos, so auto-merge needs a public repo or a paid plan.
- Where the dispatcher's state lives: a SQLite file on the Pi, so a reboot resumes each issue at its last stage.

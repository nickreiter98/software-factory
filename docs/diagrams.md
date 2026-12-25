# Software factory: object and sequence diagrams

These diagrams show the factory as designed in the [README](../README.md) once all milestones (M0 to M5) are done. They are a design reference. Where a diagram shows something not yet built, the milestone is named in the text.

Source: Mermaid. GitHub renders these blocks directly.

---

## 1. Object model

What exists as data and which component owns it.

```mermaid
classDiagram
    direction LR

    class ProjectConfig {
        <<projects/*.toml>>
        +owner
        +name
        +default_branch
        +trigger_label = "factory"
        +hold_label = "hold"
        +local_checks
        +size_limit_lines
        +auto_merge
    }

    class ModelConfig {
        <<config table>>
        +spec_check = claude-haiku-5-5
        +build = claude-sonnet-5-6
        +review = claude-sonnet-5-6
        +review_escalation = claude-opus-5-6
    }

    class MergeRules {
        <<rules 1-8>>
        +checks_green_and_up_to_date
        +review_within_2_rounds
        +no_ci_or_settings_change_without_label
        +no_new_deps_unless_allowed
        +diff_under_size_limit
        +no_test_removed_or_skipped
        +not_on_hold
        +pause_switch_off
    }

    class Dispatcher {
        <<Pi 5, Python>>
        +slots = 2
        +poll_interval = 1 min
        +global_pause
        +usage_limit_pause
    }

    class StateDB {
        <<SQLite on Pi>>
        +issue_number
        +stage
        +branch
        +round
        +run_ids
    }

    class Issue {
        <<GitHub>>
        +number
        +labels
        +spec_body
        +comments
    }

    class Stage {
        <<enum>>
        SpecCheck
        Build
        Review
        CI
        Merge
    }

    class Run {
        <<one agent run>>
        +run_id
        +stage
        +model
        +task_md
        +commit
        +started_at
        +exit_status
    }

    class Sandbox {
        <<container, deleted after run>>
        +user = 1000 non-root
        +cap_drop = ALL
        +memory_ulimit = 2.5 GB
        +pids_limit = 256
        +cpus = 2
        +network = internal only
        +no_github_token
    }

    class EgressProxy {
        <<tinyproxy allowlist>>
        +allow Anthropic
        +allow GitHub
        +allow npm
        +allow PyPI
    }

    class Patch {
        <<run.patch>>
        +diff
        +status_txt
        +agent_log
    }

    class Branch {
        <<factory/issue-N>>
        +name
        +head_commit
        +base = main
    }

    class PullRequest {
        <<GitHub>>
        +number
        +head_branch
        +review_verdict
        +ci_status
        +diff_lines
        +merge_method = squash
    }

    class CICheck {
        <<GitHub Actions>>
        +lint
        +format
        +types
        +tests
    }

    class Review {
        <<fresh agent run>>
        +round
        +verdict
        +comments
    }

    ProjectConfig "1" --> "*" Issue : polled for label
    ProjectConfig "1" --> "1" MergeRules : enforces
    ModelConfig "1" --> "*" Run : selects model
    Dispatcher "1" --> "*" StateDB : resumes from
    Dispatcher "1" --> "*" Issue : tracks
    Issue "1" --> "1" StateDB : current stage
    Issue "1" --> "1..*" Stage : passes through
    Issue "1" --> "0..1" Branch : builds on
    Issue "1" --> "0..*" Run : spawns
    Run "1" --> "1" Sandbox : executes in
    Sandbox "1" --> "1" EgressProxy : all traffic via
    Run "1" --> "0..1" Patch : produces
    Branch "1" --> "1" PullRequest : opened as
    PullRequest "1" --> "*" CICheck : gated by
    PullRequest "1" --> "0..2" Review : reviewed in
    Review "1" --> "1" Run : is a
    Dispatcher "1" --> "1" PullRequest : merges if MergeRules pass
```

### Key objects

| Object | Lives in | Owner | Note |
| --- | --- | --- | --- |
| `ProjectConfig` | `projects/<name>.toml` | repo | Changing a value is a deliberate edit (rule set in README). |
| `ModelConfig` | one config table | dispatcher | Model follows the stage, so it can change without code changes. |
| `StateDB` | SQLite file on the Pi | dispatcher | A reboot resumes each issue at its last stage (M5). |
| `Sandbox` | podman container | runtime | Created per run and removed with `--rm`. |
| `Patch` | `out/<run>/run.patch` | sandbox output | The only result a sandbox produces. Nothing is pushed from inside. |
| `PullRequest` | GitHub | dispatcher | Opened by the dispatcher, never by the agent. |

---

## 2. Sequence: happy path, issue to merged PR

The whole flow when everything works: spec check, build, review, CI, merge.

```mermaid
sequenceDiagram
    autonumber
    actor Human as Human (PC)
    participant GH as GitHub
    participant D as Dispatcher (Pi 5)
    participant DB as StateDB (SQLite)
    participant SB as Sandbox (agent container)
    participant PX as Egress proxy
    participant API as Anthropic API
    participant CI as GitHub Actions (ci)

    Human->>GH: Open issue with spec, label "factory"
    loop every minute
        D->>GH: Poll issues with label "factory"
        GH-->>D: New issue
    end
    D->>DB: Create issue record, stage = SpecCheck

    Note over D,API: Stage 1: spec check (claude-haiku-5-5)
    D->>SB: run.sh spec-check task.md
    SB->>PX: Request api.anthropic.com
    PX->>API: Forward (allowlisted)
    API-->>SB: Verdict: ready
    SB-->>D: Result (log only, no push)
    D->>DB: stage = Build

    Note over D,API: Stage 2: build (claude-sonnet-5-6)
    D->>SB: run.sh build repo-url commit task.md out/run-1
    SB->>PX: Clone github.com, fetch npm and PyPI packages
    PX-->>SB: Allowed responses
    SB->>API: Agent edits code and writes tests
    API-->>SB: Changes
    SB-->>D: run.patch
    D->>D: Apply patch, run local checks (lint, types, tests)
    D->>GH: Push branch factory/issue-N with the applied commits
    D->>GH: Open PR (head factory/issue-N, base main)
    D->>DB: stage = Review

    Note over D,API: Stage 3: review, fresh context (claude-sonnet-5-6)
    D->>SB: run.sh review diff + spec
    SB->>API: Check diff against spec
    API-->>SB: Verdict: approved
    SB-->>D: Review result
    D->>GH: Post review comment
    D->>DB: stage = CI

    Note over GH,CI: Stage 4: CI runs on GitHub's servers
    GH->>CI: Run lint, format, types, tests on PR head
    CI-->>GH: Status: success
    GH-->>D: Check status success

    Note over D: Stage 5: merge if all 8 rules pass
    D->>D: Evaluate MergeRules (checks, review, labels, size, deps, tests, hold, pause)
    D->>GH: Squash merge into main
    GH-->>Human: Merged (one squash commit, revertable)
    D->>DB: stage = Done
```

Milestone notes: at M2 the spec check and review stages are skipped and a human does the merge. At M3 spec check and review are added, still with a human merge. At M4 the dispatcher merges automatically when `MergeRules` pass.

---

## 3. Sequence: spec question and human answer

When the spec check finds the issue unclear, the factory asks a question and waits.

```mermaid
sequenceDiagram
    autonumber
    actor Human as Human (PC)
    participant GH as GitHub
    participant D as Dispatcher (Pi 5)
    participant DB as StateDB
    participant SB as Sandbox
    participant API as Anthropic API

    D->>GH: Poll issues with label "factory"
    GH-->>D: Issue N (no spec yet)
    D->>DB: stage = SpecCheck
    D->>SB: Spec check run
    SB->>API: Is this spec buildable?
    API-->>SB: Not clear: question about scope
    SB-->>D: Question text
    D->>GH: Comment with question
    D->>DB: stage = AwaitingAnswer

    loop every minute
        D->>GH: Poll issue N comments
    end

    Note over Human,GH: Human has not answered yet
    Human->>GH: Reply with answer in a comment
    GH-->>D: New comment from Human
    D->>DB: stage = SpecCheck (round 2)
    D->>SB: Spec check with answer appended
    SB->>API: Re-check spec with answer
    API-->>SB: Verdict: ready
    D->>DB: stage = Build
    Note over D: continues at the Build sequence in diagram 2
```

---

## 4. Sequence: review rounds and escalation

Review gets two rounds. Opus is used only after two failed rounds. Then a human decides.

```mermaid
sequenceDiagram
    autonumber
    participant D as Dispatcher
    participant DB as StateDB
    participant SB as Sandbox (review)
    participant BSB as Sandbox (build)
    participant API as Anthropic API
    participant GH as GitHub
    actor Human as Human

    D->>DB: round = 1, stage = Review
    D->>SB: Review with claude-sonnet-5-6 (fresh context)
    SB->>API: Diff + spec
    API-->>SB: Verdict: changes requested
    SB-->>D: Feedback
    D->>GH: Comment feedback on PR

    D->>DB: round = 2
    D->>BSB: Build fix run (task = feedback)
    BSB-->>D: run.patch
    D->>GH: Push fix commits
    D->>SB: Review round 2 with claude-sonnet-5-6
    SB->>API: Diff + spec
    API-->>SB: Verdict: changes requested

    alt Still failing after round 2
        D->>DB: round = 3 (escalation)
        D->>SB: Review with claude-opus-5-6 (last try)
        SB->>API: Diff + spec
        API-->>SB: Verdict approved or rejected
        alt Approved
            D->>GH: Continue to CI and merge rules
        else Rejected
            D->>GH: Label hold, comment summary
            D->>DB: stage = NeedsHuman
            GH-->>Human: Notification
        end
    else Approved in round 2
        D->>GH: Continue to CI and merge rules
    end
```

---

## 5. Sequence: merge queue with two slots

One merge at a time. After each merge, other open branches are updated from `main` and must pass CI again.

```mermaid
sequenceDiagram
    autonumber
    participant D as Dispatcher
    participant Q as Merge queue (in DB)
    participant GH as GitHub
    participant CI as GitHub Actions
    participant BSB as Sandbox (build agent)

    Note over D,Q: Slot A and slot B both have approved PRs (PR 12, PR 13)
    D->>Q: Enqueue PR 12, PR 13 in order
    D->>D: Check pause switch and usage limit
    alt Paused
        D->>Q: Keep queue, wait
    else Running
        D->>GH: Squash merge PR 12
        GH-->>D: Merged into main
        D->>Q: PR 12 done

        loop for each remaining open PR
            D->>GH: Update branch from main
            alt No conflict
                GH->>CI: Run ci on new head
                CI-->>GH: Success or failure
                GH-->>D: Check status
            else Conflict
                D->>BSB: Build agent resolves conflict
                BSB-->>D: Resolved patch
                D->>GH: Push resolution
                GH->>CI: Run ci again
            end
        end

        D->>GH: Squash merge PR 13 (only if ci green)
        GH-->>D: Merged into main
        D->>Q: PR 13 done
    end
```

Milestone notes: the queue and two-slot run are M5. Before M5 only one slot runs.

---

## 6. Issue lifecycle (state)

Each issue has one stage at a time, stored in `StateDB`, so a reboot resumes at the last stage.

```mermaid
stateDiagram-v2
    [*] --> SpecCheck: label "factory" added
    SpecCheck --> AwaitingAnswer: question posted
    AwaitingAnswer --> SpecCheck: human comments
    SpecCheck --> Build: spec ready
    Build --> Review: PR opened, local checks pass
    Build --> NeedsHuman: build fails
    Review --> Build: changes requested (round 1 or 2)
    Review --> CI: approved
    Review --> NeedsHuman: rejected after escalation
    CI --> MergeRules: ci green and branch up to date
    CI --> Build: ci red (fix round)
    MergeRules --> Merged: all 8 rules pass, auto-merge on or human merges
    MergeRules --> NeedsHuman: a rule fails or hold label
    Merged --> [*]
    NeedsHuman --> [*]: human closes or relabels
```

---

## Milestone coverage

| Part | Built at | Notes |
| --- | --- | --- |
| Sandbox (`Sandbox`, `EgressProxy`, `Patch`) | M1 | Verified once end to end, guarantee checks 12 of 12. |
| Dispatcher, `Branch`, `PullRequest`, local checks | M2 | Human merges. |
| Spec check, `Review`, escalation to Opus | M3 | Still human merge. |
| Auto-merge, `MergeRules` enforced by dispatcher | M4 | Kill switch on. |
| Two slots, merge queue, usage-limit pause, `StateDB` resume | M5 | Survives a Pi reboot mid-run. |

# ADLC: AI Development Life Cycle

A Claude Code plugin that takes a task from intake to an open pull request. Each stage's work is done by its own subagent, a human decides at the gates between stages, and a local dashboard shows every task's progress across projects.

```
intake → analysis → plan → implement → test → review → PR → close-out
 light     HARD      HARD    summary    loop    HARD   HARD   light
                                         └── fail → implement (max 3, then asks you)
```

| Gate | Meaning |
|---|---|
| **HARD** | Stops until you approve, approve after editing the file, send back with feedback, or abort |
| light | One-question confirmation |
| summary | Shows what changed and why, then continues |
| loop | Test failures go back to Implement automatically, up to `max_test_loops`, then ask you |

## Install

```bash
claude plugin marketplace add /path/to/AISDLC
claude plugin install adlc@aisdlc
```

To try it in a single session without installing: `claude --plugin-dir /path/to/AISDLC/plugins/adlc`.

Requirements: `python3`, `git`, and for the PR stage `gh` logged in to GitHub.

## Use

In the repo you want to work on:

1. Drop a task into `.adlc/inbox/` as a `.md` file (the first line is the title), or paste it when asked.
2. Run `/adlc:run`. It sets up `.adlc/` on first use, lists new and in-flight tasks, and runs the one you pick.
3. Run `/adlc:dashboard` to open http://localhost:4777.

A task is **Paused** when nobody is working on it: you closed its session mid-stage (a plugin hook pauses it), you said "pause", or it is a subtask from a split that hasn't been started. A paused task's clock stops. Tasks waiting at a gate stay **Needs you**. To resume a task, in any session, run `/adlc:run T-002`. Run several tasks in parallel from separate Claude Code sessions: each task gets its own branch and git worktree.

## What it writes

| Where | What |
|---|---|
| `.adlc/config.json` | Project settings (below) |
| `.adlc/inbox/` | Local task source; finished tasks move to `inbox/done/` |
| `.adlc/tasks/T-NNN/` | `task.md`, `analysis.md`, `plan.md`, `impl-report.md`, `test-report.md`, `review.md`, `pr.md`, `closeout.md`, plus `events.jsonl` (source of truth) and `state.json` (derived) |
| `~/.adlc/registry.json` | Projects the dashboard watches |
| `~/.adlc/worktrees/<project>/<task>/` | One worktree per task |

`.adlc/` is excluded through `.git/info/exclude`, so it stays out of commits without changing your `.gitignore`.

## Config

`.adlc/config.json`; edit it directly or run `adlc.py config-set <key> <value>`:

| Key | Default | |
|---|---|---|
| `base_branch` | origin's default branch, else `main` | PRs target this |
| `test_command` | discovered by the planner | e.g. `npm test` |
| `max_test_loops` | `3` | Failed test runs before asking you |
| `max_review_rounds` | `2` | Reviews before shipping with remaining findings noted |
| `branch_prefix` | `adlc/` | |
| `worktree_root` | `~/.adlc/worktrees` | |
| `gates.<stage>` | see diagram | `hard`, `light`, `summary` or `escalate` |
| `task_source` | `{"type": "local", "path": ".adlc/inbox"}` | GitHub and Jira are planned |

## Metrics

Every stage entry, gate and test result is an event in `events.jsonl`. From these, the dashboard and `adlc.py list` show:
- agent time and time waiting on you, per stage
- implementation loops and test runs (and how many failed)
- revisions per gate
- review findings fixed out of total
- cycle time

## Layout

```
.claude-plugin/marketplace.json     local marketplace
plugins/adlc/
  .claude-plugin/plugin.json
  skills/run/                       /adlc:run: orchestrator and gates (+ pr.md, intake-sources.md)
  skills/dashboard/                 /adlc:dashboard
  agents/                           analyst, planner, implementer, tester, reviewer
  scripts/adlc.py                   state and metrics CLI (the only writer of .adlc/ state)
  dashboard/                        server.py + index.html
```

## Roadmap

- GitHub Issues and Jira intake, with subtasks written back to the source.
- Close-out comments posted on the source issue.

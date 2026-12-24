# Janus

*The Roman god of gates and transitions, with one face on what was decided and one on what comes next.*

Janus is a Claude Code plugin that runs an **AI development life cycle (ADLC)**: it takes a task from intake to an open pull request. Subagents do the work of each stage; you decide at the gates between them. The session itself only dispatches: it records state, starts agents and relays their reports, so one task's gate never holds up another's work. A live dashboard shows every task across your projects.

```
intake → analysis → plan → implement → test → review → PR → close-out
 light     HARD      HARD    summary    loop    HARD   HARD   light
                                         └── fail → implement (max 3, then asks you)
```

| Gate | What happens |
|---|---|
| **HARD** | Stops until you choose **Approve**, **Explain simpler** (once per gate), **Revise** (with feedback) or **Abort**. Edit the document before approving and Janus notices and uses your version. |
| light | One-question confirmation |
| summary | Shows one line per changed file and writes the full walkthrough (each file's diff with what changed, why, the approach and the risk) to the dashboard, then continues |
| loop | Test failures go back to Implement automatically, up to `max_test_loops`, then ask you |

The gate question is always asked on its own. Follow-ups (the plan's decisions, which review findings to fix) come in a second question, only after you approve.

## Install

```bash
claude plugin marketplace add /path/to/janus
claude plugin install janus@janus
```

To try it in one session without installing: `claude --plugin-dir /path/to/janus/plugins/janus`.

Requirements: `python3` and `git`. For GitHub issues and PRs on GitHub, `gh` logged in to GitHub; for Jira and Bitbucket Cloud, an Atlassian API token (see **Jira and Bitbucket**).

On Windows, install Git for Windows (Claude Code needs Git Bash) and Python from the Microsoft Store: Janus runs `python3`, which the Store version provides and the python.org installer does not (it provides `python` and `py`). Check that `python3 --version` works in a new terminal before installing the plugin.

## Use

In the repo you want to work on:

1. Run `/janus:run`. On first use it asks where tasks come from: a local inbox folder (`.adlc/inbox/`, one `.md` file per task), the repo's GitHub issues, or Jira Cloud. It then shows a menu of open and in-flight tasks, each with a description and a preview.
2. Run `/janus:dashboard` to open the live dashboard at http://localhost:4777.

**Task names.** A task from a GitHub issue or a Jira issue goes by that ID, `#105` or `PROJ-12`, in the dashboard, the session's questions and its branch name (`adlc/105-…`). Janus also gives every task a number of its own, `T-058`, which names its folder and is the only name of a task with no source ID (an inbox file, a manual task, a subtask not yet published). Commands take either: `/janus:run 105`, `adlc.py show PROJ-12`.

To resume a task, in any session, run `/janus:run T-002` (or `/janus:run 105`). Each task gets its own branch and git worktree, so several can run in parallel:

- **In one session:** `/janus:run T-002 T-003`, or say "also run T-004" mid-session. Agents for every task keep working while you answer. Gates queue up, longest wait first, and each question says how many more are waiting (`Approve the T-003 review? (2 more waiting: T-004 plan, T-005 PR)`). `adlc.py gates` prints the queue.
- **In separate sessions:** one task per session, each asking its own gates.

**Questions about a gate.** Before answering a gate, you can ask about any of its questions (the plan's D1, D2…, the analysis's open questions) or about the document: **Ask about this question** in the decide dialog, or a question in place of an answer in the terminal. The gate stays open. The explainer (on Sonnet, like `models.explainer`) answers in a few sentences in `clarify-<n>.md`, and the answer appears under the question; when the question itself looks wrong, it suggests a Revise. Later agents read the answers.

**Explain simpler**, at every hard gate, retells the analysis, plan, review or PR in plain language, with a box-and-arrow picture: the parts a task touches (or its subtasks), what a plan or PR changes, or where review findings sit. An explainer agent writes it to `<artifact>-explained.md` while other tasks keep moving, and the dashboard draws the picture as a flowchart. The plan explanation builds on the analysis one rather than telling the task again. A gate you always want explained can be explained as soon as it opens, without asking: `adlc.py config-set explain.plan auto` (off by default, because each explanation is an agent run).

**The test stage checks what the implementer's run cannot.** Besides every planned test case, the tester applies the change on the latest base branch in a throwaway worktree (`adlc.py merge-check`) and runs the tests there, so a collision with work merged since the task started shows before the PR. It also runs the project's CI commands that can run locally, and for the environments it cannot run (another OS, another runtime version) lists risks in the change for the reviewer. A collision asks you: update the branch now (`adlc.py update-branch` moves the worktree to the latest base, and the implementer resolves any conflict), or go on.

**After the PR, Janus follows it.** Once the PR is open the task is **Waiting for merge**, and that time counts as waiting, not agent work. The dashboard server checks open PRs with `gh` every two minutes, and so does a session waiting in the background (`adlc.py pr-check` checks by hand). When the PR merges, a waiting session runs the close-out; when its checks fail, it conflicts with the base branch or it is closed, the task appears in **Needs you** with the reason, and the session asks whether to fix it: the fix goes through Implement and Test and is pushed to the same PR after a light confirmation.

**Subtasks are checked against the whole split.** When the analysis splits a task, each subtask's planner reads the parent's goal and the other subtasks (`adlc.py family <id>` lists them with their S-numbers): it checks that what earlier subtasks promised is really in the code, and writes down what later ones will need from this one, each with a test case. The reviewer adds one end-to-end check: it follows the parent's goal through the code as it now stands, so a gap between subtasks shows up when it is made, not three subtasks later.

A task is **Paused** when nobody is working on it: you closed its session mid-stage (a plugin hook pauses it), you said "pause", or it is a subtask from a split that has not been started. A paused task's clock stops. Tasks waiting at a gate stay **Needs you**.

**Lessons go into `AGENTS.md`.** When a task needed extra loops or revisions, and the cause would change how later tasks are analysed, planned or reviewed, the PR writer adds a one-line rule to the project's `AGENTS.md` under `## Lessons from past tasks`, as its own commit in the task's PR. So lessons are committed and reviewed like code, every clone and every person on the project shares the same set, and you can drop one at the PR gate or in review. The analyst, planner and reviewer of later tasks follow them. The close-out still records every cause in `closeout.md`.

A task is **On hold** when it cannot go on until something else happens: another task has to finish first, or a person has to test something by hand. Put it on hold with **Put on hold** in an expanded task, or say "hold T-004 until T-002" or "hold T-004, needs a manual test on the phone". No agent works on a held task, and the session refuses to start one; an agent already running finishes, but its report waits. Time on hold is counted separately and stops the task's clock. When the other task is done, or for a manual test straight away, the held task appears in **Needs you** with **Resume**; nothing resumes on its own. Resume returns the task to where it was: an open gate opens again, and work that was under way picks up from its stage.

**Your turn** is for the part of a task only you can do: record real data against a live account, sign in, try it on a device. The agents do everything around it, then write the steps to `human-steps.md`, with commands to copy for Mac / Linux and Windows. The task appears in **Needs you** as **Your turn**, with the steps under **Your steps**; tick them off as you go (only your browser remembers the ticks). Answer **Done** when you have finished: Janus runs the task's check (a test the agents named) in the worktree, and while it fails it shows you its output and records nothing. **Can't do it** hands the task back with your reason, so the agents can find another way. In the terminal the same three answers are asked. Use **On hold** instead for a manual test that comes with no steps and leaves the agents nothing to do.

**Documents and research.** Not every task is code. The analyst gives each task a kind: **code**, **doc** (a document committed to the repo, such as an ADR, a high-level design or a guide) or **research** (a question answered with findings and a recommendation, nothing merged). Doc and research tasks run the same stages and gates, but three stages do other work, and the dashboard names them so:
- **Outline** (Plan): sections, sources, the options to compare and what will be checked. For an ADR, the decision itself is a question at this gate, so you make it and the document records it.
- **Draft** (Implement): the author agent writes the document in the worktree, or `findings.md`.
- **Check** (Test): every path, claim about the code and link is verified.

Review uses a checklist for documents. A doc task ends in a PR like code; a research task skips the PR, and its findings go to the issue with the close-out. When research or a design leaves work to do, the close-out proposes follow-up tasks; after you approve them at its gate, Janus creates them where your tasks come from: GitHub issues, Jira issues or inbox files. The dashboard's cycle time and implementation loops count code tasks only.

## GitHub issues

With the GitHub source:
- `/janus:run 12` imports issue #12. Labels set the task type (bug, enhancement → feature, refactor, documentation → docs).
- An approved split creates one issue per subtask, linked to the parent as sub-issues.
- The PR body says `Closes #12`, so merging closes the issue.
- After the close-out gate, a summary with metrics is posted as an issue comment.

Nothing is written to GitHub before the gate that approved it.

## Jira and Bitbucket

Janus works with Jira Cloud as the task source and Bitbucket (Cloud, or self-hosted Server / Data Center) as the code host, in any mix with GitHub: the task source is set at `init`, and the code host follows the `origin` remote. It reaches both through their REST APIs with Atlassian API tokens, read from the environment and never stored:

| Variable | For |
|---|---|
| `JIRA_EMAIL` | your Atlassian account email |
| `JIRA_API_TOKEN` | an API token from [id.atlassian.com → Security → API tokens](https://id.atlassian.com/manage-profile/security/api-tokens) |
| `BITBUCKET_API_TOKEN` | optional: an API token *with scopes* for Bitbucket Cloud (read repositories; read and write pull requests). Its email is `BITBUCKET_EMAIL`, else `JIRA_EMAIL` |
| `BITBUCKET_SERVER_TOKEN` | optional: a personal access token for a self-hosted Bitbucket Server / Data Center, with repository write permission |
| `SSL_CERT_FILE` or `REQUESTS_CA_BUNDLE` | optional: a PEM bundle with your company's CA, for servers whose certificates it signs; trusted alongside the public CAs |

Set up with `adlc.py init --source jira --site https://<yours>.atlassian.net`. Then:
- `/janus:run ABC-123` imports that issue; several at once with `adlc.py intake-import ABC-1 ABC-2`. Janus imports only the keys you name; it doesn't search the project. The issue type sets the task type (Bug → bug, Story → feature).
- The branch, the commit subject and the PR title start with the key (`adlc/ABC-123-…`), so Jira links them to the issue.
- An approved split creates a Jira issue per subtask: sub-tasks under a story, task or bug, tasks under an epic.
- After the close-out gate, the summary and metrics are posted as a comment on the issue. Janus doesn't change the issue's status.

On Bitbucket, with `BITBUCKET_API_TOKEN` set, Janus opens the PR and follows it like a GitHub PR: merged, declined, failed builds, conflicts. Without it, git still pushes the branch, and Janus gives you a link to Bitbucket's new-PR form, filled in with the branch; you create the PR, paste its link back, and say when it merges. `adlc.py pr-preflight` shows which mode applies.

A self-hosted Bitbucket Server / Data Center works the same way, with `BITBUCKET_SERVER_TOKEN`. Janus recognises an `origin` like `https://<host>/scm/<PROJECT>/<repo>.git` or `ssh://git@<host>:7999/…`; otherwise name it in the config (`code_host` below).

## Dashboard

- **Needs you:** tasks waiting on your decision, longest wait first, with the question being asked. **Decide** answers the gate right there: Approve (Continue at light gates), Explain simpler, Revise with feedback, or Abort (click twice). With Approve, the dialog asks the gate's follow-up questions (the plan's decisions, the analysis's open questions, which findings to fix), with the recommended option already picked, and puts the cursor on them. An expanded task and the documents drawer show the open gate with its answers as buttons.
- **Pipeline:** one row per task with an 8-stage strip and its status: agent working, needs you, paused, on hold, waiting for merge, done.
- **Work by hand:** a stage that is yours to do, at a **Your turn** gate or on hold for a test only you can do (**Needs your test**), is striped orange in the strip, so it stands apart from a decision. A small orange mark stays on every stage that had work by hand; hover it for what was asked and how long it took, and an expanded task lists them under **By hand**.
- **What each task is about:** once the analysis is written, a task carries a one-line description under its title: in its row, in Needs you, in the decide and hold dialogs and in the documents drawer, so you can tell tasks apart when you come back to one. The analyst writes it as `gist:` in the analysis; older tasks fall back to the first sentence of the analysis's Understanding, and subtasks to their goal.
- **Metrics:** agent time per stage, implementation loops, test failures, revisions, review findings fixed, and tokens. Time waiting on you is still recorded in each task's `state.json`, but the dashboard doesn't chart it.
- **Cost and tokens:** each task shows what its agents cost at Claude API list prices, in euros by default, with the tokens behind it: new tokens (input, cache writes and output) and cache reads, and a breakdown per stage. Each model call is priced in USD when it is recorded, from the model, the cache-write type (5 minutes or 1 hour), Haiku's long-prompt tier, fast mode and US-only routing; the dashboard converts it with the project's `currency` setting. On a Claude subscription you are not billed per token, so read it as what the same use would cost on the API. The session that runs `/janus:run` serves every task at once, so its cost is shown per project, next to the project's name, not on any one task. Hooks record usage as agents finish and as the session works; for tasks from before, run `python3 <plugin>/scripts/adlc.py usage-import` in the project, which reads Claude Code's logs (kept about 30 days) and can be run again safely. The price table is `PRICES` in `adlc.py`; costs already recorded keep the prices of the day they were recorded.
- **Documents:** every artifact the agents wrote, in pipeline order, formatted, with chips for test results, review verdicts and severities, and a per-file diff viewer.

It updates live: the server pushes a change the moment any task file changes.

**Answering in the dashboard.** By default the session still asks each gate in the terminal, and picks up any gate you already answered in the dashboard instead of asking it. To answer only in the dashboard, set `gate_answers` to `dashboard`: the session then never asks, and keeps one background wait running for every task in the project, so an answer, an abort, a hold or a resume reaches it at once while the agents keep working. A decision no session has picked up after 20 seconds says so on its task row. An abort is complete the moment you give it: the task is aborted, and a split parent whose last subtask it was is closed, whether or not a session is running. You can still answer in the terminal ("approve T-003"). The first answer to a gate wins; a second one is refused.

The server listens on localhost only. Its one write, answering a gate, goes through `adlc.py` and needs a token that the server puts into the page it serves, so other websites open in your browser cannot answer gates.

## What it writes

| Where | What |
|---|---|
| `.adlc/config.json` | Project settings (below) |
| `.adlc/inbox/` | Local task source; finished tasks move to `inbox/done/` |
| `.adlc/usage.json` | Tokens of the sessions that drove this project's tasks |
| `.adlc/tasks/T-NNN/` | `task.md`, `analysis.md`, `plan.md`, `impl-report.md`, `findings.md` (research), `follow-up-tasks.json` (proposed follow-ups), `human-steps.md` (when a task needs you), `changes.diff`, `test-report.md`, `review.md`, `pr.md`, `closeout.md`, plus `events.jsonl` (the source of truth) and `state.json` (derived from it) |
| `~/.adlc/registry.json` | Projects the dashboard watches |
| `~/.adlc/worktrees/<project>/<task>/` | One git worktree per task |

`.adlc/` is excluded through `.git/info/exclude`, so it stays out of commits without changing your `.gitignore`.

## Config

Edit `.adlc/config.json`, or run `python3 plugins/janus/scripts/adlc.py config-set <key> <value>`:

| Key | Default | |
|---|---|---|
| `task_source` | `{"type": "local", "path": ".adlc/inbox"}` | or `{"type": "github"}`, or `{"type": "jira", "site": "https://<yours>.atlassian.net"}` (`child_type` names the issue type for subtasks under an epic; default `Task`) |
| `code_host` | `{"type": "auto"}`: from the `origin` remote | `{"type": "github" or "bitbucket", "repo": "owner/name"}`, or `{"type": "bitbucket-server", "url": "https://<host>[:port]", "repo": "<PROJECT>/<repo>"}`, when `origin` doesn't say |
| `base_branch` | origin's default branch, else `main` | PRs target this |
| `test_command` | discovered by the planner | e.g. `npm test` |
| `max_test_loops` | `3` | Failed test runs before asking you |
| `max_review_rounds` | `2` | Reviews before shipping with remaining findings noted |
| `branch_prefix` | `adlc/` | |
| `worktree_root` | `~/.adlc/worktrees` | |
| `gates.<stage>` | see the diagram | `hard`, `light`, `summary` or `escalate` |
| `explain` | `ask` at `analysis`, `plan`, `review` and `pr` | `auto` writes the simpler explanation as soon as that gate opens, for example `adlc.py config-set explain.analysis auto`; `ask` writes it only when you choose Explain simpler |
| `models` | `implementer`, `tester`, `explainer`, `writer`: `sonnet`; the rest: the session's model | The model each agent runs on: `opus`, `sonnet`, `haiku` or `fable`, or `inherit` for the session's model, for example `adlc.py config-set models.reviewer sonnet`. Each task's **Cost per agent** shows what each agent cost and the model it ran on |
| `gate_answers` | `terminal` | `dashboard`: the session never asks gates and waits for dashboard answers |
| `currency` | `EUR`, 0.934 per USD | The currency costs are shown in and its rate per USD, for example `adlc.py config-set currency.per_usd 0.95` |

## Layout

```
.claude-plugin/marketplace.json     marketplace
plugins/janus/
  .claude-plugin/plugin.json
  skills/run/                       /janus:run: the dispatching orchestrator and gates (+ pr.md, intake-sources.md)
  skills/dashboard/                 /janus:dashboard
  agents/                           analyst, planner, implementer, author, tester, reviewer, explainer, writer
  hooks/hooks.json                  records tokens as agents finish and the session works; pauses a session's working tasks when it ends
  scripts/adlc.py                   state and metrics CLI, the only writer of .adlc/ state
  scripts/session_hook.py
  dashboard/                        server.py, index.html (the page shell)
  dashboard/static/                 dashboard.css; core.js, render.js, docs.js, decide.js, live.js (loaded in that order)
tests/                              the test suite
.github/workflows/tests.yml         runs the tests on macOS, Linux and Windows
```

## Tests

```bash
python3 -m unittest discover -s tests
```

No packages to install: the tests use Python's standard library, like Janus itself (Python 3.9 or later). They run `adlc.py` against a scratch project with a fake clock, so stage and wait times are checked to the second, and start the dashboard server on a free port. GitHub Actions runs them on every pull request.

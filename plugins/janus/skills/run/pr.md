# PR stage

The first outward-facing step: nothing leaves the machine before the human approves `pr.md`.

## 1. Draft
Spawn `janus:writer` in the background with job `pr`. It checks that `gh` is logged in, that `origin` is on GitHub and that the latest test run passed, then adds what the task taught to the project's `AGENTS.md` (when it taught something later tasks need), and writes `pr.md` and `commit-msg.txt` in the task dir. A report starting with `ESCALATE:` (a check failed) opens an escalation gate with what failed.

## 2. Gate: hard
Run the gate protocol on `pr.md`, with the writer's report and a link to `changes.diff` in the task dir: the exact change that will be pushed. When the writer changed `AGENTS.md`, name the lessons in the gate question: the human can drop or reword them like any part of the change (Revise). Explain simpler follows **Explain simpler** in SKILL.md.

## 3. Ship, only after approval
```bash
git -C <worktree> add -A
git -C <worktree> commit -F <task dir>/commit-msg.txt
git -C <worktree> push -u origin <branch>
```
When `lessons-msg.txt` is in the task dir, the lessons go in a commit of their own, so a reviewer can drop them without touching the change. Commit the change without `AGENTS.md`, then the lessons:
```bash
git -C <worktree> add -A -- . ':(exclude)AGENTS.md'
git -C <worktree> commit -F <task dir>/commit-msg.txt
git -C <worktree> add AGENTS.md
git -C <worktree> commit -F <task dir>/lessons-msg.txt
git -C <worktree> push -u origin <branch>
```
Then open the PR:
```bash
gh pr create --repo <owner/repo> --base <base> --head <branch> --title "<title>" --body-file <body file>
```
The title is `pr.md`'s frontmatter `title`; the body file is `pr.md` without its frontmatter. Record the URL with `ADLC set <id> pr_url <url>`, then show it to the human. The task now waits for the merge: follow **After the PR** in SKILL.md; close-out comes when the PR merges.

If push or PR creation fails, show the error and open an escalation gate. A partly shipped PR is fixed with the human, not retried blindly.

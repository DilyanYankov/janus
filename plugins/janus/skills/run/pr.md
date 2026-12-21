# PR stage

The first outward-facing step: nothing leaves the machine before the human approves `pr.md`.

## 1. Preflight
In the worktree, all must hold before drafting. Report any that fail and stop:
- `gh auth status` succeeds.
- `git -C <worktree> remote get-url origin` points at GitHub.
- The latest `ADLC test` result is `pass`.

## 2. Draft `pr.md` in the task dir

```markdown
---
title: <imperative, under 70 chars>
base: <config base_branch>
head: <state branch>
---
## Summary
<2-4 sentences: the problem and the change>

## Changes
- <file or area>: <what and why>

## Test cases
<the approved plan's test cases, each marked passing>

## Review
<findings fixed; findings dismissed or remaining, with the human's reason>

## Janus
Task <id>: <title> · implementation loops <n> · review findings fixed <x>/<y>
```

When the task source is GitHub, add `Closes #<n>` to the Summary.
Write the commit message as a conventional subject line plus a body summarizing the change.

## 3. Gate: hard
Run the gate protocol on `pr.md`. Present the title, the commit message, the overview from `ADLC diff <id> --stat`, and a link to `changes.diff` in the task dir: the exact change that will be pushed. **Explain simpler** retells the PR in plain language, without changing it. Follow [explain-simpler.md](explain-simpler.md).

## 4. Ship, only after approval
```bash
git -C <worktree> add -A
git -C <worktree> commit -F <commit message file>
git -C <worktree> push -u origin <branch>
gh pr create --repo <owner/repo> --base <base> --head <branch> --title "<title>" --body-file <body file>
```
The body file is `pr.md` without its frontmatter. Record the URL with `ADLC set <id> pr_url <url>`, then show it to the human.

If push or PR creation fails, show the error and open an escalation gate. A partly shipped PR is fixed with the human, not retried blindly.

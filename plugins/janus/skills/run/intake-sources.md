# Intake sources

Every source ends the same way: one task created through `ADLC`, so later stages never depend on where it came from. `config.task_source.type` names the source; `ADLC intake-list` and `ADLC intake-import <ref>` work for every source.

Write-back to a remote tracker is an outward-facing action: it runs only after the gate that approved its content.

## local (default)
The inbox folder is `config.task_source.path`, default `.adlc/inbox/`, holding one `.md` or `.txt` file per task. The first non-empty line is the title.
- Import: `ADLC intake-import <file>`
- Split: subtasks stay local.
- Close-out: `ADLC source-close <id>` moves the file to `<inbox>/done/`.

## github
Set up with `ADLC init --source github [--repo owner/name]`. Without `--repo`, it uses the origin remote.
- List: open issues not yet imported.
- Import: `ADLC intake-import <number>`. Labels set the type hint: bug → bug, enhancement/feature → feature, refactor, documentation → docs, chore, spike.
- Split, after the analysis gate approves it: `ADLC source-split <id>` creates one issue per subtask, says "Part of #N" in each, and links them as sub-issues of the parent. The subtasks then carry their own issue numbers.
- PR: the body's Summary carries `Closes #<n>`, so merging closes the issue.
- Close-out, after its gate: `ADLC source-close <id> --body-file <closeout.md>` comments the summary and metrics on the issue.

## jira (Jira Cloud)
Set up with `ADLC init --source jira --site https://<yours>.atlassian.net`. Janus reads Jira's REST API with `JIRA_EMAIL` (the Atlassian account email) and `JIRA_API_TOKEN` (an API token from https://id.atlassian.com/manage-profile/security/api-tokens) from the environment; neither is stored.
- List: none. Jira tasks come in by key, the ones the human names: `ADLC intake-import ABC-123 ABC-124`. Asked to "run ABC-123", import it first. The issue type sets the type hint (Bug → bug, Story → feature, Spike → spike), then labels as for GitHub.
- The branch carries the key (`adlc/ABC-123-<slug>`); the writer puts it at the start of the commit subject and the PR title. Jira links all three to the issue when it is connected to the code host.
- Split, after the analysis gate approves it: `ADLC source-split <id>` creates one Jira issue per subtask under the original: sub-tasks under a story, task or bug, the project's Task type under an epic (`task_source.child_type` names another). A sub-task can't have children: then the subtasks stay local.
- Close-out, after its gate: `ADLC source-close <id> --body-file <closeout.md>` posts the summary and metrics as a comment on the issue. Janus does not change the issue's status.

# Code hosts

Where the PR goes follows the `origin` remote: github.com, bitbucket.org, or a Bitbucket Server (`code_host` in the config overrides it). `ADLC pr-preflight <id>` says which, and how PRs are opened from here.

## github
Through the `gh` CLI, logged in with `gh auth login`.

## bitbucket (Bitbucket Cloud)
- With `BITBUCKET_API_TOKEN` in the environment (an Atlassian API token with Bitbucket scopes: read and write pull requests, read repositories; its email is `BITBUCKET_EMAIL`, else `JIRA_EMAIL`), `ADLC pr-create` opens the PR and Janus follows it like a GitHub PR: merged, declined, failed builds, conflicts.
- Without a token, the branch is still pushed with git, and `ADLC pr-create` prints the link to Bitbucket's new-PR form. The human creates the PR and pastes its link back (`ADLC set <id> pr_url <link>`). Nothing can see the PR from here, so the human says when it merges: `ADLC pr-check <id> --state merged` (or `closed`).

## bitbucket-server (Bitbucket Server / Data Center, self-hosted)
- Read from an `origin` like `https://<host>[:port]/scm/<PROJECT>/<repo>.git`, or `ssh://git@<host>:7999/<project>/<repo>.git` (then the web address is guessed as `https://<host>`: `pr-preflight` says so). Otherwise name it in `.adlc/config.json`: `"code_host": {"type": "bitbucket-server", "url": "https://<host>[:port]", "repo": "<PROJECT>/<repo>"}`.
- With `BITBUCKET_SERVER_TOKEN` (a personal access token with repository write permission) in the environment, `ADLC pr-create` opens the PR and Janus follows it: merged, declined, failed builds, conflicts. Without it, it works by hand as on Bitbucket Cloud.
- A company CA: point `SSL_CERT_FILE` or `REQUESTS_CA_BUNDLE` at its PEM bundle; it is trusted alongside the public CAs.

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

## jira (planned)
Same shape, through a Jira connector or the `acli` CLI, with `--source-type jira --source-ref <KEY-123>`.

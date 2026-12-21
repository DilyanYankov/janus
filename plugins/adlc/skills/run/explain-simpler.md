# Explain simpler

The human chose **Explain simpler** at the Plan or Review gate. Retell the gate's artifact (`plan.md` or `review.md`) so that someone who has not read the code understands it. The artifact itself stays unchanged.

Use everyday words. When a technical term is unavoidable, define it in a few words the first time. Each further **Explain simpler** goes one level plainer, with an example or analogy, and a simpler picture.

## 1. Write the explanation

### At the Plan gate
- **The problem:** one or two sentences on what goes wrong today, as a user of the software would notice it.
- **The picture:** a text diagram (step 2).
- **The fix:** what will change, one plain sentence per change in plan order. Say what each piece does and why it is needed, not how the code is written.
- **How we'll know it works:** each test case as "when …, then …" in everyday words.
- **What could go wrong:** the main risk in one sentence.

### At the Review gate
- **The verdict:** one sentence. Is the change safe to ship as it is, and if not, what stands in the way?
- **What was checked:** each acceptance criterion as one plain line saying whether it is met.
- **The picture:** a text diagram (step 2) with each finding marked where it sits.
- **The findings:** blockers and majors first, one short paragraph each:
  - what is wrong
  - when it would show up, as a concrete situation a user or a later change would run into
  - how serious it is
  - what the suggested fix would change
  - what happens if it is left alone
  Minors and nits follow as one plain line each.
- **The recommendation:** which findings to fix, and why those and not the rest.

## 2. Draw the picture

A box-and-arrow diagram, in a plain code block, of the flow the artifact concerns. It shows how data or control moves through the parts involved, from what the user does to what they see.

- A box is a part of the system, named in plain words ("Read item text"), not by file or function name.
- Plan: mark each changed box with `*` and each new box with `+`. When the plan changes behavior, draw **Now** above **After**; when it only adds something, draw **After** alone.
- Review: draw the flow as it is after the change, and mark each finding on the box where it lives, as `!F1`. Blockers and majors get their severity in capitals (`!F1 MAJOR`).
- Add a one-line legend under the diagram.
- At most about 8 boxes and 70 characters wide, so it fits a terminal. Leave out parts the artifact does not touch, except one box on each side for context.

Plan example, for "median is wrong with an even number of listings":

```
Now     [Read item text] ──▶ [Look up listings] ──▶ [Work out prices] ──▶ [Show result]
                                                      median = the upper
                                                      of the two middle prices

After   [Read item text] ──▶ [Look up listings] ──▶ [Work out prices*] ──▶ [Show result]
                                                      median = the average
                                                      of the two middle prices

* changed
```

Review example:

```
[Read item text] ──▶ [Build search] ──▶ [Ask trade site] ──▶ [Work out prices] ──▶ [Show result]
                        !F3                 !F1 MAJOR            !F2

!F<n> = a review finding at this step
```

## 3. Save it, and open the drawn version

Write the whole explanation to `plan-explained.md` or `review-explained.md` in the task dir, replacing any earlier one. Under the text diagram, add the same picture as a Mermaid flowchart. Changed, new and finding boxes get a class, so the dashboard draws them highlighted:

````markdown
```mermaid
flowchart LR
  A[Read item text] --> B[Build search]:::finding --> C["Ask trade site<br/>F1 major"]:::finding --> D[Show result]
  classDef changed fill:#fde7c7,stroke:#f47230,stroke-width:2px
  classDef new fill:#d9ecff,stroke:#257de0,stroke-width:2px
  classDef finding fill:#fbe0e0,stroke:#dc3c3d,stroke-width:2px
```
````

If the dashboard is running (`curl -s -o /dev/null -w "%{http_code}" http://localhost:4777/api/state` prints `200`), open the drawn version:
`open "http://localhost:4777/?project=<url-encoded project root>&task=<id>&art=<plan|review>-explained.md"`.

## 4. Show it and ask again

In the chat, show the explanation with the text diagram, and link the saved file. Then ask the gate question again, alone. Follow-ups (the plan's decisions, which findings to fix) come only after the human approves.

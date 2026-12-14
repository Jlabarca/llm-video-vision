# Orkest unattended lane card

Read this card, the project's own instructions and your tracker. That is all an unattended run needs; the long
[WORKFLOW.md](WORKFLOW.md) and [PROTOCOL.md](PROTOCOL.md) are for people and long interactive sessions.

`H` below is `python -X utf8 bin/orkest.py --repo <root>`; say `python3` where `python` is missing (Linux containers). Every call takes `--lane unattended`; name your branch
with `--own-branch <branch>` unless the runner set `ORKEST_RUN_BRANCH`. Run each `next_command` the helper hands
back; do not invent steps.

## 1. Start

Use the first line that fits:

- **From a ticket**: the runner set `ORKEST_TICKET` and wrote the ticket's description to `/orkest/ticket.md` (or the
  file `ORKEST_TICKET_FILE` names). `H start <ticket> --lane unattended`, with `solo` or `team` after the ticket id when
  the request asks for it. The description's "Done when" list is the goal: no person has to commit a goal file.
  - Answer `bootstrap`: `H bootstrap --lane unattended` builds a tracker with one phase and one box per "Done when" item.
    When the answer has `split`, the ticket lists many parts: first edit the draft it names into 2 to 6 phases, then
    run `next_command`. For any other ticket that needs phases, write your own draft under `.git/orkest/drafts/` and run
    `H bootstrap --lane unattended --name <NAME> --input-file <draft.md>`. Its shape is `docs/orkest/ORK.template.md`,
    with `ORK-PENDING` for the id and every instruction and placeholder in it replaced. Leave the acceptance section out:
    the helper quotes the ticket's list itself. Phases that may run side by side say `> parallel: yes`, stand next to each
    other, own different files in the plan, and have one more phase after them where you join their work.
  - Answer `plan`: the ticket already has a tracker and you are resuming it.
- **On an existing tracker**: `H start <tracker id> --lane unattended`.
- **From a goal file** a person committed (you never write it): `H start <description> --lane unattended --goal GOAL.md`,
  then `H bootstrap --lane unattended --goal GOAL.md --name <NAME> --input-file <draft.md>`.

Whenever `ORKEST_TICKET` is set, the tracker carries it as `ticket:`. A tracker bound to another ticket refuses the
start: stop and report.

- The tracker's `tier:` decides the ceremony. **lean**: one `H plan --phase all --input-file <plan.md> --paths
  <N:file ...>` for the whole goal. **full**: `H plan --phase N` per phase. When the tracker's `surface:` is `ui` or
  `cli`, the same call records each phase's visible check: `--visible "N:screen <e2e test>"`,
  `"N:screenshot <file>"` or `"N:transcript <file>"`.

## 2. Box (repeat)

1. Write the failing test, then `H verify --phase N --box <id> --expect red --command-json '[...]'`. A red is a failing
   assertion, so a missing import is refused. For a new module or name, first add it in its planned file with the right
   names, returning a wrong value (it must not throw): an assertion on the result then fails (in pytest, a lone
   `pytest.raises` does not count). A refused red is a step to repeat, not a reason to stop; refused again with the stub
   in place, change the assertion or the runner, and report it only if that fails too.
2. Implement, then the same `verify` without `--expect red`. Name only the tests this box affects: a slow command that names
   no test is refused here, with the affected tests listed (`--whole` runs it anyway). The whole suite runs once, in section 3.
3. `H checkpoint --phase N --box <id> --paths <exact files>`: the code and its evidence in one commit.
   Boxes whose code is already committed need no commit each: `verify` every one of them, then run
   `H checkpoint --phase N --proof-only` once. It ticks every proven box, each with its own evidence.
4. `H next`. It names the next box, phase step or gate.

A phase with `> visible: screen|screenshot|transcript <target>` needs that check made in the phase: an e2e test
whose receipt names the target, or the screenshot or transcript file committed with a box. QA refuses a phase of a
`surface: ui|cli` tracker without one.

If `next` answers `parallel`, its phases own disjoint files: give each to its own subagent with the command it lists
(`H next --phase N --lane unattended`, then the box steps above for that phase only, until it answers
`parallel-done`). Wait for all of them; the `join`
phase runs after.

**Staffing.** `plan` and `next` answer `staffing`: a phase `by: builder` goes to a subagent with the named `model`
(`tier-high`, `tier-med`, `tier-low`), and its brief repeats the answer's `red_step`; at `qa-pass` a fresh auditor on high gets the diff, the "Done
when" list and the report to fill (section 3), never your conclusion. Without a tool to start subagents, add `--subagents off` to `start`, do it all
yourself and say so in your closing note. If the tool refuses a call or a model name, do that part yourself, say so and go
on.

## 3. Gate

- At the last phase's boundary run the whole suite **once**, in a fresh clone of HEAD, with everything committed:
  `H verify --phase N --fresh --command-json '[...]'`, with every test command of the project in it, joined by `"&&"`: the
  helper cannot know that one is missing. The setup and the `build` script of each changed Node package are added for you. On `gate-running`, repeat the same call: it waits for that
  run and never starts a second. Then `qa-pass`, `logbook --input-file <json>` and `commit-phase`. A lean tracker does this
  once, at its last phase; an earlier phase of a full one takes `verify --phase N` without `--fresh`.
- That run is the phase's proof, the QA evidence and the close-out gate. Do not run the suite again on code that has not
  changed: a check that passed on the same content is reused, and the answer names the run (`reused_from`). `--rerun`
  runs it anyway, for a test you do not trust.
- When `next` still answers `fresh-gate`, run its `next_command` as printed and wait for its verdict with
  `H gate wait <id>`. If you change it, keep every proof and build in it.
- `'&&'`, quoted, joins commands that run in order. Fix a build that fails; if it only misses a sibling package of the
  workspace, build that one earlier in the chain.
  A workspace root's build may go when it fails on a package the run did not change.
- **Auditor.** `qa-pass` answers `audit_report`, a JSON file with the diff's hash and every "Done when" line. The auditor
  runs checks of its own, not only reads the diff, and fills in a verdict and evidence per line, the commands it ran and
  its findings. It reads the log of the full run (`full_run`) instead of repeating it. Fix a finding or write why it stays.
  Take all the fixes together: run the tests they affect, commit them with git, record them with
  `H checkpoint --phase N --box <id>` (a ticked box), then `verify --phase N --fresh` once more, `qa-pass`, `logbook` and
  `commit-phase`, and have the new report filled.
- **Never wait in the background**, for `verify` as well as for gates. The end of your turn ends this run and kills every
  job it started. A check that may take over 100 seconds goes through `H gate run --phase N --name <slug> -- <command>`;
  then repeat `H gate wait <id>` until it answers `gate-verdict`, and take the result with
  `H verify --phase N --box <id> --gate <id>`, with `--expect red` when it is the red. If your tool allows calls of ten minutes, add `--max-s 540` to the wait.
- Never start a long command outside `gate run`; never judge a run by a log tail.

## 4. Close

- `H close --lane unattended --as agent --input-file <audit_report>` when you are sure: every box evidenced, the fresh gate
  passed and the audit report filled, each line `pass`. It writes the run's closing note, the audit and `closed: agent`
  to the tracker in one commit. Without the report it is refused, and says what is missing.
- When it answers `ask`, you are not sure: run `H commit-run` if `next` still asks for the note, post its reason and its list of commits (sha and subject) as your request
  for a manual check, and stop. Do not close, do not promote, do not merge or push.
- Rule 24 always: stay on your own branch, never promote, never touch another tracker, a person's box or the goal file.

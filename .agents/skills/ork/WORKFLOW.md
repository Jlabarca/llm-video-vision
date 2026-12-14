# Internal Orkest workflow

These are procedures inside `/ork`, not additional skills or slash commands.
Use the project's canonical state/decisions and hard rules. Do not count external
board/session status as evidence or import external product code/assets.

## Read and resolve

Read project instructions (AGENTS.md), docs/PROJECT.md (docs/CONTEXT.md before a
fold) and the matched live tracker. Sweep CAPABILITIES, reference/ and done/impl history before a negative
claim or a bootstrap. Resolve exact id first, then deterministic title/filename
matches; ties ask, unmatched descriptions bootstrap, empty args use the active
target or ask. Do not confuse a description's words with shell code.

Finish read-only preflight before acquiring a writer: integration branch liveness,
conflicts, foreign locks/armed targets, source ownership inventory, Open Questions
and active-phase placeholders. Age and an advanced HEAD never prove a writer is
gone. Recover only a deliberately confirmed inactive owner, preserving its work.
Default interactive runs may preserve unrelated staged/unstaged/untracked work;
whole-file commits require ownership of every included hunk. Use source/docs to
resolve prerequisites rather than asking the person to enumerate discoverable
paths or commands.

The shared docs (`docs/PROJECT.md`, `docs/ROADMAP.md`, `docs/CAPABILITIES.md`)
are written by every tracker, so another session's open edit to one is routine:
the final audit and promotion commit it as it is, in a commit of its own
(`docs(orkest): commit existing edits to <paths> before <step>`), and continue.
Only a `--no-commit` run still stops there. Any other dirty file a step writes,
such as the tracker or its counter, is an ownership question and still stops.

Each tracker is one board task (D-68): a board task for agent work starts with
`/ork <its id>`, and the tracker is the task. Its own state picks the column
(`inspect` shows `board.column` and `board.stage`; v0.1-468): backlog (planned or
parked; agents never take it), queued (ready, or paused with boxes done and no run;
anyone may resume it), running (a run holds its lock), blocked (waiting on a person:
a stopped run, only human boxes open, or every box checked and awaiting promotion),
done (promoted), and cancelled (boards hide it behind a filter). Column and stage are
stable ids; boards localize their labels. Each state-changing step appends a
`tracker-state` event (`board_schema` 2, with `stage`) to
`<git-dir>/orkest/publish.ndjson` when the column or stage changes; a board publisher
moves the ticket from those events. From v0.1-468 that folder is the common Git
directory, shared by every worktree, or the origin's for a clone of a repository on
this machine. People may move tasks by hand to report their state. The board
appends each move to `requests.ndjson` there, and `orkest.py requests` answers it
once with a `board-request-result` (accepted, refused or needs-run, plus a stable
code the board localizes). Moving a card to backlog parks the tracker and moving it
out unparks it, each as one commit. Moving it to blocked is a person's hold, which
stops `start` until a person moves it out. Running and done are earned by a run
(`/ork <id>`). Any move on a tracker a run holds is refused.

The helper's run state and locks are per worktree, independent of document layout.
Runs on different trackers share one checkout; each holds its own tracker lock and
`start` lists the others (`parallel_runs`).
On a clean interactive tree with verified installed readers, the shared migrator
can apply the validated old-to-new transaction before target execution. A dirty
tree may defer only the layout move, using verified dual-read for an existing
legacy target. It cannot invent a compatibility receipt, bootstrap into a mixed
layout, hide a pending transaction, or promote before migration completes.
Startup/version progress and `.layout` completion remain separate.

## Simple-task route

Before bootstrapping, decide whether the description is genuinely simple: at
most two source files (or documentation only), no design or contract change,
one commit, verification in minutes, and the project rules allow the route.
If so, run `simple --title <one line> --paths <exact files> --input-file <JSON
logbook draft> --command-json <JSON argument array> [--tier docs|build|unit]
[--type fix|polish|refactor|docs|test]`. The helper preflights the branch and
budget, executes the command without a shell, records a receipt and commits
only the named files, with the draft's four lists in the commit message (D-90: Git is
the record). A failed verification commits nothing. Tracker and docs/orkest paths are refused,
as are more than two source files or test edits without behavioral
verification. Never split one real feature into several simple commits to
avoid a tracker; when in doubt, bootstrap.

## Adopting work that shipped before the helper

A ticked box with no helper-written `evidence:` suffix cannot be promoted, and
work already live cannot be re-earned red then green. For that work only, a
person runs `adopt <tracker> --box ID|--phase N|--all --evidence <ancestor sha
or tracked receipt/audit path> --accepted-by <handle> [--reason ...]`. It
appends `— adopted DATE by HANDLE: shipped before the helper; evidence REF` to
each ticked, unevidenced box, adds one note listing them and commits
the tracker. A box that shipped but was never ticked needs a fresh
green first: `verify --phase N --box ID --expect green` inside the run, then
`adopt ... --green <receipt id>`; adopt ticks it only when that receipt is an
accepted green for that exact box on the current source (no red is demanded,
because the code already landed). It refuses the unattended lane, an unticked
box without such a receipt, a human box, a box that already carries evidence and an evidence sha that is not an ancestor of
HEAD; `--dry` writes nothing. `promote` counts an adopted box as evidenced and
records earned versus adopted boxes; a phase made only of adopted boxes needs
no phase record. A tracker with no earned box proves its claimed tier with a
qualifying `gate run --tier <unit|integration|e2e>` verdict on HEAD (only docs
commits may follow it; `--tier-name` selects a tiers plan and proves nothing); without
one, promotion falls back to the project's run rail. `audit`/`promote --phase N` name
any adopted phase there. A phase that mixes earned and adopted boxes verifies on its
source head or on any later commit whose difference is docs-only (a spec edit, an
adopt commit); owned source must still match. A `- [~]` deferred line is not a box
and blocks nothing; record where the deferred work went.
A ticked box that is neither evidenced nor adopted still blocks promotion: adopt it,
earn it, or move the unfinished part to another tracker. Adopt is the person's
explicit acceptance, never for new work and never a way to skip verification.

## Bootstrap and clarification

When resolution says bootstrap, ground the design in real code and docs. Use
available planning/review agents in parallel where useful; otherwise work inline.
Draft 1–6 composable phases, with the first a small testable slice. Name exact
files, acceptance tests, dependencies, Tier (high, med or low, never a model), Effort and behavioral verify tiers.
Use the installed ORK template and at most three Open Questions. Honor settled
operator decisions. Resolve ordinary choices from source-supported defaults;
defer genuinely expensive ambiguous choices with their dependencies. Ask only
for mandatory missing input, not routine approval of the bootstrap. When a
choice has a recommended option, take it and continue; a run never pauses
between steps or phases to ask whether to proceed (SKILL, "Boundaries and
stopping").

Pass the grounded draft to the bootstrap helper. The local allocator assigns
`KEY-N` when `docs/orkest/.key` declares a key, else `ORK-N` without leading zeroes. Linked worktrees reserve new bootstrap numbers in their common Git directory. Frontmatter id/H1 agree and the filename is the lowercase
`<topic>.imp.md` (H1 keeps DESCRIPTION_NAME). A description that already exists
as `.imp.md`, `-ORK.md` or `-IMPL.md`, in any lifecycle folder, is a collision.
Persist the counter with the tracker under the writer lock and commit exactly the
tracker and its counter; no CONTEXT, TODO, index or logbook write (D-90).
A run started from a ticket (`start <KEY>` with `ORKEST_TICKET`) builds the draft
from the ticket's description instead: what to build and its "Done when" list, read
from `/orkest/ticket.md` or the file `ORKEST_TICKET_FILE` names (outside the
checkout). One phase, one box per item, and `## Acceptance (ticket)` with the
description's hash; `--goal <file>` stays for scripted use.
No-commit remains a preview. Then **continue immediately into implementation**;
there is no bootstrap-only default in `/ork`.

## Per-box loop

Helper protocol: `plan --phase N --input-file <grounded-plan> --paths <exact-source-files>`
records scope and commits the plan. Declare all touched project keys with `--projects`
(the default is `.`). Name expensive projects (Unity editor or device rigs, UI
end-to-end, long integration suites) with `--batched`: they stay in the declared
inventory but are proven once per phase at the boundary instead of per box, so
cheap unit checks run early and scarce resources run once. Batched proof is never
skipped: `next` demands it before `qa-pass`, and promotion re-verifies every
project. `verify --phase N --box <box-id> --expect red|green
--project <key> --command-json <JSON-argument-array>` executes the actual command,
without a shell. Inspect its `accepted`, exit code and counts; a rejected receipt
is a failed gate even when the helper successfully reports it. `checkpoint --phase N
--box <box-id> --paths <exact-owned-files>` earns the box only with fresh proof.
`next` recomputes the action from Git and receipts. After each source checkpoint,
run phase verification again against the committed source head. `release` removes
only the caller's lock and sticks: a later step from the same session is refused
until `start` takes the lock again, which retains the phase ledger. A failed step
keeps the lock: fix and retry the step, or release. A failed `start` or `simple`
gives back only a lock that call created. Release when you abandon a run and
before any long wait on the person mid-phase (a review, an editor dialog, a question): a kept lock blocks every other
session in the checkout for up to 8 h. Clearing another session's lock is the
operator's step: Claude Code's permission check refuses `recover-lock --confirm-inactive`
on a lock the caller does not own, so ask the person once instead of retrying.
Always include the explicit repository and actual session identity in helper calls.

Run-loop edge cases (v0.1-468). A draft passed with `--input-file` may live
outside the tree (an absolute path, such as a scratchpad) or in
`.git/orkest/drafts/`; the helper only reads it. `plan --phase N` again on an
already planned phase keeps open edits in files that phase already owned
(recorded as `replan_dirty`) and keeps its receipts and box commits; a newly added
file with open edits still stops. A box proven on committed source with no file
change (an on-screen end-to-end check, a probe) checkpoints with `--proof-only`
and no `--paths`: the commit holds the tracker tick only, and there is no red.
One such checkpoint ticks every open box of the phase that is already proven on
that source, each with its own evidence, so verify them all first; `--box` names
one that must be among them. Then verify the phase, without a box.
When a later phase edits an earlier phase's file, re-pin the earlier phase with
`checkpoint --phase <earlier> --box <one of its checked boxes>` (no
`--existing-commit`), then verify it again on the current source. `verify` runs
the argument vector without a shell; on Windows a `python` that resolves to a
`.bat`/`.cmd` shim runs as the helper's own interpreter, so `&` in an argument
survives. A red must print a failing assertion: one of `AssertionError`, `FAIL:`,
`assert `, `Assert.`, `expect(` or ``Snapshot ` `` (source lines the runner echoes do not count); a probe that is not a test prints one itself.
A module or name that does not exist yet first gets a stub in its planned file that
returns a wrong value and does not throw; then the same `verify` runs again.

On a cold resume, validate already checked/evidenced boxes with `checkpoint
--existing-commit <actual-full-SHA>` (or its unambiguous Git subject match).
The helper checks ancestry, the exact box ID and changed source paths, imports
no invented result and makes no empty commit. Re-run phase verification on the
current source before continuing. Completed phases retain their committed QA
snapshot when later phases evolve shared files; final promotion still requires
fresh verification of every phase/project against the final HEAD.

Runner summaries retain native skip and expected-result categories. The receipt's
verification `skipped` total includes native skips and expected failures; neither
earns a behavioral pass. Pytest xpasses retain their native category and count
as passes only with the runner's successful exit. Unittest unexpected successes
remain failures. An all-excluded run never supplies green verification.

A skip is not a pass: a green receipt requires `skipped` within the skip budget,
which is 0 unless the phase's `> requires:` block declares `skip_budget: N` or the
call passes `--skip-budget N`. Name the allowed skips and why in the plan. A rejected
receipt carries `reject_reason`. Receipts also record `started_at` and `duration_s`.

1. Establish the runnable phase from its dependencies, not checklist order alone.
   Capture the phase-base SHA before its first plan/source checkpoint. Read its
   Tier/Effort and verify tier. Preserve unknown/human dependencies unchanged.
2. Inventory source-content files. For two or more, obtain a concrete plan using
   available delegation, append it under `## Plan — PHASE`, and commit it before
   source edits. Pure documentation/single-source work records a waiver. Include
   touched project/test roots and exact verification commands. Update the plan
   explicitly if the owned file inventory changes.
3. Sibling guard before adding a route, tool or adapter, handler, migration or enum
   value: find its nearest sibling and `git grep` every place the sibling appears
   (registries, indexes, catalogs, architecture tests); list those surfaces in the Plan
   and update them in the same box or justify them. Do not assert exact counts of
   growable collections; assert membership or derive the expectation from the source of
   truth. An intentional pin states its reason in the assertion message.
   TDD for behavior: one meaningful failing assertion, run it, minimal code to
   green, then refactor with green tests. A typo/import error is not the required
   red. Do not batch speculative tests or claim a never-run test. Nonbehavioral
   documentation/rename work records its justified verify tier; test-writing
   work must execute at least unit tests.
4. Use the verify helper with the actual command argument vector, expected red or
   green, phase/box and project. It records execution, output/counts and source
   fingerprints. Never pass invented passed/total numbers or treat an external
   status as a receipt. Re-run after relevant source changes.
5. Re-read the box's criteria. Tick only proven work, with an evidence suffix on
   that same line. Never tick a human box from inference. The checkpoint helper
   includes the tracker and exact owned files through workflow-git.py. The
   subject is `<feat|docs>(<tracker key in lowercase>): <box id> <box title>`, the
   title taken from the box line and cut on a word boundary to 72 characters, so
   `git log --oneline` reads as the work; `verified checkpoint` (or `proof-only
   verified checkpoint`), the actual verification and its counts go in the body,
   then the trailers (v0.1-471). Preserve unrelated pre-staging. No blanket add, no
   amend, no branch switching or hidden prerequisite commits under no-commit.
6. Repeat without stopping for a green box. If a real failure survives one fix,
   report it, retain reviewable work and release the owned lock.

### Commit trailers

Every harness commit that belongs to a tracker (bootstrap, plan, box
checkpoint, phase bookkeeping, adoption, promotion) ends with this trailer block,
in this order:

```
Orkest-Ticket: <tracker id, e.g. ORK-000009 or GDE-12>
Session-Id: <native session id>
```

The value is the tracker's native id; a tracker without one uses its
repository-relative path (a promotion keeps the pre-move path). The helpers add
it: `orkest.py` passes `workflow-git.py commit --ticket <value>`, which inserts it
before `Session-Id:` and never writes a second or an empty one. A hand-made
commit for a tracker passes the same `--ticket`. Commits with no tracker (the
simple route, doctor repairs, harness Update) carry no `Orkest-Ticket:`.
Readers resolve a commit's ticket from this trailer first, then an id in the
message, then `Session-Id`. History before the trailer has none: `doctor`
reports such commits per tracker as `ticket-trailer-missing` (info) and
`promote` returns them under `advisories`; neither ever fails.

## Phase boundary

Use `qa-pass --phase N` to capture the complete owned phase-base diff and actual
committed-source test receipts. Its answer names `audit_report`, a JSON file with the
diff's hash and every "Done when" line. A fresh auditor runs the checks and fills a
verdict (`pass`, `fail`, `unsure`) and evidence per line, the `commands` it ran with
their results, and its `findings` with their resolution. `logbook --phase N --input-file <JSON-draft>` accepts grounded string
lists named `accomplished`, `decisions`, `blockers`, and `next`. `commit-phase
--phase N` writes the tracker status, a phase note in the tracker built from the
draft, and the QA report in one scoped documentation commit. Then use `next` and continue.
In the unattended lane `commit-phase` commits only the tracker status and the QA
report; the notes wait for `commit-run` at the end of the run (see "Runners").

Execute the declared verification of every touched project, tests included.
Require actual behavioral execution where declared; all-skipped is not green, and a
partly skipped run is green only inside its declared skip budget.
Verify receipts against committed source fingerprints and their phase source
head. A plan, assertion string, clean status or compile-only check cannot prove
test execution. Preserve skipped counts and all command results.

Run QA against the complete phase-base diff, including committed, working and
untracked owned paths. Check box evidence/commits, tests changed and run, build of
test projects, current Updated date and valid links.
Collect advisory findings and continue; a build/behavioral failure is a gate.
Do not call an uncommitted preview Shipped.

The phase note has four lists: Accomplished / Decisions / Blockers / Next.
Derive decisions from verified choices, never invent operator rationale. The
person's run already authorizes its bookkeeping; no second apply prompt. Never
rewrite prior notes. Update the tracker status with the QA verdict and commit
phase bookkeeping. A decision that governs the project goes into PROJECT.md's
"Decisions in force" by a person's choice, not by bookkeeping. Continue the next runnable phase.

## Tiers, visible checks, parallel phases and closing

These arrive with v0.1-474. A tracker without the front matter keys below keeps
the earlier behaviour, so an Update changes no live run.

- **Tier.** Bootstrap records `tier:` in the tracker's front matter: the draft's
  `lean` or `full`, else `lean` under 25 boxes and `full` from 25. A lean tracker
  has one plan for the whole goal (`plan --phase all --paths N:file ...`), still
  one commit per box with its evidence, and one verify, QA pass, phase note
  and bookkeeping commit, at its last phase; an unattended lean run then takes
  one fresh-clone gate and one closing commit. The last phase owns every planned
  path and is the goal boundary.
- **Person-visible check.** A phase names one with `> visible: screen <target>`
  (an accepted green run whose command names the target: a Playwright or other
  e2e assertion), `> visible: screenshot <image>` or `> visible: transcript
  <file>` (committed, not empty, changed in the phase). `plan --visible
  "N:<kind> <target>"` writes the line in the plan's own commit. Bootstrap records
  `surface: ui|cli|none` (the draft's, else detected from the project). QA
  refuses a phase without a satisfied check when the surface is `ui` or `cli`;
  with no `surface:` it is an advisory finding.
- **Parallel phases.** Consecutive phases marked `> parallel: yes`, planned with
  owned paths that do not overlap and followed by another phase, form a group.
  `next` then answers `parallel: {phases, join, commands}`. Give each phase to its
  own subagent running `next --phase N` and that phase's box steps; each commits
  its own boxes. `verify` and `checkpoint` write the shared run state and tracker
  under the commit lock, so they may run at the same moment. `next --phase N`
  answers `parallel-done` when its phase is complete; the coordinator then runs
  the join phase, where the group's work is integrated and proven. An unattended
  run uses it the same way: the coordinator holds the run lock and the subagents
  work under its session.
- **Ticket.** `ORKEST_TICKET`, set by a runner, is written into the tracker as
  `ticket:` by `start` (one commit) or `bootstrap`; another ticket refuses the
  start. Each `tracker.state` the run publishes carries it.
- **Run channel.** Besides `publish.ndjson`, tracker state goes to the run's
  channel: `ORKEST_RUN_PUBLISH=file:<path>` (NDJSON) or `off`, else the agency
  kernel's `publish` endpoint when `ORKEST_AFK_URL` and the run's token are
  present, as `tracker.state` events (column, stage, closed, receipt, by, at,
  reason, ticket).
- **Run branch.** The unattended guard takes the run branch from `--own-branch`
  or `ORKEST_RUN_BRANCH` first (never `main`, `master`, `develop`, `development`,
  origin's default or the declared integration branch); only when neither names
  it does it infer the integration branch and refuse to run on it.
- **Closing (D-87).** `close --as agent` closes the tracker the agent's own run
  holds, only when sure: every box evidenced in the run, every phase bookkept,
  a passing fresh-clone gate on HEAD and the filled audit report (`--input-file`)
  with every line `pass`; without the report it is refused. It commits the tracker alone, with the
  run's closing note when `commit-run` has not written it, and `closed: agent`, `closed-by`, `closed-at`,
  `closed-reason` and `closed-gate`. When not sure it writes nothing and answers
  `ask` with its reasons and the run's commits (sha and subject): post them as a
  request for a person's manual check. `close <id> --as override --by <person>
  [--reason ...]` is a person's act, in the interactive lane only: it commits
  `closed: override` and lists every unchecked box as waived. An override is
  never evidence; promotion still needs every box. A closed tracker shows as Done
  (`done_agent`, `done_override`); an override-closed tracker refuses every start
  and an agent-closed one every unattended start. Reverting the close commit
  reopens it. (`/ork close`, the session-family wrap-up, is a different thing.)

## Runners

A runner (Orkest's launcher, a Paperclip task, a scheduler) drives `/ork` without a
person watching. From v0.1-471 the helper gives it:

- **Its own branch without a commit.** `ORKEST_RUN_BRANCH=<branch>` in the session's
  environment, equal to the checked-out branch, makes that branch a run branch for
  the session. `.orkest/branches.json` stays the rule for everything else and is
  never written for it. Unattended runs take it in place of `--own-branch`.
- **Progress.** `orkest.py status [<id>] --json` prints `tracker`, `phase`, `boxes`
  (`ticked`, `total`), `step` (what `next` would answer), `last_receipt`, `branch` and
  `head`; it takes no lock and writes nothing. After each committed checkpoint,
  phase bookkeeping and `commit-run`, the helper writes the same object to
  `<git-dir>/orkest/progress.json` for the runner to post.
- **A fresh-clone gate.** `gate run --fresh [--phase all] --name <slug> -- <command>`
  clones HEAD with `git clone` (never `git worktree`) into a new folder under the
  system temp directory, outside the checkout, runs the command there from scratch
  (it installs what it needs; submodules are not initialised for it), records an
  ordinary verdict marked `fresh`, `fresh_head`, `fresh_removed`, and removes the
  folder. A literal `'&&'` argument joins commands that run in order and stop at the
  first failure; `cd <folder>` is one of them. With `--phase`, a command that runs none
  of those phases' proofs is refused before it starts, with one that does. A clone that
  cannot be made is a `spawn-error` verdict. The folder is named
  in the gate's `run.json` first, so a cancelled gate or a lost supervisor removes it.
- **One bookkeeping commit per run.** In the unattended lane, once every phase is
  bookkept, `next` answers `fresh-gate` (the run keeps its lock) until every phase's
  boundary proof ran in a passing, qualifying fresh gate on HEAD; phases proven by
  different commands may take one gate each, and `missing` names each uncovered
  phase with its `targets` (or whole command). `next_command` is the whole gate, package
  setup included, and is accepted as printed. Then `close --as agent` writes one note for
  every phase (naming the fresh gates) and closes the tracker in one commit. When it
  answers `ask`, or the tracker stays open, `commit-run` writes the note alone; then `next` stops with `fresh_gate` and `fresh_gates` named. Per-phase
  QA stays a gate and its report still commits. Interactive runs are unchanged: their
  notes move per phase, and they never need a fresh gate. A person who
  finishes a tracker an unattended run started gets `commit-run` (no fresh gate) for
  the deferred phases before the final audit; promotion refuses until it is written,
  and a restarted run never writes it twice.

- **A tracker from a person's goal** (v0.1-472). An unattended run with no tracker
  may bootstrap one only from a committed goal file (Rule 24): a regular file,
  tracked and unchanged at HEAD, committed before the run on the integration branch
  (a runner that writes the goal names its launch commit in `ORKEST_RUN_BASE`) and
  not by the run, with a "Done when" heading and a numbered or bulleted list under it. `next` in the unattended lane with no run names
  a qualifying root `GOAL*.md` and the command to start from it:
  `orkest.py start <description> --lane unattended --goal GOAL.md --own-branch <branch>`,
  then `orkest.py bootstrap --lane unattended --goal GOAL.md --name <NAME> --input-file <draft.md>`
  with a grounded draft. The tracker gets `## Acceptance (goal)` (the goal path, its
  blob and the done-when lines, quoted verbatim). The run never edits the goal:
  verify, checkpoint and promote refuse once its blob changes. Without a qualifying
  goal the old refusals stand.

## Final audit and promotion

After committing the reference and remaining owned bookkeeping, execute final
verification for every phase/project against current HEAD. `audit --phase N
--input-file <audit_report>` validates gates and records the filled report, and refuses
one that is incomplete, does not pass, or is for another diff;
`promote --phase N` rechecks them, moves/rebases the tracker and links, commits
the exact promotion files and runs `workflow-git.py check-complete`. The helper
passes its executed test receipts directly to the checker; an absent external
rail does not waive the skill's own verification gate.

A check that already passed on the same content is not run again: `verify` and
`gate run` take that run as their evidence and name it in `reused_from`. The key is
the command, the project, every file's content, the installed packages, the ignored
files, the programs and the environment. Only Markdown in `docs/` or at the top may
be left out, when the plan does not own it and no project file names it or reads
documents by a pattern. Only a clean pass counts: nothing failed, skipped, retried, cut or moved,
and the latest run decides. Whatever the key cannot describe runs again, and so does
anything with `--rerun`.

Verify a box with the narrowest target that holds its tests (one test class,
`tools.test_x.SomeTests`) and leave whole modules to the phase gate. A command that
names no test and took a minute or more last time is refused for a box; `--whole`
passes it. An unattended run proves its last phase with `verify --phase N --fresh`,
one run of the whole suite in a fresh clone, which is its close-out gate too. For final
verification run one gate over every phase, `gate run --phase all --name final
-- <command naming every phase's modules>`, then `verify --phase N --gate <id>`
once per phase. A covering gate counts for a phase only at HEAD, with that
phase's own fingerprint, and when its command names every test target that
proved the phase at its boundary (a module covers the classes inside it).

Before promotion, finish owned implementation and tracked bookkeeping, reconcile
the exact changed-path inventory with Git and verify the final implementation.
Create a missing reference from verified source rather than asking a routine
question. A genuinely undecidable contract still needs mandatory input.

Require all required boxes evidenced and committed, no open bugs or author
do-not-promote marker, an existing truthful reference (shape is machine-checked;
content remains a review judgment), fresh behavioral receipts and no owned dirt.
Use the fresh auditor of SKILL.md, "Staffing", when subagents are available: it gets the diff and the
"Done when" list, never your conclusion; otherwise perform the same audit
inline and state that capability. Failed gates produce a punch list, never a
proceed-anyway question. Advisory QA does not waive tests or required human gates.

Only the person's default run authorizes APPLY. No-commit/no-promote/stop limits,
pending migration and every unattended run withhold promotion. Mechanically move
the tracker to done/, rebase incoming/outgoing links, write its closing note,
update CAPABILITIES when the project has one, then make exactly one promotion
commit; refresh PROJECT.md's generated block in its own commit. Verify
the archived tracker, reference and all owned changes are committed at
HEAD with workflow-git.py check-complete before reporting success or emitting a
done event. The commit itself is the reversible review surface.

## Codex usage and context policy

Keep the authorized goal intact while working in bounded slices. Check actual
usage at run/phase boundaries through the available host tool or the internal
`bin/orkest.py budget --repo <absolute-root> --harness codex` helper. The helper
uses only native initialize/initialized/account/rateLimits/read RPCs, without a
model call, login, reset, credit action, thread creation or settings change.
An installed `orkest-budget.json` sets the account thresholds. The release default
warns at 80% used and stops at 98% used. Existing files keep their configured
thresholds. A missing `reserve_action` means `stop`. With `warn`, the percentage
reserve is advisory. Provider limits and actual context safeguards apply in both modes.

Report the source and observation time, each primary/secondary window's duration,
reset, used percentage and remaining percentage (`100 - used`), and the window
that triggered the warning. Slot names do not imply five-hour or weekly periods.
These are the API's reports, not independent verification of the current UI's
account/allowance. A conflicting UI/reset observation is disputed; do not invert
the API figure or insist the user is out of allowance. Missing, stale, null or
unavailable values are UNKNOWN, never zero. Short sanitized caching avoids
repeated service calls. Other harnesses do not query the Codex account.

The runner checks before acquiring a start lock and at safe next/phase boundaries;
it does not interrupt TDD or an atomic source checkpoint. A configured explicit reserve
stop records its reason, preserves phases/verification/index and releases only
the caller's lock. Resume normally when quota/policy permits. Explicit user
policy changes remain authoritative; never bypass a stop on your own. Dry and
doctor paths do not query/cache usage. A new chat never resets account allowance.

The run ledger persists every source checkpoint; keep a concise human-readable
continuation checkpoint after two boxes or about 20 minutes. Name actual HEAD,
phase/next action, owned edits, test receipts, pending inputs and unresolved gates.
Reuse it instead of re-reading large unchanged histories. Default routine tool
output to about 1,500 tokens, save long logs and report totals/failures/paths. Run
required verification once; repeat after relevant changes/failures/new concerns.

Message budget: emit progress only at a box checkpoint, a phase boundary, a first
failure, a needed decision, or after at least 20 minutes. "Still waiting" and "no new
failure" are not events. Collapse identical status lines and never repeat an unchanged
log tail. Do not re-read a log whose command already ended with an exit code and counts;
open it only on failure and read the failing section. Between launching a blocking wait
and its return, send no messages and make no other tool calls.

When native context stats are available, prepare compaction near 70% used
and finish the safe checkpoint before another large slice near 85%. The account
RPC does not supply context usage: until the host provides that metric, context
thresholds are instruction guidance, not a claimed hard numeric guard. Report
UNKNOWN rather than estimating. Use actual native compaction when available for
the same objective. A fresh task still requires explicit user authorization;
carry the tracker's next step rather than the transcript. Do not create tasks or change
model/effort automatically to work around limits.

## Doctor and ancillary duties

Doctor checks layout, identities, broken links, tracker drift/evidence, policy
wiring/disables, promotion candidates and agent branches. It is read-only unless
explicit fix is requested; even its preflight must not trigger migration. Native
doctor/session tools are conditional and their output is diagnostic, never
implementation evidence. Prefer verified local session/digest sources when a
service is unavailable. Branch deletion requires the proven zero-ahead/unowned
class and `git branch -d`; patch-equivalence is only a report for a person.

Run `bin/orkest.py doctor --repo <absolute-project-root> --harness <actual-harness>`.
The JSON report separates findings, registered skill roots, policy status,
consumer readiness, promotion candidates and branch proof classes. It does not
write caches, locks, the index or global configuration. A checked box requires an
exact box reference in a local Git subject; this diagnostic is not a substitute
for the run engine's verified receipts. Fenced identity examples are document
content, not real identity claims. Missing components are reported explicitly.
Never repair a drifted skill by overwriting a possible local customization.
On a large repository the report can exceed the tool output limit: add `--summary`
(counts by code and severity, top files per code, every other section) or write
the full report to a file outside the project; never judge a truncated report.
A link `fix` has `path` confidence: its one committed candidate keeps more than
the file name (two or more trailing segments, a move into legacy/done/archive/
parked/planned, or an ancestor/descendant folder under the same top-level
directory). A name-only match is a `proposal` (`basename`, or `ambiguous` with
its candidates) and is never applied unless the person accepts it with
`--accept-link FILE=DESTINATION`; `--skip-link FILE` vetoes a file's link fixes.
Harness metadata roots (`.orkest`, `.claude`, `.codex`, `.agents`, `.grok`,
`.ghostdev`, `.runs`) are never candidates. Checked-without-evidence and an
invalid tracker are errors only in live trackers; finished ones report info.
Evidence may carry a short qualifier: `evidence (scope): ...`. `inspect` also lists `writer_locks` (the run lock under the Git dir and
legacy tracker locks, the caller's own included) for tools that preview an update without taking a
lock. A foreign writer lock names its session and its idle time; a lock
held by a running session is waited for, never cleared, and one idle past the stale window is recovered by the next write.
The heartbeat moves with the owner's helper calls, so a long idle time can still be a live session working between calls.
Update also writes nothing while a merge, rebase, cherry-pick, revert or bisect is
unfinished in the checkout (status `git-operation`); finish or abort it, then rerun.
An Update with nothing to write (this release installed and its files current) checks no lock. One with work to
do waits while another session holds a run lock (status `lock-held`, a `lock-refused` event with reason
`update-gate`); `start` then defers the Update to a later start and goes on with its own tracker.

The current session service GET and digest generator both write state; do not
invoke them during read-only doctor. An existing project-local JSON export may
be supplied with `--session-report`: schema 1, absolute `repo`, source
`methrep-cache` or `digest-cache`, `scannedAt`, and `sessions` rows containing
`id`, `state`, `stateEvidence`. Report its historical timestamp and quote state
evidence as diagnostic claims. Never reinterpret it as implementation proof.
Without such an export, report unavailable and continue portable checks.
Supplied exports are explicitly unverified historical snapshots. Their claimed
source and timezone-qualified timestamp do not attest provenance or freshness.

In the active Claude harness only, invoke native `/doctor` if that actual
capability is available and quote its observed output. The helper never starts
a different runtime. If an existing project-local observation is available,
`--native-doctor-report` accepts JSON with `harness: claude-code`, absolute
`repo`, `observedAt` and verbatim `output`; it remains an unverified diagnostic
observation. Codex/Grok finish the portable report with native doctor unavailable.
Do not create diagnostic input files merely to run a read-only check.

`doctor --fix` first collects the complete read-only report. Dry, no-commit and
unattended invocations remain read-only previews; their `repair_preview` lists
the exact files and each change (link old/new with confidence, heading, hooks,
branch delete) a real `--fix` would commit now, plus the bookkeeping files, the
skipped files and how many proposals stay unapplied. Show that preview to the
person before an interactive `--fix`. Interactive repair requires the
live integration branch, the actual session identity, no foreign/active writer
and no armed scheduler targets. A required migration runs first with verified
readers and registered consumer readiness, as its own refactor commit; otherwise
repair defers. It never stamps a marker to conceal an incomplete transaction.

The safe set is deliberately narrow: clean files with one local link destination,
an existing unique frontmatter identity plus an otherwise matching H1 missing
only that ID, the adapter's owned hook changes, and harness sections that older
bookkeeping repeated in CONTEXT, TODO or README (each merged into its first
occurrence, a tracker keeping its latest line); those files are repaired only
when they exist, never created. Keep explicit disables,
empty event arrays and local handlers. Preserve dirty/untracked files, malformed
groups, conflicting identities and ambiguous destinations. Revalidate old,
zero-ahead class A branches and worktree ownership immediately before `git branch
-d`; class C, unmerged, young and in-use branches stay. Commit the remaining
repair set and report with exact paths in one fix commit.
Restore only this transaction's unchanged writes/branch refs on commit failure;
preserve unrelated index entries and concurrent user edits. A second clean check
does not produce another repair commit.

The final single skill also owns internal handoff, project-page and procedure duties.
Handoffs quote the actual request, phase, receipts, pending inputs and next safe
action. The project page's generated block and roadmaps reconcile real tracker/reference state and never create shipped
claims from heuristics. Record procedures only from verified work, preserving
preconditions, exact scoped commands, expected results and permissions. Execute
a recorded procedure only after its run gate; delegation cannot grant broader
permissions. Keep procedure storage portable and preserve local custom content.

## Lanes, worktrees and `doctor git`

Policy: one lane is one branch in one worktree. Lanes merge only into the
integration branch, never into each other. Merged means removed: the lane's own
worktree and its branch, through `doctor git --fix` (below), never by hand. A
submodule pin comes only from the submodule's trunk, and the shared main checkout
stays on the integration branch. Remote branches are only reported; deleting one
on the remote needs an explicit yes from the person.

A session that creates a worktree by hand records its owner so a later check can
tell finished from abandoned:
`python bin/orkest_forks.py stamp <worktree> --session <session-id> --harness <harness> [--branch <name>] [--tracker <id>]`.
The stamp lives in git's own admin directory for that worktree, so removing the
worktree removes it.

`/ork doctor git` (`bin/orkest.py doctor git --repo <root>`) is the git-only
scope: no docs scan, read-only without `--fix`, one batched pass per repository (the repo, every
submodule's real repository and `.orkest/forks.json` `siblings`, or `--sibling`).
It measures lanes against the trunk (`--trunk`, `.orkest/forks.json` `trunk`,
`.orkest/branches.json` integration, then origin's default). Classes:

| Class | Meaning | Action |
|---|---|---|
| REAP | merged into trunk (by ancestry, or every commit as a cherry-picked copy), owner gone or no worktree, past the grace period (default 24 h, `--grace-hours`) | listed as `WOULD REMOVE`; `doctor git --fix` removes it |
| PARK | unmerged and the owner is gone or idle over 7 days | suggest tag `parked/<branch>`, then delete; per-branch confirm |
| ASK | unmerged, owner idle 1-7 days | ask the person |
| KEEP | owner live, worktree dirty or locked, inside the grace period, checked out in the main checkout, or merged with commits on no remote | none |

A zero-ahead branch is not dead: a lane created a minute ago from the trunk is
zero-ahead, so liveness plus the grace period are always required. Liveness
comes from, in trust order: the agent's `list_sessions` export (below), owner
stamps, session scratchpad paths (a missing scratchpad folder means the session
is gone; its transcript time is the last activity), the worktree's own index
time (any harness or tool working there refreshes it; a merged lane used within
7 days is kept), then reflog and tip times. A session row counts for a branch
only when its cwd is inside this repository.
The report also lists stale worktree records, submodule pins that are not on the
submodule's trunk, lane-into-lane merges and lanes whose upstream is the trunk.

Merged is not the same as safe to remove: work can be merged into a trunk that
was never pushed. The report counts, per branch, the commits that are on no
remote (`local_only`; a repository without any remote reports none). A merged
lane that has such commits is KEEP, never REAP; a protected branch that has
them is listed as `LOCAL`. It also gives the number of stashes per repository
(`STASH`) and a submodule pin that is on the trunk but behind its tip
(`PIN_BEHIND`, with the distance), counted apart from pins off the trunk. Push,
pin or deliberately drop that work before removing a lane or a worktree.

The scan skips `git status` on worktrees because it costs about 0.6 s each on a
large tree; REAP/PARK rows then say "not yet checked clean". Add `--verify` to
prove each worktree clean (parallel; slow on large trees).

`doctor git --fix` removes the REAP lanes, one at a time, and re-proves every
claim right before acting. For each lane it:

1. Scans again with `--verify` facts; the lane must still be REAP. The main
   checkout (the first `git worktree list` entry) and the worktree the run
   starts from are never lanes, whichever worktree runs it.
2. Checks the worktree is still registered, unlocked and clean, and that no
   other worktree, the main checkout or a nested `.git` lies inside it.
3. Checks every submodule checkout is clean, has its HEAD on a remote-tracking
   ref, has no ref of any kind (branch, tag, other) reaching a commit on no
   remote and has no stash. Checkouts git cannot list refuse the lane.
4. Proves the merge again: `merge-base --is-ancestor`, or `git cherry` for a
   copies lane.
5. Finds every link (symlink or junction) inside the worktree without
   following one. A folder it cannot list, a reparse point that is not a
   readable link, or a link git tracks refuses the lane.
6. Appends a record to `<git common dir>/orkest/removed.ndjson`. If it cannot
   be written, nothing is removed.
7. Removes the links as links and checks each target is unchanged.
8. Proves the worktree clean once more, then runs `git worktree remove`, with
   `--force` only for a worktree whose
   submodule checkouts passed step 3.
9. Deletes the branch with `git update-ref -d refs/heads/<branch> <tip>`, so a
   branch that moved since step 4 is kept.

Any failed check before step 7 leaves that lane untouched and prints a
`REFUSED` line with the reason; a git timeout is a refusal too. The run goes
on to the next lane. A failure in step 7 or 8 after a link went prints
`PARTIAL` with the links already removed; the worktree and branch stay.
Cloud-synced folders refuse. `doctor git --restore <branch>`
recreates a removed branch from the log at its tip; `git worktree add` brings
the worktree back. A promoted run marks its stamped worktree `finished`, and
startup in the main checkout says how many finished worktrees are waiting.
Never remove a worktree by hand: a recursive delete follows junctions and has
emptied a main checkout's `node_modules`.

Inside Claude Code, the agent calls the app's `list_sessions` tool with archived
sessions included and writes `{schema: 1, source: "ccd-list-sessions", scannedAt,
sessions: [{sessionId, cwd, branch, isArchived, isRunning, lastActivityAt}]}` to a
JSON file, then passes it with `--session-report <file>`. That is the strongest
liveness source: a running session keeps its lane; an archived one releases it.

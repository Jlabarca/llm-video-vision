# Internal Orkest workflow

These are procedures inside `/orkest`, not additional skills or slash commands.
Use the project's canonical state/decisions and hard rules. Do not count external
board/session status as evidence or import external product code/assets.

## Read and resolve

Read project instructions, CONTEXT, documentation protocol and the matched live
tracker. Sweep CAPABILITIES, reference/ and done/impl history before a negative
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

The shared docs (`docs/CONTEXT.md`, `docs/TODO.md`, `docs/README.md`,
`docs/CAPABILITIES.md`, the logbook) are written by every tracker, so another
session's open edit to one is routine: bootstrap, phase bookkeeping, the final
audit and promotion commit it as it is, in a commit of its own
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
only the named files plus the four-section logbook entry (the legacy
docs/LOGBOOK.md while layout migration is pending). A failed verification
commits nothing. Tracker, CONTEXT, logbook and docs/orkest paths are refused,
as are more than two source files or test edits without behavioral
verification. Never split one real feature into several simple commits to
avoid a tracker; when in doubt, bootstrap.

## Adopting work that shipped before the helper

A ticked box with no helper-written `evidence:` suffix cannot be promoted, and
work already live cannot be re-earned red then green. For that work only, a
person runs `adopt <tracker> --box ID|--phase N|--all --evidence <ancestor sha
or tracked receipt/audit path> --accepted-by <handle> [--reason ...]`. It
appends `— adopted DATE by HANDLE: shipped before the helper; evidence REF` to
each ticked, unevidenced box, adds one logbook entry listing them and commits
the tracker and logbook. A box that shipped but was never ticked needs a fresh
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
files, acceptance tests, dependencies, Model/Effort and behavioral verify tiers.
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
Persist the counter with the tracker under the writer lock. Update CONTEXT first,
then TODO/index, append the grounded bootstrap logbook and commit the exact files.
No-commit remains a preview. Then **continue immediately into implementation**;
there is no bootstrap-only default in `/orkest`.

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
When a later phase edits an earlier phase's file, re-pin the earlier phase with
`checkpoint --phase <earlier> --box <one of its checked boxes>` (no
`--existing-commit`), then verify it again on the current source. `verify` runs
the argument vector without a shell; on Windows a `python` that resolves to a
`.bat`/`.cmd` shim runs as the helper's own interpreter, so `&` in an argument
survives. A red must print a failing assertion: one of `AssertionError`, `FAIL:`,
`assert `, `Assert.` or `expect(`; a probe that is not a test prints one itself.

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
   Model/Effort and verify tier. Preserve unknown/human dependencies unchanged.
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
   includes the tracker and exact owned files through workflow-git.py. Include
   the box id in the subject, actual verification/exit code in the body and the
   native session trailer. Preserve unrelated pre-staging. No blanket add, no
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
committed-source test receipts. Review its findings with the available audit
capability. `logbook --phase N --input-file <JSON-draft>` accepts grounded string
lists named `accomplished`, `decisions`, `blockers`, and `next`. `commit-phase
--phase N` writes CONTEXT first, tracker/TODO, the append-only entry and the QA
report in one scoped documentation commit. Then use `next` and continue.

Execute the declared verification of every touched project, tests included.
Require actual behavioral execution where declared; all-skipped is not green, and a
partly skipped run is green only inside its declared skip budget.
Verify receipts against committed source fingerprints and their phase source
head. A plan, assertion string, clean status or compile-only check cannot prove
test execution. Preserve skipped counts and all command results.

Run QA against the complete phase-base diff, including committed, working and
untracked owned paths. Check box evidence/commits, tests changed and run, build of
test projects, current Updated date, valid index links and logbook coverage.
Collect advisory findings and continue; a build/behavioral failure is a gate.
Do not call an uncommitted preview Shipped.

Append a four-section logbook entry: Accomplished / Decisions / Blockers / Next.
Derive decisions from verified choices, never invent operator rationale. The
person's run already authorizes its bookkeeping; no second apply prompt. Never
rewrite prior entries. Update CONTEXT first, then tracker status/TODO/index with
the QA verdict, and commit phase bookkeeping. Continue the next runnable phase.

## Final audit and promotion

After committing the reference and remaining owned bookkeeping, execute final
verification for every phase/project against current HEAD. `audit --phase N
--input-file <grounded-final-review>` validates gates and records that review;
`promote --phase N` rechecks them, moves/rebases the tracker and links, commits
the exact promotion files and runs `workflow-git.py check-complete`. The helper
passes its executed test receipts directly to the checker; an absent external
rail does not waive the skill's own verification gate.

Verify a box with the narrowest target that holds its tests (one test class,
`tools.test_x.SomeTests`) and leave whole modules to the phase gate. For final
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
Use an independent auditor when available; otherwise perform the same audit
inline and state that capability. Failed gates produce a punch list, never a
proceed-anyway question. Advisory QA does not waive tests or required human gates.

Only the person's default run authorizes APPLY. No-commit/no-promote/stop limits,
pending migration and every unattended run withhold promotion. Mechanically move
the tracker to done/, rebase incoming/outgoing links, update CONTEXT/TODO/index,
append LOGBOOK and CAPABILITIES, then make exactly one promotion commit. Verify
the archived tracker, reference, indices and all owned changes are committed at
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

When native context stats are available, prepare handoff/compaction near 70% used
and finish the safe checkpoint before another large slice near 85%. The account
RPC does not supply context usage: until the host provides that metric, context
thresholds are instruction guidance, not a claimed hard numeric guard. Report
UNKNOWN rather than estimating. Use actual native compaction when available for
the same objective. A fresh task still requires explicit user authorization;
carry a compact handoff rather than the transcript. Do not create tasks or change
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
bookkeeping repeated in CONTEXT/TODO/README (each merged into its first
occurrence, a tracker keeping its latest line). Keep explicit disables,
empty event arrays and local handlers. Preserve dirty/untracked files, malformed
groups, conflicting identities and ambiguous destinations. Revalidate old,
zero-ahead class A branches and worktree ownership immediately before `git branch
-d`; class C, unmerged, young and in-use branches stay. Commit the remaining
repair set, context/logbook and report with exact paths in one fix commit.
Restore only this transaction's unchanged writes/branch refs on commit failure;
preserve unrelated index entries and concurrent user edits. A second clean check
does not produce another repair commit.

The final single skill also owns internal handoff, roadmap and procedure duties.
Handoffs quote the actual request, phase, receipts, pending inputs and next safe
action. Roadmaps reconcile real tracker/reference state and never create shipped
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

`/orkest doctor git` (`bin/orkest.py doctor git --repo <root>`) is the git-only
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

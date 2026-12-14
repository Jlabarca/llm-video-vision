# Orkest documentation and execution protocol

Project instructions and settled operator decisions take precedence. This is the
canonical ten-rule protocol for the single `/ork` skill. The mapping below
keeps historical rule references meaningful during the transition.

## Rule 1 — State, decisions and history

`docs/PROJECT.md` is the one project page. It has four sections: "At a glance",
which `orkest.py roadmap` generates between its markers and nobody edits by hand;
"What this is"; "Direction"; and "Decisions in force", one row per decision with
date and rationale. When a decision is superseded, move its row verbatim to the
append-only `docs/archive/decisions.md` and keep one line pointing to the row that
replaced it. Do not write status by hand: the generated block, the trackers and
Git hold it. A tracker's notes and its closing note are its history, and Git is
the record of every change; no separate session log, sprint list or backlog is
required. A project that still has `docs/CONTEXT.md` and `docs/ROADMAP.md` keeps
them until a person runs `orkest.py fold --apply`, which builds PROJECT.md from
them. Existing TODO, BACKLOG, LOGBOOK and handoff files are left alone and never
deleted; the harness no longer writes them.

## Rule 2 — Document ownership and placement

Product docs remain in `docs/`: design for intended architecture, research for
possible work, reference for the verified current system, archive for settled
history. Harness trackers, reports and procedures belong in `docs/orkest/`.
Keep root living documents ALL CAPS; use lowercase descriptive names in topic
subfolders. Add a topic cluster when it earns its existence, not a one-file
catch-all. Remove stale links and temporary scaffolds after their purpose ends.
Compaction snapshots stay in Git's own directory, never committed. `AGENTS.md`
is the one source of agent rules; `CLAUDE.md` is `@AGENTS.md` plus lines only
Claude Code reads. Update one canonical document per fact and link to it
elsewhere. Diagrams use dark Mermaid configuration. Link real source paths,
explain constraints and failure cases, and date stale claims.

## Rule 3 — Ground design and maintain a living tracker

Before a negative or sole-existence claim, sweep CAPABILITIES, reference files,
done/legacy promoted trackers and PROJECT.md (CONTEXT before a fold); cite the dated sweep.
Read actual code before planning. A live tracker is `docs/orkest/<topic>.imp.md`,
where `<topic>` is DESCRIPTION_NAME in lowercase, with a unique frontmatter ID
and H1 `ID: DESCRIPTION_NAME`; filename and H1 agree casefolded. The ID is
`KEY-N` when `docs/orkest/.key` declares the project key (2-6 capitals/digits,
other than ORK, with unpadded N), else `ORK-N`. Existing six-digit ORK IDs remain readable. Both draw from one counter, so
`ORK-000082` and `KEY-82` name the same tracker; existing IDs are never rewritten.
Older `DESCRIPTION_NAME-ORK.md` and legacy `-IMPL.md` trackers stay
readable and keep their IDs; no casefolded description may repeat across the
three names or lifecycle folders. Allocate monotonically; never reset the counter
or infer an ID from an issue/board. Done trackers go to `done/`; planned and
parked trackers remain distinct and never auto-resume. Prefer at most five live
trackers; park the overflow deliberately. Keep the continuation prompt, Open
Questions, architecture, current state, bugs, tests, phase/tier/effort table,
evidenced checklist, exact key files and design rationale current. At most three
grounded questions; resolve ordinary defaults, leave genuine human/deferred
dependencies explicit. Human boxes require actual operator evidence.
Genuinely simple work (at most two source files or documentation only, no new
design or contract, one commit) may skip the tracker through the simple helper;
it still requires executed verification and an exact-path commit whose message
carries the notes. Project rules may exclude the route.

## Rule 4 — Plan and test behavior

For two or more source-content files, obtain a concrete architect plan using an
available Plan/review agent, or perform it inline if delegation is unavailable.
Paste and commit the plan before source edits. Name exact paths, affected
projects, dependencies and verification. Record a waiver for docs-only or one
source file. Follow Red / Green / Refactor for behavior changes: execute a
meaningful failing assertion, implement the smallest behavior, then refactor
with green tests. Import/syntax failures do not prove a behavioral red. Preserve
optional require-red proof inline when the project requires it. Never evaluate
commands from tracker prose. Translate tool names to actual harness capabilities.

## Rule 5 — Commit and evidence checkpoints

Commit the plan, each source-changing box, phase bookkeeping and promotion as
separate checkpoints. Use only `feat`, `polish`, `fix`, `refactor`, `docs`, `test`;
put the exact box/phase ID in the subject and truthful native session fingerprint
in trailers, preceded by `Orkest-Ticket: <tracker id or repo path>` on every
tracker commit (never empty; omitted when no tracker owns the commit). Use workflow-git preflight and exact paths; preserve unrelated
staged/unstaged/untracked work. Own every included hunk; no blanket staging,
amend, reset, branch switch or implicit stash. A no-diff box may fold into the
next checkpoint with its evidence; one-file phases or atomic interface changes
may combine boxes only with an explicit explanation naming every box.

Tick only with actual evidence on the box line in its checkpoint commit. A human
box uses `done DATE by the operator`. Verify every touched project, test projects
included; expensive projects may be declared batched and proven once per phase,
never waived. Test edits require executed unit/integration tests, never compile-only
proof. Preserve failure/skip/expected-result counts; all-excluded is unverified.
Receipts must match the committed source. Audit the complete phase-base diff,
including owned working/untracked content. Report Shipped only with commits,
green declared verification/build and evidenced boxes; otherwise Executed,
unverified. Documentation-only evidence is its diff; explicitly say when no
build exists. External status, vendor doctor and clean Git are not test evidence.

Work that shipped and went live before the helper existed may be adopted instead of earned:
the person runs `adopt` (interactive lane only) with a git sha or tracked receipt as evidence;
a box that was never ticked also needs a fresh green verify receipt for that box (`--green`).
The box then carries a distinct `adopted DATE by HANDLE` suffix, promotion reports adopted
versus earned boxes, and adopt never applies to new work.

## Rule 6 — One writer per tracker and the live integration branch

One session owns a tracker's run and its structural sections; runs on different
trackers share one checkout in parallel. Acquire the tracker's run lock
(`<git-dir>/orkest/locks/`) with actual session/target/branch; check cross-tracker
exclusions and scheduler arming before edits. Another writer or an advanced HEAD never
authorizes lock theft. The run lock carries the owner's host and a heartbeat that
every helper call by the owner refreshes, and `verify` and `gate wait` keep
refreshing it while they block. The owner's own work between helper calls (edits,
builds, a wait on the person) does not, so a long idle time can still be a live
session. A lock on this host idle past ORKEST_LOCK_STALE_HOURS (default 8) is
abandoned and the next write recovers it, recording whose it was in
.git/orkest/recovered-locks.log. A lock that saw no call since `start` is abandoned
after 30 minutes instead, but only when its holder's transcript is found and idle that
long. A tracker lock idle 10 minutes (ORKEST_PARKED_LOCK_MINUTES) whose holder's
transcript is idle as long is parked: a session that wants the same tracker takes
it over, with a record, and the holder's next step retakes it if free or stops. A younger lock, or one from another host, is waited for; `orkest.py
recover-lock` lists them and `--confirm-inactive` removes every listed foreign lock,
live or not, so the operator runs it only knowing each owner is gone. A tracker lock
guards only its own tracker. A failed step keeps the lock; a failed `start` or
`simple` gives back only a lock that call created. A `release` sticks: no later step
takes the lock back, only `start` does. A session whose lock was cleared under it
(recover-lock, an Update) takes it back at its next step when nothing else holds the
repository; if another session holds it, the step stops and names it. Release the
lock when abandoning a run or waiting on the person.
Append-only bug/history notes may coexist without rewriting structural state.
Parallel runs share the index and the shared docs, so each harness read-modify-write
of those docs and each `git add` plus `git commit` holds the short commit lock, and
each run stages only its declared paths. `start` lists the other live runs and warns
when their planned paths overlap; a checkpoint never commits a path that an
earlier-started live run owns while it has open edits (the later run waits), and a
run that overlapped three times in 30 minutes stops at `start` to wait or ask. Update,
migration and doctor fixes still wait for every run lock. A refused `start` queues;
the holder's `release` names the next waiter. Release only the caller's lock on exit.

Use develop/development only when it exists and is not behind the default
branch; otherwise use the default. A project may declare its own layout in
`.orkest/branches.json` (`{"schema":1,"integration":"develop","also":["codex/*"]}`):
`integration` overrides the inference, and `also` lists globs of further long-lived
working branches. Attended runs and Update accept the integration branch or a
declared one and refuse any other; unattended runs still keep their own branch.
A runner (Orkest's launcher, a Paperclip task) may instead name the run's branch in
`ORKEST_RUN_BRANCH`: when it equals the current branch the helper accepts it for that
session, with no `.orkest/branches.json` edit or commit, and an unattended run takes
it as its own branch when `--own-branch` is absent. It never makes the integration
branch an unattended run's own.
A malformed layout fails closed and `doctor` reports it. Report stale branches. A skill never performs
the release merge back to default. Branch cleanup requires old, zero-ahead,
no-worktree graph proof and `git branch -d`; patch-equivalent class C is a report
for a person, never deletion proof. Keep unmerged/young/in-use branches.

## Rule 7 — Continue the authorized run

A person invoking default `/ork` authorizes grounded bootstrap, all runnable
phases, QA, phase notes, final audit and committed promotion. Continue after green
tests and phase boundaries. Only explicit limits or the real stop set halt:
a build/test failure surviving one fix, unsatisfied policy/review escalation,
another writer, mandatory missing input, unresolved deferred dependency, an
explicit run budget or infeasibility. Record the exact stop clause and pending
evidence. Leave human/unknown dependencies unchecked and continue independently
established work. Advisory QA findings are collected, not a halt by themselves.
Never expand a no-commit/no-promote/dry/stop-at invocation into a default run.

## Rule 8 — Promotion applies a person's decision

Separate DECIDE from APPLY. The person's default run, or explicit promotion
decision, supplies DECIDE. Mechanical APPLY verifies all preconditions, truthful
reference, complete committed evidence, no open bugs/do-not-promote marker,
fresh phase/project verification and owned-clean final diff, then moves the
tracker, rebases links, writes the tracker's closing note and updates CAPABILITIES
when the project has one.
Make exactly one promotion commit; run check-complete. Do not ask a second
confirmation. A failed precondition is a repair punch list, never "proceed
anyway?". Never promote from inference, a no-commit run or the unattended lane.
Dry preview prints the proposed change without writes. Source verification is
machine-checked; reference truth still requires review. No push or release merge
is implied. Keep the commit as the reversible review surface.

## Rule 9 — Upgrade and diagnose without losing local work

Doctor is read-only by default, including caches/index/locks and startup upgrade.
Only explicit fix applies the proven safe set. Startup uses the locally installed
qualifying ready release, registry roots and prior owned byte inventory; it does
not fetch, sweep sibling/global repos, run features or promote. Install/verify
the new skill before retiring old owned copies. Preserve customized/unrelated
files and hook disables/handlers; back up outside discovery roots. Journal stages
separately from `.layout`, resume only matching pre/postimages and report real
conflicts precisely. Clean-tree, compatible deployed consumers/callers and native
discovery gates precede layout migration/live retirement. Migration is a dry-run
plan, git moves/link rewrites, marker last, one separate refactor commit,
idempotent. Keep verified dual-read while deferred. Never stamp a marker to hide
unfinished work or remove the old startup bridge before its replacement works.
A customized superseded skill does not stop Update: it is retired, its bytes kept in the transaction's
image store (and in Git history when committed). When the tree has local changes, `start` migrates the
layout in a clean temporary worktree and fast-forwards this checkout, so local edits stay put; if Git
refuses because an edit overlaps a migrated file, nothing changes and migration stays deferred.

## Rule 10 — Unattended execution cannot grant itself authority

Origin determines the lane; a person leaving a session open does not make it AFK.
A scheduler/AFK run requires its explicit existing target and own branch/worktree.
Two exceptions (Rule 24). First (v0.1-475): a run started from a ticket
(`ORKEST_TICKET`) may bootstrap its tracker from that ticket's description, which
the runner writes outside the checkout (`/orkest/ticket.md` or the file
`ORKEST_TICKET_FILE` names). The description says what to build and has a "Done
when" list; bootstrap makes one box per item and records the description's hash
in `## Acceptance (ticket)`, and later steps refuse if it changed. Second
(v0.1-472): with no tracker, it may bootstrap one from a goal file a person committed, named at `start --goal FILE` and `bootstrap --goal
FILE`. The file must be a regular file tracked at HEAD, unchanged in the index and
worktree, outside the harness's own documents, last committed before the run started
on the integration branch (or under a runner's `ORKEST_RUN_BASE`) and not by the run
(its Session-Id or Orkest-Run trailer), with a heading containing "Done when"
followed by a numbered or bulleted list. Bootstrap copies that list verbatim into the tracker's `## Acceptance (goal)`
section with the file's blob; from then on verify, checkpoint and promote refuse if
the file changed. Without such a ticket or goal the refusal stands, and adopt stays
interactive-only.
It cannot start with any unchecked human box or repo-scope agent-blocked marker;
cannot tick human boxes, edit peer trackers, write outside its worktree, change
branches, merge, rebase, push, run any submodule operation, migrate, promote or
move docs into done/reference. It may edit source, stage/commit its target on its
own branch, tick ordinary boxes with evidence and emit checkpoints. Record
denials and touched paths. No exception permits merge, push or submodule work.

An adopter's optional promoter preview is a separate carve-out: only a person
explicitly invoking Promote on a target whose readiness check says ready can
start it. It writes only allowed promotion/reference/index paths in its sandbox,
uncommitted, for that same person's approval. No scheduler/director/other role
dispatches it; path guards enforce scope. A preview is never promotion or a new
permission grant. Existing external callers must be compatible before retirement.

## Historical rule mapping

| Old rule | New rule | Protection retained |
|---|---|---|
| 1 | 1 | PROJECT.md first (D-90; was CONTEXT) |
| 2 | 1 | Superseded decisions archived verbatim; tracker notes and Git as history (D-90) |
| 3 | 2 | Research/reference/archive lifecycle |
| 4 | 1–2 | Reference describes current system, not milestones |
| 5 | 2 | Technical quality, real links, dark diagrams |
| 6 | 2 | One update point per fact |
| 7 | 2 | Temporary docs expire |
| 8 | 1 | Decisions in force in PROJECT.md |
| 9 | 2 | One canonical document per fact |
| 10 | 2–3 | Root naming, bounded live trackers |
| 11 | 2 | Earned topic clusters |
| 12 | 3, 8 | Living tracker and mechanical promotion |
| 13 | 3 | Grounded clarification and explicit dependencies |
| 14 | 4 | Architect plan before multi-file edits |
| 15 | 5 | Closed commit taxonomy |
| 16 | 6 | Cross-tracker worktree/index coordination |
| 17 | 3 | Prior-art sweep before negative claims |
| 18 | 7 | Chain through promotion; recorded real stop |
| 19 | 8, 10 | Person decides; APPLY without second confirmation |
| 20 | 5 | Per-checkpoint exact commits |
| 21 | 6 | Integration liveness and branch proof classes |
| 22 | 5 | Evidence, build, actual test execution, shipped claims |
| 23 | 6 | Single writer, symmetric scheduler/interactive exclusion |
| 24 | 10 | Unattended limits and explicit person-started preview |

---
name: ork
description: Build one tracked piece of work end to end - match or create its tracker, plan, test first, commit, audit, promote. `/ork status` and `/ork doctor` only read. Do not use it for questions, one-line fixes, edits to PROJECT.md, AGENTS.md or notes, spikes, operations (deploys, restarts, data work) or reviews.
---

# Orkest

The one suite skill is `/ork [description]`. `/ork status` and `/ork doctor` are its read-only
subcommands: where the work stands, and harness hygiene. Never
create another doctor skill, skill aliases or deprecated skill stubs. Read [WORKFLOW.md](WORKFLOW.md) and the project's own
instructions before acting. The project rules and the person's settled decisions
take precedence over defaults here.
Read [PROTOCOL.md](PROTOCOL.md) for the ten rules and historical mapping,
[OPERATIONS.md](OPERATIONS.md) for internal handoff/roadmap/procedure work, and
[SAFETY.md](SAFETY.md) for the hook protection handover.

## When not to use it

Do these directly, with no tracker, run or lock:

- a question, or an explanation of the code;
- a one-line fix;
- an edit to `docs/PROJECT.md`, `AGENTS.md` or notes;
- a spike, whose code is thrown away;
- an operation: a deploy, a restart, data work;
- a review of someone else's change.

If one of these grows into work with its own "Done when", start `/ork` then. A person who types `/ork` for one of
them has decided: run it.

## Entry and intent

Parse the actual invocation: a description, an exact tracker or ticket id (with `solo` or `team` after it, see
"Staffing"), `status`, `close`, `doctor`, `--dry`,
`--no-commit`, `--no-promote`, or `--stop-at <step>`. Reject unknown flags before
writes. Doctor routes directly to its internal procedure; it never bootstraps a
feature named doctor and never runs a write-on-start upgrade as part of its check.
`doctor git` is its git-only scope (finished and abandoned lanes, worktrees; see
WORKFLOW.md, "Lanes, worktrees and `doctor git`"). It reports; `doctor git --fix`
removes only lanes proven finished at that moment, logging each one first.

`status`, also asked as `tldr` or in plain words ("what is going on", "where are
we", "what should happen next"), is a read-only report: follow
[OPERATIONS.md](OPERATIONS.md), "Status". A request whose point is to learn the
state goes there even when it names a feature. Status never bootstraps, starts a
run, takes a lock, edits, commits, messages or archives anything, and its wording
is never a feature description. When the same message also asks for changes,
report first, then do only what was asked, under each action's own rules.

`close` (also "wrap up the sessions", "clean up the children") reports this
session's family with a verdict for each session and archives only what the
person approves: follow [OPERATIONS.md](OPERATIONS.md), "Close". It needs two
approvals, one before messaging children to finish and one for the exact archive
list. It never runs unattended and never deletes a session.

An ordinary person-invoked `/ork` means **bootstrap if needed, then run through
all phases, verification, QA, phase notes, final audit and committed promotion**.
It is the person's Rule 19 decision. No second promotion confirmation is needed.
An empty invocation resumes the recorded active live tracker; an unknown id or
ambiguous description needs a mandatory question. Done/planned/parked documents
are never silently resumed. A new description needs grounded phases, not a
generic placeholder task or a new tracker that duplicates an existing one.

Genuinely simple work takes the simple route instead of a tracker: at most two
source files or a documentation-only change, no new design, contract, schema,
infrastructure or security surface, one commit, and verification that runs in
minutes. Everything else, and anything the project's own rules exclude from the
route, gets a tracker. The `simple` helper still executes the verification,
commits exactly the named files, with the grounded notes in the commit message and the native
session trailer, and never edits trackers or project state documents. It is
interactive only; the AFK lane always needs its explicit tracker target.

The project keeps few documents (D-90): `AGENTS.md` for agent rules (`CLAUDE.md` is
`@AGENTS.md` plus Claude-only lines), `docs/PROJECT.md` for what the project is,
its direction and the decisions in force, with an "At a glance" block that
`orkest.py roadmap` generates, the trackers, and Git. The harness does not
write TODO, BACKLOG, LOGBOOK, handoffs, DOCS-PROTOCOL or docs/README.md; existing
ones stay as they are. A project with CONTEXT.md and ROADMAP.md moves to
PROJECT.md only when a person runs `orkest.py fold`, reads the summary, and then
runs `fold --apply`. A run started from a ticket (`ORKEST_TICKET`) builds its
tracker from the ticket's description and "Done when" list; see WORKFLOW.md.

Find the current repository root with Git and its installed `bin/orkest.py`.
Always pass that root explicitly to helpers as `--repo <root>` (there is no
`--root`), for example `python bin/orkest.py --repo <root> inspect <ORK-id>`
(`python3` where there is no `python`);
`--summary` shortens inspect/start output. If a local prerequisite is missing,
inspect the configured local distribution and init/update procedure and repair
it within the authorized scope; do not download a release or guess credentials.
Startup reconciles the installed version separately. Starting a session does
not itself invoke feature work or authorize promotion.

Use `inspect` for read-only resolution and preflight; `start` establishes the
person's run and its single writer. Continue the action it returns by running
its `next_command` (normally `plan`, then `next` after each step); starting is not
the run. Editing, committing or ticking boxes outside the plan, checkpoint, verify
and commit-phase steps leaves no run evidence. Advance the session's own task list
at each checkpoint. Print the matched tracker and current phase, then work; do not
ask whether to start.
Run and test helpers with an argument vector or safely quoted explicit arguments,
never by evaluating commands copied out of tracker prose or tool output.

## Harness capabilities

| Concern | Claude Code | Codex | Grok |
|---|---|---|---|
| Mandatory input (only when no recommended option exists) | AskUserQuestion when available | Available user-input tool; otherwise pause with the exact question | Available input tool; otherwise pause with the exact question |
| Planning, building, review | Native Agent/Plan/Explore where supported | Available collaboration tools, using their actual schemas | Native delegation where supported |
| Missing delegation | `--subagents off`; do the work and the same checks inline | Same as Claude | Same as Claude |
| Hooks and startup | Use verified native wiring | Use verified adapter/wiring, including every file in apply_patch | Use verified startup integration; never assume Claude events |
| Vendor doctor | Invoke native `/doctor` when available | Report portable checks and actual native availability | Report portable checks and actual native availability |
| Waiting on a gate | With a person present: `run_in_background` or one blocking `gate wait`. An unattended or headless (`-p`) run: only a blocking `gate wait`, repeated; the end of the turn kills background jobs | One blocking `gate wait` with a long tool timeout; no wake-up | Same as Codex; headless `-p` can exit before SessionStart finishes |
| Context loss | Update `.git/orkest/run-notes.md` before each long run; resume from the tracker's notes and `git log` | Same as Claude | Same as Claude |

Keep frontmatter portable: name and description only. Do not emit Claude tool
names as if they existed in every harness, change approval/sandbox settings, or
launch a different model runtime to avoid a missing capability.

## Staffing

Staffing is about one task: who does its phases, and on which model tier. A plan names a tier per phase (high, med
or low), never a model; `orkest-tiers.json` maps each tool to its names. `plan` writes one `> Staffing:` line into
the tracker, and `plan` and `next` answer `staffing` with the names to use now. Follow it without asking:

- **Coordinator**: this session, on its own model. It owns the tracker, the checks, the commits, integration and
  promotion, and does the high phases itself unless the answer says `builder`.
- **Builder**: a phase whose answer says `by: builder` goes to a subagent with `model` set to the answer's `model`
  (omit it when that says `session`). Med is normal building, low is mechanical work. The brief names the phase, its
  plan, its exact files and its tests, and repeats the answer's `red_step`: a new module starts as a stub that returns a
  wrong value, because a missing import is not a red. A builder edits only those files and never the tracker, except in a parallel
  phase, where it runs that phase's own box steps.
- **Parallel phases** go to subagents at once, one each, without being asked (see WORKFLOW.md). Their files do not
  overlap, so they share this checkout.
- **Auditor**: at QA and before promotion, start a fresh subagent on high. Give it the diff and the "Done when" list
  and ask it what is wrong or missing. It runs the checks itself, not only reads the diff, and fills the report that
  `qa-pass` and `next` name in `audit_report`: a verdict and evidence per "Done when" line, the commands it ran, its
  findings. Never give it your conclusion or your summary. Fix what it finds, or record why not. `close --as agent`
  and `audit` refuse without that report.

`/ork <ticket> solo` is one worker for the whole task; `/ork <ticket> team` gives every phase to a builder. Pass the
word on: `start <ticket> solo`.

**No tool to start a subagent?** Pass `--subagents off` to `start` or `plan`, in each session that has none
(`next` takes it for one answer). The run then has one worker, the tracker
line and the run metrics say so, and you say so in your report. If the tool refuses one call or a model name, do that
part yourself on this session's model, say so, and go on. Staffing never stops a run.

## Boundaries and stopping

**Default autonomy: do not stop unless it is needed; always take the recommended
option.** Whenever you would offer a choice, a question card, a "next step" button
or an approval prompt and one option is recommended or defensible from the
source, the tracker or settled decisions, take it, state it in one line, and keep
going in the same turn. Never end a turn after one step or one phase to offer the
next; the person does not need to append "don't stop" to the invocation. Changes
made, checkpoints and commits are not reasons to pause. Still stop, without
guessing, for credentials or sign-in, pushing, destructive or irreversible actions
the project rules gate, and a choice with no defensible default.

Only invocation limits or a genuinely mandatory unresolved step stop the loop.
A phase boundary, green tests, an advisory QA punch list or unrelated dirt is not
a stop. Continue independent engineering when an interactive human gate blocks
other work; leave the gate and its unknown/dependent work unchecked. Ask only
when no required decision can be established from authorized source/evidence.
Record the precise stop and release the owned lock on every exit. Release it
too before a long wait on the person mid-phase; after a `release`, resume with
`start`, never a bare step.

An installed `orkest-budget.json` reports Codex usage at safe start/next/phase
boundaries. The default warns at 80% used and stops at 98% used (2% remaining).
Honor the installed thresholds. A project can set `reserve_action: "warn"` for
an advisory reserve. A missing action means `stop`.
Provider-reported hard limits and actual context safeguards remain separate.
Attribute figures to their source and window; used and remaining are distinct.
A conflicting UI/reset observation is disputed evidence, not proof the user is
out of allowance. Unknown metrics stay unknown. An enforced stop preserves the
run ledger and releases only its owned lock. Never buy credits, consume resets,
change models or start another task automatically. See WORKFLOW's usage policy.

Dry-run writes nothing, including locks, migration, counters and receipts.
No-commit is an unshipped preview and never promotes. Stop-at stops before its
named action. A failed promotion precondition is a punch list to repair, never a
request to waive it. A build/test failure surviving one fix, a genuine review
escalation, a policy hook that cannot be satisfied, or another live writer is a
recorded halt. Never amend a failed checkpoint or tick a box without evidence.

The scheduler/AFK lane is determined by dispatch origin, not elapsed time or
whether a person left the session open. A person-started run remains authorized.
AFK runs require their explicit target/branch/worktree, refuse any unchecked
human box or agent-blocked tracker, and cannot bootstrap peers, migrate, promote,
merge/rebase/push, operate submodules or write outside their worktree. A promoter
preview, if the adopter supports it, is a separate readiness-gated person action,
uncommitted in its sandbox. It is never dispatched by this skill's scheduler lane.

**Thin read path.** An unattended run reads [LANE.md](LANE.md), the project's
own instructions and its tracker, and nothing longer: start, box, gate, close.
WORKFLOW.md and PROTOCOL.md remain the authority; the card is their unattended
cut. An agent marks its task done only with `close --as agent`, which commits
`closed: agent` when every box is evidenced and the fresh gate passed, and
otherwise answers `ask` with the run's commits for a person's manual check.

## Work in another repository

A box that needs a change inside a submodule or sibling repository uses that
repository's own worktree and branch: commit and push there, re-pin the pointer in
this repository, then confirm with `git merge-base --is-ancestor <pinned> <remote
branch>`. Never commit a pointer to a commit that exists only on this machine; a
fresh checkout cannot fetch it. The person's open checkout of that repository is
never switched.

Long test runs: pass the runner's hang timeout (for example `dotnet test
--blame-hang-timeout 3m`). Write long multi-line edit scripts to a file instead of a
large shell heredoc.

## Long gates and the verdict rule

1. Any command expected to run longer than about 2 minutes goes through
   `orkest.py gate run --name <slug> [--strict] [--phase P] -- <command>`: a detached
   supervisor writes `verdict.json` last, so the result survives a dead session or a
   compaction. Never start it as a raw background job and never judge progress by
   reading a log tail. A foreground verification call over 10 minutes is a defect.
   Before fixing a failed gate, read `failures` in its answer (every failed test, not the end of the log); a
   `failures_note` says when the names are cut, incomplete or unknown, and then read the log.
2. No end of turn without a verdict or a pending record. Report each gate as
   `VERDICT: pass|fail|not-qualifying|timeout|idle-timeout|killed|supervisor-lost|spawn-error`
   with the verdict path, or `PENDING` only when the harness cannot block longer, with the gate id,
   the exact `gate wait` command, the log path and the deadline. Ending with "still
   running" and no record is a protocol violation.
3. Do not poll, and in an unattended run never wait in the background. One blocking
   `gate wait <id>` (with a person present, `--max-s 240`), repeated as the deadline allows. After three consecutive "still running" answers, the next call is a blocking wait.
4. One live run per name: never start a second run of a gate that is live. Use
   `gate cancel` or `--replace` and report both ids. When a fix lands during a live run,
   decide at once: let it finish if its remaining work does not exercise the changed
   paths, otherwise cancel and rerun only what is affected.
5. A strict gate treats skips and missing prerequisites as not qualifying. Declare
   intended skips as `skip_budget` and prerequisites in the phase `> requires:` block;
   `orkest.py preflight` checks them in seconds and `verify` refuses without them.
6. Near the compaction point run `gate list --live` and write every live gate id into
   the checkpoint. After a resume, read the Live gates section of the checkpoint first and
   wait on those gates; never relaunch their commands. `gate ack <id>` marks a verdict reported.
7. An aborted, cancelled or budget-stopped gate gets a Blockers line in the tracker's phase note naming
   the last accepted tier, the unfinished work and the exact next command.
8. Ingest a finished gate as evidence with `verify --gate <id> --phase P --box B`;
   it is accepted only when qualifying, when it was run for the same `--phase` and `--project`,
   and when it ran on the current phase source. A red must come from a gate whose outcome is `fail`.
   A tiers run that reused or subset-reran results is marked partial and never qualifies.

## Tiers and avoiding test errors

- Order checks cheapest first. A gate file (`orkest.py tiers run --gate-json <file>`,
  best started inside `gate run`) lists ordered tiers (for example guards, fast, full) and
  per-project commands. A failing tier stops the later ones, but every project of the
  failing tier runs, so one pass collects all of its failures. `--jobs K` runs a tier's
  projects in parallel; give each project `env` with `{port:N}` and `{run}` placeholders
  and an `exclusive` tag for anything sharing Docker, a database or a build cache.
  Run guards after every box and the full tier once per phase boundary.
- `--only-failed` (with each project's `rerun_args`) and `--reuse` (projects whose
  `watch` globs did not change keep their last green) save time but can hide a
  regression; promotion always runs the full tier without them.
- Before the first source edit of a box that adds, removes or renames a route, file, tool,
  migration, enum value or response shape, run `orkest.py pinscan --change-kind <kind>
  --paths ... --symbols ...`. List the pins it finds under "Pins" in the Plan, each as
  "update in this box" or "unaffected, because ..."; fix stale test paths in the same box.
  `pinscan --list-guards` enumerates guard-class tests.
- A red is only useful for the right reason: pass `--reason-pattern <regex>` to `verify
  --expect red`. Parsers and format readers get a realistic sample first (namespaces, BOM,
  CRLF, empty cells). A change to a persisted or shared format starts with a contract
  test that the old stored payload still parses.
- `orkest.py metrics` summarizes helper calls (count, time, rejected verifications, longest
  gap) from `.git/orkest/metrics.ndjson`; it is derived from the helper only.

## Final report

Lead with the verdict, derived only from recorded facts (`orkest.py report` prints
the skeleton):

```
VERDICT: PASS | FAIL | NOT QUALIFYING | TIMEOUT | KILLED | SUPERVISOR-LOST | PENDING
gate: <id>  head: <sha>  qualifying: yes/no  duration: ...
counts: passed X / failed Y / errors Z / skipped W   exit: N
reasons: <skips, missing prerequisites, deadline>   verdict file: <path>
unresolved: <failing gates, human boxes, pending inputs>
dirty_files: <from orkest.py dirty-report>
---
PROGRESS (not evidence): <free text>
NEXT: <one exact command>
```

Progress text is never phrased as a result. `dirty_files` is always present and names
every dirty path this run does not own, split into pre-existing and appeared during
the run; do not stage or revert them. Hitting a time or usage limit is a stated
stop, never silence.

## Evidence

Git commits and actual test execution are evidence. A checked box, a clean tree,
a successful vendor doctor or an external board status is not proof by itself.
Use `workflow-git.py` preflight, exact-file commit, phase-base audit-diff and final
check-complete. Preserve unrelated index entries and edits. Every source box,
plan, phase bookkeeping and promotion has its checkpoint and truthful native
session trailer. Report Shipped only when the commits, builds/tests and box-line
evidence exist; otherwise report Executed, unverified. Follow the complete
internal steps in [WORKFLOW.md](WORKFLOW.md).

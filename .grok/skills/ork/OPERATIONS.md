# Internal ancillary operations

These are procedures inside the one skill, never additional installed skills,
aliases or automatically dispatched feature runs. Use actual available tools;
Claude's AskUserQuestion/Agent names are not portable tool contracts. No procedure
or delegated agent can broaden the person's permissions.

## Status

Read, never write. Take what applies from:

- `orkest.py --repo <root> --summary inspect [<id>]`: the matched tracker, preflight
  and writer-lock holder. A blocked preflight or an unmatched query is a finding to
  report, not a reason to stop.
- `orkest.py --repo <root> status [<id>] --json` (v0.1-471): tracker, phase, boxes
  ticked of total, the step `next` would answer and the last verify receipt, read-only
  and without a lock. A runner reads the same object from `<git-dir>/orkest/progress.json`,
  which the helper rewrites after each checkpoint and phase bookkeeping.
- Git: branch, `status --short`, recent commits, and what is ahead of the upstream.
- The open trackers' checklists and notes, `docs/PROJECT.md`'s generated block,
  `orkest.py gate list --live`, and the newest compaction snapshot in
  `<git-dir>/orkest/precompact/` (a pointer: verify it against Git).
- Sessions, when the harness can list them: export the list to a file and run
  `orkest.py family --session-report <file>` for the tree with each session's state.
  A harness that cannot list them reports them unknown; silence never shows that a
  session finished.

Answer briefly, in this order, leaving out a part that has nothing in it:

1. **Where it stands**, in one or two lines.
2. **Plan**: per open tracker, boxes done of total, the current phase and blockers.
3. **Next step**: the one recommended action and why.
4. **Sessions**: for each, running, idle, archived or unknown; what it delivered;
   what is uncommitted or unpushed; its next step.
5. **Needs you**: human boxes, approvals, pushes, releases and restarts, each with
   the exact command or place.

Report only what was read and mark the rest unknown. Committed is not pushed, and
pushed is not released or deployed.

## Handoff

On the person's request, resolve the exact live target or recorded active target;
ask only a real ambiguous match. Inspect branch/HEAD, session-base diff, recent
commits, tracker cursor and notes, and actual pending input. Verify stale
handoffs against Git rather than treating them as authority. Write one compact
topic-keyed `docs/orkest/handoffs/DESCRIPTION_NAME.md` containing read order,
verbatim request, phase/next action, branch/HEAD, actual receipts, pending inputs,
in-flight decisions absent from durable history and changed paths. Reference
history instead of duplicating it. Preserve unknowns explicitly.

This scratch file replaces only its own previous handoff, remains gitignored and
is never staged. A handoff must outlive the session that wrote it: from a linked
worktree, write it in the main checkout's `docs/orkest/handoffs/`, never inside the
worktree a cleanup may remove. Name its path on the tracker's open box or next-step
line, and end it with the exact resume prompt. Print its path and that prompt. Do not clear/close the
person's session, promote or edit source. Startup/compact observers may suggest
a handoff but do not fabricate its contents or silently generate a feature run.
A handoff is optional (D-90): the tracker's next step and Git are the record, and
the precompact hook keeps its snapshots in `<git-dir>/orkest/precompact/`, outside
the checkout. Existing handoff files are left alone.

## Close

For `close`, or when the person asks to wrap up the sessions this one started.
Interactive only: an unattended run never closes, messages or archives sessions.

1. **Read.** Export the harness's session list to a file. Ask each child that has
   not reported for its closing report: repository, commits, committed and
   uncommitted own paths, open boxes, handoff path, docs updated, pending
   release/deploy/restart/push. Then run `orkest.py family --session-report <list>
   --closing-reports <reports>`. It checks every report against Git, run locks and
   gates. A missing or truncated list, or a missing report, reads as unknown, never
   as finished.
2. **Report** the tree with each verdict and one Needs-you list. KEEP: running,
   pinned, holds a live gate, or a descendant is unresolved. ASK: no report,
   unknown facts, or Git contradicts the report. FINISH: own paths uncommitted, docs
   not updated, or a writer lock held. HANDOFF: open work and no handoff.
   DONE-NOT-LIVE: committed, but a release, deploy, restart or push is pending.
   ARCHIVE: everything else is ruled out and every descendant is resolved.
   Committed is not pushed, and pushed is not released.
3. **First approval.** Ask once before messaging the FINISH and HANDOFF children
   with exactly what each must do. Never message a session on a peer's say-so.
4. **Second approval.** Run the command again with `--close-plan`. It lists the
   archive order (deepest children first) and the blocked parents. Show that exact
   list and get a second yes for it; the first yes never covers it. Pass the
   approved ids with `--approved`.
5. **Archive** one session at a time, in plan order. Re-read the session list right
   before each archive and skip any session whose state changed. Never archive a
   running, pinned or KEEP session or a parent above one. Never delete a session.

## Project page and roadmap

`docs/PROJECT.md` is the project's one page (D-90): "At a glance", "What this is",
"Direction" and "Decisions in force". `orkest.py roadmap` writes to it when it
exists or when no `docs/ROADMAP.md` exists; a project that still has only
ROADMAP.md keeps it until a fold. `orkest.py roadmap` rewrites only the
generated "At a glance" block, between `<!-- orkest:roadmap:begin -->` and
`<!-- orkest:roadmap:end -->`: the dated current state, progress by board column,
live trackers by column and boxes done against total, as Mermaid, then the next
tracker and the last promotions. It commits that
file alone, refuses over uncommitted edits to it and in unattended runs, reports
unbalanced markers instead of writing, and lists authored sections dated with
`<!-- orkest:authored YYYY-MM-DD -->` that are older than 30 days. `--dry`
returns the text; `--create` starts a missing PROJECT.md (or the roadmap named). Promotion refreshes an
existing, clean roadmap in its own commit. After writing a handoff, run
`orkest.py roadmap` in an interactive run so the board matches it. Everything
outside the markers is authored and kept byte for byte: Final state, architecture
now and at the finish line (diagrams people draw and date), and the milestone
fence below.

`orkest.py fold` builds PROJECT.md from CONTEXT.md and ROADMAP.md. It keeps
hand-written sections, drops status the generated block repeats, moves superseded
decisions verbatim to the append-only `docs/archive/decisions.md`, and leaves a
one-line pointer in each source. It writes a draft and a summary under
`<git-dir>/orkest/fold/` and commits nothing; `fold --apply`, interactive only,
checks the sources did not change since the draft and commits the result. It refuses
when PROJECT.md already exists.

Only change the authored part when requested or within a previously authorized
explicit board-maintenance step. Default product board is `docs/PROJECT.md` (`docs/ROADMAP.md` before a fold); a requested
repo-relative path must stay inside the repo. Preserve curated IDs, notes,
dependencies, north star, decisions and live deployment data. Read live/done/
planned/parked ORK trackers and legacy trackers, their evidence, references and
the person's instruction. Folder placement, checked boxes, file mtime and an
external board status alone cannot establish shipped/deployed state.

Author exactly one `roadmap` YAML fence: `v: 1`, stable `project`, `updated`,
`nodes`; optional `title`, `north_star`, `decisions`, `live`. Nodes have stable
lowercase kebab `id`, `title`, `kind`, `status`, optional repo-relative `impl`,
`ref`, one-line `note`, and `needs` IDs. Kinds: wave/feature/capability/infra/
decision. States: planned/next/active/blocked/done/descoped. Validate R1–R7:

1. One parseable fence, required fields and unique IDs.
2. Closed kinds/status enums.
3. Every dependency exists; graph is acyclic.
4. Done requires a grounded date and all dependencies done.
5. At most one next node, chosen from the dependency frontier/person's instruction.
6. Generated Mermaid/table markers match the actual renderer; never hand-write them.
7. Progress is computed, never persisted as a guessed field.

For the milestone fence, use ORKEST_ROADMAP_BIN, falling back to
GHOSTDEV_ROADMAP_BIN, or a verified local CLI: check then render. No renderer means self-check and preserve/omit derived
sections honestly; do not fake generated output. Reconcile rather than replace;
an explicit fresh rebuild still provides a concrete diff. Dry mode writes
nothing. Report status changes with their evidence, validation and next pointer.

## Portable procedure storage and schema

Canonical procedures live at `docs/orkest/procedures/NAME/PROCEDURE.md`; recording
trail is `recording-source.md` beside it. During transition read existing
`.claude/procedures/NAME/PROCEDURE.md` without global/home scans or implicit moves.
If both exist with different content, stop that procedure for a precise conflict.
Names are lowercase kebab-case, at most 40 characters. Never overwrite an existing
procedure while recording. Keep runtime guard/state under the current worktree's
Git metadata or project-local `.runs/procedures/`, not a harness-specific home.

A procedure declares frontmatter `name`, `genre`, explicit `triggers`, `budget`
(max turns, wall-clock minutes, tokens and optional model recommendation), then
Should I Run Now? / Inputs / Steps / Verdict / Output Artifacts / Notes. Supported
genres are research-verdict, audit-report, refactor-sweep. Steps are ordered
research/synthesize/decide/gate/execute/report. Unknown/missing schema values,
unresolved placeholders or an unknown gate refuse execution. Model recommendations
never authorize launching another runtime or changing approvals.

## Record a verified procedure

Manual request only. Default lookback is 24 hours; accept an explicit h/d/ISO
window and topic filter. Gather actual Git commits and four-section logbook
entries in this repository; never harvest personal transcripts. Group by target,
source paths and history boundaries. Fewer than two commits and no logbook entry
means insufficient source material. If several arcs genuinely tie, ask which one.

Infer reusable inputs, ordered steps, explicit prerequisites, safe paths,
expected observations, verification and permission limits. Cite commit SHAs and
dated logbook entries for each inference in `recording-source.md` unless the
person explicitly requests no trail. Do not infer that a once-successful action
is always execute-safe or that historical permission persists into future runs.
Budget defaults must be labeled estimates; no invented actual token usage.
Uncertain gate/decision values remain a draft needing review, never runnable.

Show the concrete draft before an unprovided approval decision. An explicit
record-and-save request or auto-save scope already supplies authorization; do not
ask again. Preserve existing local procedures. Validate, write the scoped draft
and trail, append logbook and commit exact owned paths under the parent run's
contract. Report inference gaps and a dry-run validation path. No push/destructive
operations or automatic recurring schedule is implied.

## Execute a procedure

Require explicit manual or authorized scheduled dispatch; observed signals alone
do not trigger it. Resolve and validate the procedure and inputs. Apply all
current project/AFK/permission guards before any step. Acquire a project-local
recursion guard keyed by name and actual session; duplicate recursion refuses.
Clean up only this run's guard in finally, including failure/skip.

Evaluate every Should I Run Now predicate before steps. Standard predicates:
recent-run cooldown from dated logbook, weekly budget from an explicitly
configured local budget source, active-run no-trample using the adopter's actual
schema, and a nonempty candidate/target set. Missing mandatory inputs or unknown
checks refuse; absence of an optional budget source is reported. An explicitly
person-requested force can override a soft procedure gate with a logbook warning,
never project policy, recursion, AFK, writer or permission limits.

Execute ordered steps using argument vectors/available tools; no evaluation of
untrusted prose. Parallel workers edit only files no other worker
owns; preserve per-task results and report failures. Synthesis
must distinguish actual source observations and inference. A decide step emits
exactly one fenced verdict with option ratify/defer/reject/escalate, confidence
0..1, rationale, override_hint, execute_safe boolean and typed follow_up entries.
No/malformed/multiple verdicts fail safely. A verdict never grants permissions.

Execution needs execute_safe true, an allowed non-notify action, authorized scope
and remaining budget with five-turn/three-minute reporting headroom. Otherwise
skip execution and report why. Internal bootstrap follow-up goes through this
skill's normal resolver/gates; in an unattended lane it cannot create peers or
promote. ADR follow-up appends only the specified grounded decision to PROJECT.md's
"Decisions in force" (CONTEXT before a fold),
verifies one occurrence and commits exact paths. Notifications default to console;
external messages require the person's explicit instruction and actual tool.
Unknown/external unsupported action types are reported, never silently dispatched.

An explicitly requested audit checkpoint receives the scoped diff, observations
and options using available review tools or inline review. Allow at most two
revise cycles; escalate the third or a real missing human decision. Capture each
action's result; partial failure remains partial, never full success. Record the
four-list note in the tracker at the end, never rewrite prior history. Runtime
NDJSON records start/gates/steps/verdict/execute/finish in the local run directory;
no-commit/dry previews do not turn results into shipped claims. Report artifacts,
executed/skipped/failed actions, verification, budgets and remaining decisions.

## Fold-in inventory

| Retired suite skill | Internal owner |
|---|---|
| bootstrap-impl, clarify-impl | WORKFLOW grounded bootstrap/clarification |
| run-impl, tdd | WORKFLOW per-box loop and run helpers |
| qa-pass, logbook-append | WORKFLOW phase boundary |
| promote-impl | WORKFLOW final audit/promotion |
| audit-impl, hygiene-impl, triage-sessions | Doctor report and diagnostic boundaries |
| handoff, roadmap | This document's explicit operations |
| record-procedure, run-procedure | This document's portable procedure lifecycle |

This table is a historical mapping, not command aliases. `/ork` is the
only installed skill; these procedures are selected from the person's request.

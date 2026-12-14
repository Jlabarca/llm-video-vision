# Hook protection handover

Retirement is conditional on the replacement being implemented and tested, not
on this mapping existing. Keep the startup bridge until native cutover works.

| Legacy component | New owner and retained protection |
|---|---|
| session-fingerprint | Retained hook plus exact workflow-git session trailers |
| tdd-test-gate | Retained hook; actual run verification remains inline too |
| statusline | Retained dual-read status while layout migration defers |
| state-prime | Inline prior-art sweep before design/negative claims; no prompt injection required |
| precompact-handoff | Snapshot in `<git-dir>/orkest/precompact/`, never committed; no fabricated automatic handoff |
| check-impl-phase | Resolver/plan gate, same-commit evidence, complete tracker structure/byte checks, writer/arming preflight |
| tdd-require-red | Optional required-red receipt gate in per-box verification; disabling the old hook never waives project requirements |
| declare-session-state | Runtime checkpoints/explicit owned exit state; do not invent native session-idle signals |
| init-guard | Resolver/version/installed prerequisite preflight before writes |
| audit-logbook | Warns about uncommitted files; tracker notes and Git are the record (D-90) |
| session-reload-skills | Minimal native startup reconciliation/discovery bridge; Claude-only reload fields remain conditional |
| branch-reaper | Doctor report and strictly proven branch-d safe repair; class C report only |
| ghostdev-hooks adapter | Renamed adapter retains every-file apply_patch normalization and native output translation |

Tool-independent invariants apply in every harness. Claude and Codex use their
verified native hook/adapter contracts. Grok's native SessionStart requires a
trusted project; otherwise report the init/trust prerequisite without modifying
global trust. Other protections run inline where native hooks are unavailable.
Never claim startup/native discovery acceptance from unit configuration tests.
Keep user disables, explicit event arrays and customized/local handlers.

Startup and doctor cannot run feature actions or promote. The upgrade release
journal and document layout marker prove different stages. Missing consumer
deployment/readiness or a dirty tree defers migration; edited old skills remain
recoverable and are never deleted because their name matches a retired name.

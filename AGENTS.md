# llm-video-vision

Token-budgeted video perception for any LLM: one contact sheet, captions before transcription, a hard cap of 12 frames.

## Stack

- **Language**: TypeScript (Node.js 20+)
- **Framework**: MCP stdio server (`@modelcontextprotocol/sdk`) plus the `lvw` CLI
- **Build / runtime**: `tsc`. Runtime needs `ffmpeg`, `ffprobe`, and `yt-dlp` for URLs
- **Test**: vitest (`npm test`)

## Orkest harness

This file is the one source of agent rules: Claude Code reads it through `CLAUDE.md` (`@AGENTS.md`), Codex, Grok
and other agents read it directly. Rules only; a fact that changes belongs in `docs/PROJECT.md`.

The project keeps four kinds of doc. This file. `docs/PROJECT.md`, the project doc: an "At a glance" block that
`orkest.py roadmap` generates from the trackers, then What this is, Direction and the Decisions in force (superseded
ones move to `docs/archive/decisions.md`). Trackers in `docs/orkest/<topic>.imp.md`, built from the ticket the run
started from. Optional notes in `docs/reference/` and `docs/research/`. The board holds the queue, git and each
tracker's notes hold the history: there is no TODO, BACKLOG, LOGBOOK or handoff file to keep.

The only suite entry is `/ork [description]`: match or create a grounded live tracker, plan,
TDD, commit each evidenced box, QA and continue through committed promotion. `/ork doctor` is its read-only
hygiene subcommand; explicit `--fix` applies only its proven safe set. Read the canonical skill's PROTOCOL, WORKFLOW
and OPERATIONS; locate authoring and projection roots in harness-registry.json.

Tracker ids, front matter and H1 agree as `KEY-N: DESCRIPTION_NAME` (key from docs/orkest/.key; `ORK-N` without a
key). Existing `-ORK.md` and legacy `-IMPL.md` trackers stay readable. Done, planned and parked stay separate.

Two or more source-content files require a committed Plan before edits. Use only feat/polish/fix/refactor/docs/test
commit types, exact owned paths and actual session trailers. A checked box, clean Git, vendor doctor or external
board is not verification. Execute required tests and builds and preserve unrelated local work. The person's default
run is the promotion decision; no second confirmation. Unattended runs never promote, migrate, edit peer trackers or
leave their worktree.

Update and bin/orkest-init share the journaled reconciler that startup runs. It installs and verifies new skill bytes
before retiring proven-owned old copies, keeps backups outside discovery roots and preserves local edits and
disables. Startup never fetches, sweeps other repos, runs a feature or promotes. Runs and Update need the integration
branch or one declared in `.orkest/branches.json`. Honor native first trust; never change global trust or approvals.
Use ORKEST_* settings; new hook disables go in .orkest/hooks.json.

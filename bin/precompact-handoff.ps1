#!/usr/bin/env pwsh
# bin/precompact-handoff.ps1
# PreCompact hook (CC-NATIVE-WINS.1 + DISCIPLINE-HARDENING.5). Before Claude Code
# compacts context, (a) snapshot the transcript to a stable location, and
# (b) AUTO-AUTHOR a topic-keyed <FEATURE>.md from on-disk state so the next session
# resumes without the operator remembering the ~120k smart-zone limit. Since D-90
# (v0.1-475) both live in <git-dir>/orkest/precompact, never in docs/: handoff files are
# retired, and the tracker plus git are the record.
# Deterministic (a hook can't LLM-compress) — a structured snapshot, not the smart
# /handoff artifact, but far better than a bare nudge. ALWAYS exits 0; never blocks.
$ErrorActionPreference = 'SilentlyContinue'

$raw = ''
try { $raw = [Console]::In.ReadToEnd() } catch { }
$j = $null
try { $j = $raw | ConvertFrom-Json -ErrorAction Stop } catch { $j = $null }

$tp = if ($j) { $j.transcript_path } else { $null }
$trigger = if ($j -and $j.trigger) { $j.trigger } else { 'unknown' }
$cwd = (Resolve-Path "$PSScriptRoot/..").Path   # repo root, not the session cwd

$gitDir = ''
try { $gitDir = ((& git -C $cwd rev-parse --absolute-git-dir 2>$null) -join '').Trim() } catch { }
if (-not $gitDir) {
    [Console]::Error.WriteLine("[precompact] context compacting ($trigger) - not a Git checkout; no snapshot written.")
    exit 0
}
$hd = Join-Path $gitDir 'orkest/precompact'
$handoffRoot = $hd.Replace('\', '/')
if (-not (Test-Path $hd)) { New-Item -ItemType Directory -Force -Path $hd | Out-Null }
$stamp = (Get-Date).ToString('yyyy-MM-dd HH:mm:ss')

# (a) Backstop snapshot (unchanged behavior).
if ($tp -and (Test-Path $tp)) {
    Copy-Item -Path $tp -Destination (Join-Path $hd 'precompact-backstop.jsonl') -Force -ErrorAction SilentlyContinue
}
$note = @"
# PreCompact backstop

> Auto-written by bin/precompact-handoff on context compaction. A deterministic safety
> net, NOT the smart /handoff artifact (a hook can't LLM-compress).

- when:       $stamp
- trigger:    $trigger compaction
- transcript: $tp
- snapshot:   $handoffRoot/precompact-backstop.jsonl (copy of the pre-compaction transcript)
"@
Set-Content -Path (Join-Path $hd 'precompact-backstop.md') -Value $note -ErrorAction SilentlyContinue

# Live gates and the run lock: recorded facts only, best effort (a missing Python never blocks compaction).
$liveMd = ''
foreach ($candidate in @($env:ORKEST_PYTHON, $env:GHOSTDEV_PYTHON, 'python3', 'python')) {
    if (-not $candidate -or -not (Get-Command $candidate -CommandType Application -ErrorAction SilentlyContinue)) { continue }
    & $candidate -c 'import sys; sys.exit(0 if sys.version_info[0] == 3 else 1)' 2>$null | Out-Null
    if ($LASTEXITCODE -eq 0) {
        try { $liveMd = ((& $candidate -X utf8 (Join-Path $cwd 'bin/orkest_gate.py') handoff $cwd 2>$null) -join "`n") } catch { }
        break
    }
}
if ($liveMd) { Add-Content -Path (Join-Path $hd 'precompact-backstop.md') -Value "`n$liveMd" -ErrorAction SilentlyContinue }

# (b) Auto-author $handoffRoot/<FEATURE>.md from on-disk state.
#     FEATURE = first *-IMPL.md (most-recently-written) with an unchecked box.
$feature = $null; $activePhase = $null; $implPath = $null
$implFiles = @(Get-ChildItem -Path (Join-Path $cwd 'docs') -Filter '*-IMPL.md' -File -ErrorAction SilentlyContinue; Get-ChildItem -Path (Join-Path $cwd 'docs/orkest') -Filter '*-ORK.md' -File -ErrorAction SilentlyContinue; Get-ChildItem -Path (Join-Path $cwd 'docs/orkest') -Filter '*.imp.md' -File -ErrorAction SilentlyContinue)
foreach ($impl in ($implFiles | Sort-Object LastWriteTime -Descending)) {
    $content = Get-Content $impl.FullName -Raw -ErrorAction SilentlyContinue
    if (-not $content) { continue }
    if ($content -match '(?m)^- \[ \]\s+\*?\*?([A-Z][A-Z0-9-]*\.\d+(?:\.\d+)?)\*?\*?\s+[—\-]\s+(.+)$') {
        $feature = ($impl.Name -replace '(-(IMPL|ORK)|\.imp)\.md$', '')
        $activePhase = "$($matches[1]) — $($matches[2].Trim())"
        $implPath = $impl.FullName.Substring($cwd.Length + 1).Replace('\', '/')
        break
    }
}

if ($feature) {
    # git diff stat since HEAD — the "what just happened".
    $gitStat = ''
    try { Push-Location $cwd; $gitStat = ((& git diff --stat HEAD 2>$null) -join "`n"); Pop-Location } catch { }

    $handoff = @"
# Handoff — $feature

> Auto-authored by bin/precompact-handoff at $stamp (context compaction, $trigger).
> Deterministic snapshot of on-disk state — NOT an LLM-compressed /handoff. Re-run
> /handoff for a richer resume. Overwritten on each compaction (topic-keyed).

## Read first
1. $implPath — the active tracker (its notes are the run's record)
2. docs/PROJECT.md — the project doc (docs/CONTEXT.md before the fold)
3. ``git log`` — what the run committed

## You are here
- Active phase: **$activePhase**
- Tracker: $implPath

## Uncommitted work (git diff --stat HEAD)
``````
$gitStat
``````

$liveMd

## Resume prompt
Continue $feature from the first unchecked box ($activePhase). Read the tracker and
its latest notes, verify the uncommitted diff, then proceed. If gates are listed
above, wait for them instead of relaunching their commands.
"@
    Set-Content -Path (Join-Path $hd "$feature.md") -Value $handoff -ErrorAction SilentlyContinue
    [Console]::Error.WriteLine("[precompact] context compacting ($trigger) - auto-authored $handoffRoot/$feature.md + backstop. Next session resumes from $activePhase.")
}
else {
    [Console]::Error.WriteLine("[precompact] context compacting ($trigger) - snapshot saved to $handoffRoot/precompact-backstop.*; run /handoff for a compressed resume.")
}

exit 0

#!/usr/bin/env pwsh
# bin/tdd-test-gate.ps1
# PreToolUse hook (Edit|Write matcher) — TDD back-pressure (Pocock /tdd).
# Warns/blocks implementation edits when the session diff has no test edit.
# Warn-mode by default; block on ORKEST_HOOK_BLOCK=1.
# Exit: 0 allow, 1 warn (stderr, tool proceeds), 2 block (tool refused).
# Contract: bin/fixtures/tdd-gate/README.md. Policy: docs/research/hooks-policy.md.

param(
    [string]$RepoRoot = (Resolve-Path "$PSScriptRoot/..").Path
)
# One-release process-local legacy environment fallback.
if (-not $env:ORKEST_GRADUATED) { $env:ORKEST_GRADUATED = $env:GHOSTDEV_GRADUATED }
if (-not $env:ORKEST_HOOK_BLOCK) { $env:ORKEST_HOOK_BLOCK = $env:GHOSTDEV_HOOK_BLOCK }
if (-not $env:ORKEST_SESSION_ID) { $env:ORKEST_SESSION_ID = $env:GHOSTDEV_SESSION_ID }
if (-not $env:ORKEST_TDD_BASE_REF) { $env:ORKEST_TDD_BASE_REF = $env:GHOSTDEV_TDD_BASE_REF }
if (-not $env:ORKEST_TDD_DIFF_FILE) { $env:ORKEST_TDD_DIFF_FILE = $env:GHOSTDEV_TDD_DIFF_FILE }
if (-not $env:ORKEST_TDD_PENDING_DIFF) { $env:ORKEST_TDD_PENDING_DIFF = $env:GHOSTDEV_TDD_PENDING_DIFF }
if (-not $env:ORKEST_TDD_TARGET) { $env:ORKEST_TDD_TARGET = $env:GHOSTDEV_TDD_TARGET }


$ErrorActionPreference = 'Stop'
$logDir = Join-Path $RepoRoot 'logs/hooks'
$today = Get-Date -Format 'yyyy-MM-dd'
$logFile = Join-Path $logDir "$today.log"
function Write-HookLog {
    param([string]$Status, [string]$Message)
    if (Test-Path $logDir) {
        $stamp = (Get-Date).ToString('o')
        Add-Content -Path $logFile -Value "$stamp tdd-test-gate PreToolUse $Status $Message" -ErrorAction SilentlyContinue
    }
}

# 1. Target path: stdin JSON (.tool_input.file_path) or ORKEST_TDD_TARGET override.
#    Also capture session_id for graduated enforcement (step 6).
$target = $env:ORKEST_TDD_TARGET
$sessionId = $env:ORKEST_SESSION_ID
if (-not $target) {
    try {
        $raw = [Console]::In.ReadToEnd()
        if ($raw) {
            $j = $raw | ConvertFrom-Json -ErrorAction SilentlyContinue
            $target = $j.tool_input.file_path
            if (-not $sessionId -and $j.session_id) { $sessionId = $j.session_id }
        }
    } catch { }
}
if (-not $sessionId) { $sessionId = 'nosession' }
if (-not $target) { Write-HookLog 'noop' 'no target path'; exit 0 }

# 1b. Retired logbook: after the layout migration docs/LOGBOOK.md is no longer read; warn, never block.
$norm = ($target -replace '\\', '/')
if ((($norm -ceq 'docs/LOGBOOK.md') -or $norm.EndsWith('/docs/LOGBOOK.md', [System.StringComparison]::Ordinal)) -and
    (Test-Path (Join-Path $RepoRoot 'docs/orkest/.layout'))) {
    [Console]::Error.WriteLine("[tdd-gate] $target - docs/LOGBOOK.md was retired by the Orkest layout; the tracker notes and git are the record (D-90). [warn]")
    Write-HookLog 'warn' "legacy logbook write: $target"; exit 1
}

# 2. Impl-path classification: code ext AND not a test path.
$ext = ([System.IO.Path]::GetExtension($norm)).ToLower()
$codeExts = @('.cs', '.ts', '.tsx', '.js', '.jsx', '.py')
$testPath = '(?i)(^|/)(tests?|__tests__)/|\.(test|spec)\.|(^|/)test_|_test\.'
$isTestPath = $norm -match $testPath
if (($codeExts -notcontains $ext) -or $isTestPath) {
    Write-HookLog 'noop' "non-impl: $target"; exit 0
}

# 3. Active-IMPL gate (OQ1 proxy). Skipped in test mode (explicit diff file).
$blockModeImpl = $false
if (-not $env:ORKEST_TDD_DIFF_FILE) {
    $activeImpl = $null
    foreach ($d in @('docs', 'docs/orkest')) {
        $p = Join-Path $RepoRoot $d
        if (-not (Test-Path $p)) { continue }
        foreach ($f in Get-ChildItem -Path $p -File -ErrorAction SilentlyContinue | Where-Object { ($d -eq 'docs' -and $_.Name -like '*-IMPL.md') -or ($d -eq 'docs/orkest' -and ($_.Name -like '*-ORK.md' -or $_.Name -like '*.imp.md')) }) {
            $c = Get-Content $f.FullName -Raw -ErrorAction SilentlyContinue
            if ($c -match '(?m)^- \[ \]') {
                $activeImpl = $f.Name
                if ($c -match '(?m)^>\s*block-mode:\s*true\s*$') { $blockModeImpl = $true }
                break
            }
        }
        if ($activeImpl) { break }
    }
    if (-not $activeImpl) { Write-HookLog 'noop' 'no active IMPL phase'; exit 0 }
}

# 4. Session diff: explicit file (tests) or git diff since base (HEAD, or ORKEST_TDD_BASE_REF).
$diff = ''
if ($env:ORKEST_TDD_DIFF_FILE -and (Test-Path $env:ORKEST_TDD_DIFF_FILE)) {
    $diff = Get-Content $env:ORKEST_TDD_DIFF_FILE -Raw
}
else {
    $base = $env:ORKEST_TDD_BASE_REF; if (-not $base) { $base = 'HEAD' }
    try {
        $path = if ([IO.Path]::IsPathRooted($norm)) { $norm } else { Join-Path $RepoRoot $norm }
        $dir = Split-Path -Parent $path
        while ($dir -and -not (Test-Path -LiteralPath $dir -PathType Container)) { $dir = Split-Path -Parent $dir }
        if (-not $dir) { $dir = $RepoRoot }
        & git -C $dir rev-parse --verify --quiet "$base^{commit}" 2>$null | Out-Null
        if ($LASTEXITCODE -ne 0) { $base = 'HEAD' }
        $diff = (& git -C $dir diff --no-color --no-ext-diff --no-textconv $base -- 2>$null) -join "`n"
    }
    catch { }
}
# A multi-file engine patch (Codex apply_patch) that adds the test alongside the code
# satisfies test-first: bin/ghostdev-hooks.py hands its added lines over here.
if ($env:ORKEST_TDD_PENDING_DIFF -and (Test-Path $env:ORKEST_TDD_PENDING_DIFF)) {
    $diff = $diff + "`n" + (Get-Content $env:ORKEST_TDD_PENDING_DIFF -Raw)
}

# 5. Accept added or replaced code in a test file. Old headerless pending diff
# payloads can still supply a test declaration. Neither form proves a red run.
$testSym = '^\+\s*(?:(?:it|describe|test)\s*\(|\[(?:Test|Fact)\]|def test_)'
$hasTest = $false
$fileKnown = $false
$inHunk = $false
$testFile = $false
foreach ($ln in ($diff -split "`n")) {
    if ($ln.StartsWith('diff --git ') -or $ln -match '^--- (a/|/dev/null)') {
        $fileKnown = $true; $inHunk = $false; $testFile = $false
    } elseif (-not $inHunk -and $ln.StartsWith('+++ ')) {
        $fileKnown = $true
        $path = ($ln.Substring(4) -split "`t", 2)[0].Trim().Trim('"')
        $testFile = ($path -match $testPath) -and ($codeExts -contains [IO.Path]::GetExtension($path))
    } elseif ($ln.StartsWith('@@')) {
        $inHunk = $true
    } elseif (($inHunk -and $testFile -and $ln -match '^\+\s*(?!\s|//|#|/\*|\*)[^\r\n]*\w') -or
              (-not $fileKnown -and $ln -match $testSym)) {
        $hasTest = $true
        break
    }
}
if ($hasTest) { Write-HookLog 'allow' "$target (test edit present)"; exit 0 }

# 6. Violation — warn (1) or block (2).
#    Explicit env / block-mode blocks immediately. Otherwise, graduated enforcement
#    (opt-in: ORKEST_GRADUATED=1) warns the first violation this SESSION and blocks
#    repeats — the warn-fatigue fix (§6.4) without surprising on the first hit.
$explicitBlock = ($env:ORKEST_HOOK_BLOCK -eq '1') -or ($env:GHOST_HARNESS_HOOK_BLOCK -eq '1') -or ($env:MAREMOTO_METHOD_HOOK_BLOCK -eq '1') -or $blockModeImpl
$repeat = $false
if (($env:ORKEST_GRADUATED -eq '1') -and -not $explicitBlock) {
    if (-not (Test-Path $logDir)) { New-Item -ItemType Directory -Force -Path $logDir | Out-Null }
    $countFile = Join-Path $logDir ("tdd-violations-" + ($sessionId -replace '[^A-Za-z0-9_.-]', '_') + '.count')
    $n = 0
    if (Test-Path $countFile) { $n = [int]((Get-Content $countFile -Raw -ErrorAction SilentlyContinue).Trim()) }
    $n++
    Set-Content -Path $countFile -Value $n -ErrorAction SilentlyContinue
    if ($n -ge 2) { $repeat = $true }
}
$shouldBlock = $explicitBlock -or $repeat
$base = "[tdd-gate] $target - no test edit found in the session diff. Add or update a failing test (Red), then run it after the implementation (Green)."
if ($shouldBlock) {
    $why = if ($repeat -and -not $explicitBlock) { ' [BLOCK: repeat violation this session]' } else { ' [BLOCK]' }
    [Console]::Error.WriteLine("$base$why")
    Write-HookLog 'block' "$target"
    exit 2
}
else {
    [Console]::Error.WriteLine("$base [warn]")
    Write-HookLog 'warn' "$target"
    exit 1
}

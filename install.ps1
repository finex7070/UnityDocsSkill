<#
.SYNOPSIS
  Installs the unity-docs skill into ~/.claude/skills so it is available in
  every project.

.DESCRIPTION
  Copies SKILL.md, references/ and scripts/ to
  $HOME\.claude\skills\unity-docs. This folder stays the source of truth -
  re-run the script after editing it.

.PARAMETER Target
  Alternative install directory (e.g. a project's .claude\skills for a
  project-scoped install).

.PARAMETER WhatIf
  Show what would be copied without touching anything.

.EXAMPLE
  .\install.ps1
.EXAMPLE
  .\install.ps1 -Target D:\game\.claude\skills\unity-docs
#>
[CmdletBinding(SupportsShouldProcess = $true)]
param(
    [string]$Target = (Join-Path $HOME ".claude\skills\unity-docs"),
    [switch]$Force
)

$ErrorActionPreference = "Stop"
$src = $PSScriptRoot
$items = @("SKILL.md", "references", "scripts")

foreach ($i in $items) {
    if (-not (Test-Path (Join-Path $src $i))) {
        throw "missing in source: $i (run this from the skill folder)"
    }
}

# python is a hard requirement - fail loudly now instead of at first use
$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) { $py = Get-Command python3 -ErrorAction SilentlyContinue }
if (-not $py) {
    Write-Warning "python not found on PATH - the skill needs Python 3.9+ (stdlib only)"
} else {
    $v = & $py.Source -c "import sys,sqlite3;print(sys.version.split()[0], sqlite3.sqlite_version)"
    Write-Host "python: $($py.Source) ($v)"
    $fts = & $py.Source -c "import sqlite3
try:
    sqlite3.connect(':memory:').execute('create virtual table t using fts5(x)')
    print('yes')
except Exception:
    print('no')"
    if ($fts.Trim() -ne "yes") {
        Write-Warning "this Python's sqlite3 has no FTS5 - the skill cannot index without it"
    }
}

$exists = Test-Path $Target
if ($exists -and -not $Force) {
    Write-Host ""
    Write-Host "Target already exists: $Target"
    $answer = Read-Host "Overwrite SKILL.md, references/ and scripts/ there? [y/N]"
    if ($answer -notmatch '^[yYjJ]') {
        Write-Host "aborted, nothing changed"
        return
    }
}

if ($PSCmdlet.ShouldProcess($Target, "install unity-docs skill")) {
    New-Item -ItemType Directory -Force -Path $Target | Out-Null
    foreach ($i in $items) {
        $from = Join-Path $src $i
        if (Test-Path (Join-Path $Target $i)) {
            Remove-Item (Join-Path $Target $i) -Recurse -Force
        }
        Copy-Item $from -Destination $Target -Recurse -Force
        Write-Host "  copied $i"
    }
    # a stale __pycache__ from the source tree is dead weight in the install
    Get-ChildItem $Target -Recurse -Directory -Filter "__pycache__" -ErrorAction SilentlyContinue |
        Remove-Item -Recurse -Force -ErrorAction SilentlyContinue

    Write-Host ""
    Write-Host "installed to $Target"
    Write-Host "verify (no index needed, answers off the docs site):"
    Write-Host "  python `"$Target\scripts\unity_docs.py`" api Rigidbody.AddForce --line 6000.3"
    Write-Host "warm the index up front (optional, ~40 s per editor line):"
    Write-Host "  python `"$Target\scripts\indexer.py`" build 6000.3"
}

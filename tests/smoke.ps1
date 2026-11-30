<#
.SYNOPSIS
  End-to-end smoke test for the unity-docs skill against live Unity documentation.

.DESCRIPTION
  Every assertion is pinned to a verified public fact, so a failure means either
  the skill regressed or Unity changed something worth knowing about. Examples of
  what is pinned:

    * Rigidbody.AddForce(Vector3, ForceMode) is the first overload on 6000.3
    * Object.FindObjectOfType is marked obsolete on 6000.3 and names
      FindFirstObjectByType as its replacement
    * Rigidbody.velocity exists on 2022.3 and is gone on 6000.3
    * the 6000.3 editor line ships URP as a @<major>.<minor> package doc set

  The test uses its own index under $env:TEMP so the developer's cache is never
  touched. A full run downloads the 6000.3 index (~40 s) plus a handful of pages.

.PARAMETER Keep
  Keep the test index afterwards, so -Offline can be used next.

.PARAMETER Offline
  Skip everything that needs the network and re-check the index-backed logic.
  Requires a previous -Keep run.

.PARAMETER Line
  Editor doc line to test against. Default 6000.3.

.PARAMETER OldLine
  Second line, used for the version-comparison assertions. Default 2022.3.

.EXAMPLE
  tests/smoke.ps1
.EXAMPLE
  tests/smoke.ps1 -Keep
.EXAMPLE
  tests/smoke.ps1 -Offline
#>
[CmdletBinding()]
param(
    [switch]$Keep,
    [switch]$Offline,
    [string]$Line = "6000.3",
    [string]$OldLine = "2022.3"
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$docs = Join-Path $root "scripts\unity_docs.py"
$indexer = Join-Path $root "scripts\indexer.py"
$fixture = Join-Path $PSScriptRoot "fixtures\FakeProject"

$cache = Join-Path $env:TEMP "unity-docs-smoke"
$env:UNITY_DOCS_CACHE = $cache
# a few assertions only hold on a cold cache; a -Keep rerun skips them
$coldCache = -not (Test-Path (Join-Path $cache "docs.sqlite"))

$py = (Get-Command python -ErrorAction SilentlyContinue) ?? (Get-Command python3 -ErrorAction SilentlyContinue)
if (-not $py) { throw "python not found on PATH" }

$script:pass = 0
$script:fail = 0
$script:failed = @()

function Check {
    param([string]$Name, [bool]$Ok, [string]$Detail = "")
    if ($Ok) {
        $script:pass++
        Write-Host ("  ok   " + $Name) -ForegroundColor DarkGreen
    } else {
        $script:fail++
        $script:failed += $Name
        Write-Host ("  FAIL " + $Name) -ForegroundColor Red
        if ($Detail) {
            $trimmed = ($Detail -split "`n" | Select-Object -First 6) -join "`n         "
            Write-Host ("         " + $trimmed) -ForegroundColor DarkGray
        }
    }
}

function Docs {
    param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Args)
    $out = & $py.Source $docs @Args 2>&1 | Out-String
    [pscustomobject]@{ Out = $out; Exit = $LASTEXITCODE }
}

function Indexer {
    param([Parameter(ValueFromRemainingArguments = $true)][string[]]$Args)
    $out = & $py.Source $indexer @Args 2>&1 | Out-String
    [pscustomobject]@{ Out = $out; Exit = $LASTEXITCODE }
}

function Section { param([string]$Title) Write-Host ""; Write-Host $Title -ForegroundColor Cyan }

Write-Host "unity-docs smoke test"
Write-Host "  line    $Line (compare against $OldLine)"
Write-Host "  cache   $cache"
Write-Host "  mode    $(if ($Offline) { 'offline' } else { 'full (network)' })"

# --------------------------------------------------------------------------- #
Section "environment"

$ver = & $py.Source -c "import sys;print('%d.%d' % sys.version_info[:2])"
Check "python 3.9+" ([version]$ver -ge [version]"3.9") "found $ver"

$fts = & $py.Source -c "import sqlite3
try:
    sqlite3.connect(':memory:').execute('create virtual table t using fts5(x)')
    print('yes')
except Exception:
    print('no')"
Check "sqlite3 has FTS5" ($fts.Trim() -eq "yes") $fts

$compile = & $py.Source -c "import py_compile,sys
try:
    py_compile.compile(sys.argv[1], doraise=True)
    py_compile.compile(sys.argv[2], doraise=True)
    print('ok')
except Exception as e:
    print(e)" $indexer $docs
Check "both scripts compile" ($compile.Trim() -eq "ok") $compile

# --------------------------------------------------------------------------- #
Section "project detection (no network)"

$r = Indexer detect $fixture
$detect = $r.Out | ConvertFrom-Json
Check "fixture project is found" ($null -ne $detect.project) $r.Out
Check "editor version read from ProjectVersion.txt" ($detect.editor_version -eq "6000.3.23f1") $r.Out
Check "editor version maps to doc line 6000.3" ($detect.line -eq "6000.3") $r.Out
Check "packages read from packages-lock.json" `
    ($detect.packages.'com.unity.inputsystem' -eq "1.14.2") $r.Out
Check "builtin package versions are kept" `
    ($detect.packages.'com.unity.render-pipelines.universal' -eq "17.3.0") $r.Out

# --------------------------------------------------------------------------- #
if (-not $Offline) {
    Section "exact lookup without an index (answers off the docs site)"

    $r = Docs api Rigidbody.AddForce --line $Line
    Check "api Rigidbody.AddForce succeeds" ($r.Exit -eq 0) $r.Out
    # docs.unity.com (6000.x) prints the declaration without defaults or `;`,
    # the classic docs.unity3d.com layout (2022.3 and older) with both
    Check "declaration is verbatim" `
        ($r.Out -clike "*public void AddForce(Vector3 force, ForceMode mode)*" -or
         $r.Out -clike "*public void AddForce(Vector3 force, ForceMode mode = ForceMode.Force);*") $r.Out
    Check "both overloads are reported" ($r.Out -clike "*[2/2]*") $r.Out
    Check "parameter descriptions are parsed" `
        ($r.Out -clike "*Force vector in world coordinates.*") $r.Out
    Check "canonical url is printed" `
        ($r.Out -clike "*/$Line/script-reference/unityengine/rigidbody/addforce*" -or
         $r.Out -clike "*/$Line/Documentation/ScriptReference/Rigidbody.AddForce.html*") $r.Out
    if ($coldCache) {
        # an explicit --line must not leave a 38 MB index behind: a cross-version
        # sweep would otherwise index every line it touched
        $st = Indexer status
        Check "explicit --line does not trigger a background build" `
            ($st.Out -notlike "*api:$Line*") $st.Out
    }

    $r = Docs api Vector3.normalized --line $Line
    Check "property resolves to its dash slug" `
        ($r.Out -clike "*/vector3/normalized*" -or $r.Out -clike "*Vector3-normalized.html*") $r.Out
    Check "property declaration is parsed" ($r.Out -clike "*Vector3 normalized { get; }*") $r.Out

    $r = Docs exists Rigidbody.AddForce --versions "$Line,latest"
    Check "exists finds a method on the redirected docs.unity.com pages" `
        ($r.Out -match "$([regex]::Escape($Line))\s+present" -and $r.Out -match "latest\s+present") $r.Out

    $r = Docs members Rigidbody --line $Line --kind methods
    Check "members parses the type page tables" ($r.Out -clike "*AddForce *Adds a force*") $r.Out

    $r = Docs api Object.FindObjectOfType --line $Line
    Check "obsolete member is flagged" ($r.Out -clike "*!! OBSOLETE*") $r.Out
    Check "obsolete message names the replacement" `
        ($r.Out -clike "*FindFirstObjectByType*") $r.Out
    Check "obsolete marker is not doubled" ($r.Out -notlike "*OBSOLETE  Obsolete*") $r.Out

    $r = Docs api Object.FindFirstObjectByType --line $Line
    Check "the replacement itself is not obsolete" ($r.Out -notlike "*OBSOLETE*") $r.Out

    $r = Docs api Physics.Raycast --line $Line
    Check "code sample is withheld by default" `
        ($r.Out -clike "*add --example*") $r.Out
    $r = Docs api Physics.Raycast --line $Line --example
    Check "--example emits the C# sample" ($r.Out -clike "*using UnityEngine;*") $r.Out

    $r = Docs api NoSuchType.NoSuchMember --line $Line
    Check "unknown symbol exits 3" ($r.Exit -eq 3) $r.Out
    Check "unknown symbol says not found" ($r.Out -clike "*not found*") $r.Out
}

# --------------------------------------------------------------------------- #
if (-not $Offline) {
    Section "version awareness"

    $r = Docs exists Rigidbody.velocity --versions "$OldLine,$Line"
    Check "exists reports the old line as present" `
        ($r.Out -match "$([regex]::Escape($OldLine))\s+present") $r.Out
    Check "exists reports the new line as missing" `
        ($r.Out -match "$([regex]::Escape($Line))\s+MISSING") $r.Out

    $r = Docs api Rigidbody.velocity --line $OldLine
    Check "removed member still resolves on the old line" ($r.Exit -eq 0) $r.Out

    $r = Docs api Rigidbody.velocity --line $Line
    Check "removed member exits 3 on the new line" ($r.Exit -eq 3) $r.Out

    $r = Docs exists Object.FindObjectOfType --versions $Line
    Check "exists surfaces the obsolete state" ($r.Out -clike "*OBSOLETE*") $r.Out

    $r = Docs exists Totally.Bogus.Symbol --versions $Line
    Check "exists on a bogus symbol exits 3" ($r.Exit -eq 3) $r.Out
}

# --------------------------------------------------------------------------- #
if (-not $Offline) {
    Section "output contracts"

    $r = Docs api Vector3.normalized --line $Line --format json
    $json = $null
    try { $json = $r.Out | ConvertFrom-Json } catch { }
    Check "api --format json parses" ($null -ne $json) $r.Out
    if ($json) {
        Check "api json carries slug and url" `
            ($json.slug -eq "Vector3-normalized" -and $json.url -like "http*") $r.Out
        Check "api json carries the overload list" ($null -ne $json.overloads) $r.Out
        Check "api json description has no stray carriage returns" `
            ($json.overloads[0].description -notmatch "`r") "description contained CR"
    }
}

# --------------------------------------------------------------------------- #
if (-not $Offline) {
    Section "index build"

    $r = Indexer build $Line
    Check "build succeeds" ($r.Exit -eq 0) $r.Out

    # counts come from status, not from the build output, so a -Keep rerun (which
    # reports "fresh" and rebuilds nothing) asserts the same numbers
    $st = Indexer status
    $apiRows = 0
    if ($st.Out -match "api rows\s+(\d+)") { $apiRows = [int]$Matches[1] }
    Check "ScriptReference index has >30k pages" ($apiRows -gt 30000) "got $apiRows`n$($st.Out)"
    $chunks = 0
    if ($st.Out -match "manual chunks\s+(\d+)") { $chunks = [int]$Matches[1] }
    Check "Manual index has >90k paragraphs" ($chunks -gt 90000) "got $chunks`n$($st.Out)"
    Check "status lists the built line" ($st.Out -clike "*api:$Line*") $st.Out
}

# --------------------------------------------------------------------------- #
Section "index-backed search"

$r = Docs search "raycast against colliders" --line $Line --max-hits 6
Check "search finds Physics.Raycast" ($r.Out -clike "*Physics.Raycast*") $r.Out
Check "search prints the API section" ($r.Out -clike "*API*ScriptReference*") $r.Out

$r = Docs search "instantiate prefab at position" --line $Line --max-hits 4
Check "search surfaces Object.Instantiate despite extra words" `
    ($r.Out -clike "*Object.Instantiate*") $r.Out

$r = Docs search "navmesh agent set destination" --line $Line --max-hits 6
Check "CamelCase symbols are reachable from split words" `
    ($r.Out -clike "*NavMeshAgent.SetDestination*") $r.Out

$r = Docs search "qzzxwv plmokn wsxedcrfv" --line $Line
Check "no hits exits 3" ($r.Exit -eq 3) $r.Out

$r = Docs manual "build your application for android" --line $Line --max-hits 4
Check "manual finds the Android build page" `
    ($r.Out -clike "*android-BuildProcess*") $r.Out

$r = Docs manual "bake navmesh at runtime" --line $Line --max-hits 3
Check "manual returns paragraph excerpts" ($r.Out -clike "*<<*>>*") $r.Out

$r = Docs api rigidbody.addforce --line $Line
Check "symbol lookup is case-insensitive" ($r.Exit -eq 0) $r.Out
Check "and reports the correct casing" ($r.Out -clike "*Rigidbody.AddForce*") $r.Out

$r = Docs api AddForce --line $Line
Check "bare member name is reported as ambiguous" ($r.Out -clike "*ambiguous*") $r.Out
Check "ambiguous lists the declaring types" `
    ($r.Out -clike "*Rigidbody.AddForce*" -and $r.Out -clike "*Rigidbody2D.AddForce*") $r.Out

$r = Docs search "raycast" --line $Line --no-build
Check "--no-build answers from the index alone" ($r.Exit -eq 0) $r.Out

# --------------------------------------------------------------------------- #
Section "members"

$r = Docs members Rigidbody --line $Line --filter velocity
Check "members finds linearVelocity" ($r.Out -clike "*linearVelocity*") $r.Out
Check "member summaries are parsed" ($r.Out -clike "*angular velocity vector*") $r.Out
Check "inherited members are hidden by default" `
    ($r.Out -clike "*inherited members hidden*") $r.Out

$r = Docs members Rigidbody --line $Line --inherited --filter transform
Check "--inherited exposes inherited members" ($r.Out -clike "*Inherited*") $r.Out
Check "and transform is among them" ($r.Out -clike "*transform*") $r.Out

$r = Docs members Rigidbody --line $Line --kind properties --filter angular
Check "--kind picks a single section" `
    ($r.Out -clike "*angularVelocity*" -and $r.Out -notlike "*Public Methods*") $r.Out

$r = Docs members Rigidbody --line $Line
Check "members groups methods separately" ($r.Out -clike "*Public Methods*") $r.Out

# --------------------------------------------------------------------------- #
if (-not $Offline) {
    Section "package docs"

    $r = Docs pkg urp "ScriptableRenderPass" --line $Line --max-hits 3
    Check "urp alias resolves to the package" `
        ($r.Out -clike "*com.unity.render-pipelines.universal@*") $r.Out
    Check "package doc version is a major.minor" `
        ($r.Out -match "com\.unity\.render-pipelines\.universal@\d+\.\d+") $r.Out
    Check "the declaring class outranks its subclasses" `
        ($r.Out -match "Class ScriptableRenderPass") $r.Out

    $r = Docs pkg input "InputAction performed callback" --project $fixture --max-hits 3
    Check "project lock file pins the package doc version" `
        ($r.Out -clike "*com.unity.inputsystem@1.14*") $r.Out

    $r = Docs pkg navigation "bake navmesh at runtime" --line $Line --max-hits 3
    Check "navigation package answers what the Manual no longer covers" `
        ($r.Out -clike "*NavMeshSurface*") $r.Out

    $r = Docs pkg --project $fixture
    Check "pkg with no arguments lists the project packages" `
        ($r.Out -clike "*com.unity.ai.navigation*" -and $r.Out -clike "*com.unity.inputsystem*") $r.Out
}

# --------------------------------------------------------------------------- #
Write-Host ""
if (-not $Keep) {
    Remove-Item $cache -Recurse -Force -ErrorAction SilentlyContinue
    Write-Host "test index removed (use -Keep to keep it for -Offline runs)"
} else {
    Write-Host "test index kept at $cache"
}

Write-Host ""
Write-Host ("$script:pass passed, $script:fail failed") `
    -ForegroundColor $(if ($script:fail) { "Red" } else { "Green" })
if ($script:fail) {
    foreach ($f in $script:failed) { Write-Host "  - $f" -ForegroundColor Red }
    exit 1
}
exit 0

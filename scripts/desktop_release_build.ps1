#Requires -Version 5.1
<#
.SYNOPSIS
  One-shot desktop release build for Familiar Studio.

.DESCRIPTION
  Encodes the slow loop from docs/windows-desktop-dev.md plus the two lessons
  BUILD-LEDGER recorded the hard way:

  1. The app must not be running while its files are replaced - a live
     FamiliarStudioBackend holds win-unpacked and the mirror step dies with
     EBUSY (ledger 09-04 15:05).
  2. omnigent/_build_info.py is written by setup.py's build_py, not by the
     PyInstaller path - a stale stamp once shipped inside a fresh build
     (ledger 09-04 12:49). This script regenerates the stamp FIRST and
     verifies the frozen artifact carries HEAD's SHA afterwards.

  Run it from PowerShell with the native PATH: the pnpm lookup here expects
  the Windows PATH shape, which Git Bash mangles into a colon-separated form
  the cmd.exe shim never finds (ledger 09-04 16:24).

  Steps: preflight -> stamp regen -> web bundle -> PyInstaller backend ->
  robocopy mirror into win-unpacked -> stamp verification -> ledger row text.
  -IncludeInstaller switches to the full electron-builder path
  (pnpm --filter familiar-studio-desktop-electron run build:win), which rebuilds web and backend
  internally and produces the NSIS installer plus a fresh win-unpacked.

  Smoke (launch-token /v1/info check) stays a manual step by design: it needs
  the packaged launch flow, and this script never starts the app for you.

.PARAMETER RepoRoot
  Canonical checkout to build from. Default C:\FamiliarStudio-build.

.PARAMETER IncludeInstaller
  Build the NSIS installer via electron-builder instead of the fast
  unpacked-only loop.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\desktop_release_build.ps1
#>
param(
    [string]$RepoRoot = "C:\FamiliarStudio-build",
    [switch]$IncludeInstaller,
    [switch]$UnsignedEngineeringBuild
)

$ErrorActionPreference = "Stop"

function Fail([string]$Message) { throw "desktop_release_build: $Message" }
function Step([string]$Message) { Write-Host "== $Message" -ForegroundColor Cyan }

function Invoke-Native([scriptblock]$Block) {
    # PowerShell 5.1 turns the first stderr line of a native command into a
    # terminating NativeCommandError under $ErrorActionPreference = "Stop"
    # (uv prints "Using CPython ..." to stderr; corepack warns there too).
    # Run the call with errors non-terminating and decide on the exit code.
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        # Stream the output to the host instead of the pipeline: the return
        # value must be exactly $LASTEXITCODE, otherwise a caller comparing
        # "$rc -ne 0" gets an array of output lines, which is always truthy.
        & $Block | Out-Host
        return $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previous
    }
}

# ── Preflight ────────────────────────────────────────────────────

Step "Preflight"
if (-not (Test-Path (Join-Path $RepoRoot "omnigent"))) {
    Fail "RepoRoot $RepoRoot does not look like the product checkout."
}
Set-Location $RepoRoot

$head = (git rev-parse HEAD).Trim()
if (-not $head) { Fail "git rev-parse HEAD returned nothing." }
$branch = (git rev-parse --abbrev-ref HEAD).Trim()
if ($branch -ne "fix/windows-personal-release") {
    Write-Warning "Building from branch '$branch', not fix/windows-personal-release."
}

$dirtyCount = @(git status --porcelain).Count
if ($dirtyCount -gt 0) {
    Fail "Working tree has $dirtyCount dirty entries; commit the reviewed source before building."
}
if ($UnsignedEngineeringBuild) {
    $env:FAMILIAR_UNSIGNED_ENGINEERING = '1'
    Write-Warning 'UNSIGNED ENGINEERING BUILD. Not a beta/release candidate.'
} else {
    Remove-Item Env:FAMILIAR_UNSIGNED_ENGINEERING -ErrorAction SilentlyContinue
    if (-not $env:FAMILIAR_SIGN_PUBLISHER -or $env:FAMILIAR_SIGN_CERT_SHA1 -notmatch '^[a-fA-F0-9]{40}$') {
        Fail 'Trusted signing certificate and publisher are required for a release build.'
    }
}

$script:PnpmArgs = @()
if (Get-Command pnpm -ErrorAction SilentlyContinue) {
    $script:PnpmExe = "pnpm"
}
elseif (Get-Command corepack -ErrorAction SilentlyContinue) {
    # No pnpm shim on PATH: enabling corepack shims needs admin rights on
    # C:\Program Files\nodejs (ledger 09-04 12:49). Corepack resolves the
    # pinned pnpm from its local cache, so route through it instead.
    $script:PnpmExe = "corepack"
    $script:PnpmArgs = @("pnpm")
}
else {
    Fail "neither pnpm nor corepack is on this shell's PATH. Run this script from PowerShell with the native PATH (ledger 09-04 16:24)."
}
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Fail "uv is not on this shell's PATH."
}

$listener = Get-NetTCPConnection -LocalPort 16767 -State Listen -ErrorAction SilentlyContinue
if ($listener) {
    Fail "port 16767 is listening (PID $($listener.OwningProcess[0])). Close Familiar Studio first - a live backend holds win-unpacked and the mirror step dies with EBUSY (ledger 09-04 15:05)."
}

Step "HEAD $head on $branch"

# ── Stamp regeneration (before any build) ────────────────────────

Step "Regenerating omnigent/_build_info.py at HEAD"
# Run setup.py on the build venv's python directly. `uv run` would inspect
# the default .venv first and try to repair it even under --no-sync; this
# machine's .venv carries a WSL-made lib64 symlink Windows cannot remove
# (os error 5, live run 09-04). The build venv is the documented build
# environment and has setuptools already.
$buildPython = Join-Path $RepoRoot ".venv-win-electron\Scripts\python.exe"
if (-not (Test-Path $buildPython)) {
    Fail "build venv python not found at $buildPython - create it once with UV_PROJECT_ENVIRONMENT=.venv-win-electron uv sync (docs/windows-desktop-dev.md)."
}
$env:OMNIGENT_SKIP_WEB_UI = "true"
try {
    $rc = Invoke-Native { & $buildPython setup.py build_py }
    if ($rc -ne 0) { Fail "setup.py build_py failed (exit $rc)." }
}
finally {
    Remove-Item Env:OMNIGENT_SKIP_WEB_UI -ErrorAction SilentlyContinue
}

$stampPath = Join-Path $RepoRoot "omnigent\_build_info.py"
if (-not (Test-Path $stampPath)) { Fail "stamp file $stampPath was not written." }
$stampText = Get-Content $stampPath -Raw
$stampMatch = [regex]::Match($stampText, "COMMIT_SHA: str = '([0-9a-f]*)'")
if (-not $stampMatch.Success) { Fail "stamp file has no COMMIT_SHA line." }
$stampSha = $stampMatch.Groups[1].Value
if (-not $stampSha) { Fail "stamp COMMIT_SHA is empty - git metadata was unavailable to setup.py; aborting instead of shipping a blank provenance." }
if ($stampSha -ne $head) {
    Fail "stamp is stale: COMMIT_SHA=$stampSha but HEAD=$head. Do not build over a stale stamp (ledger 09-04 12:49)."
}

# ── Build ────────────────────────────────────────────────────────

if ($IncludeInstaller) {
    Step "NSIS installer via electron-builder (rebuilds web and backend internally)"
    $rc = Invoke-Native { & $PnpmExe @PnpmArgs --filter familiar-studio-desktop-electron run build:win }
    if ($rc -ne 0) { Fail "build:win failed (exit $rc)." }
}
else {
    Step "Building web bundle"
    $rc = Invoke-Native { & $PnpmExe @PnpmArgs --dir web run build }
    if ($rc -ne 0) { Fail "web build failed (exit $rc)." }

    Step "Freezing backend with PyInstaller (UV_PROJECT_ENVIRONMENT=.venv-win-electron)"
    $env:UV_PROJECT_ENVIRONMENT = Join-Path $RepoRoot ".venv-win-electron"
    try {
        $rc = Invoke-Native {
            uv run --project $RepoRoot --with pyinstaller python -m PyInstaller `
                --noconfirm --clean --onedir --name FamiliarStudioBackend `
                --distpath (Join-Path $RepoRoot "web\electron\backend-dist") `
                --workpath (Join-Path $RepoRoot "web\electron\backend-build") `
                --specpath (Join-Path $RepoRoot "web\electron\backend-build") `
                --collect-all omnigent `
                (Join-Path $RepoRoot "scripts\desktop_backend_entry.py")
        }
        if ($rc -ne 0) { Fail "PyInstaller failed (exit $rc)." }
    }
    finally {
        Remove-Item Env:UV_PROJECT_ENVIRONMENT -ErrorAction SilentlyContinue
    }

    Step "Mirroring backend into win-unpacked"
    $mirrorSrc = Join-Path $RepoRoot "web\electron\backend-dist\FamiliarStudioBackend"
    $mirrorDst = Join-Path $RepoRoot "web\electron\dist\win-unpacked\resources\backend\FamiliarStudioBackend"
    $robocopyOutput = @(robocopy $mirrorSrc $mirrorDst /MIR)
    $robocopyExit = $LASTEXITCODE
    if ($robocopyExit -ge 8) {
        $robocopyOutput | Select-Object -Last 20 | Write-Host
        Fail "robocopy failed with exit $robocopyExit."
    }
    Write-Host "robocopy exit $robocopyExit (0-7 mean success)."
}

# ── Verification: the frozen artifact carries HEAD ───────────────

Step "Verifying the frozen stamp matches HEAD"
$verifiedCount = 0
$stampCandidates = @(
    (Join-Path $RepoRoot "web\electron\backend-dist\FamiliarStudioBackend\_internal\omnigent\_build_info.py"),
    (Join-Path $RepoRoot "web\electron\dist\win-unpacked\resources\backend\FamiliarStudioBackend\_internal\omnigent\_build_info.py")
)
foreach ($candidate in $stampCandidates) {
    if (-not (Test-Path $candidate)) {
        Write-Warning "expected artifact not found: $candidate"
        continue
    }
    $built = [regex]::Match((Get-Content $candidate -Raw), "COMMIT_SHA: str = '([0-9a-f]*)'").Groups[1].Value
    if ($built -ne $head) {
        Fail "frozen artifact stamp mismatch: $candidate has '$built', expected '$head'."
    }
    Write-Host "OK $candidate"
    $verifiedCount++
}

if ($verifiedCount -eq 0) {
    Fail "neither expected artifact was found - nothing was verified; refusing to report a successful build."
}

# ── Ledger row text ──────────────────────────────────────────────

if (-not $UnsignedEngineeringBuild) {
    $verifyPaths = @(
        (Join-Path $RepoRoot 'web\electron\dist\win-unpacked\Familiar Studio.exe'),
        (Join-Path $RepoRoot 'web\electron\dist\win-unpacked\resources\backend\FamiliarStudioBackend\FamiliarStudioBackend.exe')
    )
    if ($IncludeInstaller) {
        $installers = @(Get-ChildItem (Join-Path $RepoRoot 'web\electron\dist') -Filter '*.exe' -File)
        if ($installers.Count -ne 1) { Fail 'Expected exactly one installer artifact for signature verification.' }
        $verifyPaths += $installers[0].FullName
    }
    & (Join-Path $RepoRoot 'scripts\verify_windows_signatures.ps1') -Paths $verifyPaths
}

$now = Get-Date -Format "MM-dd HH:mm"
Step "Done. Ledger row skeleton (fill the 'what went in' and gates columns):"
Write-Host "| $now | ``$head`` | <what went in> | <exact gate commands and results> | exe <hash or exe timestamp>, ``_build_info`` = ``$head`` | smoke pending: FamiliarStudioBackend.exe launch-token /v1/info.build_commit must equal ``$head`` | <receipt reference> | no |"
Write-Host "Smoke reminder: launch the app, then confirm GET /v1/info -> build_commit == $head before declaring the build delivered."
# The API answering is not the app opening. On 2026-09-11 a build shipped
# with /health and /v1/info green while the site root 404d, so the desktop
# Connect screen could not load the server at all. Check the front door too.
Write-Host "Smoke reminder: also confirm GET / returns 200 text/html (the SPA shell) - a green /v1/info does not prove the UI opens."

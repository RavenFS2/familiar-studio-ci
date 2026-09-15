<#
.SYNOPSIS
Launch Familiar Studio against the WSL server, with no second backend.

.DESCRIPTION
The packaged app always starts a bundled backend of its own and cannot be told
not to: `main.js` spawns it unconditionally under `app.isPackaged` on Windows,
and quits if it fails. Switching that app to the WSL server therefore leaves
two backends running — one serving you, one idling with its own database.

Run the shell UNPACKAGED instead and there is no second backend at all: the
same `main.js` only spawns one when packaged, so unpackaged it just connects to
the saved server. `app.setName("Familiar Studio")` runs before any userData
lookup, so this shell reads the SAME settings.json as the packaged app and
therefore the same saved server.

This script is the whole launch: it brings the WSL server up if it is not
already listening, then opens the shell on it.

What you give up versus the packaged app: auto-update, and the app identity
electron-builder stamps in. What you keep: the same UI, the same settings, the
same window behaviour — and one backend instead of two.

.PARAMETER Port
Port the WSL server serves on. Defaults to 16777.

.PARAMETER Distro
WSL distribution name. Defaults to Ubuntu.

.EXAMPLE
pwsh -File scripts\familiar-studio.ps1
Starts the server if needed and opens the app on it.
#>
[CmdletBinding()]
param(
    [int]$Port = 16777,
    [string]$Distro = "Ubuntu"
)

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
$electronDir = Join-Path $repoRoot "web\electron"
# The real binary, not the .bin shim. Under pnpm the shim resolves into the
# content-addressed store, where this project's copy of the 230MB electron.exe
# is not unpacked -- the shim then decides Electron is missing and tries to
# DOWNLOAD it at launch, which fails and opens an error window instead of the
# app. The dist binary next to the package is the one that is actually here.
$electronBin = Join-Path $electronDir "node_modules\electron\dist\electron.exe"
if (-not (Test-Path $electronBin)) {
    $electronBin = Join-Path $electronDir "node_modules\.bin\electron.cmd"
}

if (-not (Test-Path $electronBin)) {
    throw "Electron is not installed. Run: pnpm --dir '$electronDir' install"
}

# Bring the server up if nothing is listening. Started hidden and detached so
# it outlives this launcher — closing the app window must not take the server
# with it, and there is no console window to leave lying around.
$serverUp = $false
try {
    $serverUp = (Invoke-WebRequest -Uri "http://127.0.0.1:$Port/" -UseBasicParsing -TimeoutSec 3).StatusCode -eq 200
} catch {
    # Not listening yet, which just means we start it below.
}

if (-not $serverUp) {
    Write-Host "Starting the Familiar Studio server in $Distro..."
    $serverScript = Join-Path $PSScriptRoot "wsl-server.ps1"
    Start-Process -FilePath "pwsh" `
        -ArgumentList @("-NoProfile", "-WindowStyle", "Hidden", "-File", $serverScript, "-Port", $Port, "-Distro", $Distro) `
        -WindowStyle Hidden

    # The server needs a moment to bind; the shell would otherwise open on the
    # setup page and the user would think the server never came up.
    $deadline = (Get-Date).AddSeconds(90)
    while ((Get-Date) -lt $deadline) {
        Start-Sleep -Seconds 2
        try {
            if ((Invoke-WebRequest -Uri "http://127.0.0.1:$Port/" -UseBasicParsing -TimeoutSec 3).StatusCode -eq 200) {
                $serverUp = $true
                break
            }
        } catch {
            # Keep waiting until the deadline.
        }
    }
    if (-not $serverUp) {
        throw "The server did not answer on http://127.0.0.1:$Port within 90s. Start it by hand with scripts\wsl-server.ps1 to see why."
    }
}

Write-Host "Server ready on http://127.0.0.1:$Port — opening Familiar Studio."
Set-Location $electronDir
& $electronBin "."

<#
.SYNOPSIS
Run the Familiar Studio server inside WSL and reach it from Windows.

.DESCRIPTION
Windows cannot run the terminal-backed harnesses (claude-native, codex-native,
and the rest of the *-native family): they drive a private tmux server for
multiplexing, session persistence, scrollback and control-mode streaming, and
Windows has no tmux. Readiness reports them as `unsupported-platform` and the
picker greys them out.

Running the server itself under WSL fixes that at the root rather than working
around it: the server's own in-process host is then a Linux host, so every
harness is available, including the native ones. WSL2 forwards Windows
localhost to services listening inside the distro, so the app reaches it at
http://127.0.0.1:<Port> with no .wslconfig change and no second host to
register.

The server binds loopback INSIDE the distro on purpose. A 0.0.0.0 bind is
reachable from the distro's network and makes the server switch itself into
accounts mode (it refuses to serve a non-local interface without login);
loopback keeps it single-user and unexposed while staying reachable from
Windows through the port forward.

.PARAMETER Port
Port to serve on. Defaults to 16777 -- deliberately not the packaged app's
16767, so this server and the app's own bundled backend can coexist.

.PARAMETER Distro
WSL distribution name. Defaults to Ubuntu.

.PARAMETER Stop
Stop a server started earlier instead of starting one. The server keeps
running when the launching window goes away, so this is how you take it down
deliberately.

.PARAMETER Update
Pull the working tree's current branch into the server checkout before
starting, so the server adopts your latest commits. Without it the checkout
stays where it was -- which is the point of having it, but it also means a
commit you just made is NOT running until you ask for it.

.EXAMPLE
pwsh -File scripts\wsl-server.ps1
Starts the server and prints the URL to open in the app.
#>
[CmdletBinding()]
param(
    [int]$Port = 16777,
    [string]$Distro = "Ubuntu",
    [switch]$Stop,
    [switch]$Update
)

$ErrorActionPreference = "Stop"

# The clone's OWN venv. This is the half that actually isolates: `uv sync`
# installs the project editable, so the venv -- not the working directory --
# decides which tree the server executes. A venv synced against the working
# tree keeps running the working tree no matter where the server is started
# from, which is exactly the trap this script exists to avoid.
$venv = "/home/user/.venvs/fs-server"

$dataDir = "/home/user/.familiar-studio"

# A SEPARATE clone, never the checkout you develop in. The venv installs the
# project editable, so the server executes whatever tree it was synced against
# -- point it at the working tree and an agent editing omnigent/** is editing
# the code its own session runs on, where one bad edit takes the session down
# with the server. Update this clone deliberately (git pull) when you want the
# server to adopt your changes.
$repo = "/home/user/fs-server"

# Agent bundles registered at startup, so they show up in the picker.
$agents = @(
    "$repo/examples/fs-lead",
    "$repo/examples/fs-research",
    "$repo/examples/fs-reflector"
)

if ($Stop) {
    wsl.exe -d $Distro -u user -- bash -lc "pkill -f 'omnigent server --host 127.0.0.1 --port $Port' || true"
    Write-Host "Stopped the Familiar Studio server on port $Port (if it was running)."
    exit 0
}

# Already up? Re-running this must not start a second server on the same port.
try {
    $probe = Invoke-WebRequest -Uri "http://127.0.0.1:$Port/" -UseBasicParsing -TimeoutSec 3
    if ($probe.StatusCode -eq 200) {
        Write-Host "Familiar Studio (WSL) is already serving on http://127.0.0.1:$Port"
        exit 0
    }
} catch {
    # Nothing listening yet, which is the normal path -- fall through and start.
}

$absent = wsl.exe -d $Distro -u user -- bash -lc "test -d $repo/.git || echo absent"
if ($absent -match "absent") {
    throw "No server checkout at $repo. Create one with:`n" +
          "  wsl -d $Distro -u user -- git clone /mnt/c/FamiliarStudio-build $repo"
}

$missing = wsl.exe -d $Distro -u user -- bash -lc "test -x $venv/bin/omnigent || echo missing"
if ($missing -match "missing") {
    Write-Host "Creating the WSL environment (one-time, a few minutes)..."
    wsl.exe -d $Distro -u user -- bash -lc `
        "cd $repo && UV_PROJECT_ENVIRONMENT=$venv UV_NO_PROGRESS=1 uv sync --frozen"
}

wsl.exe -d $Distro -u user -- bash -lc "mkdir -p $dataDir/artifacts"

if ($Update) {
    # Pull whatever branch the working tree is on right now, so "adopt my
    # changes" is one command rather than a git incantation to remember.
    $branch = (git -C C:\FamiliarStudio-build rev-parse --abbrev-ref HEAD).Trim()
    Write-Host "Updating the server checkout to $branch..."
    wsl.exe -d $Distro -u user -- bash -lc `
        "cd $repo && git fetch --quiet origin $branch && git reset --hard --quiet FETCH_HEAD && git log --oneline -1"
}

# The web bundle is a build artifact and gitignored, so `git pull` never brings
# it and a fresh clone has none. Refresh it on EVERY start, not just when it is
# missing: a stale bundle is the worse failure -- the server comes up fine and
# silently serves the previous frontend, so a rebuilt UI looks like it did
# nothing. Only the Python side needs true isolation; a broken SPA cannot take
# the backend down with it, while a broken import can.
$uiSrc = "/mnt/c/FamiliarStudio-build/omnigent/server/static/web-ui"
Write-Host "Refreshing the web bundle in the server checkout..."
wsl.exe -d $Distro -u user -- bash -lc `
    "mkdir -p '$repo/omnigent/server/static' && rm -rf '$repo/omnigent/server/static/web-ui' && cp -r '$uiSrc' '$repo/omnigent/server/static/'"

Write-Host "Starting Familiar Studio server in $Distro on port $Port..."
Write-Host "Open http://127.0.0.1:$Port in the app (Server -> Change Server...)."
Write-Host "Ctrl-C stops it here; if it outlives this window, use -Stop."

# One line on purpose. A here-string would carry this file's CRLF endings into
# bash, where the CR lands before each backslash and kills the continuation --
# the arguments then arrive mangled and `omnigent server` rejects them.
# `exec` so Ctrl-C reaches the server rather than the wrapping shell.
$agentArgs = ($agents | ForEach-Object { "--agent '$_'" }) -join " "
# The cloud provider takes its key by REFERENCE from the environment; the key
# itself stays in the secret store and never appears on a command line. Set the
# reference only when that secret actually exists -- resolve_secret fails loud
# on a dangling reference, so hardcoding it would stop the server from starting
# on a machine that has no Jules key.
$probe = "$venv/bin/python -c 'import sys;from omnigent.onboarding import secrets;sys.exit(0 if secrets.load_secret(sys.argv[1]) else 1)' jules >/dev/null 2>&1 && echo present"
$julesPrefix = ""
if ((wsl.exe -d $Distro -u user -- bash -lc $probe) -match "present") {
    $julesPrefix = "export OMNIGENT_JULES_API_KEY_REF=keychain:jules && "
    Write-Host "Jules key found; the cloud provider will start configured."
}

$cmd = "cd $repo && ${julesPrefix}exec $venv/bin/omnigent server --host 127.0.0.1 --port $Port --database-uri 'sqlite:///$dataDir/chat.db' --artifact-location $dataDir/artifacts --no-open --desktop-self-host $agentArgs"
wsl.exe -d $Distro -u user -- bash -lc $cmd

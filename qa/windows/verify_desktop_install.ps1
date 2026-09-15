#Requires -Version 5.1
param(
    [Parameter(Mandatory=$true)][string]$CandidateInstaller,
    [Parameter(Mandatory=$true)][string]$PreviousInstaller,
    [Parameter(Mandatory=$true)][string]$ExpectedCandidateCommit,
    [Parameter(Mandatory=$true)][string]$ExpectedPreviousCommit,
    [Parameter(Mandatory=$true)][string]$EvidenceDirectory,
    [switch]$HostedRunner
)
$ErrorActionPreference = 'Stop'
# Never run destructive installer QA in a developer's primary profile.
if (-not $HostedRunner -or $env:GITHUB_ACTIONS -ne 'true' -or
    $env:RUNNER_ENVIRONMENT -ne 'github-hosted' -or $env:RUNNER_OS -ne 'Windows') {
    throw 'Installer lifecycle QA requires an isolated GitHub-hosted Windows runner.'
}
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).ProviderPath
$installRoot = Join-Path $env:LOCALAPPDATA 'Programs\Familiar Studio QA'
$storeRoot = Join-Path $env:APPDATA 'Familiar Studio'
$evidence = [IO.Path]::GetFullPath($EvidenceDirectory)
if ((Test-Path -LiteralPath $installRoot) -or (Test-Path -LiteralPath $storeRoot)) {
    throw 'Installer QA requires a fresh profile with no existing Familiar Studio installation/data.'
}
New-Item -ItemType Directory -Path $evidence -Force | Out-Null
$steps = [System.Collections.Generic.List[object]]::new()
$exe = Join-Path $installRoot 'Familiar Studio.exe'
$backend = Join-Path $installRoot 'resources\backend\FamiliarStudioBackend\FamiliarStudioBackend.exe'
$uninstaller = Join-Path $installRoot 'Uninstall Familiar Studio.exe'

function Record($Name, $Details) {
    $steps.Add([pscustomobject]@{step=$Name;utc=[DateTime]::UtcNow.ToString('o');details=$Details})
    $steps | ConvertTo-Json -Depth 8 | Set-Content (Join-Path $evidence 'installer-steps.json') -Encoding UTF8
}
function Run-Installer([string]$Path, [string[]]$Arguments, [int]$Timeout=120) {
    $process = Start-Process -FilePath $Path -ArgumentList $Arguments -PassThru -WindowStyle Hidden
    if (-not $process.WaitForExit($Timeout * 1000)) {
        Stop-Process -Id $process.Id -ErrorAction SilentlyContinue
        throw 'Installer process exceeded its bounded deadline.'
    }
    $process.Refresh()
    return $process.ExitCode
}
. (Join-Path $PSScriptRoot 'stop_owned_process_tree.ps1')
function Stop-OwnedApp {
    Stop-OwnedProcessTree -RootDirectory $installRoot
}
function Verify-Signatures([string[]]$Paths) {
    & (Join-Path $repo 'scripts\verify_windows_signatures.ps1') -Paths $Paths | Out-Host
}
function Verify-Protocols([switch]$Legacy) {
    $protocols = @{}
    foreach ($scheme in @('familiarstudio')) {
        $key = Get-Item -LiteralPath "HKCU:\Software\Classes\$scheme\shell\open\command"
        $command = $key.GetValue('')
        if (-not $command.StartsWith('"' + $exe + '"', [StringComparison]::OrdinalIgnoreCase)) {
            throw "Protocol $scheme does not point to the installed executable."
        }
        $protocols[$scheme] = $command
    }
    $upstream = Get-Item -LiteralPath 'HKCU:\Software\Classes\omnigent\shell\open\command'
    if (-not $Legacy -and $upstream.GetValue('') -cne $foreignCommand) {
        throw 'Candidate install/launch replaced the upstream protocol handler.'
    }
    $protocols['omnigent'] = $upstream.GetValue('')
    return $protocols
}
function Install([string]$Path, [switch]$Legacy) {
    Verify-Signatures @($Path)
    $code = Run-Installer $Path @('/S', '/currentuser', "/D=$installRoot")
    if ($code -ne 0) { throw "Installer failed with exit code $code" }
    if (-not (Test-Path -LiteralPath $exe)) { throw 'Installed desktop executable is missing.' }
    Verify-Signatures @($exe, $backend, $uninstaller)
    # The historical installer registers links only on first application launch.
    $protocols = $(if ($Legacy) { @{verification='after historical first launch'} } else { Verify-Protocols })
    if (Test-Path -LiteralPath (Join-Path $installRoot 'resources\app-update.yml')) {
        throw 'An upstream update configuration was packaged.'
    }
    $signatures = @($exe, $backend, $uninstaller | ForEach-Object {
        $signature = Get-AuthenticodeSignature -LiteralPath $_
        @{path=$_;status=$signature.Status.ToString();publisher=$signature.SignerCertificate.Subject;thumbprint=$signature.SignerCertificate.Thumbprint;timestamp=$signature.TimeStamperCertificate.Thumbprint;sha256=(Get-FileHash -LiteralPath $_ -Algorithm SHA256).Hash}
    })
    return @{protocols=$protocols;signatures=$signatures;version=[Diagnostics.FileVersionInfo]::GetVersionInfo($exe).ProductVersion}
}
function Launch([string]$Commit) {
    if (Get-NetTCPConnection -LocalPort 16767 -State Listen -ErrorAction SilentlyContinue) {
        throw 'Unexpected listener before isolated application launch.'
    }
    $null = Start-Process -FilePath $exe -ArgumentList '--disable-gpu' -PassThru -WindowStyle Hidden
    $deadline = (Get-Date).AddSeconds(120)
    $info = $null
    do {
        try { $info = Invoke-RestMethod 'http://127.0.0.1:16767/v1/info' -TimeoutSec 2 } catch { }
        if ($info) { break }
        Start-Sleep -Milliseconds 500
    } while ((Get-Date) -lt $deadline)
    if (-not $info -or $info.build_commit -cne $Commit) { throw 'Installed live build identity mismatch.' }
    $health = Invoke-RestMethod 'http://127.0.0.1:16767/health' -TimeoutSec 5
    Record 'launch' @{commit=$info.build_commit;health=$health}
    Record 'launched-protocols' (Verify-Protocols -Legacy:($Commit -eq $ExpectedPreviousCommit))
    Stop-OwnedApp
}
function Snapshot-Store {
    $result = @{}
    foreach ($relative in @('backend\chat.db','backend\config\config.yaml','backend\config\qa-preservation.txt','qa-preservation.txt')) {
        $path = Join-Path $storeRoot $relative
        $result[$relative] = (Get-FileHash -LiteralPath $path -Algorithm SHA256).Hash
    }
    return $result
}
function Assert-Store($Expected) {
    $actual = Snapshot-Store
    foreach ($key in $Expected.Keys) {
        if ($actual[$key] -cne $Expected[$key]) { throw "Store/config changed during installer operation: $key" }
    }
    return $actual
}
function Uninstall([hashtable]$PreservedProtocols=@{}) {
    Verify-Signatures @($uninstaller)
    $code = Run-Installer $uninstaller @('/S')
    if ($code -ne 0) { throw "Uninstaller failed with exit code $code" }
    $deadline = (Get-Date).AddSeconds(30)
    while ((Test-Path -LiteralPath $exe) -and (Get-Date) -lt $deadline) { Start-Sleep -Milliseconds 250 }
    if (Test-Path -LiteralPath $exe) { throw 'Desktop executable survived uninstall.' }
    foreach ($scheme in @('familiarstudio','omnigent')) {
        if ($PreservedProtocols.ContainsKey($scheme)) {
            $key = Get-Item -LiteralPath "HKCU:\Software\Classes\$scheme\shell\open\command"
            if ($key.GetValue('') -cne $PreservedProtocols[$scheme]) { throw "Foreign protocol handler changed: $scheme" }
        } elseif (Test-Path -LiteralPath "HKCU:\Software\Classes\$scheme") {
            throw "Protocol survived uninstall: $scheme"
        }
    }
}

try {
    $foreignCommand = '"C:\Familiar Studio QA Other Handler\handler.exe" "%1"'
    $foreignPath = 'HKCU:\Software\Classes\omnigent\shell\open\command'
    if (Test-Path -LiteralPath 'HKCU:\Software\Classes\omnigent') {
        throw 'Upstream protocol fixture requires a fresh profile.'
    }
    New-Item -Path $foreignPath -Force | Out-Null
    Set-Item -LiteralPath $foreignPath -Value $foreignCommand
    Record 'clean-install' (Install $CandidateInstaller)
    Launch $ExpectedCandidateCommit
    Uninstall @{omnigent=$foreignCommand}
    Record 'clean-uninstall' @{removed=$true}
    # Only the fresh, disposable hosted-runner profile created above is reset.
    $resolvedStore = [IO.Path]::GetFullPath($storeRoot)
    $expectedStore = [IO.Path]::GetFullPath((Join-Path $env:APPDATA 'Familiar Studio'))
    if ($resolvedStore -cne $expectedStore -or $resolvedStore -eq [IO.Path]::GetPathRoot($resolvedStore)) {
        throw 'Refusing an unconfined disposable-store reset.'
    }
    Remove-Item -LiteralPath $resolvedStore -Recurse -Force
    Record 'previous-install' (Install $PreviousInstaller -Legacy)
    Launch $ExpectedPreviousCommit
    # Restore the upstream fixture after the historical build's known takeover.
    Set-Item -LiteralPath $foreignPath -Value $foreignCommand
    New-Item -ItemType Directory -Path (Join-Path $storeRoot 'backend\config') -Force | Out-Null
    'Personal installation preservation fixture' | Set-Content (Join-Path $storeRoot 'qa-preservation.txt') -Encoding UTF8
    'Configuration preservation fixture' | Set-Content (Join-Path $storeRoot 'backend\config\qa-preservation.txt') -Encoding UTF8
    $configFile = Join-Path $storeRoot 'backend\config\config.yaml'
    if (-not (Test-Path -LiteralPath $configFile)) { '{} # Personal installer fixture' | Set-Content $configFile -Encoding UTF8 }
    $before = Snapshot-Store
    Record 'upgrade' (Install $CandidateInstaller)
    Record 'upgrade-store-preserved' (Assert-Store $before)
    Launch $ExpectedCandidateCommit
    $before = Snapshot-Store
    $corrupt = Join-Path $evidence 'truncated-upgrade.exe'
    Copy-Item -LiteralPath $CandidateInstaller -Destination $corrupt
    $stream = [IO.File]::Open($corrupt, 'Open', 'Write', 'None')
    try { $stream.SetLength([long]($stream.Length / 2)) } finally { $stream.Dispose() }
    $failureCode = Run-Installer $corrupt @('/S', '/currentuser', "/D=$installRoot") 45
    if ($failureCode -eq 0) { throw 'Truncated upgrade unexpectedly reported success.' }
    Record 'failed-upgrade' @{exit_code=$failureCode;failure='truncated NSIS payload';store=(Assert-Store $before)}
    Remove-Item -LiteralPath $corrupt
    Record 'rollback' (Install $PreviousInstaller -Legacy)
    Record 'rollback-store-preserved' (Assert-Store $before)
    Launch $ExpectedPreviousCommit
    Set-Item -LiteralPath $foreignPath -Value $foreignCommand
    $before = Snapshot-Store
    # Re-upgrade after proving historical rollback so final removal tests the
    # candidate uninstaller, whose protocol cleanup is the behavior under test.
    Record 're-upgrade-after-rollback' (Install $CandidateInstaller)
    Record 're-upgrade-store-preserved' (Assert-Store $before)
    Launch $ExpectedCandidateCommit
    Uninstall @{omnigent=$foreignCommand}
    Record 'foreign-protocol-handler-preserved' @{scheme='omnigent';command=$foreignCommand}
    # Remove only this controlled foreign-handler fixture after exact comparison.
    $foreignKey = Get-Item -LiteralPath 'HKCU:\Software\Classes\omnigent\shell\open\command'
    if ($foreignKey.GetValue('') -cne $foreignCommand) { throw 'Foreign fixture ownership changed.' }
    Remove-Item -LiteralPath 'HKCU:\Software\Classes\omnigent' -Recurse
    Record 'uninstall-store-preserved' (Assert-Store $before)
    Record 'complete' @{passed=$true;trust='personal certificate in disposable profile';candidate_sha256=(Get-FileHash $CandidateInstaller -Algorithm SHA256).Hash}
} finally {
    Stop-OwnedApp
}

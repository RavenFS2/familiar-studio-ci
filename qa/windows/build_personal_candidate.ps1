#Requires -Version 5.1
param(
    [Parameter(Mandatory=$true)][string]$PreviousRoot,
    [Parameter(Mandatory=$true)][string]$OutputDirectory
)
$ErrorActionPreference = 'Stop'
if ($env:GITHUB_ACTIONS -ne 'true' -or $env:RUNNER_ENVIRONMENT -ne 'github-hosted' -or $env:RUNNER_OS -ne 'Windows') {
    throw 'Personal candidate CI builds require an isolated GitHub-hosted Windows runner.'
}
$candidateRoot = (Resolve-Path (Join-Path $PSScriptRoot '..\..')).ProviderPath
$previousRootPath = (Resolve-Path -LiteralPath $PreviousRoot).ProviderPath
$output = [IO.Path]::GetFullPath($OutputDirectory)
New-Item -ItemType Directory -Path $output -Force | Out-Null
Write-Host 'Preparing the disposable runner signing identity (120 second limit).'
$certificateJob = Start-Job -ArgumentList $output -ScriptBlock {
    param($OutputPath)
    $ErrorActionPreference = 'Stop'
    Write-Host 'Creating a non-exportable software signing key.'
    $cert = New-SelfSignedCertificate -Type CodeSigningCert -Subject 'CN=Familiar Studio Personal Developer' `
        -FriendlyName 'Familiar Studio isolated personal candidate' -CertStoreLocation 'Cert:\CurrentUser\My' `
        -Provider 'Microsoft Software Key Storage Provider' -KeyProtection None `
        -KeyExportPolicy NonExportable -KeyLength 3072 -HashAlgorithm SHA256 `
        -NotBefore (Get-Date).AddMinutes(-15) -NotAfter (Get-Date).AddYears(1)
    $publicPath = Join-Path $OutputPath 'personal-publisher.cer'
    [IO.File]::WriteAllBytes($publicPath, $cert.RawData)
    # The hosted VM is disposable and elevated. Machine-root import avoids the
    # interactive CurrentUser root-store trust dialog in unattended Windows CI.
    Write-Host 'Trusting the public certificate in the disposable machine store.'
    & certutil.exe -f -addstore Root $publicPath | Out-Host
    if ($LASTEXITCODE -ne 0) { throw "Certificate trust import failed: $LASTEXITCODE" }
    if (-not (Test-Path "Cert:\LocalMachine\Root\$($cert.Thumbprint)")) {
        throw 'Imported signing certificate is missing from the disposable root store.'
    }
    $cert.Thumbprint
}
try {
    if (-not (Wait-Job $certificateJob -Timeout 120)) {
        Receive-Job $certificateJob | Out-Host
        throw 'Signing identity preparation exceeded 120 seconds.'
    }
    $thumbprint = Receive-Job $certificateJob -ErrorAction Stop
    if ($certificateJob.State -ne 'Completed') { throw 'Signing identity preparation failed.' }
    $certificate = Get-Item "Cert:\CurrentUser\My\$thumbprint"
} finally {
    Stop-Job $certificateJob
    Remove-Job $certificateJob
}
Write-Host "Signing identity ready: $($certificate.Thumbprint)"
$env:FAMILIAR_SIGN_CERT_SHA1 = $certificate.Thumbprint
$env:FAMILIAR_SIGN_PUBLISHER = $certificate.Subject
$env:FAMILIAR_SIGN_STORE = 'CurrentUser'
Remove-Item Env:FAMILIAR_UNSIGNED_ENGINEERING -ErrorAction SilentlyContinue
$env:OMNIGENT_SKIP_WEB_UI = 'true'
$env:UV_NO_PROGRESS = '1'

function Native([scriptblock]$Command) {
    & $Command | Out-Host
    if ($LASTEXITCODE -ne 0) { throw "Build command failed with exit code $LASTEXITCODE" }
}
function Build([string]$Root, [bool]$MirrorIdentity) {
    Write-Host "Building desktop source at $Root (mirror identity: $MirrorIdentity)."
    $previousModulePath = $env:PSModulePath
    Push-Location $Root
    try {
        # Historical signing hooks launch PS5 through Node. Let that shell
        # construct its own default module path instead of inheriting PS7's.
        Remove-Item Env:PSModulePath -ErrorAction SilentlyContinue
        $env:FAMILIAR_CI_MIRROR_BUILD = $(if ($MirrorIdentity) { '1' } else { '0' })
        $env:UV_PROJECT_ENVIRONMENT = Join-Path $Root '.venv-win32-electron'
        Native { pnpm install --frozen-lockfile }
        Native { uv sync --locked }
        Native { uv run --no-sync --with setuptools python setup.py build_py }
        Native { pnpm --filter familiar-studio-desktop-electron run build:win --publish never }
        $stamp = Get-Content -LiteralPath (Join-Path $Root 'omnigent\_build_info.py') -Raw
        $commit = [regex]::Match($stamp, "COMMIT_SHA: str = '([0-9a-f]{40})'").Groups[1].Value
        if (-not $commit) { throw 'Built package is missing its source identity.' }
        $installer = @(Get-ChildItem -LiteralPath (Join-Path $Root 'web\electron\dist') -File -Filter '*.exe')
        if ($installer.Count -ne 1) { throw 'Expected exactly one NSIS installer.' }
        return @{installer=$installer[0].FullName;commit=$commit;checkout=(git rev-parse HEAD).Trim()}
    } finally { $env:PSModulePath = $previousModulePath; Pop-Location }
}

$previous = Build $previousRootPath $false
$candidate = Build $candidateRoot $true
$packageRoot = Join-Path $candidateRoot 'web\electron\dist\win-unpacked'
$payload = @{
    desktop=(Join-Path $packageRoot 'Familiar Studio.exe')
    backend=(Join-Path $packageRoot 'resources\backend\FamiliarStudioBackend\FamiliarStudioBackend.exe')
    installer=$candidate.installer
}
$signatures = @()
foreach ($name in $payload.Keys) {
    $file = $payload[$name]
    & (Join-Path $candidateRoot 'scripts\verify_windows_signatures.ps1') -Paths @($file) | Out-Host
    $signature = Get-AuthenticodeSignature -LiteralPath $file
    $signatures += @{artifact=$name;sha256=(Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash.ToLowerInvariant();status=$signature.Status.ToString();publisher=$signature.SignerCertificate.Subject;thumbprint=$signature.SignerCertificate.Thumbprint.ToLowerInvariant();timestamp=$signature.TimeStamperCertificate.Thumbprint}
}
& (Join-Path $PSScriptRoot 'verify_desktop_install.ps1') -HostedRunner `
    -CandidateInstaller $candidate.installer -PreviousInstaller $previous.installer `
    -ExpectedCandidateCommit $candidate.commit -ExpectedPreviousCommit $previous.commit `
    -EvidenceDirectory (Join-Path $output 'install-qa')

# Publish test artifacts only: no release, updater feed, account data or private key.
Copy-Item -LiteralPath $candidate.installer -Destination (Join-Path $output 'Familiar-Studio-Personal-Setup.exe')
Compress-Archive -Path (Join-Path $packageRoot '*') -DestinationPath (Join-Path $output 'win-unpacked.zip') -CompressionLevel Optimal
$manifest = @{source_commit=$candidate.commit;mirror_commit=$candidate.checkout;previous=$previous;trust_model='personal local trust; not a public CA';publisher=$certificate.Subject;thumbprint=$certificate.Thumbprint;certificate_sha256=(Get-FileHash (Join-Path $output 'personal-publisher.cer') -Algorithm SHA256).Hash;private_key_exported=$false;signatures=$signatures;installer_qa='passed';package_sha256=(Get-FileHash (Join-Path $output 'win-unpacked.zip') -Algorithm SHA256).Hash}
$manifest | ConvertTo-Json -Depth 8 | Set-Content -LiteralPath (Join-Path $output 'personal-candidate.json') -Encoding UTF8

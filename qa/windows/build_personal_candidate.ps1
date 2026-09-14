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
$certificate = New-SelfSignedCertificate -Type CodeSigningCert -Subject 'CN=Familiar Studio Personal Developer' `
    -FriendlyName 'Familiar Studio isolated personal candidate' -CertStoreLocation 'Cert:\CurrentUser\My' `
    -KeyExportPolicy NonExportable -KeyLength 3072 -HashAlgorithm SHA256 `
    -NotBefore (Get-Date).AddMinutes(-15) -NotAfter (Get-Date).AddYears(1)
$publicCertificate = [Security.Cryptography.X509Certificates.X509Certificate2]::new($certificate.RawData)
$store = [Security.Cryptography.X509Certificates.X509Store]::new('Root', 'CurrentUser')
try { $store.Open('ReadWrite'); $store.Add($publicCertificate) } finally { $store.Close() }
[IO.File]::WriteAllBytes((Join-Path $output 'personal-publisher.cer'), $publicCertificate.RawData)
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
    Push-Location $Root
    try {
        $env:FAMILIAR_CI_MIRROR_BUILD = $(if ($MirrorIdentity) { '1' } else { '0' })
        $env:UV_PROJECT_ENVIRONMENT = Join-Path $Root '.venv-win32-electron'
        Native { pnpm install --frozen-lockfile }
        Native { uv sync --locked }
        Native { uv run --no-sync --with setuptools python setup.py build_py }
        Native { pnpm --filter familiar-studio-desktop-electron run build:win }
        $stamp = Get-Content -LiteralPath (Join-Path $Root 'omnigent\_build_info.py') -Raw
        $commit = [regex]::Match($stamp, "COMMIT_SHA: str = '([0-9a-f]{40})'").Groups[1].Value
        if (-not $commit) { throw 'Built package is missing its source identity.' }
        $installer = @(Get-ChildItem -LiteralPath (Join-Path $Root 'web\electron\dist') -File -Filter '*.exe')
        if ($installer.Count -ne 1) { throw 'Expected exactly one NSIS installer.' }
        return @{installer=$installer[0].FullName;commit=$commit;checkout=(git rev-parse HEAD).Trim()}
    } finally { Pop-Location }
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

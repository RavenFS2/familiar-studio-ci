#Requires -Version 5.1
param(
    [Parameter(Mandatory=$true)][string[]]$Paths,
    [switch]$Sign
)
$ErrorActionPreference = 'Stop'
# A Node child of pwsh can inherit PS7-only module paths when it launches PS5.
# Load this shell's own certificate provider, never a module from that search path.
Import-Module (Join-Path $PSHOME 'Modules\Microsoft.PowerShell.Security\Microsoft.PowerShell.Security.psd1') -ErrorAction Stop
$publisher = $env:FAMILIAR_SIGN_PUBLISHER
$thumbprint = $env:FAMILIAR_SIGN_CERT_SHA1
if (-not $publisher -or $thumbprint -notmatch '^[0-9a-fA-F]{40}$') {
    throw 'Expected publisher and certificate SHA1 must be configured from the Windows certificate store.'
}
$tool = Get-Command signtool.exe -ErrorAction SilentlyContinue
if ($tool) { $signToolPath = $tool.Source }
else {
    $sdkRoot = Join-Path ${env:ProgramFiles(x86)} 'Windows Kits\10\bin'
    $signToolPath = Get-ChildItem -LiteralPath $sdkRoot -Directory -ErrorAction SilentlyContinue |
        Sort-Object Name -Descending | ForEach-Object { Join-Path $_.FullName 'x64\signtool.exe' } |
        Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
}
if (-not $signToolPath) { throw 'Windows SDK signtool.exe is required.' }
if ($Sign) {
    $certPath = 'Cert:\CurrentUser\My\' + $thumbprint
    $storeArgs = @('/s', 'My')
    if ($env:FAMILIAR_SIGN_STORE -eq 'LocalMachine') {
        $certPath = 'Cert:\LocalMachine\My\' + $thumbprint
        $storeArgs += '/sm'
    } elseif ($env:FAMILIAR_SIGN_STORE -and $env:FAMILIAR_SIGN_STORE -ne 'CurrentUser') {
        throw 'FAMILIAR_SIGN_STORE must be CurrentUser or LocalMachine.'
    }
    $certificate = Get-Item -LiteralPath $certPath
    if (-not $certificate.HasPrivateKey -or $certificate.NotAfter -le (Get-Date) -or
        $certificate.NotBefore -gt (Get-Date) -or $certificate.Subject -cne $publisher) {
        throw 'Signing certificate identity, validity or private-key access is invalid.'
    }
}
foreach ($file in $Paths) {
    $resolved = (Resolve-Path -LiteralPath $file).ProviderPath
    if ($Sign) {
        & $signToolPath sign @storeArgs /sha1 $thumbprint /fd SHA256 /tr 'http://timestamp.digicert.com' /td SHA256 $resolved
        if ($LASTEXITCODE -ne 0) { throw 'Authenticode signing failed.' }
    }
    $signature = Get-AuthenticodeSignature -LiteralPath $resolved
    if ($signature.Status -ne 'Valid' -or -not $signature.TimeStamperCertificate -or
        $signature.SignerCertificate.Subject -cne $publisher -or
        $signature.SignerCertificate.Thumbprint -ine $thumbprint) {
        throw "Untrusted, untimestamped or unexpected publisher signature: $resolved"
    }
    & $signToolPath verify /pa /all /tw $resolved
    if ($LASTEXITCODE -ne 0) { throw 'Authenticode chain/timestamp verification failed.' }
    [PSCustomObject]@{path=$resolved; status='Valid'; publisher=$publisher; thumbprint=$thumbprint}
}

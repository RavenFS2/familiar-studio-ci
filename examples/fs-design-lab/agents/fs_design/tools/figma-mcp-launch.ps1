# Launch Framelink Figma MCP. Reads PAT from the platform secret file.
# Never prints the token. Never puts it on argv.
$ErrorActionPreference = 'Stop'
$secret = Join-Path $env:APPDATA 'Familiar Studio\backend\secrets\figma_pat'
if (-not (Test-Path -LiteralPath $secret)) {
    throw 'FIGMA_PAT_MISSING: expected %APPDATA%\Familiar Studio\backend\secrets\figma_pat'
}
$env:FIGMA_API_KEY = (Get-Content -LiteralPath $secret -Raw).Trim()
if ([string]::IsNullOrWhiteSpace($env:FIGMA_API_KEY)) {
    throw 'FIGMA_PAT_EMPTY'
}
if (-not $env:FIGMA_API_KEY.StartsWith('figd_')) {
    throw 'FIGMA_PAT_UNEXPECTED_PREFIX'
}
New-Item -ItemType Directory -Force -Path 'D:\figma-mcp-images' | Out-Null
& npx -y figma-developer-mcp@0.13.2 --port 18932 --host 127.0.0.1 --no-telemetry --image-dir 'D:\figma-mcp-images'

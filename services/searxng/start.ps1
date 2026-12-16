[CmdletBinding()]
param([switch]$SkipChecks)

$ErrorActionPreference = 'Stop'
$dockerCommand = Get-Command docker -ErrorAction SilentlyContinue
$dockerExe = if ($dockerCommand) { $dockerCommand.Source } else { $null }
if (-not $dockerExe) {
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA 'Programs\DockerDesktop\resources\bin\docker.exe'),
        (Join-Path $env:ProgramFiles 'Docker\Docker\resources\bin\docker.exe')
    )
    $dockerExe = $candidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
}
if (-not $dockerExe) { throw 'Docker CLI not found. Open a new PowerShell window after installing Docker Desktop.' }

$engineType = & $dockerExe info --format '{{.OSType}}'
if ($LASTEXITCODE -ne 0) { throw 'Docker is not ready. Open Docker Desktop and wait for Engine running.' }
if ($engineType -ne 'linux') { throw 'Switch Docker Desktop to Linux containers before starting SearXNG.' }

$secretPath = Join-Path $PSScriptRoot '.env'
if (-not (Test-Path -LiteralPath $secretPath)) {
    $secretBytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    try { $rng.GetBytes($secretBytes) } finally { $rng.Dispose() }
    $secret = [BitConverter]::ToString($secretBytes).Replace('-', '').ToLowerInvariant()
    [IO.File]::WriteAllText($secretPath, "SEARXNG_SECRET=$secret`n", (New-Object Text.UTF8Encoding $false))
}
$configDirectory = Join-Path $PSScriptRoot 'runtime\config'
New-Item -ItemType Directory -Path $configDirectory -Force | Out-Null
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'settings.yml') -Destination (Join-Path $configDirectory 'settings.yml') -Force
$composeArgs = @('compose', '--project-directory', $PSScriptRoot, '--env-file', $secretPath, '-f', (Join-Path $PSScriptRoot 'compose.yaml'))
& $dockerExe @composeArgs config --quiet
if ($LASTEXITCODE -ne 0) { throw 'Docker Compose rejected the configuration. Copy the error above.' }

Write-Host 'Starting Jarvis Local Search. The first run downloads the official SearXNG image.'
& $dockerExe @composeArgs up -d --force-recreate
if ($LASTEXITCODE -ne 0) { throw 'SearXNG could not start. Copy the Docker error above.' }

$ready = $false
for ($attempt = 0; $attempt -lt 20; $attempt++) {
    try {
        $null = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8888/' -TimeoutSec 2
        $ready = $true
        break
    } catch { Start-Sleep -Milliseconds 500 }
}
if (-not $ready) {
    & $dockerExe @composeArgs logs --tail 50 searxng
    throw 'The search page did not become ready. Copy the logs above.'
}
Write-Host 'Search page ready: http://127.0.0.1:8888/' -ForegroundColor Green
if (-not $SkipChecks) { & (Join-Path $PSScriptRoot 'verify.ps1') }

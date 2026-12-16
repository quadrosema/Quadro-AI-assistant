[CmdletBinding()]
param()
$ErrorActionPreference = 'Stop'
$npmCommand = Get-Command npm.cmd -ErrorAction SilentlyContinue
if (-not $npmCommand) { throw 'Node.js/npm is required. Install a current Node.js LTS, then reopen PowerShell.' }
Push-Location -LiteralPath $PSScriptRoot
$previousSkip = $env:PUPPETEER_SKIP_DOWNLOAD
try {
    $env:PUPPETEER_SKIP_DOWNLOAD = 'true'
    & $npmCommand.Source ci --omit=optional --ignore-scripts --no-fund --no-audit
    if ($LASTEXITCODE -ne 0) { throw 'WhatsApp dependencies could not be installed.' }
    Write-Host 'WhatsApp connection dependencies installed. Jarvis Chromium will be reused.'
} finally {
    $env:PUPPETEER_SKIP_DOWNLOAD = $previousSkip
    Pop-Location
}

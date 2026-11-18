param([int]$Port = 18765)
$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    & python (Join-Path $PSScriptRoot 'app.py') --port $Port
    if ($LASTEXITCODE -ne 0) { throw 'Service stopped with an error. Check Python 3.12+ and port availability.' }
} finally {
    Pop-Location
}

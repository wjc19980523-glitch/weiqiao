# Optional. Dot-source in your current PowerShell, then run start.ps1 in that same session.
# Values only enter this process environment; no disk writes or echo.
$ErrorActionPreference = 'Stop'
foreach ($settingName in @('INBOUND_TOKEN','BOT_WEBHOOK_TOKEN','BOT_CALLBACK_TOKEN')) {
    $secretValue = Read-Host "$settingName (use provider key for BOT_WEBHOOK_TOKEN; other keys 24+ chars; empty to skip)" -AsSecureString
    $secretPointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secretValue)
    try {
        $plainValue = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($secretPointer)
        if ($plainValue.Length -gt 0) {
            if ($settingName -ne 'BOT_WEBHOOK_TOKEN' -and $plainValue.Length -lt 24) { throw "$settingName must contain at least 24 characters" }
            [Environment]::SetEnvironmentVariable($settingName, $plainValue, 'Process')
        }
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($secretPointer)
        $plainValue = $null
        $secretValue.Dispose()
    }
}
Write-Host 'Session variables set. No secrets were written to disk.'

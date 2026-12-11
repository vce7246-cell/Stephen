# Run in the same Windows user session that runs the WeCom callback listener.
param([Parameter(Mandatory)][string]$Database, [Parameter(Mandatory)][string]$ClientFile, [switch]$Write, [switch]$Consent)
$ErrorActionPreference = 'Stop'
$client = (Get-Content -LiteralPath $ClientFile -Raw | ConvertFrom-Json).installed
if (-not $client.client_id -or -not $client.client_secret) {
    throw 'Google Desktop OAuth client ID or secret missing'
}
$env:GOOGLE_OAUTH_CLIENT_ID = $client.client_id
$env:GOOGLE_OAUTH_CLIENT_SECRET = $client.client_secret
try {
    python `
        -m runtime.calendar.google_connect --db $Database `
        $(if ($Write) { '--write' }) $(if ($Consent) { '--consent' })
} finally {
    Remove-Item Env:GOOGLE_OAUTH_CLIENT_ID -ErrorAction SilentlyContinue
    Remove-Item Env:GOOGLE_OAUTH_CLIENT_SECRET -ErrorAction SilentlyContinue
    Remove-Variable client -ErrorAction SilentlyContinue
}

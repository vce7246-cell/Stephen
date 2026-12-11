# Run in the PowerShell session that holds the process-local WeCom configuration.
param([Parameter(Mandatory)][string]$Database,
      [Parameter(Mandatory)][string]$GrantId,
      [Parameter(Mandatory)][string]$ClientFile)
$ErrorActionPreference = 'Stop'
$client = (Get-Content -LiteralPath $ClientFile -Raw | ConvertFrom-Json).installed
if (-not $client.client_id) { throw 'Google Desktop OAuth client ID missing' }
$env:GOOGLE_OAUTH_CLIENT_ID = $client.client_id
try {
    python `
        -m runtime.conversation.wecom_dev --db $Database `
        --calendar-grant-id $GrantId
} finally {
    Remove-Item Env:GOOGLE_OAUTH_CLIENT_ID -ErrorAction SilentlyContinue
    Remove-Variable client -ErrorAction SilentlyContinue
}

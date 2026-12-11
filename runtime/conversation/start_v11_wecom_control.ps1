# Start the control listener for an existing database and Windows account binding.
param([Parameter(Mandatory)][string]$Database, [ValidateRange(1, 65535)][int]$Port = 8767)
$ErrorActionPreference = 'Stop'
if (-not (Test-Path -LiteralPath $Database -PathType Leaf)) {
    throw 'An existing control database is required.'
}
python -m runtime.conversation.wecom_dev --db $Database --control-only --wecom-startup-config --port $Port

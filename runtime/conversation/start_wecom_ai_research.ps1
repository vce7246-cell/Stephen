# Run after setup_wecom_env.ps1 in the same PowerShell session.
param([Parameter(Mandatory)][string]$Database, [Parameter(Mandatory)][string]$GrantId,
      [string]$TimingLog)
$ErrorActionPreference = 'Stop'
$listenerArgs = @('--db', $Database, '--grant-id', $GrantId)
if ($TimingLog) { $listenerArgs += @('--timing-log', $TimingLog) }
python -m runtime.conversation.wecom_dev @listenerArgs

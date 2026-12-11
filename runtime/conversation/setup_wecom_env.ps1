# Sets process-local WeCom configuration without putting values in command history.
$ErrorActionPreference = 'Stop'

function Set-WeComSecretEnv([string]$name) {
    $secure = Read-Host $name -AsSecureString
    $ptr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try {
        [Environment]::SetEnvironmentVariable(
            $name,
            [Runtime.InteropServices.Marshal]::PtrToStringBSTR($ptr),
            'Process'
        )
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($ptr)
    }
}

foreach ($name in @(
    'WECOM_CORP_ID', 'WECOM_AGENT_ID', 'WECOM_CORP_SECRET',
    'WECOM_CALLBACK_TOKEN', 'WECOM_ENCODING_AES_KEY'
)) {
    Set-WeComSecretEnv $name
}

$senderId = Read-Host '用于手机测试的企业微信成员 UserID'
if ([string]::IsNullOrWhiteSpace($senderId)) {
    throw 'WeCom UserID 不能为空'
}
$senderMap = @{}
$senderMap[$senderId] = 'user'
$env:WECOM_SENDER_USERS_JSON = ConvertTo-Json -InputObject $senderMap -Compress

python -c "from runtime.conversation.wecom import WeComConfig; WeComConfig.from_environment(); print('WeCom 配置格式有效')"
if ($LASTEXITCODE -ne 0) {
    throw 'WeCom 配置格式无效；请检查输入后重新运行脚本'
}

# Personal Assistant defaults apply only when no local model file is present.
$modelFile = Join-Path $env:LOCALAPPDATA 'Stephen\models.env'
if (-not (Test-Path -LiteralPath $modelFile)) {
    if (-not $env:PLANNER_MODEL) { $env:PLANNER_MODEL = 'gpt-6-luna' }
    if (-not $env:RESPONSE_MODEL) { $env:RESPONSE_MODEL = 'gpt-6-sol' }
}

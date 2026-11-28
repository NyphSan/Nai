param([ValidateRange(60,600)][int]$WaitSeconds=600)
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'desktop_process.ps1')
$project=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../../..'))
$out=Join-Path $project 'outputs/2026-10-31-tulpa-removal'
$result=Join-Path $out 'desktop-connect-r4.json'
$node='C:/apps/Luma/node.exe'
$config=Join-Path $out 'desktop-connection.prepare.json'
try {
 $settings=Get-Content -LiteralPath $config -Raw|ConvertFrom-Json
 if ($settings.stateDir -notmatch 'desktop-transport-20261101-r4$') {throw 'instance_mismatch'}
 $live=& $node (Join-Path $PSScriptRoot 'service_cli.mjs') status $config|ConvertFrom-Json
 if ($LASTEXITCODE -ne 0 -or $live.status -ne 'ready' -or $live.binding_revision -ne 'group-private-source-v2') {throw 'prepared_host_unverified'}
 @{status='waiting_normal_exit';helper_pid=$PID;guard=$live.binding_revision;at=[DateTime]::UtcNow.ToString('o')}|ConvertTo-Json|Set-Content -LiteralPath $result -Encoding utf8
 $deadline=[DateTime]::UtcNow.AddSeconds($WaitSeconds)
 while (Get-LiveDesktopProcess) {
  if ([DateTime]::UtcNow -ge $deadline) {throw 'normal_exit_not_observed'}
  Start-Sleep -Milliseconds 250
 }
 # The prepared host is already running; never create another host here.
 & (Join-Path $PSScriptRoot 'desktop_connection.ps1') -Mode LaunchDesktop -Approved|Out-Null
 @{status='launch_requested';guard=$live.binding_revision;at=[DateTime]::UtcNow.ToString('o');full_chain_verified=$false}|ConvertTo-Json|Set-Content -LiteralPath $result -Encoding utf8
} catch {
 $reason=if ($_.Exception.Message -match '^[a-z_]+$') {$_.Exception.Message} else {'connection_unverified'}
 @{status='refused';reason=$reason;error_line=$_.InvocationInfo.ScriptLineNumber;at=[DateTime]::UtcNow.ToString('o')}|ConvertTo-Json|Set-Content -LiteralPath $result -Encoding utf8
}

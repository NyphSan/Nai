# One authorized maintenance window; no forced close, goal resume or QQ write.
param([ValidateRange(60,600)][int]$WaitSeconds=600)
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'desktop_process.ps1')
$project=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../../..'))
$out=Join-Path $project 'outputs/2026-10-31-tulpa-removal'
$prepare=Join-Path $out 'desktop-connection.prepare.json'
$previous=Join-Path $out 'desktop-connection.previous.json'
$checkpoint=Join-Path $out 'desktop-reload-r4.json'
function Read-ConnectionHash {
 $hasher=[Security.Cryptography.SHA256]::Create()
 try {return [BitConverter]::ToString($hasher.ComputeHash([IO.File]::ReadAllBytes($prepare)))} finally {$hasher.Dispose()}
}
try {
 $original=Get-Content -LiteralPath $prepare -Raw|ConvertFrom-Json
 $originalHash=Read-ConnectionHash
 if ($original.stateDir -notmatch 'desktop-transport-20261101-r3$') {throw 'original_instance_unverified'}
 $next=$original.PSObject.Copy()
 $next.stateDir=$original.stateDir -replace 'desktop-transport-20261101-r3$','desktop-transport-20261101-r4'
 if (Test-Path -LiteralPath $next.stateDir) {throw 'new_instance_already_exists'}
 @{status='waiting_normal_exit';helper_pid=$PID;at=[DateTime]::UtcNow.ToString('o')}|ConvertTo-Json|Set-Content -LiteralPath $checkpoint -Encoding utf8
 $deadline=[DateTime]::UtcNow.AddSeconds($WaitSeconds)
 while (Get-LiveDesktopProcess) {
  if ([DateTime]::UtcNow -ge $deadline) {throw 'normal_exit_not_observed'}
  Start-Sleep -Milliseconds 250
 }
 if ((Read-ConnectionHash) -ne $originalHash) {throw 'connection_changed_during_wait'}
 if (Test-Path -LiteralPath $previous) {
  $backup=Join-Path $out 'desktop-connection.previous.before-r4.json'
  if (Test-Path -LiteralPath $backup) {throw 'previous_backup_already_exists'}
  Copy-Item -LiteralPath $previous -Destination $backup
 }
 Copy-Item -LiteralPath $prepare -Destination $previous
 $next|ConvertTo-Json|Set-Content -LiteralPath $prepare -Encoding utf8
 & (Join-Path $PSScriptRoot 'restart_after_exit.ps1') -RetirePrevious -WaitSeconds 60
 $result=Get-Content -LiteralPath (Join-Path $out 'desktop-cutover-launch.json') -Raw|ConvertFrom-Json
 if ($result.status -ne 'launch_requested') {throw 'reload_launch_unverified'}
 $node='C:/apps/Luma/node.exe'
 $live=& $node (Join-Path $PSScriptRoot 'service_cli.mjs') status $prepare | ConvertFrom-Json
 if ($LASTEXITCODE -ne 0 -or $live.status -ne 'ready' -or $live.binding_revision -ne 'group-private-source-v2') {throw 'new_guard_not_verified'}
 @{status='new_guard_loaded';binding_revision=$live.binding_revision;at=[DateTime]::UtcNow.ToString('o');qq_chain_verified=$false}|ConvertTo-Json|Set-Content -LiteralPath $checkpoint -Encoding utf8
} catch {
 $reason=if ($_.Exception.Message -match '^[a-z_]+$') {$_.Exception.Message} else {'reload_unverified'}
 @{status='refused';reason=$reason;error_type=$_.Exception.GetType().FullName;error_line=$_.InvocationInfo.ScriptLineNumber;at=[DateTime]::UtcNow.ToString('o');qq_chain_verified=$false}|ConvertTo-Json|Set-Content -LiteralPath $checkpoint -Encoding utf8
}

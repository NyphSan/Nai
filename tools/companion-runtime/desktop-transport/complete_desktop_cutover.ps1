# Run this reviewed helper outside Codex (Explorer), then pause the current goal
# and normally exit the App. It never force-kills a turn or resumes a paused goal.
$ErrorActionPreference='Stop'
$project=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../../..'))
$node='C:/apps/Luma/node.exe'
$previous=Join-Path $project 'outputs/2026-10-31-tulpa-removal/desktop-connection.previous.json'
$prepare=Join-Path $project 'outputs/2026-10-31-tulpa-removal/desktop-connection.prepare.json'
$original=Get-Content -LiteralPath $previous -Raw|ConvertFrom-Json
if ($original.stateDir -notmatch 'desktop-transport-20261101-r2$') {throw 'original_instance_unverified'}
$next=$original.PSObject.Copy()
$next.stateDir=$original.stateDir -replace 'desktop-transport-20261101-r2$','desktop-transport-20261101-r3'
if (Test-Path -LiteralPath $next.stateDir) {throw 'new_instance_already_exists'}
# Preserve the currently working connection until normal App exit.
. (Join-Path $PSScriptRoot 'desktop_process.ps1')
$deadline=[DateTime]::UtcNow.AddMinutes(10)
while (Get-LiveDesktopProcess) {
 if ([DateTime]::UtcNow -ge $deadline) {throw 'normal_exit_not_observed'}
 Start-Sleep -Milliseconds 250
}
$next|ConvertTo-Json|Set-Content -LiteralPath $prepare -Encoding utf8
& (Join-Path $PSScriptRoot 'restart_after_exit.ps1') -RetirePrevious
$checkpoint=Get-Content -LiteralPath (Join-Path $project 'outputs/2026-10-31-tulpa-removal/desktop-cutover-launch.json') -Raw|ConvertFrom-Json
if ($checkpoint.status -eq 'launch_requested') {
 & (Join-Path $project 'tools/qq-stack-launcher/Start-QQStack.ps1') -NoPause
}

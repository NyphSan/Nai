param([switch]$RetirePrevious,[string]$AdapterDirectory,[ValidateRange(30,600)][int]$WaitSeconds=100)
$ErrorActionPreference='Stop'
. (Join-Path $PSScriptRoot 'desktop_process.ps1')
$project=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../../..'))
$result=Join-Path $project 'outputs/2026-10-31-tulpa-removal/desktop-cutover-launch.json'
try {
    @{status='waiting_normal_exit';at=[DateTime]::UtcNow.ToString('o');helper_pid=$PID;verified_connected=$false} | ConvertTo-Json | Set-Content -LiteralPath $result -Encoding utf8
    $deadline=[DateTime]::UtcNow.AddSeconds($WaitSeconds)
    while (Get-LiveDesktopProcess) {
        if ([DateTime]::UtcNow -ge $deadline) { throw 'normal_exit_not_observed' }
        Start-Sleep -Milliseconds 250
    }
    if ($RetirePrevious) {
        # The App's normal shutdown cancels its own turn asynchronously.
        # The authenticated stop still refuses if any turn remains active.
        Start-Sleep -Seconds 5
        $node='C:/apps/Luma/node.exe'
        $previous=Join-Path $project 'outputs/2026-10-31-tulpa-removal/desktop-connection.previous.json'
        $entry=Join-Path $PSScriptRoot 'service_cli.mjs'
        $reply=& $node $entry stop $previous | ConvertFrom-Json
        if ($LASTEXITCODE -ne 0 -or $reply.status -ne 'stop_requested') { throw 'previous_service_stop_refused' }
        $stopDeadline=[DateTime]::UtcNow.AddSeconds(10)
        do {
            Start-Sleep -Milliseconds 250
            $state=& $node $entry status $previous | ConvertFrom-Json
        } while ($state.status -ne 'stopped' -and [DateTime]::UtcNow -lt $stopDeadline)
        if ($state.status -ne 'stopped' -or -not $state.cleanup_complete) { throw 'previous_service_exit_unverified' }
    }
    # This helper must be launched by Explorer, independently of the closing App.
    # Start the service only here; never inherit the closing tool process tree.
    if (-not $AdapterDirectory) {
        $start=& (Join-Path $PSScriptRoot 'desktop_connection.ps1') -Mode StartService -Approved
        if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) { throw 'prepared_service_start_failed' }
    }
    $launch=& (Join-Path $PSScriptRoot 'desktop_connection.ps1') -Mode LaunchDesktop -Approved -AdapterDirectory $AdapterDirectory
    if ($LASTEXITCODE -and $LASTEXITCODE -ne 0) { throw 'prepared_desktop_launch_failed' }
    @{status='launch_requested';at=[DateTime]::UtcNow.ToString('o');verified_connected=$false} | ConvertTo-Json | Set-Content -LiteralPath $result -Encoding utf8
} catch {
    $reason=if ($_.Exception.Message -match '^[a-z_]+$') { $_.Exception.Message } else { 'exit_or_launch_unverified' }
    $fallback=$false
    if (-not (Get-LiveDesktopProcess)) {
        try { $null=& (Join-Path $PSScriptRoot 'desktop_connection.ps1') -Mode LaunchDefaultDesktop -Approved; $fallback=$true } catch { }
    }
    @{status='refused';at=[DateTime]::UtcNow.ToString('o');reason=$reason;default_launch_requested=$fallback;verified_connected=$false} | ConvertTo-Json | Set-Content -LiteralPath $result -Encoding utf8
}

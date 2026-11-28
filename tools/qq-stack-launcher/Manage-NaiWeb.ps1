[CmdletBinding()]
param([ValidateSet('install','start','status','restart','uninstall','open','code')][string]$Action = 'status')

$ErrorActionPreference = 'Stop'
$project = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$entry = Join-Path $project 'plugins/gptniang-core/web_service.py'
$taskName = 'Nai Web Admin'
$shortcut = Join-Path ([Environment]::GetFolderPath('Programs')) '奈 Web 管理.lnk'
$python = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
$pythonw = Join-Path (Split-Path -Parent $python) 'pythonw.exe'
$runArgs = '-X utf8 -B "{0}" serve' -f $entry
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$account = $identity.Name
$taskDescription = 'Nai loopback Web admin only. Starts at this Windows user logon.'

function Get-ManagedTask {
    $task = Get-ScheduledTask -TaskName $taskName -TaskPath '\' -ErrorAction SilentlyContinue
    if ($task) {
        $registered = @($task.Actions)
        $taskUser = [string]$task.Principal.UserId
        $sameUser = $taskUser -eq $identity.User.Value
        if (!$sameUser -and $taskUser) {
            try { $sameUser = ([Security.Principal.NTAccount]::new($taskUser).Translate([Security.Principal.SecurityIdentifier])).Value -eq $identity.User.Value }
            catch { $sameUser = $false }
        }
        if (!$sameUser -or $task.Description -ne $taskDescription -or $task.Principal.LogonType -ne 'Interactive' -or
            $registered.Count -ne 1 -or $registered[0].Execute -ne $pythonw -or $registered[0].Arguments -ne $runArgs -or
            $registered[0].WorkingDirectory -ne $project) {
            throw 'An unrelated scheduled task already uses the Nai Web Admin name.'
        }
    }
    return $task
}

function Get-WebStatus {
    $value = & $python -X utf8 -B $entry status
    return ($value | ConvertFrom-Json)
}

function Wait-WebReady {
    for ($attempt=0; $attempt -lt 25; $attempt++) {
        $web = Get-WebStatus
        if ($web.status -eq 'ready') { return $web }
        Start-Sleep -Milliseconds 400
    }
    throw 'Nai Web did not become ready. Check the task result and NaiWeb/web-service.log under LocalAppData.'
}

function Assert-WebIdle {
    $value = & $python -X utf8 -B $entry idle
    if ($LASTEXITCODE -ne 0 -or ($value | ConvertFrom-Json).status -ne 'idle') {
        throw 'Nai Web has active panel tasks or its activity cannot be verified.'
    }
}

if ($Action -in @('open','code')) {
    & $python -X utf8 -B $entry $Action
    exit $LASTEXITCODE
}

$task = Get-ManagedTask
if ($Action -eq 'install') {
    if (!(Test-Path -LiteralPath $pythonw -PathType Leaf)) { throw 'pythonw.exe is unavailable.' }
    $link = (New-Object -ComObject WScript.Shell).CreateShortcut($shortcut)
    $openArgs = '-X utf8 -B "{0}" open' -f $entry
    if ((Test-Path -LiteralPath $shortcut) -and ($link.TargetPath -ne $pythonw -or $link.Arguments -ne $openArgs)) {
        throw 'An unrelated Start menu shortcut already uses the Nai Web name.'
    }
    if (!$task) {
        $trigger = New-ScheduledTaskTrigger -AtLogOn -User $account
        $principal = New-ScheduledTaskPrincipal -UserId $account -LogonType Interactive -RunLevel Limited
        $settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) `
            -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
        $program = New-ScheduledTaskAction -Execute $pythonw -Argument $runArgs -WorkingDirectory $project
        Register-ScheduledTask -TaskName $taskName -TaskPath '\' -Action $program -Trigger $trigger -Principal $principal `
            -Settings $settings -Description $taskDescription | Out-Null
        $task = Get-ManagedTask
    }
    $link.TargetPath = $pythonw
    $link.Arguments = $openArgs
    $link.WorkingDirectory = $project
    $link.Description = 'Open the fixed Nai Web admin and authenticate as the local Windows user.'
    $link.Save()
}

if ($Action -in @('install','start','restart','uninstall') -and !$task) { throw 'Nai Web management is not installed.' }
if ($Action -in @('restart','uninstall') -and $task.State -eq 'Running') {
    Assert-WebIdle
    Stop-ScheduledTask -TaskName $taskName -TaskPath '\'
    for ($attempt=0; $attempt -lt 30 -and (Get-ManagedTask).State -eq 'Running'; $attempt++) {
        Start-Sleep -Milliseconds 200
    }
    if ((Get-ManagedTask).State -eq 'Running') { throw 'The scheduled task has not stopped.' }
}

if ($Action -eq 'uninstall') {
    Unregister-ScheduledTask -TaskName $taskName -TaskPath '\' -Confirm:$false
    if (Test-Path -LiteralPath $shortcut) {
        $link = (New-Object -ComObject WScript.Shell).CreateShortcut($shortcut)
        if ($link.TargetPath -eq $pythonw -and $link.Arguments -eq ('-X utf8 -B "{0}" open' -f $entry)) {
            Remove-Item -LiteralPath $shortcut
        }
    }
    [pscustomobject]@{status='uninstalled';address='http://127.0.0.1:17859/'} | ConvertTo-Json -Compress
    return
}

if ($Action -in @('install','start','restart')) {
    if ((Get-ManagedTask).State -ne 'Running') { Start-ScheduledTask -TaskName $taskName -TaskPath '\' }
    $web = Wait-WebReady
} else { $web = Get-WebStatus }
$task = Get-ManagedTask
$info = if ($task) { Get-ScheduledTaskInfo -TaskName $taskName -TaskPath '\' }
[pscustomobject]@{service=$web;task_state=[string]$task.State;logon_type=[string]$task.Principal.LogonType;
    trigger=if ($task) {$task.Triggers[0].CimClass.CimClassName};last_task_result=$info.LastTaskResult;
    shortcut=(Test-Path -LiteralPath $shortcut)} | ConvertTo-Json -Depth 5 -Compress

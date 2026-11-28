param([switch]$CheckOnly, [switch]$HostOnly)
$ErrorActionPreference='Stop'
$project=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../../..'))
$python=Join-Path $env:USERPROFILE '.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe'
$pwsh=Join-Path $env:USERPROFILE '.cache/codex-runtimes/codex-primary-runtime/dependencies/native/powershell/pwsh.exe'
$node='C:/apps/Luma/node.exe'
$out=Join-Path $project 'outputs/2026-10-31-tulpa-removal'
$config=Join-Path $out 'desktop-connection.prepare.json'
$entry=Join-Path $PSScriptRoot 'service_cli.mjs'
$refresh=Join-Path $PSScriptRoot 'refresh_host_cli.py'
$evidence=Join-Path $out 'INDEPENDENT-HOST-START.json'
$bindingFile=Join-Path $project 'outputs/2026-10-27-gpt-companion-roadmap/runtime-data/character-execution.json'
$hostLock=$null
$locked=$false

function Get-HostStatus([string]$ConfigPath) {
    $raw=& $node $entry status $ConfigPath 2>$null
    if($LASTEXITCODE -eq 0){return ($raw|Out-String)|ConvertFrom-Json}
}

function Read-HostState([string]$File) {
    $item=Get-Item -LiteralPath $File
    if($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -or $item.Length -gt 16384){
        throw 'host_state_unverified'
    }
    Get-Content -LiteralPath $File -Raw|ConvertFrom-Json
}

function Test-OldHostReleased($Owner,$Service,[string]$ExpectedSha,[int[]]$ProcessIds,[int[]]$ListenerPorts) {
    if($Owner.schema -ne 'companion-shared-host-v1' -or $Service.schema -ne 'companion-shared-service-v1' -or
        -not $Owner.instance -or $Owner.instance -cne $Service.instance -or $Owner.cli_sha256 -ine $ExpectedSha -or
        $Owner.host_pid -ne $Service.host_pid -or $Service.pid -le 0 -or $Service.host_pid -le 0){
        return $false
    }
    $upstream=[uri]$Owner.upstream_url
    $control=[uri]$Service.control_url
    if($upstream.Scheme -ne 'ws' -or $control.Scheme -ne 'http' -or
        $upstream.Host -ne '127.0.0.1' -or $control.Host -ne '127.0.0.1' -or
        $upstream.UserInfo -or $control.UserInfo -or $upstream.Port -le 0 -or $control.Port -le 0){
        return $false
    }
    return ($Service.pid -notin $ProcessIds -and $Service.host_pid -notin $ProcessIds -and
        $upstream.Port -notin $ListenerPorts -and $control.Port -notin $ListenerPorts)
}

function Confirm-OldHostReleased($Settings) {
    $owner=Read-HostState (Join-Path $Settings.stateDir 'owner.json')
    $service=Read-HostState (Join-Path $Settings.stateDir 'service.json')
    $pids=@(Get-CimInstance Win32_Process -Filter "ProcessId=$([int]$service.pid) OR ProcessId=$([int]$service.host_pid)" | ForEach-Object ProcessId)
    $ports=@(Get-NetTCPConnection -State Listen | ForEach-Object LocalPort)
    if(-not(Test-OldHostReleased $owner $service $Settings.expectedCliSha256 $pids $ports)){
        throw 'old_host_release_unverified'
    }
}

function Write-StateAtomic([string]$File,[byte[]]$Content) {
    $temporary="$File.$([guid]::NewGuid().ToString('N')).tmp"
    try {
        [IO.File]::WriteAllBytes($temporary,$Content)
        [IO.File]::Move($temporary,$File,$true)
    } finally {
        if(Test-Path -LiteralPath $temporary){Remove-Item -LiteralPath $temporary}
    }
}

try {
    $probe=& $python -c 'import sys,json;sys.path.insert(0,sys.argv[1]);from windows_breakaway_launcher import probe_current_job;print(json.dumps(probe_current_job()))' $PSScriptRoot
    if($LASTEXITCODE -ne 0){throw 'starter_job_probe_failed'}
    $job=($probe|Out-String)|ConvertFrom-Json
    $self=Get-CimInstance Win32_Process -Filter "ProcessId=$PID"
    $parent=Get-CimInstance Win32_Process -Filter "ProcessId=$($self.ParentProcessId)"
    # Explorer may share a non-killing outer Job. The Codex command Job has
    # KILL_ON_JOB_CLOSE and must never own the persistent service starter.
    if($parent.Name -ne 'explorer.exe' -or $job.kill_on_job_close -eq $true){throw 'starter_not_independent_of_codex'}
    if($CheckOnly){@{status='independent_starter_checked';parent_pid=$parent.ProcessId;job=$job}|ConvertTo-Json -Depth 5;exit 0}
    $hostLock=[Threading.Mutex]::new($false,'Local\CodexTeamNaiIndependentHost')
    try {$locked=$hostLock.WaitOne(0)} catch [Threading.AbandonedMutexException] {$locked=$true}
    if(-not $locked){throw 'independent_host_launcher_busy'}
    $settings=Read-HostState $config
    $binding=Read-HostState $bindingFile
    $prepareHash=(Get-FileHash -LiteralPath $config).Hash
    $bindingHash=(Get-FileHash -LiteralPath $bindingFile).Hash
    if($binding.execution_lifecycle -ne 'episode' -or
        [IO.Path]::GetFullPath($binding.node_path) -ine [IO.Path]::GetFullPath($node) -or
        [IO.Path]::GetFullPath($binding.descriptor_path) -ine [IO.Path]::GetFullPath((Join-Path $settings.stateDir 'owner.json'))){
        throw 'execution_binding_mismatch'
    }
    $cliCurrent=(Test-Path -LiteralPath $settings.cliPath -PathType Leaf) -and
        (Get-FileHash -LiteralPath $settings.cliPath).Hash -ieq $settings.expectedCliSha256
    $state=Get-HostStatus $config
    if($state.status -eq 'ready' -and $state.host_alive -and -not $cliCurrent){
        throw 'active_host_cli_change_requires_safe_exit'
    }
    $activeConfig=$config
    $oldSettings=$null
    $upgradeReport=$null
    if(-not ($state.status -eq 'ready' -and $state.host_alive) -and (Test-Path -LiteralPath $settings.stateDir)){
        Confirm-OldHostReleased $settings
        $oldSettings=$settings
        # A deterministic successor lets an interrupted launcher adopt the same candidate.
        $suffix=$prepareHash.Substring(0,24).ToLowerInvariant()
        $settings=[pscustomobject]@{
            schema=$oldSettings.schema;cliPath=$oldSettings.cliPath;expectedCliSha256=$oldSettings.expectedCliSha256
            stateDir=(Join-Path (Split-Path $oldSettings.stateDir -Parent) "desktop-transport-recover-$suffix")
        }
        $activeConfig=Join-Path $out "desktop-connection.recover-$suffix.json"
        if(-not $cliCurrent){
            $upgradeReport="$activeConfig.probe.json"
            $raw=& $python -X utf8 -B $refresh stage $upgradeReport
            if($LASTEXITCODE -ne 0){throw 'cli_upgrade_probe_failed'}
            $candidate=($raw|Out-String)|ConvertFrom-Json
            $settings.cliPath=$candidate.cli_path
            $settings.expectedCliSha256=$candidate.cli_sha256
        }
        if(-not(Test-Path -LiteralPath $activeConfig)){
            [IO.File]::WriteAllText($activeConfig,($settings|ConvertTo-Json),[Text.UTF8Encoding]::new($false))
        }
        $staged=Read-HostState $activeConfig
        foreach($key in 'schema','cliPath','expectedCliSha256','stateDir'){
            if($settings.$key -cne $staged.$key){throw 'candidate_config_conflict'}
        }
    } elseif(-not $cliCurrent){
        throw 'cli_upgrade_old_host_unverified'
    }
    & $node $entry review $activeConfig | Out-Null
    if($LASTEXITCODE -ne 0){throw 'cli_or_state_revalidation_required'}
    $process=$null
    if(-not(Test-Path -LiteralPath $settings.stateDir)){
        $process=Start-Process -FilePath $node -ArgumentList @($entry,'start',$activeConfig) -WorkingDirectory $project -WindowStyle Hidden -PassThru -RedirectStandardOutput (Join-Path $out 'independent-host.stdout.log') -RedirectStandardError (Join-Path $out 'independent-host.stderr.log')
    }
    $ready=$false
    for($attempt=0;$attempt -lt 12;$attempt++){
        $state=Get-HostStatus $activeConfig
        if($state.status -eq 'ready' -and $state.host_alive){$ready=$true;break}
        if($process -and $process.HasExited){throw 'independent_service_exited'}
        Start-Sleep -Milliseconds 250
    }
    if(-not $ready){throw 'independent_service_readiness_unverified'}
    $service=Read-HostState (Join-Path $settings.stateDir 'service.json')
    $expectedDescriptor=Join-Path $settings.stateDir 'owner.json'
    if($oldSettings){
        Confirm-OldHostReleased $oldSettings
        if((Get-FileHash -LiteralPath $config).Hash -ne $prepareHash -or (Get-FileHash -LiteralPath $bindingFile).Hash -ne $bindingHash){
            throw 'execution_binding_changed'
        }
        $oldConfigBytes=[IO.File]::ReadAllBytes($config)
        $oldBindingBytes=[IO.File]::ReadAllBytes($bindingFile)
        [IO.File]::WriteAllBytes((Join-Path $out "desktop-connection.pre-recover-$suffix.json"),$oldConfigBytes)
        [IO.File]::WriteAllBytes((Join-Path $out "character-execution.pre-recover-$suffix.json"),$oldBindingBytes)
        if($upgradeReport){
            & $python -X utf8 -B $refresh publish $upgradeReport $activeConfig $prepareHash $bindingHash | Out-Null
            if($LASTEXITCODE -ne 0){throw 'cli_upgrade_binding_unverified'}
        } else {
            $binding.descriptor_path=$expectedDescriptor
            Write-StateAtomic $config ([IO.File]::ReadAllBytes($activeConfig))
            try {Write-StateAtomic $bindingFile ([Text.Encoding]::UTF8.GetBytes(($binding|ConvertTo-Json -Depth 8)))}
            catch {Write-StateAtomic $config $oldConfigBytes;throw}
        }
    }
    if(-not $HostOnly){
        Start-Process -FilePath $pwsh -ArgumentList @('-NoProfile','-File',(Join-Path $project 'tools/qq-stack-launcher/Start-QQStack.ps1'),'-NoPause') -WorkingDirectory $project -WindowStyle Hidden -RedirectStandardOutput (Join-Path $out 'independent-qq-stack.stdout.log') -RedirectStandardError (Join-Path $out 'independent-qq-stack.stderr.log')
    }
    @{status='execution_host_ready';qq_launch_requested=(-not $HostOnly);host_pid=$service.host_pid;binding_revision=$state.binding_revision;at=[DateTime]::UtcNow.ToString('o')}|ConvertTo-Json|Set-Content -LiteralPath $evidence -Encoding utf8
} catch {
    @{status='refused';reason=$_.Exception.Message;at=[DateTime]::UtcNow.ToString('o')}|ConvertTo-Json|Set-Content -LiteralPath $evidence -Encoding utf8
    throw
} finally {
    if($locked){$hostLock.ReleaseMutex()}
    if($hostLock){$hostLock.Dispose()}
}

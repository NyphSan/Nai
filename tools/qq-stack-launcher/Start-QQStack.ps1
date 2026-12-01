[CmdletBinding()]
param([switch]$CheckOnly, [switch]$NoPause)

$ErrorActionPreference = 'Stop'
# Load the accepted multi-action role protocol only in this launcher process
# and its existing controllers; user admission/capability settings are separate.
$env:COMPANION_ACTOR_PROTOCOL = '2'
$runtime = 'C:\dev\Nai\tools\companion-runtime'
$manager = Join-Path $runtime 'companion_manage.mjs'
$luma = 'C:\apps\Luma'
$node = Join-Path $luma 'node.exe'
$lumaNode = 'C:\apps\Luma\node.exe'
$projectRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..\..'))
$launcherLock = $null
$locked = $false

function Invoke-Manager([string]$Command, [string[]]$TaskArguments = @()) {
    $raw = & $node $manager $Command @TaskArguments
    if ($LASTEXITCODE -ne 0 -and [string]::IsNullOrWhiteSpace(($raw | Out-String))) {
        throw "Management command failed: $Command"
    }
    return (($raw | Out-String) | ConvertFrom-Json)
}

function Test-ExecutionHostEvidence {
    param(
        [object]$Prepare,
        [object]$Binding,
        [object]$Owner,
        [object]$Service,
        [object]$Status,
        [object]$Process,
        [string]$ActualCliSha256,
        [string]$ExpectedOwnerPath
    )

    $notReady = { param([string]$Reason) [pscustomobject]@{ ready = $false; reason = $Reason } }
    if (-not $Prepare -or $Prepare.schema -ne 'companion-shared-service-config-v1' -or
        -not $Prepare.cliPath -or $Prepare.expectedCliSha256 -notmatch '^[0-9a-fA-F]{64}$') {
        return (& $notReady 'prepare_invalid')
    }
    if (-not $Binding -or -not $Binding.descriptor_path -or
        [IO.Path]::GetFullPath([string]$Binding.descriptor_path) -ine [IO.Path]::GetFullPath($ExpectedOwnerPath)) {
        return (& $notReady 'binding_mismatch')
    }
    if (-not $Owner -or $Owner.schema -ne 'companion-shared-host-v1' -or
        -not $Service -or $Service.schema -ne 'companion-shared-service-v1' -or
        $Owner.instance -ne $Service.instance -or
        [long]$Owner.host_pid -ne [long]$Service.host_pid -or
        $Owner.cli_sha256 -notmatch '^[0-9a-fA-F]{64}$' -or
        $Owner.cli_sha256 -ine $Prepare.expectedCliSha256 -or
        $ActualCliSha256 -ine $Prepare.expectedCliSha256) {
        return (& $notReady 'host_identity_mismatch')
    }
    if (-not $Status -or $Status.status -ne 'ready' -or $Status.host_alive -ne $true -or
        [string]::IsNullOrWhiteSpace([string]$Status.binding_revision) -or $Status.binding_revision -eq 'unknown') {
        return (& $notReady 'service_status_unready')
    }
    if (-not $Process -or [long]$Process.ProcessId -ne [long]$Service.host_pid -or
        -not $Process.ExecutablePath -or
        [IO.Path]::GetFullPath([string]$Process.ExecutablePath) -ine [IO.Path]::GetFullPath([string]$Prepare.cliPath)) {
        return (& $notReady 'host_process_mismatch')
    }
    return [pscustomobject]@{ ready = $true; reason = 'authenticated_binding' }
}

function Get-CurrentExecutionHostReadiness([string]$ProjectRoot) {
    $profile = Join-Path $ProjectRoot 'outputs\2026-10-27-gpt-companion-roadmap\runtime-data'
    $preparePath = Join-Path $ProjectRoot 'outputs\2026-10-31-tulpa-removal\desktop-connection.prepare.json'
    $bindingPath = Join-Path $profile 'character-execution.json'
    $serviceCli = Join-Path $ProjectRoot 'tools\companion-runtime\desktop-transport\service_cli.mjs'
    $stateRoot = Join-Path $profile 'qq-worker-state'
    try {
        foreach ($file in @($preparePath, $bindingPath)) {
            if (-not (Test-Path -LiteralPath $file -PathType Leaf) -or
                ((Get-Item -LiteralPath $file -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                return [pscustomobject]@{ ready = $false; reason = 'binding_input_unavailable' }
            }
        }
        $prepare = Get-Content -LiteralPath $preparePath -Raw | ConvertFrom-Json
        $binding = Get-Content -LiteralPath $bindingPath -Raw | ConvertFrom-Json
        if (-not $prepare.stateDir -or -not $prepare.cliPath) {
            return [pscustomobject]@{ ready = $false; reason = 'prepare_invalid' }
        }
        $stateDir = [IO.Path]::GetFullPath([string]$prepare.stateDir)
        $stateRoot = [IO.Path]::GetFullPath($stateRoot)
        if ([IO.Path]::GetDirectoryName($stateDir) -ine $stateRoot -or
            [IO.Path]::GetFileName($stateDir) -notmatch '^desktop-transport-[a-z0-9-]{1,80}$') {
            return [pscustomobject]@{ ready = $false; reason = 'prepare_scope_refused' }
        }
        $expectedOwnerPath = Join-Path $stateDir 'owner.json'
        if ([IO.Path]::GetFullPath([string]$binding.descriptor_path) -ine [IO.Path]::GetFullPath($expectedOwnerPath)) {
            return [pscustomobject]@{ ready = $false; reason = 'binding_mismatch' }
        }
        $ownerPath = Join-Path $stateDir 'owner.json'
        $servicePath = Join-Path $stateDir 'service.json'
        foreach ($file in @($ownerPath, $servicePath)) {
            if (-not (Test-Path -LiteralPath $file -PathType Leaf) -or
                ((Get-Item -LiteralPath $file -Force).Attributes -band [IO.FileAttributes]::ReparsePoint)) {
                return [pscustomobject]@{ ready = $false; reason = 'host_descriptor_unavailable' }
            }
        }
        $owner = Get-Content -LiteralPath $ownerPath -Raw | ConvertFrom-Json
        $service = Get-Content -LiteralPath $servicePath -Raw | ConvertFrom-Json

        # Use the existing authenticated status path. Never print raw descriptors or tool output.
        $rawStatus = & $node $serviceCli status $preparePath 2>$null
        $statusExit = $LASTEXITCODE
        $status = $null
        try { $status = ($rawStatus | Out-String) | ConvertFrom-Json } catch { }
        if ($statusExit -ne 0 -or -not $status) {
            return [pscustomobject]@{ ready = $false; reason = 'service_status_unavailable' }
        }

        $actualHash = $null
        if (Test-Path -LiteralPath $prepare.cliPath -PathType Leaf) {
            $actualHash = (Get-FileHash -LiteralPath $prepare.cliPath -Algorithm SHA256).Hash
        }
        $process = Get-CimInstance Win32_Process -Filter "ProcessId=$($service.host_pid)" -ErrorAction SilentlyContinue
        return Test-ExecutionHostEvidence -Prepare $prepare -Binding $binding -Owner $owner `
            -Service $service -Status $status -Process $process -ActualCliSha256 $actualHash `
            -ExpectedOwnerPath $expectedOwnerPath
    } catch {
        return [pscustomobject]@{ ready = $false; reason = 'host_readback_failed' }
    }
}

try {
    # Nai's local life has a separate manager; QQ transport readiness is not its gate.
    $personaAction = if ($CheckOnly) { 'status' } else { 'start' }
    try {
        & (Join-Path $PSScriptRoot 'Manage-NaiPersona.ps1') -Action $personaAction
        if ($LASTEXITCODE -ne 0) { Write-Warning 'Nai personal runtime needs attention; QQ startup remains separate.' }
    } catch { Write-Warning 'Nai personal manager unavailable; QQ startup remains separate.' }
    if (-not (Test-Path -LiteralPath $node -PathType Leaf)) { throw 'Bundled SnowLuma Node is unavailable.' }
    Write-Host 'Nai personal runtime + independent QQ transport'
    Write-Host 'Checks do not call a model; the active personal runtime can perform scheduled internal work.'

    if (-not $CheckOnly) {
        $launcherLock = [Threading.Mutex]::new($false, 'Local\CodexTeamQQStackLauncher')
        if (-not $launcherLock.WaitOne(0)) { throw 'Another launcher is running. Wait for it to finish.' }
        $locked = $true
        $executionHost = Get-CurrentExecutionHostReadiness -ProjectRoot $projectRoot
        if (-not $executionHost.ready) {
            $transport = Join-Path $runtime 'desktop-transport'
            $recoveryRecord = Join-Path $projectRoot 'outputs/2026-10-31-tulpa-removal/INDEPENDENT-HOST-START.json'
            $dispatchTime = [DateTime]::UtcNow
            try {
                & (Join-Path $transport 'Invoke-ExplorerProcess.ps1') -StaticScriptPath (Join-Path $transport 'Start-IndependentHost.ps1') -Arguments '-HostOnly' | Out-Null
                if ($LASTEXITCODE -ne 0) { throw 'independent_host_dispatch_failed' }
                $deadline = $dispatchTime.AddSeconds(35)
                while ([DateTime]::UtcNow -lt $deadline) {
                    Start-Sleep -Milliseconds 500
                    if ([IO.File]::GetLastWriteTimeUtc($recoveryRecord) -lt $dispatchTime) { continue }
                    $recovery = Get-Content -Raw -LiteralPath $recoveryRecord | ConvertFrom-Json
                    if ($recovery.status -eq 'execution_host_ready') { break }
                    if ($recovery.status -eq 'refused') {
                        if ($recovery.reason -match '^[a-z_]{1,80}$') { Write-Host "Execution host recovery: $($recovery.reason)" }
                        else { Write-Host 'Execution host recovery: refused; see local recovery record.' }
                        break
                    }
                }
            } catch {
                Write-Host 'Execution host recovery could not be confirmed; continuing receiver startup.'
            }
        }
        $ports = @(3001, 3002) | ForEach-Object {
            [bool](Get-NetTCPConnection -LocalPort $_ -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1)
        }
        if (-not ($ports[0] -and $ports[1])) {
            $existing = @(Get-CimInstance Win32_Process -Filter "Name='node.exe'" | Where-Object {
                $_.ExecutablePath -and $_.ExecutablePath.StartsWith($luma, [StringComparison]::OrdinalIgnoreCase) -and
                $_.CommandLine -match '(?:^|\s|["\\/])index\.mjs(?:["\s]|$)'
            })
            if ($existing.Count -gt 0 -or $ports[0] -or $ports[1]) {
                Write-Host 'Luma is starting or partially online; keeping the existing process.'
            } else {
                & $lumaNode (Join-Path $PSScriptRoot 'start_luma.mjs') | Out-Null
                if ($LASTEXITCODE -ne 0) { throw 'Original Luma entry failed to start.' }
                Write-Host 'Started Luma. If login is needed, open http://127.0.0.1:5099/'
            }
        }
    }

    $ports = @(3001, 3002) | ForEach-Object {
        [bool](Get-NetTCPConnection -LocalPort $_ -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1)
    }
    Write-Host ('Luma ports: 3001={0}, 3002={1} (ports alone do not prove QQ login)' -f $ports[0], $ports[1])

    $privateList = Invoke-Manager 'privates'
    if ($privateList.status -eq 'configured') {
        foreach ($privateChannel in $privateList.privates) {
            if (-not $privateChannel.enabled -or $privateChannel.paused) {
                Write-Host ('Private {0}: disabled or paused; preserved.' -f $privateChannel.key)
                continue
            }
            $privateScope = @('--root', $privateChannel.root, '--session-id', $privateChannel.sessionId)
            if (-not $CheckOnly) {
                $privateStart = Invoke-Manager 'start' $privateScope
                Write-Host ('Private {0} start: {1}' -f $privateChannel.key, $privateStart.status)
            }
            $privateStatus = Invoke-Manager 'status' $privateScope
            Write-Host ('Private {0}: ready={1}' -f $privateChannel.key, $privateStatus.receiver.receiver_ready)
        }
    }
    $groupList = Invoke-Manager 'groups'
    if ($groupList.status -eq 'configured') {
        foreach ($group in $groupList.groups) {
            if (-not $group.enabled -or $group.paused) {
                Write-Host ('Group {0}: {1}; preserved.' -f $group.key, $group.state)
                continue
            }
            if (-not $CheckOnly) {
                $request = Invoke-Manager 'group-start' @('--route', $group.key, '--max-seconds', '86400', '--max-messages', '100')
                if ($request.status -eq 'refused' -and $request.reason -in @('existing_or_unverified_controller_state','existing_or_unverified_worker_state')) {
                    $before=Invoke-Manager 'group-status' @('--route',$group.key)
                    $worker=$before.worker
                    if ($before.supervisor.control -eq 'active' -and $before.supervisor.controller.state -in @('absent','stale_owner') -and
                        $worker.status -in @('configured','stale_lock') -and -not $worker.paused -and -not $worker.stopped -and
                        $worker.attempting -eq 0 -and $worker.unknown -eq 0) {
                        # Original recovery verifies dead identities and archives their
                        # exact leases. Pending inbox items are retained and do not
                        # prove a live writer. Pauses and UNKNOWN are never retried.
                        $recovery=Invoke-Manager 'group-recover' @('--route',$group.key)
                        $after=Invoke-Manager 'group-status' @('--route',$group.key)
                        if ($after.supervisor.control -eq 'active' -and $after.supervisor.controller.state -eq 'absent' -and
                            $after.worker.status -eq 'configured' -and $after.worker.lock_present -eq $false -and
                            -not $after.worker.paused -and -not $after.worker.stopped -and
                            $after.worker.attempting -eq 0 -and $after.worker.unknown -eq 0) {
                            $request=Invoke-Manager 'group-start' @('--route',$group.key,'--max-seconds','86400','--max-messages','100')
                        }
                    }
                }
                Write-Host ('Group {0} start: {1} (launch is separate from readiness)' -f $group.key, $request.status)
            } else {
                $groupStatus = Invoke-Manager 'group-status' @('--route', $group.key)
                Write-Host ('Group {0}: {1}, authenticated={2}, received={3}' -f $group.key,
                    $groupStatus.worker.status, $groupStatus.worker.authenticated, $groupStatus.worker.received)
            }
        }
        if (-not $CheckOnly) {
            Write-Host 'Final group readiness check (separate from process launch):'
            foreach ($group in $groupList.groups) {
                if (-not $group.enabled -or $group.paused) { continue }
                $finalGroupState = Invoke-Manager 'group-status' @('--route', $group.key)
                Write-Host ('Group {0}: {1}, authenticated={2}, received={3}, pending={4}, unknown={5}' -f $group.key,
                    $finalGroupState.worker.status, $finalGroupState.worker.authenticated,
                    $finalGroupState.worker.received, $finalGroupState.worker.pending, $finalGroupState.worker.unknown)
            }
        }
    }
    $executionHost = Get-CurrentExecutionHostReadiness -ProjectRoot $projectRoot
    if ($executionHost.ready) {
        Write-Host ('Execution host (current 奈 binding): ready ({0})' -f $executionHost.reason)
    } else {
        Write-Host ('Execution host (current 奈 binding): degraded ({0}); receiver readiness is reported separately.' -f $executionHost.reason) -ForegroundColor Yellow
    }
    $codex = @(Get-Process -Name Codex -ErrorAction SilentlyContinue)
    Write-Host ('Codex processes: {0} (process presence alone is not a connection)' -f $codex.Count)
    & $node (Join-Path $PSScriptRoot 'Check-Dsh.mjs')
    Write-Host 'Finished. Stop markers and UNKNOWN requests were left unchanged.'
} catch {
    Write-Host ('ERROR: ' + $_.Exception.Message) -ForegroundColor Red
} finally {
    if ($locked) { $launcherLock.ReleaseMutex(); $launcherLock.Dispose() }
    if (-not $NoPause) { Read-Host 'Press Enter to close' | Out-Null }
}

param(
    [ValidateSet('Review','StartService','LaunchDesktop','StopService','LaunchDefaultDesktop')]
    [string]$Mode = 'Review',
    [switch]$Approved,
    [string]$AdapterDirectory
)
$ErrorActionPreference = 'Stop'
$project = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../../..'))
$node = 'C:\apps\Luma\node.exe'
$entry = Join-Path $PSScriptRoot 'service_cli.mjs'
$config = Join-Path $project 'outputs/2026-10-31-tulpa-removal/desktop-connection.prepare.json'
# Resolve the currently registered package instead of retaining an installation
# path that disappears after a normal Codex update.
$appPackages = @(Get-AppxPackage -Name OpenAI.Codex -ErrorAction Stop | Where-Object {
    $_.PackageFamilyName -eq 'OpenAI.Codex_2p2nqsd0c76g0'
})
if ($appPackages.Count -ne 1) { throw '当前用户的 Codex 安装路径无法唯一核实；没有启动旧版。' }
$appExe = Join-Path $appPackages[0].InstallLocation 'app/ChatGPT.exe'
if (!(Test-Path -LiteralPath $appExe -PathType Leaf)) { throw '当前注册的 Codex 可执行文件不存在；没有启动旧版。' }
. (Join-Path $PSScriptRoot 'desktop_process.ps1')
. (Join-Path $PSScriptRoot 'desktop_launch.ps1')

function Invoke-Service([string]$Action) {
    $raw = & $node $entry $Action $config
    if ($LASTEXITCODE -ne 0) { throw '共享服务检查失败；没有切换桌面。' }
    return ($raw | ConvertFrom-Json)
}
function Require-ClosedDesktop {
    if (Get-LiveDesktopProcess) {
        throw '当前桌面仍在运行。请先正常退出；此入口不会强制结束聊天或进程。'
    }
}

if ($Mode -eq 'Review') {
    $review = Invoke-Service 'review'
    [pscustomobject]@{
        status = $review.status
        app_present = Test-Path -LiteralPath $appExe -PathType Leaf
        desktop_running = [bool](Get-LiveDesktopProcess)
        state_directory_exists = $review.state_directory_exists
        desktop_modified = $false
        qq_configuration_modified = $false
    } | ConvertTo-Json -Compress
    exit 0
}
if (-not $Approved) { throw '当前只获准备授权；实际启动或接入必须在 master 确认后显式使用 -Approved。' }

switch ($Mode) {
    'StartService' {
        $review = Invoke-Service 'review'
        if ($review.state_directory_exists) { throw '状态目录已存在，须先核实原实例；不会清锁或复用。' }
        $log = Join-Path $project 'outputs/2026-10-31-tulpa-removal/desktop-service-start.log'
        $errLog = Join-Path $project 'outputs/2026-10-31-tulpa-removal/desktop-service-start.stderr.log'
        $helper = Start-Process -FilePath $node -ArgumentList @($entry,'start',$config) -WindowStyle Hidden -PassThru -RedirectStandardOutput $log -RedirectStandardError $errLog
        $deadline = [DateTime]::UtcNow.AddSeconds(18)
        $settings = Get-Content -LiteralPath $config -Raw | ConvertFrom-Json
        $descriptor = Join-Path $settings.stateDir 'service.json'
        while ([DateTime]::UtcNow -lt $deadline) {
            if ($helper.HasExited) { throw '准备服务在就绪前退出；请检查固定错误记录。' }
            if (Test-Path -LiteralPath $descriptor -PathType Leaf) {
                $state = Invoke-Service 'status'
                if ($state.status -eq 'ready' -and $state.host_alive) {
                    '{"status":"service_ready","desktop_modified":false,"qq_configuration_modified":false}'
                    exit 0
                }
            }
            Start-Sleep -Milliseconds 150
        }
        throw '服务就绪尚未证实；没有切换桌面，不自动重启。'
    }
    'StopService' {
        Require-ClosedDesktop
        Invoke-Service 'stop' | ConvertTo-Json -Compress
    }
    'LaunchDesktop' {
        Require-ClosedDesktop
        $state = Invoke-Service 'status'
        if ($state.status -ne 'ready' -or -not $state.host_alive) { throw '共享服务未就绪。' }
        $settings = Get-Content -LiteralPath $config -Raw | ConvertFrom-Json
        $launchDirectory=$settings.stateDir
        if ($AdapterDirectory) {
            $adapterPath=[IO.Path]::GetFullPath($AdapterDirectory)
            $parent=[IO.Path]::GetFullPath((Join-Path $project 'outputs/2026-10-27-gpt-companion-roadmap/runtime-data/qq-worker-state'))
            if ([IO.Path]::GetDirectoryName($adapterPath) -ne $parent -or [IO.Path]::GetFileName($adapterPath) -notmatch '^desktop-adapter-[a-z0-9-]+$' -or ((Get-Item -LiteralPath $adapterPath).Attributes -band [IO.FileAttributes]::ReparsePoint)) { throw 'adapter_scope_refused' }
            $adapter=Get-Content -LiteralPath (Join-Path $adapterPath 'adapter.json') -Raw | ConvertFrom-Json
            $service=Get-Content -LiteralPath (Join-Path $settings.stateDir 'service.json') -Raw | ConvertFrom-Json
            $control=[uri]$adapter.control_url
            if ($adapter.schema -ne 'companion-desktop-adapter-v1' -or $control.Scheme -ne 'http' -or $control.Host -ne '127.0.0.1' -or $adapter.host_instance -ne $service.instance -or $adapter.host_pid -ne $service.host_pid) { throw 'adapter_binding_refused' }
            $actual=Invoke-RestMethod -Uri ($adapter.control_url+'/status') -Headers @{Authorization=('Bearer '+$adapter.control_token)} -TimeoutSec 3
            if (-not $actual.ready -or $actual.instance -ne $adapter.instance -or $actual.pid -ne $adapter.pid -or $actual.host_instance -ne $service.instance) { throw 'adapter_readiness_refused' }
            $launchDirectory=$adapterPath
        }
        $launch = Get-Content -LiteralPath (Join-Path $launchDirectory 'desktop.json') -Raw | ConvertFrom-Json
        if ($AdapterDirectory -and $launch.instance -ne $adapter.instance) { throw 'adapter_launch_instance_refused' }
        $url = $launch.environment.CODEX_APP_SERVER_WS_URL
        if ($launch.schema -ne 'companion-desktop-launch-v1' -or $url -notmatch '^ws://127\.0\.0\.1:[0-9]+/desktop/[A-Za-z0-9_-]{40,100}$') { throw '桌面连接信息未通过校验。' }
        $gateway = [uri]$url
        $process = Start-DesktopProcess -FilePath $appExe -WorkingDirectory ([IO.Path]::GetDirectoryName($appExe)) -Environment @{
            CODEX_APP_SERVER_WS_URL = $url
            CODEX_APP_SERVER_FORCE_CLI = $null
        }
        $connection = Wait-DesktopGatewayConnection -ProcessId $process.Id -GatewayPort $gateway.Port -TimeoutSeconds 20
        if ($connection.connected) {
            @{status='desktop_network_connected';launch='submitted';network_connected=$true;desktop_connection_complete=$false;connection_proof=$connection.proof;qq_configuration_modified=$false} | ConvertTo-Json -Compress
        } else {
            @{status='attention_required';launch='submitted';network_connected=$false;connection='unconfirmed';desktop_connection_complete=$false;connection_proof=$connection.proof;qq_configuration_modified=$false} | ConvertTo-Json -Compress
        }
    }
    'LaunchDefaultDesktop' {
        Require-ClosedDesktop
        $process = Start-DesktopProcess -FilePath $appExe -WorkingDirectory ([IO.Path]::GetDirectoryName($appExe)) -Environment @{
            CODEX_APP_SERVER_WS_URL = $null
            CODEX_APP_SERVER_FORCE_CLI = $null
        }
        '{"status":"default_desktop_launch_requested","verified_connected":false}'
    }
}

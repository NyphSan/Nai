function Start-DesktopProcess {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][string]$FilePath,
        [string[]]$ArgumentList = @(),
        [Parameter(Mandatory)][hashtable]$Environment,
        [string]$WorkingDirectory = [Environment]::CurrentDirectory
    )

    $startInfo = [Diagnostics.ProcessStartInfo]::new()
    $startInfo.FileName = $FilePath
    $startInfo.WorkingDirectory = $WorkingDirectory
    $startInfo.UseShellExecute = $false
    $startInfo.CreateNoWindow = $false
    $startInfo.WindowStyle = [Diagnostics.ProcessWindowStyle]::Normal
    foreach ($argument in $ArgumentList) { [void]$startInfo.ArgumentList.Add($argument) }
    foreach ($name in $Environment.Keys) {
        if ($null -eq $Environment[$name]) {
            [void]$startInfo.Environment.Remove([string]$name)
        } else {
            $startInfo.Environment[[string]$name] = [string]$Environment[$name]
        }
    }

    $process = [Diagnostics.Process]::Start($startInfo)
    if ($null -eq $process) { throw 'desktop_process_start_failed' }
    return $process
}

function Wait-DesktopGatewayConnection {
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)][int]$ProcessId,
        [Parameter(Mandatory)][int]$GatewayPort,
        [ValidateRange(1,60)][int]$TimeoutSeconds = 20,
        [scriptblock]$ConnectionQuery = { Get-NetTCPConnection -State Established -ErrorAction Stop }
    )

    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSeconds)
    while ([DateTime]::UtcNow -lt $deadline) {
        try {
            $connection = @(& $ConnectionQuery) | Where-Object {
                $_.State -eq 'Established' -and
                [int]$_.OwningProcess -eq $ProcessId -and
                $_.RemoteAddress -eq '127.0.0.1' -and
                [int]$_.RemotePort -eq $GatewayPort
            } | Select-Object -First 1
        } catch {
            return [pscustomobject]@{ connected = $false; proof = 'connection_observation_unavailable' }
        }
        if ($connection) {
            return [pscustomobject]@{ connected = $true; proof = 'tcp_established_to_loopback_gateway' }
        }
        Start-Sleep -Milliseconds 250
    }

    return [pscustomobject]@{ connected = $false; proof = 'connection_not_observed_within_deadline' }
}

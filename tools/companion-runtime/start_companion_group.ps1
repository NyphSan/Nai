[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$RuntimeRoot,

    [Parameter(Mandatory = $true)]
    [string]$SessionId,

    [string]$NodePath,

    [string]$ServicePath,

    [ValidateRange(1, 86400)]
    [int]$MaxSeconds = 86400,

    [ValidateRange(1, 100)]
    [int]$MaxMessages = 100
)

$ErrorActionPreference = 'Stop'
$resolvedRoot = (Resolve-Path -LiteralPath $RuntimeRoot).Path
if ([string]::IsNullOrWhiteSpace($SessionId)) { throw 'SessionId is required.' }
if ([string]::IsNullOrWhiteSpace($ServicePath)) {
    $ServicePath = Join-Path $PSScriptRoot 'companion_group_service.mjs'
}
if ([string]::IsNullOrWhiteSpace($NodePath)) {
    $nodeCommand = Get-Command node.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1
    $NodePath = [string]$nodeCommand.Source
}
if ([string]::IsNullOrWhiteSpace($NodePath) -or -not (Test-Path -LiteralPath $NodePath -PathType Leaf)) {
    throw 'NodePath must identify one existing executable file.'
}
if (-not (Test-Path -LiteralPath $ServicePath -PathType Leaf)) { throw 'ServicePath must identify one existing script file.' }
$nodeResolved = (Resolve-Path -LiteralPath $NodePath).Path
$serviceResolved = (Resolve-Path -LiteralPath $ServicePath).Path

$quoteWindowsArgument = {
    param([string]$Value)
    $builder = [System.Text.StringBuilder]::new()
    [void]$builder.Append('"')
    $slashes = 0
    foreach ($character in $Value.ToCharArray()) {
        if ($character -eq [char]92) { $slashes++; continue }
        if ($character -eq [char]34) {
            [void]$builder.Append(('\' * ($slashes * 2 + 1)))
            [void]$builder.Append([char]34)
            $slashes = 0
            continue
        }
        if ($slashes -gt 0) { [void]$builder.Append(('\' * $slashes)); $slashes = 0 }
        [void]$builder.Append($character)
    }
    if ($slashes -gt 0) { [void]$builder.Append(('\' * ($slashes * 2))) }
    [void]$builder.Append('"')
    return $builder.ToString()
}

$workerArguments = @($serviceResolved, 'run', '--root', $resolvedRoot, '--session-id', $SessionId,
    '--max-seconds', [string]$MaxSeconds, '--max-messages', [string]$MaxMessages)
$argumentLine = ($workerArguments | ForEach-Object { & $quoteWindowsArgument ([string]$_) }) -join ' '
$child = Start-Process -FilePath $nodeResolved -ArgumentList $argumentLine -WorkingDirectory (Split-Path -Parent $serviceResolved) `
    -WindowStyle Hidden -PassThru
[pscustomobject]@{
    status = 'started'
    pid = $child.Id
    mode = 'hidden_background'
    readiness = 'not_yet_verified'
    bounded_seconds = $MaxSeconds
    bounded_messages = $MaxMessages
} | ConvertTo-Json -Compress

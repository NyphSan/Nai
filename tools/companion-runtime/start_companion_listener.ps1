[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$RuntimeRoot,

    [Parameter(Mandatory = $true)]
    [string]$SessionId,

    [string]$NodePath,

    [ValidateSet('run', 'stop', 'resume', 'status')]
    [string]$Action = 'run',

    [switch]$Background
)

$ErrorActionPreference = 'Stop'
$resolvedRoot = (Resolve-Path -LiteralPath $RuntimeRoot).Path
$serviceScript = Join-Path $PSScriptRoot 'companion_listener_service.mjs'
if ([string]::IsNullOrWhiteSpace($NodePath)) {
    $nodeCommand = Get-Command node.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1
    $NodePath = [string]$nodeCommand.Source
}
if ([string]::IsNullOrWhiteSpace($NodePath) -or -not (Test-Path -LiteralPath $NodePath -PathType Leaf)) {
    throw 'NodePath must identify one existing executable file.'
}
$nodePathResolved = (Resolve-Path -LiteralPath $NodePath).Path
$arguments = @($serviceScript, '--root', $resolvedRoot, '--session-id', $SessionId, $Action)

if ($Background) {
    if ($Action -ne 'run') {
        throw 'Background mode is only supported for Action=run.'
    }
    $quoteWindowsArg = {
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
    $argumentLine = ($arguments | ForEach-Object { & $quoteWindowsArg ([string]$_) }) -join ' '
    $child = Start-Process -FilePath $nodePathResolved -ArgumentList $argumentLine -WorkingDirectory $PSScriptRoot -WindowStyle Hidden -PassThru
    [pscustomobject]@{ status = 'started'; pid = $child.Id; mode = 'hidden_background' } | ConvertTo-Json -Compress
    return
}

& $nodePathResolved @arguments
exit $LASTEXITCODE

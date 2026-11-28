[CmdletBinding()]
param(
    [ValidateSet('start','status','stop','resume')][string]$Action = 'status'
)
$ErrorActionPreference = 'Stop'
$project = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$entry = Join-Path $project 'tools/companion-runtime/companion_personal_runtime.mjs'
$profile = Join-Path $project 'outputs/2026-10-27-gpt-companion-roadmap/runtime-data'
$node = (Get-Command node.exe -CommandType Application | Select-Object -First 1).Source
if (!(Test-Path -LiteralPath $entry -PathType Leaf)) { throw 'Nai personal runtime is not installed.' }
# This entry deliberately does not start Luma, QQ listeners, Web, or Codex UI.
$raw = & $node $entry $Action --root $profile
$exitCode = $LASTEXITCODE
$value = (($raw | Out-String) | ConvertFrom-Json)
if ($exitCode -eq 0 -and $Action -in @('start','resume') -and $value.status -eq 'starting') {
    for ($attempt = 0; $attempt -lt 20; $attempt++) {
        Start-Sleep -Milliseconds 250
        $next = & $node $entry status --root $profile
        if ($LASTEXITCODE -ne 0) { continue }
        $observed = (($next | Out-String) | ConvertFrom-Json)
        if ($observed.status -eq 'running' -and $observed.descriptor.last_tick_at) { $value = $observed; break }
        if ($observed.descriptor.state -in @('failed','stopped')) { $value = $observed; break }
    }
}
$value | ConvertTo-Json -Depth 8 -Compress
exit $exitCode

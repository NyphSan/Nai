$ErrorActionPreference = 'Stop'
$sourcePath = Join-Path $PSScriptRoot 'Start-QQStack.ps1'
$tokens = $null
$parseErrors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile($sourcePath, [ref]$tokens, [ref]$parseErrors)
if ($parseErrors.Count) { throw 'launcher_parse_failed' }
$functionAst = $ast.Find({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -eq 'Test-ExecutionHostEvidence'
}, $true)
if (-not $functionAst) { throw 'readiness_function_missing' }
Invoke-Expression $functionAst.Extent.Text

$hash = 'a' * 64
$expectedOwner = 'C:\fixture\owner.json'
$prepare = [pscustomobject]@{
    schema = 'companion-shared-service-config-v1'
    cliPath = 'C:\fixture\codex.exe'
    expectedCliSha256 = $hash
}
$binding = [pscustomobject]@{ descriptor_path = $expectedOwner }
$owner = [pscustomobject]@{
    schema = 'companion-shared-host-v1'; instance = 'instance-1'; host_pid = 4242; cli_sha256 = $hash
}
$service = [pscustomobject]@{
    schema = 'companion-shared-service-v1'; instance = 'instance-1'; host_pid = 4242
}
$status = [pscustomobject]@{ status = 'ready'; host_alive = $true; binding_revision = 'fixture-v1' }
$process = [pscustomobject]@{ ProcessId = 4242; ExecutablePath = $prepare.cliPath }

function Assert-ReadinessCase([string]$Name, [bool]$ExpectedReady, [string]$ExpectedReason, [object]$Actual) {
    if ($Actual.ready -ne $ExpectedReady -or $Actual.reason -ne $ExpectedReason) {
        throw "fixture_failed:$Name"
    }
    Write-Output "PASS $Name"
}

$healthy = Test-ExecutionHostEvidence $prepare $binding $owner $service $status $process $hash $expectedOwner
Assert-ReadinessCase 'bound healthy host is ready' $true 'authenticated_binding' $healthy

$wrongBinding = [pscustomobject]@{ descriptor_path = 'C:\fixture\other\owner.json' }
$mismatch = Test-ExecutionHostEvidence $prepare $wrongBinding $owner $service $status $process $hash $expectedOwner
Assert-ReadinessCase 'wrong binding is degraded' $false 'binding_mismatch' $mismatch

$staleStatus = [pscustomobject]@{ status = 'refused'; host_alive = $false; binding_revision = 'fixture-v1' }
$stale = Test-ExecutionHostEvidence $prepare $binding $owner $service $staleStatus $process $hash $expectedOwner
Assert-ReadinessCase 'stale host is degraded' $false 'service_status_unready' $stale

$wrongProcess = [pscustomobject]@{ ProcessId = 4242; ExecutablePath = 'C:\fixture\other.exe' }
$wrongExe = Test-ExecutionHostEvidence $prepare $binding $owner $service $status $wrongProcess $hash $expectedOwner
Assert-ReadinessCase 'wrong executable is degraded' $false 'host_process_mismatch' $wrongExe

$wrongHash = Test-ExecutionHostEvidence $prepare $binding $owner $service $status $process ('b' * 64) $expectedOwner
Assert-ReadinessCase 'wrong CLI binding is degraded' $false 'host_identity_mismatch' $wrongHash

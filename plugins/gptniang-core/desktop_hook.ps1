# Windows UTF-8 stdin/stdout adapter for the scoped desktop hook.
$ErrorActionPreference = 'Stop'
$utf8 = New-Object System.Text.UTF8Encoding($false)
$child = $null
try {
    $reader = New-Object System.IO.StreamReader([Console]::OpenStandardInput(), $utf8, $true, 1024, $true)
    try { $raw = $reader.ReadToEnd() } finally { $reader.Dispose() }
    if ($utf8.GetByteCount($raw) -gt 65536) { throw 'input_limit' }
    $start = New-Object System.Diagnostics.ProcessStartInfo
    $start.FileName = 'C:/Users/LocalUser/.cache/codex-runtimes/codex-primary-runtime/dependencies/python/python.exe'
    $start.Arguments = '-X utf8 -B "' + (Join-Path $PSScriptRoot 'desktop_hook.py') + '"'
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.RedirectStandardInput = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $start.StandardOutputEncoding = $utf8
    $start.StandardErrorEncoding = $utf8
    $child = New-Object System.Diagnostics.Process
    $child.StartInfo = $start
    [void]$child.Start()
    $stdout = $child.StandardOutput.ReadToEndAsync()
    $stderr = $child.StandardError.ReadToEndAsync()
    $writer = New-Object System.IO.StreamWriter($child.StandardInput.BaseStream, $utf8, 1024, $true)
    try { $writer.Write($raw); $writer.Flush() } finally { $writer.Dispose() }
    $child.StandardInput.Close()
    if (-not $child.WaitForExit(6000)) { $child.Kill(); throw 'child_timeout' }
    $result = $stdout.GetAwaiter().GetResult()
    [void]$stderr.GetAwaiter().GetResult()
    if ($child.ExitCode -ne 0) { throw 'child_failed' }
    [void]($result | ConvertFrom-Json)
    [Console]::OutputEncoding = $utf8
    [Console]::Out.Write($result)
} catch {
    # Failed context collection never blocks normal conversation.
    [Console]::Out.WriteLine('{}')
} finally {
    if ($null -ne $child) { $child.Dispose() }
}
exit 0

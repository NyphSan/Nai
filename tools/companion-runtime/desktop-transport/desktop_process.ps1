# Windows can enumerate a terminated process whose ID can no longer be opened.
# Ignore only that confirmed absence; access/inspection failures remain blocking.
function Get-LiveDesktopProcess {
    foreach ($candidate in @(Get-Process -Name ChatGPT -ErrorAction SilentlyContinue)) {
        try {
            $actual = [Diagnostics.Process]::GetProcessById($candidate.Id)
            # Invoke explicitly: Windows PowerShell can turn a failed property
            # read into $null, which must never count as a live-process proof.
            if (-not $actual.get_HasExited()) { $actual }
        } catch {
            if ($_.Exception.InnerException -is [ArgumentException]) { continue }
            throw
        }
    }
}

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$StaticScriptPath,
    [AllowEmptyString()]
    [string]$Arguments = ''
)

$ErrorActionPreference = 'Stop'

function Resolve-FinalPath([string]$Path) {
    $full = [System.IO.Path]::GetFullPath($Path)
    $driveRoot = [System.IO.Path]::GetPathRoot($full)
    $cursor = $driveRoot
    $parts = $full.Substring($driveRoot.Length).Split([System.IO.Path]::DirectorySeparatorChar,
        [System.StringSplitOptions]::RemoveEmptyEntries)
    foreach ($part in $parts) {
        $candidate = Join-Path -Path $cursor -ChildPath $part
        $item = Get-Item -LiteralPath $candidate -Force -ErrorAction Stop
        if ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
            $target = $item.ResolveLinkTarget($true)
            if ($null -eq $target) { throw 'static_path_reparse_target_unavailable' }
            $cursor = $target.FullName
        } else {
            $cursor = $item.FullName
        }
    }
    return [System.IO.Path]::GetFullPath($cursor)
}

function Test-StrictChildPath([string]$Path, [string]$Root) {
    $prefix = $Root.TrimEnd('\') + '\'
    return $Path.StartsWith($prefix, [System.StringComparison]::OrdinalIgnoreCase)
}

try {
    if ($PSVersionTable.PSEdition -ne 'Core' -or $PSVersionTable.PSVersion.Major -lt 7) {
        throw 'powershell_7_required'
    }
    if (-not [System.IO.Path]::IsPathFullyQualified($StaticScriptPath)) {
        throw 'static_path_must_be_absolute'
    }
    if ($StaticScriptPath -match '[\r\n\x00]' -or $Arguments -match '[\r\n\x00]') {
        throw 'newline_or_nul_rejected'
    }
    if ([System.IO.Path]::GetExtension($StaticScriptPath) -ine '.ps1') {
        throw 'static_script_must_be_ps1'
    }
    if (-not [System.IO.File]::Exists($StaticScriptPath)) {
        throw 'static_script_not_found'
    }

    $scriptPath = Resolve-FinalPath $StaticScriptPath
    $allowedRoots = @(
        'C:\dev\Nai\tools',
        'C:\dev\Nai\outputs\2026-10-31-tulpa-removal'
    ) | ForEach-Object { Resolve-FinalPath $_ }
    $allowed = $false
    foreach ($root in $allowedRoots) {
        if (Test-StrictChildPath $scriptPath $root) { $allowed = $true; break }
    }
    if (-not $allowed) { throw 'static_script_outside_allowlist' }

    $pwsh = [System.IO.Path]::GetFullPath((Join-Path $PSHOME 'pwsh.exe'))
    if (-not [System.IO.File]::Exists($pwsh)) { throw 'powershell_executable_unavailable' }
    $workingDirectory = [System.IO.Path]::GetDirectoryName($scriptPath)
    $helperClass = 'CodexTeamExplorerDispatch_' + [Guid]::NewGuid().ToString('N')
    $source = @"
using System;
using System.Diagnostics;
using System.Runtime.InteropServices;
public static class $helperClass {
  [DllImport("user32.dll", SetLastError=true)]
  private static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint processId);
  private static void Release(object value) {
    if (value != null && Marshal.IsComObject(value)) Marshal.FinalReleaseComObject(value);
  }
  public static int Launch(string pwsh, string script, string arguments, string workingDirectory) {
    object location = null, root = null;
    int hwnd = 0;
    object windows = null, desktop = null, document = null, application = null;
    try {
      Type shellWindowsType = Type.GetTypeFromCLSID(new Guid("9482a0b2-acec-5165-8e4c-8442c4c8a544"), true);
      windows = Activator.CreateInstance(shellWindowsType);
      dynamic dispatch = windows;
      desktop = dispatch.FindWindowSW(ref location, ref root, 8, ref hwnd, 1);
      if (desktop == null || hwnd == 0) throw new InvalidOperationException("desktop_dispatch_unavailable");
      uint explorerPid;
      if (GetWindowThreadProcessId(new IntPtr(hwnd), out explorerPid) == 0 || explorerPid == 0)
        throw new InvalidOperationException("desktop_window_owner_unavailable");
      using (Process owner = Process.GetProcessById((int)explorerPid)) {
        if (!String.Equals(owner.ProcessName, "explorer", StringComparison.OrdinalIgnoreCase))
          throw new InvalidOperationException("desktop_window_owner_not_explorer");
      }
      dynamic desktopDispatch = desktop;
      document = desktopDispatch.Document;
      dynamic documentDispatch = document;
      application = documentDispatch.Application;
      if (application == null) throw new InvalidOperationException("desktop_application_unavailable");
      dynamic shellApplication = application;
      string commandLine = "-NoLogo -NoProfile -NonInteractive -WindowStyle Hidden -File \"" + script + "\"";
      if (!String.IsNullOrEmpty(arguments)) commandLine += " " + arguments;
      shellApplication.ShellExecute(pwsh, commandLine, workingDirectory, "open", 0);
      return (int)explorerPid;
    } finally {
      Release(application); Release(document); Release(desktop); Release(windows);
    }
  }
}
"@
    $type = Add-Type -TypeDefinition $source -Language CSharp -PassThru -ErrorAction Stop
    $explorerPid = [int]$type.GetMethod('Launch').Invoke($null, @($pwsh, $scriptPath, $Arguments, $workingDirectory))
    [pscustomobject]@{
        status = 'shell_execute_requested'
        explorer_pid = $explorerPid
        script = $scriptPath
        show = 0
    } | ConvertTo-Json -Compress
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    throw
}

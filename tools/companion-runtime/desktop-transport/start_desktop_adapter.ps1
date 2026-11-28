$ErrorActionPreference='Stop'
$project=[IO.Path]::GetFullPath((Join-Path $PSScriptRoot '../../..'))
$node='C:/apps/Luma/node.exe'
$output=Join-Path $project 'outputs/2026-10-31-tulpa-removal'
# Launch this helper through Explorer, outside the Desktop tool process tree.
Start-Process -FilePath $node -ArgumentList @((Join-Path $PSScriptRoot 'desktop_adapter.mjs')) -WindowStyle Hidden -RedirectStandardOutput (Join-Path $output 'desktop-adapter.log') -RedirectStandardError (Join-Path $output 'desktop-adapter.stderr.log')

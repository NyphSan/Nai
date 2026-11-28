param(
  [Parameter(Mandatory=$true)][string]$Path,
  [ValidateSet('zh-CN','en-US')][string]$Culture='zh-CN'
)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
$engine = $null
try {
  $item = Get-Item -LiteralPath $Path -ErrorAction Stop
  if ($item.PSIsContainer -or $item.Length -gt 26214400 -or $item.Extension -ne '.wav') {
    @{status='unavailable';code='ASR_INPUT_INVALID';text='';culture=$Culture;engine='Windows-SAPI-offline'} | ConvertTo-Json -Compress
    exit 0
  }
  Add-Type -AssemblyName System.Speech
  $info = [System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers()
  $recognizer = $info | Where-Object { $_.Culture.Name -eq $Culture } | Select-Object -First 1
  if ($null -eq $recognizer) {
    @{status='unavailable';code='ASR_RECOGNIZER_MISSING';text='';culture=$Culture;engine='Windows-SAPI-offline'} | ConvertTo-Json -Compress
    exit 0
  }
  $engine = New-Object System.Speech.Recognition.SpeechRecognitionEngine($recognizer)
  $engine.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar))
  $engine.InitialSilenceTimeout = [TimeSpan]::FromSeconds(2)
  $engine.BabbleTimeout = [TimeSpan]::FromSeconds(1)
  $engine.EndSilenceTimeout = [TimeSpan]::FromMilliseconds(700)
  $engine.EndSilenceTimeoutAmbiguous = [TimeSpan]::FromSeconds(1)
  $engine.SetInputToWaveFile($item.FullName)
  $parts = New-Object System.Collections.Generic.List[string]
  $confidences = New-Object System.Collections.Generic.List[double]
  $clock = [Diagnostics.Stopwatch]::StartNew()
  while ($clock.Elapsed.TotalSeconds -lt 22 -and $parts.Count -lt 40) {
    $remaining = [Math]::Max(0.5, 22 - $clock.Elapsed.TotalSeconds)
    $result = $engine.Recognize([TimeSpan]::FromSeconds([Math]::Min(4, $remaining)))
    if ($null -eq $result) { break }
    if (-not [string]::IsNullOrWhiteSpace($result.Text)) {
      $parts.Add($result.Text.Trim())
      $confidences.Add([double]$result.Confidence)
    }
  }
  $clock.Stop()
  if ($parts.Count -eq 0) {
    @{status='unavailable';code='ASR_NO_MATCH';text='';confidence=$null;culture=$Culture;engine='Windows-SAPI-offline'} | ConvertTo-Json -Compress
  } else {
    $average = ($confidences | Measure-Object -Average).Average
    @{status='ready';code=$null;text=($parts -join ' ');confidence=[Math]::Round($average,3);culture=$Culture;engine='Windows-SAPI-offline'} | ConvertTo-Json -Compress
  }
} catch {
  $code = 'ASR_UNAVAILABLE'
  if ($_.Exception -is [System.IO.FileNotFoundException] -or $_.Exception -is [System.IO.DirectoryNotFoundException]) { $code = 'ASR_INPUT_INVALID' }
  @{status='unavailable';code=$code;text='';culture=$Culture;engine='Windows-SAPI-offline'} | ConvertTo-Json -Compress
} finally {
  if ($null -ne $engine) { $engine.Dispose() }
}

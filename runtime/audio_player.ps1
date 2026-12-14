param(
  [string]$InitialFile = ''
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName PresentationCore

function Send-Json($payload) {
  try {
    $json = $payload | ConvertTo-Json -Compress -Depth 6
    [Console]::Out.WriteLine($json)
    [Console]::Out.Flush()
  } catch {
    [Console]::Out.WriteLine('{"ok":false,"error":"json-serialize-failed"}')
    [Console]::Out.Flush()
  }
}

$script:player = $null
$script:status = 'stopped'
$script:file = ''
$script:volume = 50

function Get-PlayerState {
  $position = 0.0
  $duration = 0.0
  try { $position = [double]$script:player.Position.TotalSeconds } catch { }
  try {
    if ($script:player.NaturalDuration.HasTimeSpan) {
      $duration = [double]$script:player.NaturalDuration.TimeSpan.TotalSeconds
    }
  } catch { }
  return @{
    status = $script:status
    position = [Math]::Round($position, 2)
    duration = [Math]::Round($duration, 2)
    volume = [int]$script:volume
    file = $script:file
  }
}

try {
  $script:player = New-Object System.Windows.Media.MediaPlayer
  $script:player.Volume = 0.5
} catch {
  Send-Json @{ ok = $false; error = "mediaplayer-init-failed: $($_.Exception.Message)" }
  exit 1
}

if ($InitialFile) {
  try {
    $script:file = $InitialFile
    $script:player.Open([Uri]$InitialFile)
    $script:player.Play()
    $script:status = 'playing'
  } catch {
    Send-Json @{ ok = $false; error = "initial-play-failed: $($_.Exception.Message)" }
  }
}

while ($true) {
  $line = [Console]::In.ReadLine()
  if ($null -eq $line) { break }
  $line = $line.Trim()
  if (-not $line) { continue }

  $cmd = $null
  try {
    $cmd = $line | ConvertFrom-Json
  } catch {
    Send-Json @{ ok = $false; error = 'bad-json' }
    continue
  }

  $id = $null
  try { $id = $cmd.id } catch { }
  $action = ''
  try { $action = [string]$cmd.action } catch { }

  try {
    switch ($action) {
      'play' {
        $file = [string]$cmd.file
        if ([string]::IsNullOrWhiteSpace($file)) {
          Send-Json @{ id = $id; ok = $false; error = 'missing-file'; state = (Get-PlayerState) }
          continue
        }
        if ($null -ne $cmd.volume) {
          $script:volume = [Math]::Max(0, [Math]::Min(100, [int]$cmd.volume))
        }
        $script:player.Volume = [Math]::Max(0.0, [Math]::Min(1.0, ($script:volume / 100.0)))
        try { $script:player.Stop() } catch { }
        try { $script:player.Close() } catch { }
        $script:file = $file
        $script:player.Open([Uri]$file)
        $script:player.Play()
        $script:status = 'playing'
        Start-Sleep -Milliseconds 250
        if ($null -ne $cmd.start) {
          $start = [double]$cmd.start
          if ($start -gt 0) {
            try { $script:player.Position = [TimeSpan]::FromSeconds($start) } catch { }
          }
        }
        Send-Json @{ id = $id; ok = $true; file = $file; state = (Get-PlayerState) }
      }
      'pause' {
        try { $script:player.Pause(); $script:status = 'paused' } catch { }
        Send-Json @{ id = $id; ok = $true; state = (Get-PlayerState) }
      }
      'resume' {
        try { $script:player.Play(); $script:status = 'playing' } catch { }
        Send-Json @{ id = $id; ok = $true; state = (Get-PlayerState) }
      }
      'stop' {
        try { $script:player.Stop() } catch { }
        $script:status = 'stopped'
        Send-Json @{ id = $id; ok = $true; state = (Get-PlayerState) }
      }
      'volume' {
        if ($null -ne $cmd.volume) {
          $script:volume = [Math]::Max(0, [Math]::Min(100, [int]$cmd.volume))
          $script:player.Volume = [Math]::Max(0.0, [Math]::Min(1.0, ($script:volume / 100.0)))
        }
        Send-Json @{ id = $id; ok = $true; state = (Get-PlayerState) }
      }
      'status' {
        Send-Json @{ id = $id; ok = $true; state = (Get-PlayerState) }
      }
      'quit' {
        try { $script:player.Stop() } catch { }
        try { $script:player.Close() } catch { }
        Send-Json @{ id = $id; ok = $true; state = (Get-PlayerState) }
        break
      }
      default {
        Send-Json @{ id = $id; ok = $false; error = "unknown-action: $action"; state = (Get-PlayerState) }
      }
    }
  } catch {
    Send-Json @{ id = $id; ok = $false; error = [string]$_.Exception.Message; state = (Get-PlayerState) }
  }
}

try { $script:player.Close() } catch { }

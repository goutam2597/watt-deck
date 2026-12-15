# Live sensor stream for the Watt Desk dashboard.
# Emits one compact JSON object per second on stdout.
#
# Portable across Windows 10/11 machines:
#   * CPU / GPU / disk use CIM formatted counters (locale independent).
#   * CPU package power uses the RAPL "Energy Meter" counter when the
#     platform exposes it. The value is milliwatts; 0 means unavailable.
#   * If a counter set is missing, that field simply stays 0.

$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

function Find-RaplPath {
  # Ask for this counter set by name first: it is much faster than enumerating
  # every counter on the machine. Fall back to a full scan on odd systems.
  $sets = @(Get-Counter -ListSet 'Energy Meter' -ErrorAction SilentlyContinue)
  if (-not $sets -or -not $sets[0].PathsWithInstances) {
    $sets = @(Get-Counter -ListSet * -ErrorAction SilentlyContinue)
  }
  $paths = @()
  foreach ($s in $sets) { $paths += @($s.PathsWithInstances) }

  # Package total only. Core instances are a few milliwatts and are not a
  # substitute for the whole CPU package.
  $p = $paths | Where-Object { $_ -like '*RAPL_Package0_PKG)\Power' } | Select-Object -First 1
  if (-not $p) {
    $p = $paths | Where-Object { $_ -like '*Package0_PKG)\Power' } | Select-Object -First 1
  }
  if (-not $p) {
    $p = $paths | Where-Object { $_ -like '*Energy Meter(_Total)\Power' } | Select-Object -First 1
  }
  return $p
}

$raplPath = Find-RaplPath
if ($raplPath) { [Console]::Error.WriteLine("RAPL: $raplPath") }
$lastRaplTry = 0

while ($true) {
  $ts = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds()
  $cpu = 0.0
  $perf = 0.0
  $gpu = 0.0
  $disk = 0.0
  $rapl = 0.0
  $gotCpu = $false

  # CPU: formatted CIM counters, available on Windows 10/11 for Intel and AMD.
  try {
    $ci = Get-CimInstance Win32_PerfFormattedData_Counters_ProcessorInformation `
      -Filter "Name='_Total'" -ErrorAction Stop
    if ($ci) {
      $cpu = [double]$ci.PercentProcessorUtility
      $perf = [double]$ci.PercentProcessorPerformance
      $gotCpu = $true
    }
  } catch { }

  # Older / unusual systems: fall back to performance counters.
  if (-not $gotCpu) {
    try {
      $s = (Get-Counter -Counter '\Processor Information(_Total)\% Processor Utility' `
        -SampleInterval 1 -MaxSamples 1 -ErrorAction Stop).CounterSamples
      if ($s) { $cpu = [double]$s[0].CookedValue; $gotCpu = $true }
    } catch {
      try {
        $s = (Get-Counter -Counter '\Processor(_Total)\% Processor Time' `
          -SampleInterval 1 -MaxSamples 1 -ErrorAction Stop).CounterSamples
        if ($s) { $cpu = [double]$s[0].CookedValue; $gotCpu = $true }
      } catch { }
    }
  }

  # GPU: sum all 3D engine instances. Works for iGPUs and discrete cards.
  try {
    $engines = Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUEngine `
      -ErrorAction Stop
    foreach ($e in $engines) {
      if ($e.Name -match 'engtype_3D') {
        $gpu += [double]$e.UtilizationPercentage
      }
    }
  } catch { }

  # Disk: total percent disk time.
  try {
    $d = Get-CimInstance Win32_PerfFormattedData_PerfDisk_PhysicalDisk `
      -Filter "Name='_Total'" -ErrorAction Stop
    if ($d) { $disk = [double]$d.PercentDiskTime }
  } catch { }

  # CPU package power from RAPL, in milliwatts. This is the real package
  # sensor, not a model. Rediscover periodically if it disappears.
  if (-not $raplPath -and ($ts - $lastRaplTry) -gt 30000) {
    $lastRaplTry = $ts
    $raplPath = Find-RaplPath
  }
  if ($raplPath) {
    try {
      $s = (Get-Counter -Counter $raplPath -SampleInterval 1 -MaxSamples 1 `
        -ErrorAction Stop).CounterSamples
      if ($s) { $rapl = [double]$s[0].CookedValue }
    } catch {
      $raplPath = $null
    }
  } else {
    Start-Sleep -Milliseconds 950
  }

  if ($gpu -lt 0) { $gpu = 0 }
  if ($gpu -gt 100) { $gpu = 100 }
  if ($disk -lt 0) { $disk = 0 }
  if ($disk -gt 100) { $disk = 100 }
  if ($cpu -lt 0) { $cpu = 0 }
  if ($perf -lt 0) { $perf = 0 }

  $row = [ordered]@{
    t    = $ts
    cpu  = [Math]::Round($cpu, 1)
    perf = [Math]::Round($perf, 1)
    gpu  = [Math]::Round($gpu, 1)
    disk = [Math]::Round($disk, 1)
    rapl = [Math]::Round($rapl, 1)
  }

  [Console]::WriteLine(($row | ConvertTo-Json -Compress))
  [Console]::Out.Flush()
}

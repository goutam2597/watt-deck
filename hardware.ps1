# One-shot hardware inventory for Watt Desk.
# Prints a single compact JSON object. No serial numbers are collected.
$ErrorActionPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$cpu = Get-CimInstance Win32_Processor | Select-Object -First 1
$cs = Get-CimInstance Win32_ComputerSystem
$os = Get-CimInstance Win32_OperatingSystem
$bb = Get-CimInstance Win32_BaseBoard
$bios = Get-CimInstance Win32_BIOS
$encl = Get-CimInstance Win32_SystemEnclosure
$battery = Get-CimInstance Win32_Battery | Select-Object -First 1

$mem = @()
foreach ($m in @(Get-CimInstance Win32_PhysicalMemory)) {
  $capGB = 0
  if ($m.Capacity) { $capGB = [Math]::Round($m.Capacity / 1GB, 1) }
  $mem += [ordered]@{
    capacityGB    = $capGB
    speedMHz      = [int]$m.Speed
    configuredMHz = [int]$m.ConfiguredClockSpeed
    manufacturer  = "$($m.Manufacturer)".Trim()
    partNumber    = "$($m.PartNumber)".Trim()
    smbiosType    = [int]$m.SMBIOSMemoryType
    formFactor    = [int]$m.FormFactor
    slot          = "$($m.DeviceLocator)".Trim()
  }
}

$gpus = @()
foreach ($g in @(Get-CimInstance Win32_VideoController)) {
  $vram = 0
  if ($g.AdapterRAM -and $g.AdapterRAM -gt 0) {
    $vram = [Math]::Round($g.AdapterRAM / 1GB, 2)
  }
  $gpus += [ordered]@{
    name      = "$($g.Name)".Trim()
    vramGB    = $vram
    driver    = "$($g.DriverVersion)".Trim()
    processor = "$($g.VideoProcessor)".Trim()
    pnp       = "$($g.PNPDeviceID)".Trim()
    status    = "$($g.Status)".Trim()
  }
}

$physical = @(Get-PhysicalDisk | Select-Object FriendlyName, MediaType, BusType, Size)
$disks = @()
foreach ($d in @(Get-CimInstance Win32_DiskDrive)) {
  $match = $physical | Sort-Object { [Math]::Abs([double]$_.Size - [double]$d.Size) } |
    Select-Object -First 1
  $media = "$($d.MediaType)".Trim()
  $bus = "$($d.InterfaceType)".Trim()
  if ($match -and "$($match.MediaType)".Trim()) { $media = "$($match.MediaType)".Trim() }
  if ($match -and "$($match.BusType)".Trim()) { $bus = "$($match.BusType)".Trim() }
  $sizeGB = 0
  if ($d.Size) { $sizeGB = [Math]::Round($d.Size / 1GB, 1) }
  $disks += [ordered]@{
    name   = "$($d.Model)".Trim()
    sizeGB = $sizeGB
    media  = $media
    bus    = $bus
  }
}

$chassis = @()
foreach ($c in @($encl.ChassisTypes)) { $chassis += [int]$c }

$pcType = 0
if ($cs.PCSystemType) { $pcType = [int]$cs.PCSystemType }
$totalGB = 0
if ($cs.TotalPhysicalMemory) { $totalGB = [Math]::Round($cs.TotalPhysicalMemory / 1GB, 1) }
$maxClock = 0
if ($cpu.MaxClockSpeed) { $maxClock = [int]$cpu.MaxClockSpeed }
$cores = 0
if ($cpu.NumberOfCores) { $cores = [int]$cpu.NumberOfCores }
$threads = 0
if ($cpu.NumberOfLogicalProcessors) { $threads = [int]$cpu.NumberOfLogicalProcessors }
$l3 = 0
if ($cpu.L3CacheSize) { $l3 = [int]$cpu.L3CacheSize }

$out = [ordered]@{
  cpu = [ordered]@{
    name         = "$($cpu.Name)".Trim()
    manufacturer = "$($cpu.Manufacturer)".Trim()
    cores        = $cores
    threads      = $threads
    maxClockMHz  = $maxClock
    socket       = "$($cpu.SocketDesignation)".Trim()
    l3KB         = $l3
  }
  system = [ordered]@{
    manufacturer = "$($cs.Manufacturer)".Trim()
    model        = "$($cs.Model)".Trim()
    totalGB      = $totalGB
    pcType       = $pcType
    chassisTypes = $chassis
    hasBattery   = [bool]$battery
    batteryName  = "$($battery.Name)".Trim()
  }
  board = [ordered]@{
    manufacturer = "$($bb.Manufacturer)".Trim()
    product      = "$($bb.Product)".Trim()
    version      = "$($bb.Version)".Trim()
  }
  bios = [ordered]@{
    version = "$($bios.SMBIOSBIOSVersion)".Trim()
    date    = "$($bios.ReleaseDate)".Trim()
  }
  os = [ordered]@{
    caption = "$($os.Caption)".Trim()
    version = "$($os.Version)".Trim()
    build   = "$($os.BuildNumber)".Trim()
    arch    = "$($os.OSArchitecture)".Trim()
  }
  memory = $mem
  gpus   = $gpus
  disks  = $disks
}

$out | ConvertTo-Json -Depth 6 -Compress

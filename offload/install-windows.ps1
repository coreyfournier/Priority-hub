# Sets up this Windows PC as the NAS's GPU worker that sleeps when idle and wakes on LAN.
# Run once in an elevated PowerShell (Run as administrator) from this folder:  .\install-windows.ps1
#
# It:
#  1. creates the state folder the agent and the sleep helper share
#  2. registers "NoteSearch sleep when idle" (runs sleep-when-idle.ps1 at startup, as SYSTEM, no sign-in needed)
#  3. turns off Windows' own sleep timer on mains power (the helper decides when to sleep, so a long job is never cut off)
#  4. lets the wired network card wake the PC with a magic packet
#  5. prints the network-card address and broadcast address to enter on the NAS's System page
# Then start the agent:  docker compose up -d   (needs .env with AGENT_TOKEN and ENRICHER_URL, see compose.yaml)
param([int]$IdleMinutes = 20)
$ErrorActionPreference = "Stop"

$here = $PSScriptRoot
$state = Join-Path $here "state"
New-Item -ItemType Directory -Force $state | Out-Null

$action = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$here\sleep-when-idle.ps1`" -IdleMinutes $IdleMinutes"
$trigger = New-ScheduledTaskTrigger -AtStartup
$principal = New-ScheduledTaskPrincipal -UserId "SYSTEM" -RunLevel Highest
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName "NoteSearch sleep when idle" -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName "NoteSearch sleep when idle"
Write-Host "Registered and started 'NoteSearch sleep when idle' ($IdleMinutes min)."

powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
Write-Host "Windows' own sleep timer is off on mains power; the helper puts the PC to sleep instead."

$nic = Get-NetAdapter -Physical | Where-Object { $_.Status -eq "Up" -and $_.MediaType -eq "802.3" } | Select-Object -First 1
if (-not $nic) {
    Write-Warning "No wired network card is connected. Wake-on-LAN needs a cable; Wi-Fi can't be woken reliably."
    exit 1
}
try {
    Set-NetAdapterPowerManagement -Name $nic.Name -WakeOnMagicPacket Enabled -ErrorAction Stop
    Write-Host "Wake on magic packet is on for $($nic.Name)."
} catch {
    Write-Warning "Could not turn on wake on magic packet for $($nic.Name): turn it on in Device Manager > the network card > Power Management and Advanced."
}
$ip = Get-NetIPAddress -InterfaceIndex $nic.ifIndex -AddressFamily IPv4 | Select-Object -First 1
$mac = $nic.MacAddress -replace "-", ":"
$broadcast = ""
if ($ip) {
    $addr = [System.Net.IPAddress]::Parse($ip.IPAddress).GetAddressBytes()
    $broadcast = (0..3 | ForEach-Object {
        $bits = [Math]::Min(8, [Math]::Max(0, $ip.PrefixLength - 8 * $_))
        $addr[$_] -bor ([int][Math]::Pow(2, 8 - $bits) - 1)
    }) -join "."
}
Write-Host ""
Write-Host "On the NAS: Priority Hub > System > GPU PC > Wake-on-LAN settings:"
Write-Host "  Network-card address: $mac"
Write-Host "  Broadcast address:    $broadcast"
Write-Host ""
Write-Host "Also check, once:"
Write-Host "  - BIOS/UEFI: Wake on LAN (or 'Power on by PCI-E') on, ErP / deep sleep off"
Write-Host "  - Docker Desktop: 'Start Docker Desktop when you sign in' on, and Windows signs in by itself after a"
Write-Host "    restart (Sysinternals Autologon), so the agent comes back after updates. Sleep and wake don't need this."
Write-Host "  - To keep the PC awake while you use it: create $state\stay-awake (delete it when done)."

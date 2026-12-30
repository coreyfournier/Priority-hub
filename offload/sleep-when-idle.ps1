# Puts this PC to sleep when the offload agent has had no AI jobs for a while. The NAS wakes it again (wake-on-LAN)
# when work is waiting. install-windows.ps1 runs this at startup as a scheduled task.
#
# The agent touches state\last-job at the start and end of every job. A file named stay-awake in the same folder
# keeps the PC awake (create it while you use or maintain the PC; delete it to go back to sleeping when idle).
param(
    [string]$StateDir = (Join-Path $PSScriptRoot "state"),
    [int]$IdleMinutes = 20
)

Add-Type -AssemblyName System.Windows.Forms
$log = Join-Path $StateDir "sleep-helper.log"
New-Item -ItemType Directory -Force $StateDir | Out-Null

function Write-Log($text) {
    $line = "$(Get-Date -Format s) $text"
    Add-Content -Path $log -Value $line
    if ((Get-Item $log).Length -gt 200KB) {
        Get-Content $log -Tail 500 | Set-Content "$log.tmp"; Move-Item -Force "$log.tmp" $log
    }
}

Write-Log "started: sleeping after $IdleMinutes min without AI jobs"
$awakeSince = Get-Date
$lastLoop = Get-Date
while ($true) {
    Start-Sleep -Seconds 30
    $now = Get-Date
    if (($now - $lastLoop).TotalSeconds -gt 90) {
        # the loop did not run for a while: the PC was asleep. Give the agent time to take the waiting work.
        Write-Log "awake again"
        $awakeSince = $now
    }
    $lastLoop = $now
    if (Test-Path (Join-Path $StateDir "stay-awake")) { continue }
    $last = $awakeSince
    $jobFile = Join-Path $StateDir "last-job"
    if (Test-Path $jobFile) {
        $t = (Get-Item $jobFile).LastWriteTime
        if ($t -gt $last) { $last = $t }
    }
    if (($now - $last).TotalMinutes -ge $IdleMinutes) {
        Write-Log "no AI jobs for $IdleMinutes min: going to sleep"
        [System.Windows.Forms.Application]::SetSuspendState([System.Windows.Forms.PowerState]::Suspend, $false, $false) | Out-Null
        $awakeSince = Get-Date
        $lastLoop = Get-Date
        Write-Log "awake again"
    }
}

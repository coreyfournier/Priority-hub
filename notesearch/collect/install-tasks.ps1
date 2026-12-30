<#
.SYNOPSIS
  Runs the Priority Hub collector and push agents from Windows Task Scheduler, so they work without an open window or
  Claude Code session.

.DESCRIPTION
  Registers tasks for the signed-in user (no administrator rights needed):
    - "Priority Hub collector": starts at log-on with no window (pyw.exe, or pythonw.exe when the py launcher isn't
      installed), restarts if it stops.
    - "Priority Hub agent - <name>": one per push agent (Teams, Zoom, artifacts ...), every N minutes, running
      `claude -p` with the agent's prompt. A run is skipped when the hub can't be reached (off the VPN), and never
      overlaps the previous run.
  Each agent's prompt is read from this folder's <NAME>_AGENT.md ("The prompt" block), with {HUB_URL} and {TIME_ZONE}
  filled in, its interval from the "/loop" line and its model from the "Model:" line (sonnet when there is none: never
  the Claude Code default, which is the most expensive model), and saved to %USERPROFILE%\.notesearch\agents\<name>.md. Output goes to
  %USERPROFILE%\.notesearch\logs\<name>-<date>.log (kept 7 days). Run the script again after updating the project to
  refresh the prompts; with -PromptsOnly it changes nothing else.

  `claude -p` can't stop to ask for permission: allow the tools each agent uses first (see -AllowedTools, or run the
  agent once in an interactive session and choose "always allow").

.EXAMPLE
  .\install-tasks.ps1 -Hub http://nas.local:8767 -TimeZone America/New_York
  Collector plus every agent, at their documented intervals.

.EXAMPLE
  .\install-tasks.ps1 -Hub http://nas.local:8767 -TimeZone America/New_York -Agents teams -Every 20 -AllowedTools "mcp__m365","PowerShell"
  Only the Teams agent, every 20 minutes, with those tools allowed.

.EXAMPLE
  .\install-tasks.ps1 -Hub http://nas.local:8767 -TimeZone America/New_York -Agents zoom -Model haiku
  The Zoom agent on Haiku. Running the script again later keeps an agent's model and allowed tools unless you give them.

.EXAMPLE
  .\install-tasks.ps1 -Hub http://nas.local:8767 -TimeZone America/New_York -PromptsOnly
  New prompts for the agents already set up here; their tasks, intervals, models and allowed tools stay as they are.

.EXAMPLE
  .\install-tasks.ps1 -Remove
  Removes every Priority Hub task (prompts and logs are kept).
#>
[CmdletBinding()]
param(
  [string]$Hub = "http://nas.local:8767",
  [string]$Name = $env:COMPUTERNAME.ToLower(),
  [string]$TimeZone = "",
  [string[]]$Agents = @(),            # e.g. teams, zoom, artifacts; empty = all
  [int]$Every = 0,                    # minutes between agent runs; 0 = each agent's own interval
  [string[]]$AllowedTools = @(),      # passed to claude -p --allowedTools
  [string]$Model = "",                # claude -p --model (sonnet, haiku, opus); empty = each agent's own (Model: line)
  [switch]$NoCollector,
  [switch]$NoAgents,
  [switch]$PromptsOnly,               # only refresh the prompts of agents already set up
  [switch]$Remove
)
$ErrorActionPreference = "Stop"
$Folder = "\Priority Hub\"
$Home_ = Join-Path $env:USERPROFILE ".notesearch"
$Project = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path

if ($Remove) {
  Get-ScheduledTask -TaskPath $Folder -ErrorAction SilentlyContinue | Unregister-ScheduledTask -Confirm:$false
  Write-Host "Removed the Priority Hub tasks. Prompts and logs in $Home_ are kept."
  return
}

# Tasks from the earlier manual setup (outside \Priority Hub\) would run the collector or an agent twice
$old = @(Get-ScheduledTask -ErrorAction SilentlyContinue | Where-Object {
  $_.TaskPath -ne $Folder -and ($_.Actions | Where-Object { "$($_.Execute) $($_.Arguments)" -match "notesearch\.collect|\.notesearch\\agents|_AGENT\.md" }) })
if ($old.Count -and -not $PromptsOnly) {
  Write-Warning ("These tasks from an earlier setup run the same things, so they would run twice: " +
    (($old | ForEach-Object { "$($_.TaskPath)$($_.TaskName)" }) -join ", ") +
    ". Remove them in Task Scheduler (or: Unregister-ScheduledTask -TaskName <name>) once the new tasks work.")
}

$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

# ---------------------------------------------------------------- the collector
if (-not $NoCollector -and -not $PromptsOnly) {
  $token = Join-Path $Home_ "token"
  if (-not (Test-Path $token)) { throw "No collector token at $token. Create one in Settings > Sources (Set up a collector on another computer) and save it there." }
  # Python with no window: the py launcher's pyw.exe, else the pythonw.exe beside python.exe (winget, the Microsoft
  # Store or a company install may leave the launcher out). Each is checked with its console twin for 3.10+.
  $pyw = $null
  $found = @()
  foreach ($n in "pyw.exe", "pythonw.exe") { $found += @(Get-Command $n -All -ErrorAction SilentlyContinue | ForEach-Object Source) }
  $found += @(Get-Command python.exe -All -ErrorAction SilentlyContinue | ForEach-Object { Join-Path (Split-Path $_.Source) "pythonw.exe" })
  foreach ($w in $found | Select-Object -Unique) {
    $console = Join-Path (Split-Path $w) ($(if ((Split-Path $w -Leaf) -ieq "pyw.exe") { "py.exe" } else { "python.exe" }))
    if (-not ((Test-Path $w) -and (Test-Path $console))) { continue }
    $ok = try { & $console -c "import sys; print(sys.version_info >= (3, 10))" 2>$null } catch { $null }
    if ("$ok".Trim() -eq "True") { $pyw = $w; break }
  }
  if (-not $pyw) { throw "No Python 3.10 or later was found (looked for pyw.exe and pythonw.exe). Install it from python.org, or with: winget install Python.Python.3.12" }
  Write-Host "Collector runs with $pyw"
  $action = New-ScheduledTaskAction -Execute $pyw -WorkingDirectory $Project `
    -Argument "-m notesearch.collect --hub $Hub --name $Name --token-file `"$token`""
  $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew
  Register-ScheduledTask -TaskPath $Folder -TaskName "Priority Hub collector" -Action $action -Principal $principal `
    -Trigger (New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME") -Settings $settings -Force | Out-Null
  Write-Host "Collector: starts at log-on (start it now with: Start-ScheduledTask -TaskPath '$Folder' -TaskName 'Priority Hub collector')"
}

# ---------------------------------------------------------------- the push agents
if (-not $NoAgents) {
  if (-not $PromptsOnly -and -not (Get-Command claude -ErrorAction SilentlyContinue)) { throw "The claude command (Claude Code) wasn't found on PATH." }
  if (-not $TimeZone) {
    $iana = $null
    try { [void][TimeZoneInfo]::TryConvertWindowsIdToIanaId((Get-TimeZone).Id, [ref]$iana) } catch { }
    if (-not $iana) { throw "Give your time zone, e.g. -TimeZone America/New_York (this PowerShell can't work it out)." }
    $TimeZone = $iana
  }
  $agentDir = Join-Path $Home_ "agents"; $logDir = Join-Path $Home_ "logs"
  New-Item -ItemType Directory -Force $agentDir, $logDir | Out-Null
  $files = Get-ChildItem (Join-Path $PSScriptRoot "*_AGENT.md")
  if (-not $files) { throw "No *_AGENT.md files next to this script." }
  foreach ($f in $files) {
    $id = ($f.BaseName -replace "_AGENT$", "").ToLower()
    if ($Agents.Count -and $Agents -notcontains $id) { continue }
    $text = Get-Content -Raw -Encoding UTF8 $f.FullName
    $m = [regex]::Match($text, "(?ms)^## The prompt\s*\r?\n.*?^``````[^\n]*\n(.*?)^``````")
    if (-not $m.Success) { Write-Warning "$($f.Name): no prompt block; skipped"; continue }
    $prompt = $m.Groups[1].Value.Replace("{HUB_URL}", $Hub.TrimEnd("/")).Replace("{TIME_ZONE}", $TimeZone)
    # the prompt's fingerprint as the hub works it out (collector_package.prompt_fingerprint): the collector reports it
    $raw = [Text.Encoding]::UTF8.GetBytes($m.Groups[1].Value.Replace("`r`n", "`n").TrimEnd())
    $fingerprint = (-join ([Security.Cryptography.SHA256]::Create().ComputeHash($raw) | ForEach-Object { $_.ToString("x2") })).Substring(0, 12)
    $versionFile = Join-Path $agentDir "$id.version"
    $minutes = $Every
    if (-not $minutes) {
      $loop = [regex]::Match($text, "(?m)^/loop (\d+)([mh]) ")
      $minutes = if ($loop.Success) { [int]$loop.Groups[1].Value * $(if ($loop.Groups[2].Value -eq "h") { 60 } else { 1 }) } else { 60 }
    }
    $own = [regex]::Match($text, "(?m)^Model: ``?([A-Za-z0-9.\-]+)``?")
    $model = if ($own.Success) { $own.Groups[1].Value } else { "sonnet" }
    $promptFile = Join-Path $agentDir "$id.md"
    if ($PromptsOnly) {
      if (-not (Test-Path $promptFile)) { Write-Host "Agent $($id): not set up here; left out"; continue }
      [IO.File]::WriteAllText($promptFile, $prompt, (New-Object Text.UTF8Encoding $false))
      [IO.File]::WriteAllText($versionFile, $fingerprint, (New-Object Text.UTF8Encoding $false))
      Write-Host "Agent $($id): prompt updated ($fingerprint); used from its next run"
      continue
    }
    [IO.File]::WriteAllText($promptFile, $prompt, (New-Object Text.UTF8Encoding $false))
    [IO.File]::WriteAllText($versionFile, $fingerprint, (New-Object Text.UTF8Encoding $false))
    $allow = if ($AllowedTools.Count) { "--allowedTools " + (($AllowedTools | ForEach-Object { "'$_'" }) -join " ") } else { "" }
    $runner = Join-Path $agentDir "run-$id.ps1"
    $before = if (Test-Path $runner) { Get-Content -Raw -Encoding UTF8 $runner } else { "" }
    if (-not $allow -and $before) {  # run again without -AllowedTools: keep the ones it has
      $had = [regex]::Match($before, "(--allowedTools (?:'[^']*' ?)+)")
      if ($had.Success) { $allow = $had.Groups[1].Value.Trim(); Write-Host "Agent $($id): keeping its allowed tools ($allow)" }
    }
    if ($Model) { $model = $Model }
    elseif ($before) {  # run again without -Model: keep the model it has (a local change survives an update)
      $had = [regex]::Match($before, "--model ([A-Za-z0-9.\-]+)")
      if ($had.Success -and $had.Groups[1].Value -ne $model) { $model = $had.Groups[1].Value; Write-Host "Agent $($id): keeping its model ($model)" }
    }
    @"
# Written by install-tasks.ps1: runs the $id agent once. Edit $id.md to change its prompt.
`$log = Join-Path '$logDir' ("$id-" + (Get-Date -Format yyyy-MM-dd) + ".log")
Get-ChildItem '$logDir' -Filter '$id-*.log' | Where-Object LastWriteTime -lt (Get-Date).AddDays(-7) | Remove-Item -ErrorAction SilentlyContinue
try { Invoke-WebRequest -UseBasicParsing -TimeoutSec 10 '$($Hub.TrimEnd("/"))/health' | Out-Null }
catch { Add-Content `$log "`$(Get-Date -Format s) the hub isn't reachable (off the VPN?): skipped"; exit 0 }
Add-Content `$log "===== `$(Get-Date -Format s) start"
Get-Content -Raw -Encoding UTF8 '$promptFile' | & claude -p --model $model $allow 2>&1 | Out-File -Append -Encoding utf8 `$log
Add-Content `$log "===== `$(Get-Date -Format s) end (exit `$LASTEXITCODE)"
exit `$LASTEXITCODE
"@ | Set-Content -Encoding UTF8 $runner
    # through conhost --headless: no window at all (powershell's -WindowStyle Hidden still flashes one every run)
    $action = New-ScheduledTaskAction -Execute "conhost.exe" -WorkingDirectory $Home_ `
      -Argument "--headless powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$runner`""
    $trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) -RepetitionInterval (New-TimeSpan -Minutes $minutes)
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable `
      -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes ([Math]::Max(20, $minutes - 5)))
    Register-ScheduledTask -TaskPath $Folder -TaskName "Priority Hub agent - $id" -Action $action -Principal $principal `
      -Trigger $trigger -Settings $settings -Force | Out-Null
    Write-Host "Agent $($id): every $minutes min on $model; prompt $promptFile; logs $logDir\$id-<date>.log"
  }
}
if ($PromptsOnly) { return }
Write-Host "`nSee them in Task Scheduler under 'Priority Hub' (Last Run Result 0x0 = fine). Remove them with: .\install-tasks.ps1 -Remove"

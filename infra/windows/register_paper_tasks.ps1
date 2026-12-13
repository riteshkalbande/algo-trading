# Registers Windows scheduled tasks for paper trading on this PC. Run it yourself, once, in PowerShell:
#   powershell -ExecutionPolicy Bypass -File infra\windows\register_paper_tasks.ps1 -Repo C:\algo-trading -Config C:\algo-paper\paper_us_etf.toml
# It creates three tasks for the current user (remove them with Unregister-ScheduledTask -TaskName "algo-paper-*"):
#   algo-paper-gateway  at logon: the gateway service (keep TWS / IB Gateway paper logged in before it starts)
#   algo-paper-decide   Tue-Sat at -DecideAt (local time): Yahoo refresh, then today's decision
#   algo-paper-parity   Tue-Sat 30 min after the decision: nightly parity
# Default 08:00 IST is after the US close (02:30 IST in winter) and well before the next open's OPG cut-off (19:58 IST).
# Keep the PC awake at those times (Settings > Power), and run from a folder outside OneDrive.
param(
    [Parameter(Mandatory = $true)][string]$Repo,
    [Parameter(Mandatory = $true)][string]$Config,
    [string]$Universe = "config\universe_us_etf.toml",
    [string]$DataOut = "C:\algo-paper\data\yahoo",
    [string]$DecideAt = "08:00",
    [string]$Python = "python"
)
$ErrorActionPreference = "Stop"
if ($Repo -match "OneDrive" -or $Config -match "OneDrive") { throw "Run the paper system from a folder outside OneDrive." }
$engine = Join-Path $Repo "engine"
$logDir = Join-Path (Split-Path $Config) "logs"
New-Item -ItemType Directory -Force $logDir | Out-Null
$env_ = "`$env:PYTHONPATH='src'; Set-Location '$engine';"

$gw = "$env_ & $Python -m quant paper gateway --config '$Config' *>> '$logDir\gateway.log'"
$decide = "$env_ & $Python -m quant fetch-yahoo --universe '$Universe' --out '$DataOut' *>> '$logDir\decide.log'; " +
          "& $Python -m quant paper decide --config '$Config' *>> '$logDir\decide.log'"
$parity = "$env_ & $Python -m quant paper parity --config '$Config' *>> '$logDir\parity.log'"

function Register($name, $cmd, $trigger) {
    $action = New-ScheduledTaskAction -Execute "powershell.exe" -Argument "-NoProfile -ExecutionPolicy Bypass -Command `"$cmd`""
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -ExecutionTimeLimit (New-TimeSpan -Days 30)
    Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
    Write-Host "registered $name"
}
$days = "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"
Register "algo-paper-gateway" $gw (New-ScheduledTaskTrigger -AtLogOn)
Register "algo-paper-decide" $decide (New-ScheduledTaskTrigger -Weekly -DaysOfWeek $days -At $DecideAt)
$parityAt = ([datetime]::ParseExact($DecideAt, "HH:mm", $null)).AddMinutes(30).ToString("HH:mm")
Register "algo-paper-parity" $parity (New-ScheduledTaskTrigger -Weekly -DaysOfWeek $days -At $parityAt)

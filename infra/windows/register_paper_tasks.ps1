# Registers Windows scheduled tasks for paper trading on this PC. Run it yourself, once, in PowerShell:
#   powershell -ExecutionPolicy Bypass -File infra\windows\register_paper_tasks.ps1 -Repo C:\algo-trading -Config C:\algo-paper\paper_us_etf.toml
# It creates three tasks for the current user (remove them with Unregister-ScheduledTask -TaskName "algo-paper-*"):
#   algo-paper-gateway  at logon: the gateway service (keep TWS / IB Gateway paper logged in before it starts)
#   algo-paper-decide   on -Days at -DecideAt (local time): Yahoo refresh, then today's decision
#   algo-paper-parity   30 min after the decision: nightly parity
# Default 08:00 IST Tue-Sat is after the US close (02:30 IST in winter) and well before the OPG cut-off (19:58 IST).
# Several paper runs on one PC: give each its own -Name (tasks become algo-paper-<Name>-gateway, ...), e.g.
#   ... -Name crypto -Config C:\algo-paper\paper_crypto.toml -Universe config\universe_crypto_inr.toml -DataOut C:\algo-paper\data\crypto_inr -DecideAt 06:00 -Days Monday,Tuesday,Wednesday,Thursday,Friday,Saturday,Sunday
#   ... -Name nse -Config C:\algo-paper\paper_nse_etf.toml -Universe config\universe_nse_etf.toml -DataOut C:\algo-paper\data\nse -DecideAt 18:00 -Days Monday,Tuesday,Wednesday,Thursday,Friday
# Keep the PC awake at those times (Settings > Power), and run from a folder outside OneDrive.
param(
    [Parameter(Mandatory = $true)][string]$Repo,
    [Parameter(Mandatory = $true)][string]$Config,
    [string]$Universe = "config\universe_us_etf.toml",
    [string]$DataOut = "C:\algo-paper\data\yahoo",
    [string]$DecideAt = "08:00",
    [string]$Python = "python",
    [string]$Name = "",
    [string[]]$Days = @("Tuesday", "Wednesday", "Thursday", "Friday", "Saturday")
)
$ErrorActionPreference = "Stop"
$Days = @($Days | ForEach-Object { $_ -split "," } | ForEach-Object { $_.Trim() } | Where-Object { $_ })  # -File passes "Mon,Tue" as one string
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
$prefix = if ($Name) { "algo-paper-$Name" } else { "algo-paper" }
Register "$prefix-gateway" $gw (New-ScheduledTaskTrigger -AtLogOn)
Register "$prefix-decide" $decide (New-ScheduledTaskTrigger -Weekly -DaysOfWeek $Days -At $DecideAt)
$parityAt = ([datetime]::ParseExact($DecideAt, "HH:mm", $null)).AddMinutes(30).ToString("HH:mm")
Register "$prefix-parity" $parity (New-ScheduledTaskTrigger -Weekly -DaysOfWeek $Days -At $parityAt)

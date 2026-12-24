# Asks Windows to run the program every weekday at 10:00 and again at 14:00.
# The second run only matters if the first was missed. Running twice is safe.
param([switch]$Remove)
$ErrorActionPreference = "Stop"
$name = "Crash model paper trading"

if ($Remove) {
    Unregister-ScheduledTask -TaskName $name -Confirm:$false
    Write-Host "The daily run is switched off."
    exit 0
}

$python = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
$action = New-ScheduledTaskAction -Execute $python -Argument "trade.py run" -WorkingDirectory $PSScriptRoot
$weekdays = "Monday", "Tuesday", "Wednesday", "Thursday", "Friday"
$triggers = @(
    New-ScheduledTaskTrigger -Weekly -DaysOfWeek $weekdays -At "10:00"
    New-ScheduledTaskTrigger -Weekly -DaysOfWeek $weekdays -At "14:00"
)
$options = New-ScheduledTaskSettingsSet -StartWhenAvailable -WakeToRun -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 1)
Register-ScheduledTask -TaskName $name -Action $action -Trigger $triggers -Settings $options -Force | Out-Null
Write-Host "Done. Windows will run the program every weekday at 10:00 and 14:00, your computer's time."
Write-Host "The computer must be on (or asleep) and you must be signed in. Results are added to log.txt."

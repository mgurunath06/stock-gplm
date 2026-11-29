# Stock GPLM "service" installer. Here, service means an always-on Windows scheduled task.
[CmdletBinding(DefaultParameterSetName = "Install")]
param(
    [Parameter(ParameterSetName = "Uninstall")]
    [switch]$Uninstall,

    [Parameter(ParameterSetName = "Status")]
    [switch]$Status
)

$ErrorActionPreference = "Stop"
$TaskName = "StockGPLM Supervisor"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Python = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$SourceRoot = Join-Path $RepoRoot "src"

if ($Uninstall) {
    Write-Host "Removing the '$TaskName' always-on scheduled task if it exists."
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed '$TaskName'."
    } else {
        Write-Host "'$TaskName' is not installed."
    }
    exit 0
}

if ($Status) {
    Write-Host "Showing the '$TaskName' always-on scheduled task."
    $Task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
    if (-not $Task) {
        Write-Host "'$TaskName' is not installed."
        exit 1
    }
    $Info = Get-ScheduledTaskInfo -TaskName $TaskName
    $Task | Select-Object TaskName, State
    $Info | Select-Object LastRunTime, LastTaskResult, NextRunTime, NumberOfMissedRuns
    exit 0
}

if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) {
    throw "Repository virtual-environment Python was not found: $Python"
}

$EscapedSource = $SourceRoot.Replace("'", "''")
$EscapedPython = $Python.Replace("'", "''")
$Command = "& { `$env:PYTHONPATH = '$EscapedSource'; & '$EscapedPython' -m stock_gplm.app.cli supervise }"
$PowerShell = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
$Action = New-ScheduledTaskAction `
    -Execute $PowerShell `
    -Argument "-NoProfile -NonInteractive -ExecutionPolicy Bypass -Command `"$Command`"" `
    -WorkingDirectory $RepoRoot
$Triggers = @(
    New-ScheduledTaskTrigger -AtStartup
    New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
)
$Principal = New-ScheduledTaskPrincipal `
    -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) `
    -LogonType S4U `
    -RunLevel Highest
$Settings = New-ScheduledTaskSettingsSet `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -DisallowStartIfOnBatteries:$false `
    -StopIfGoingOnBatteries:$false `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew

Write-Host "Installing or updating the '$TaskName' always-on scheduled task."
Write-Host "  Program: $Python -m stock_gplm.app.cli supervise"
Write-Host "  Working directory: $RepoRoot"
Write-Host "  PYTHONPATH: $SourceRoot"
Write-Host "  Triggers: system start and current-user logon"
Write-Host "  Runs while logged off; restarts every minute up to 999 times; no time limit"
Write-Host "  Battery restrictions: disabled"

$Task = New-ScheduledTask -Action $Action -Trigger $Triggers -Principal $Principal -Settings $Settings
Register-ScheduledTask -TaskName $TaskName -InputObject $Task -Force | Out-Null
Write-Host "Installed '$TaskName'."

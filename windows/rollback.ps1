# Switch between the rebuild supervisor and the old Live Lab. No data is deleted.
[CmdletBinding()]
param(
    [switch]$Forward,
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"
$TaskName = "StockGPLM Supervisor"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$Python = Join-Path $RepoRoot ".venv\Scripts\python.exe"
$SourceRoot = Join-Path $RepoRoot "src"
$AuditPath = Join-Path $RepoRoot "var\reports\burnin\rollback.log"
$Direction = if ($Forward) { "FORWARD" } else { "ROLLBACK" }
$script:StepNumber = 0

function Invoke-Step {
    param([string]$Description, [scriptblock]$Action)
    $script:StepNumber += 1
    Write-Output ("[{0}] {1}" -f $script:StepNumber, $Description)
    if ($DryRun) { return }
    $stamp = Get-Date -Format "yyyy-MM-ddTHH:mm:ssK"
    try {
        & $Action
        Add-Content -LiteralPath $AuditPath -Encoding utf8 -Value "$stamp $Direction OK $Description"
    } catch {
        Add-Content -LiteralPath $AuditPath -Encoding utf8 -Value "$stamp $Direction FAILED $Description - $($_.Exception.Message)"
        throw
    }
}

if (-not $DryRun) {
    if (-not (Test-Path -LiteralPath $Python -PathType Leaf)) { throw "Python not found: $Python" }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $AuditPath) | Out-Null
    $env:PYTHONPATH = $SourceRoot
}

if (-not $Forward) {
    Invoke-Step "Stop the new app with gplm stop" {
        & $Python -m stock_gplm.app.cli stop
        if ($LASTEXITCODE -ne 0) { throw "gplm stop exited $LASTEXITCODE" }
    }
    Invoke-Step "Stop and disable scheduled task '$TaskName'" {
        $task = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
        if ($task) {
            Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
            Disable-ScheduledTask -TaskName $TaskName | Out-Null
        }
    }
    Invoke-Step "Start the old Live Lab as Start_StockGLPM_Web.bat does" {
        # Use only the launcher's Live Lab command. Its downloader and /api/collector/start paths are deliberately
        # not invoked here: rollback must not perform a separate Oracle action.
        Start-Process -FilePath $Python `
            -ArgumentList "-m", "stock_gplm.app.live_lab", "--port", "8765" `
            -WorkingDirectory $RepoRoot `
            -WindowStyle Hidden
    }
} else {
    Invoke-Step "Stop old Live Lab processes launched from this repository" {
        $escapedRoot = [Regex]::Escape($RepoRoot)
        Get-CimInstance Win32_Process | Where-Object {
            $_.CommandLine -match $escapedRoot -and
            ($_.CommandLine -match "stock_gplm\.app\.live_lab" -or
             $_.CommandLine -match "Start_StockGLPM_Web\.bat" -or
             $_.CommandLine -match "stock_gplm\.app\.cloud_retention")
        } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force }
    }
    Invoke-Step "Enable scheduled task '$TaskName'" {
        Enable-ScheduledTask -TaskName $TaskName | Out-Null
    }
    Invoke-Step "Start scheduled task '$TaskName'" {
        Start-ScheduledTask -TaskName $TaskName
    }
}

if ($DryRun) {
    Write-Output "DRY RUN: no commands were executed and no audit record was written."
} else {
    Write-Output "$Direction complete. Audit: $AuditPath"
}

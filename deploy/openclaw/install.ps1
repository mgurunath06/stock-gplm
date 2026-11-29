$ErrorActionPreference = "Stop"

$source = Join-Path $PSScriptRoot "skills\stock-gplm"
$destination = Join-Path $env:USERPROFILE ".openclaw\skills\stock-gplm"
# gplm is not on PATH on this PC: point the skill at the repository launcher (windows\gplm.cmd, which uses .venv)
$launcher = (Resolve-Path (Join-Path $PSScriptRoot "..\..\windows\gplm.cmd")).Path
if ($launcher -match "\s") { throw "The launcher path contains spaces; the skill needs a path without spaces: $launcher" }

New-Item -ItemType Directory -Force -Path $destination | Out-Null
Copy-Item -Path (Join-Path $source "*") -Destination $destination -Recurse -Force
$skill = Join-Path $destination "SKILL.md"
$text = [IO.File]::ReadAllText($skill)
[IO.File]::WriteAllText($skill, $text.Replace("gplm agent", "$launcher agent"), (New-Object Text.UTF8Encoding $false))

& $launcher agent get_health
if ($LASTEXITCODE -ne 0) {
    throw "gplm agent get_health failed; check the Stock GPLM API and device token."
}

Write-Host "Installed the Stock GPLM OpenClaw skill (commands use $launcher)."
Write-Host "Manual steps:"
Write-Host "1. Restart the OpenClaw gateway."
Write-Host "2. Confirm the Telegram allowlist contains only the owner."
Write-Host "3. Keep the model provider on local Ollama so it costs nothing."
Write-Host "4. Send 'status' to the Telegram bot."
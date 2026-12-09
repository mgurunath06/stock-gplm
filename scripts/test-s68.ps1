$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot
$python = Join-Path $repo '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    throw "Project Python was not found at $python"
}

Push-Location $repo
try {
    $env:PYTHONPATH = 'src'
    & $python -m pytest -q tests\rebuild tests\test_s66*.py tests\test_s67_*.py tests\test_s68_*.py `
        --basetemp .test-tmp\s68-owner -p no:cacheprovider --ignore=tests\rebuild\pytest-of-user
    if ($LASTEXITCODE -ne 0) {
        throw "S68 test suite failed with exit code $LASTEXITCODE"
    }
} finally {
    Pop-Location
}

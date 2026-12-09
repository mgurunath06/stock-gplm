# StockGPLM watchdog: start the supervisor if it is not running. Runs at logon and every 5 minutes.
$log = 'H:\Guru\Learning\StockGLPM\app\.tmp\watchdog.log'
$running = Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match 'stock_gplm\.app\.cli supervise' }
if ($running) { exit 0 }
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
"$(Get-Date -Format s) supervisor not running -> starting" | Add-Content $log
$cmd = 'cmd.exe /c "cd /d H:\Guru\Learning\StockGLPM\app && set PYTHONPATH=H:\Guru\Learning\StockGLPM\app\src&& .venv\Scripts\python.exe -m stock_gplm.app.cli supervise > .tmp\supervise-' + $stamp + '.log 2>&1"'
$r = Invoke-CimMethod Win32_Process -MethodName Create -Arguments @{ CommandLine = $cmd; CurrentDirectory = 'H:\Guru\Learning\StockGLPM\app' }
"$(Get-Date -Format s) started rc=$($r.ReturnValue) pid=$($r.ProcessId)" | Add-Content $log

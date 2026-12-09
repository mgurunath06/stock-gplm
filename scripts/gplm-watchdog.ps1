# StockGPLM watchdog: start the supervisor if it is not running. Runs at logon and every 5 minutes.
# Launched by the "StockGPLM Watchdog" scheduled task through gplm-watchdog.vbs (wscript), so no console
# window ever appears. The supervisor is started with its window hidden (SW_HIDE); its child processes
# inherit that hidden console. Nothing is shown on screen.
$log = 'H:\Guru\Learning\StockGLPM\app\.tmp\watchdog.log'
$running = Get-CimInstance Win32_Process -Filter "Name='python.exe'" | Where-Object { $_.CommandLine -match 'stock_gplm\.app\.cli supervise' }
if ($running) { exit 0 }
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
"$(Get-Date -Format s) supervisor not running -> starting" | Add-Content $log
$cmd = 'cmd.exe /c "cd /d H:\Guru\Learning\StockGLPM\app && set PYTHONPATH=H:\Guru\Learning\StockGLPM\app\src&& .venv\Scripts\python.exe -m stock_gplm.app.cli supervise > .tmp\supervise-' + $stamp + '.log 2>&1"'
$startup = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ ShowWindow = [uint16]0 }
$r = Invoke-CimMethod Win32_Process -MethodName Create -Arguments @{ CommandLine = $cmd; CurrentDirectory = 'H:\Guru\Learning\StockGLPM\app'; ProcessStartupInformation = $startup }
"$(Get-Date -Format s) started hidden rc=$($r.ReturnValue) pid=$($r.ProcessId)" | Add-Content $log

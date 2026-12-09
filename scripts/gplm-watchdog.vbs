' Silent launcher for the StockGPLM watchdog. wscript has no console, and window style 0 keeps PowerShell hidden.
CreateObject("WScript.Shell").Run "powershell.exe -NoProfile -NonInteractive -WindowStyle Hidden -ExecutionPolicy Bypass -File ""H:\Guru\Learning\StockGLPM\app\scripts\gplm-watchdog.ps1""", 0, False

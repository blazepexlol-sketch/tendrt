$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
if (!(Test-Path '.venv\Scripts\python.exe')) { throw 'Сначала выполните .\install.ps1' }
$hostName = if ($env:TENDER_HOST) { $env:TENDER_HOST } else { '127.0.0.1' }
$port = if ($env:TENDER_PORT) { $env:TENDER_PORT } else { '3000' }
& .\.venv\Scripts\python.exe -m uvicorn app.web.main:app --host $hostName --port $port --no-access-log

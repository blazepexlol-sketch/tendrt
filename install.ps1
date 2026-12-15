$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$py = Get-Command py -ErrorAction SilentlyContinue
if ($py) { py -3.12 -m venv .venv } else { python -m venv .venv }
if (!(Test-Path '.venv\Scripts\python.exe')) { throw 'Не удалось создать виртуальное окружение Python 3.12.' }
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
if (!(Test-Path '.env')) { Copy-Item '.env.example' '.env' }
Write-Host 'Установка завершена. Запустите .\start.ps1'

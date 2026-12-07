$ErrorActionPreference = "Stop"
$root = $PSScriptRoot
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONIOENCODING = "utf-8"

Set-Location $root
& (Join-Path $root ".venv\Scripts\python.exe") "vip_mongo_spider.py"

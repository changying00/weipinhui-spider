$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$cookieFile = Join-Path $root "data\cookies\vip_cookies_acc3.json"
$watchLog = Join-Path $root "logs\watch_acc3.log"
$startedAt = Get-Date

"watcher started: $($startedAt.ToString('yyyy-MM-dd HH:mm:ss'))" | Set-Content -LiteralPath $watchLog -Encoding UTF8

$deadline = $startedAt.AddMinutes(12)
while ((Get-Date) -lt $deadline) {
    if (Test-Path -LiteralPath $cookieFile) {
        $item = Get-Item -LiteralPath $cookieFile
        if ($item.LastWriteTime -gt $startedAt.AddSeconds(-5)) {
            "cookie detected: $($item.LastWriteTime.ToString('yyyy-MM-dd HH:mm:ss'))" |
                Add-Content -LiteralPath $watchLog -Encoding UTF8
            break
        }
    }
    Start-Sleep -Seconds 5
}

if (-not (Test-Path -LiteralPath $cookieFile)) {
    "timeout: acc3 cookie not found" | Add-Content -LiteralPath $watchLog -Encoding UTF8
    exit 1
}

$item = Get-Item -LiteralPath $cookieFile
if ($item.LastWriteTime -le $startedAt.AddSeconds(-5)) {
    "timeout: acc3 cookie was not refreshed" | Add-Content -LiteralPath $watchLog -Encoding UTF8
    exit 1
}

$env:PYTHONIOENCODING = "utf-8"
$stamp = Get-Date -Format "yyyyMMdd_HHmmss"
$out = Join-Path $root "logs\crawl_acc3_$stamp.log"
$err = Join-Path $root "logs\crawl_acc3_$stamp.err.log"
$process = Start-Process `
    -FilePath (Join-Path $root ".venv\Scripts\python.exe") `
    -ArgumentList "vip_mongo_spider.py" `
    -WorkingDirectory $root `
    -WindowStyle Hidden `
    -RedirectStandardOutput $out `
    -RedirectStandardError $err `
    -PassThru

Set-Content -LiteralPath (Join-Path $root "run\crawl.pid") -Value $process.Id -Encoding ASCII
"crawler started: pid=$($process.Id), log=$err" |
    Add-Content -LiteralPath $watchLog -Encoding UTF8

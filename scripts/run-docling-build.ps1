$ErrorActionPreference = 'Stop'
$infraPath = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$logDirectory = Join-Path $infraPath 'logs'
New-Item -ItemType Directory -Path $logDirectory -Force | Out-Null
$logPath = Join-Path $logDirectory 'docling-build.log'
$exitPath = Join-Path $logDirectory 'docling-build.exitcode'
Remove-Item -LiteralPath $exitPath -ErrorAction SilentlyContinue
Set-Location -LiteralPath $infraPath
"Started: $(Get-Date -Format o)" | Set-Content -LiteralPath $logPath -Encoding UTF8
$drive = (Get-Item -LiteralPath $infraPath).PSDrive.Name + ':'
$freeBytes = (Get-CimInstance Win32_LogicalDisk -Filter "DeviceID='$drive'").FreeSpace
if ($null -eq $freeBytes -or $freeBytes -lt 30GB) {
    "Stopped: disk $drive has less than 30 GB free; Docling build was not started." | Add-Content -LiteralPath $logPath -Encoding UTF8
    Set-Content -LiteralPath $exitPath -Value 2 -Encoding ASCII
    exit 2
}
$result = 1
try {
    $ErrorActionPreference = 'Continue'
    docker compose up -d --build docling-service *>> $logPath
    $result = $LASTEXITCODE
} catch {
    "Build command error: $($_.Exception.Message)" | Add-Content -LiteralPath $logPath -Encoding UTF8
} finally {
    $ErrorActionPreference = 'Stop'
}
"Finished: $(Get-Date -Format o)" | Add-Content -LiteralPath $logPath -Encoding UTF8
"Exit code: $result" | Add-Content -LiteralPath $logPath -Encoding UTF8
Set-Content -LiteralPath $exitPath -Value $result -Encoding ASCII
exit $result

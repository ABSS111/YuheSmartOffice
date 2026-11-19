# scripts\start_all.ps1
# One-click startup: opens three PowerShell windows
# (Celery default / Celery vision / Django), equivalent to running
# start_celery.ps1 + start_vision_worker.ps1 + start_dev.ps1 manually.

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $Root

Write-Host "Starting VLM-RAG one-click environment..." -ForegroundColor Cyan
Write-Host "  Window 1: Celery text worker (default)"
Write-Host "  Window 2: Celery vision worker (vision)"
Write-Host "  Window 3: Django :9380"
Write-Host ""

Start-Process powershell -ArgumentList "-ExecutionPolicy Bypass -File `"$Root\scripts\start_celery.ps1`"" -WorkingDirectory $Root
Start-Process powershell -ArgumentList "-ExecutionPolicy Bypass -File `"$Root\scripts\start_vision_worker.ps1`"" -WorkingDirectory $Root
Start-Process powershell -ArgumentList "-ExecutionPolicy Bypass -File `"$Root\scripts\start_dev.ps1`"" -WorkingDirectory $Root

Write-Host "Three windows opened. Check each window's log for errors." -ForegroundColor Green
Write-Host "Open http://127.0.0.1:9380/" -ForegroundColor Green

param(
  [int]$Concurrency = 1,
  [string]$LogLevel = "info"
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$env:ENABLE_VISION_WORKER = "True"

Write-Host "Starting VLM-RAG vision worker..."
Write-Host "This worker requires local Torch/Byaldi/ColPali dependencies and model files."

.\.venv\Scripts\celery.exe -A __000__django worker -n vision@local -Q vision -P solo -c $Concurrency --loglevel=$LogLevel

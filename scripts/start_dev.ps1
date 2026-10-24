param(
  [string]$HostName = "127.0.0.1",
  [string]$Port = "9380"
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $Root

python manage.py runserver "$HostName`:$Port"


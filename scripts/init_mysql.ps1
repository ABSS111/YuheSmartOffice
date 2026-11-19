param(
  [string]$HostName = "127.0.0.1",
  [string]$Port = "3306",
  [string]$User = "root",
  [string]$Database = "yf_vision_rag",
  [switch]$SeedOnly
)

$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $Root

if (-not (Get-Command mysql -ErrorAction SilentlyContinue)) {
  throw "未找到 mysql 命令，请先安装 MySQL Client 或手动执行 data\init 下 SQL。"
}

if (-not (Test-Path ".env") -and (Test-Path "data\init\.env.mysql.example")) {
  Copy-Item "data\init\.env.mysql.example" ".env"
  Write-Host "已创建 .env（MySQL 模板），请确认密码和连接信息。"
}

if (-not $SeedOnly) {
  # 注意：必须用 cmd 原始重定向，不能用 PowerShell 管道。
  # PS 5.1 管道会按控制台代码页(GBK)重新编码 UTF-8 内容，
  # 导致含中文的 SQL 语法错误(ERROR 1064)。
  cmd /c "mysql -h $HostName -P $Port -u $User -p --default-character-set=utf8mb4 < data\init\mysql_create_database.sql"
  python manage.py migrate
}

cmd /c "mysql -h $HostName -P $Port -u $User -p --default-character-set=utf8mb4 $Database < data\init\mysql_seed.sql"
Write-Host "MySQL 初始化完成：$Database"

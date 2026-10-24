# 脚本说明

## MySQL 初始化

```powershell
powershell -ExecutionPolicy Bypass -File scripts\init_mysql.ps1 -HostName 127.0.0.1 -Port 3306 -User root -Database yf_vision_rag
```

只重新导入种子数据：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\init_mysql.ps1 -HostName 127.0.0.1 -Port 3306 -User root -Database yf_vision_rag -SeedOnly
```

## 启动 Django

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start_dev.ps1
```

访问：

```text
http://127.0.0.1:9380/
```

## 启动 Celery（本机双 Worker）

不要用 docker `yf-rag-celery`。完整解析需要两个窗口：

文字队（default）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start_celery.ps1
```

页图队（vision）：

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start_vision_worker.ps1
```

自检：

```powershell
.\.venv\Scripts\celery.exe -A __000__django inspect ping
```

实测基线见：

```text
__000__doc\__003__operations\当前实测环境与测试数据.md
```

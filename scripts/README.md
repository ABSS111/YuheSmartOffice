# 脚本说明

## 一键启动（三个窗口）

```powershell
powershell -ExecutionPolicy Bypass -File scripts\start_all.ps1
```

等价于手动开三个窗口：`start_celery.ps1` + `start_vision_worker.ps1` + `start_dev.ps1`。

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

本地 Django 启动时会预热已有视觉索引的启用知识库。相同 ColPali 模型在同一检索进程中共用权重，等待日志出现「视觉索引预热完成」即可发起检索。设置 `VISION_PREWARM_ON_STARTUP=false` 可关闭。

Gunicorn 单 worker 默认预热。多 worker 可显式设置 `VISION_PREWARM_ON_STARTUP=true`，每个 worker 都会加载自己的模型权重。单张 4 GB 显卡可配置 `GUNICORN_WORKERS=1`。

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

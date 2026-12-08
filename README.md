# YF Vision RAG

YF Vision RAG 是基于 Django + Celery 的企业级 RAG 演示项目，覆盖文本 RAG、多模态页图 RAG、租户、模型管理、知识库、文档管理、会话、反馈、评测、用量成本、内容安全、审计与健康监控等能力。

## 目录入口

项目按模块化单体的目录结构组织：`config/` 统一装配 Django 与 Celery，`apps/` 按业务模块归档，模块内部保留原有实现。

```text
localGPT-Vision-main/
├── config/
│   ├── settings/
│   │   ├── base.py
│   │   ├── local.py
│   │   └── production.py
│   ├── urls.py
│   ├── celery.py
│   ├── middleware.py
│   ├── asgi.py
│   └── wsgi.py
├── apps/
│   ├── core/                 # 公共配置
│   ├── rag/                  # 现有 RAG 核心、模型与基础能力
│   ├── kb/
│   ├── document/
│   ├── chunker/
│   ├── conversation/
│   ├── llm/
│   ├── rag_conf/
│   ├── intention_type/
│   ├── ner_dict/
│   ├── colpali/
│   ├── tenant/
│   ├── ops/
│   ├── evaluation/           # 评测接口
│   ├── auth/
│   └── agents/
├── frontend/
├── docs/
├── legacy/flask/             # 历史 Flask 工程
├── evaluation/               # 独立评测脚本
├── model/
├── data/
├── docker/
├── scripts/
├── tests/
├── pyproject.toml
├── uv.lock
└── manage.py
```

默认配置入口为 `config.settings`，统一加载 `config/settings/base.py`。`local.py` 和 `production.py` 是同一配置的环境入口；环境文件仍由 `DJANGO_ENV=local/test/prod` 选择，生产启动需沿用 `DJANGO_ENV=prod` 及原有环境变量。依赖继续通过 `pyproject.toml` 和 `uv.lock` 管理。

- 项目结构说明：`docs/project_docs/项目结构说明.md`
- 需求清单：`docs/requirements/vlm-rag需求清单.md`
- 环境启动文档：`docs/operations/环境启动文档.md`
- 业务测试文档：`docs/testing/业务测试文档.md`
- VLM-RAG 测试文档：`docs/testing/vlm-rag测试文档.md`

## 快速启动

开发环境使用 **MySQL**（独立库 `yf_vision_rag`），并复用本机已有 Redis / MinIO / Elasticsearch。配置见 `.env.local`。

```powershell
set DJANGO_ENV=local
powershell -ExecutionPolicy Bypass -File scripts\init_mysql.ps1 -HostName 127.0.0.1 -Port 3306 -User root -Database yf_vision_rag
python manage.py runserver 9380
```

需要异步任务时启动 Celery：

```powershell
celery -A config worker -n e2e@local -Q default -P solo -l info
celery -A config worker -n vision@local -Q vision -P solo -l info
```

也可用脚本：`scripts\start_dev.ps1`、`start_celery.ps1`、`start_vision_worker.ps1`。

目录迁移后需使用新包名重启 Django 和 Celery Worker。Celery 默认任务名随模块路径变化，切换前应先处理完旧 Worker 的在途任务和旧队列中的任务。

## 访问地址

- 前端页面：`http://127.0.0.1:9380/`
- Swagger：`http://127.0.0.1:9380/api/docs/`
- 默认账号：`admin` / `admin123`

## 验证命令

```powershell
powershell -ExecutionPolicy Bypass -File scripts\run_checks.ps1
```

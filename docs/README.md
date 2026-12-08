# VLM-RAG 文档索引

当前项目文档已按用途分类归档：

- `project_docs`：项目结构、架构说明、开发说明
- `requirements`：业务需求清单、分期规划
- `testing`：业务测试文档、实验验证文档
- `operations`：环境启动、部署、初始化、运维说明、**当前实测基线**
- `讲义.md`：课程讲义（视觉 RAG / 双引擎培训）
- `legacy_jarvis`：历史参考工程归档，不作为当前主入口

## 常用文档（先看这些）

| 文档 | 用途 |
| --- | --- |
| [`operations/当前实测环境与测试数据.md`](./operations/当前实测环境与测试数据.md) | **2026-09-17 环境、种子、演示库、套件结果一览** |
| [`operations/环境启动文档.md`](./operations/环境启动文档.md) | 怎么起 Django / 本机 Celery 双 Worker |
| [`testing/vlm-rag测试文档.md`](./testing/vlm-rag测试文档.md) | 功能用例与实测记录 |
| [`testing/业务测试文档.md`](./testing/业务测试文档.md) | 页面业务链路验收 |
| [`project_docs/项目结构说明.md`](./project_docs/项目结构说明.md) | 代码目录 |
| [`requirements/vlm-rag需求清单.md`](./requirements/vlm-rag需求清单.md) | 需求清单 |
| [`讲义.md`](./讲义.md) | 培训讲义 |

## 当前入口与约定（摘要）

- 控制台：`http://127.0.0.1:9380/`
- 后端：`manage.py`；前端：`frontend/index.html`
- Celery：**本机** `default`（`e2e@local`）+ `vision`（`vision@local`）；不要用 docker `yf-rag-celery`
- Rerank 种子：`qwen3-rerank`
- 主演示混合库：`0cbeb584b2fd444dbcf4256375c08cff`
- Tongyi Key：页面配置；文档只写脱敏 `sk-e****fd1f`
- 角色：只读 `viewer`、编辑 `editor`、管理员 `admin`

## 上游说明

早期原型来自 [localGPT-Vision](https://github.com/PromtEngineer/localGPT-Vision)。上游英文 README（`python app.py` / `:5050`）已过时，**不要按它启动当前工程**。历史材料见 `legacy_jarvis/`。

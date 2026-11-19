# Dify 云平台检索接口联调指南

本指南适用于在 Windows 上开发、尚无公网地址的项目。检索接口为 `POST /api/v1/search`，使用 Bearer API Key。截图里的 `http://172.28.204.115:9380/api/v1/search` 是内网地址，用于本地验证。Dify 云平台通过 ngrok 提供的公网 HTTPS 地址调用同一路径。

## 1. 验证内网检索接口

启动提供 `/api/v1/search` 的服务。在准备运行 ngrok 的 Windows 机器上打开 PowerShell，执行下面的请求。按提示输入接口 API Key，不含 `Bearer ` 前缀，并把问题换成能命中测试数据的内容。

```powershell
$ragOrigin = 'http://172.28.204.115:9380'
$ragApiKey = Read-Host '输入检索接口 API Key' -AsSecureString
$ragCredential = [System.Management.Automation.PSCredential]::new('rag', $ragApiKey)
$ragHeaders = @{ Authorization = 'Bearer ' + $ragCredential.GetNetworkCredential().Password }
$ragBody = @{ query = '替换成测试问题'; top_k = 3 } | ConvertTo-Json
Invoke-RestMethod -Method Post -Uri "$ragOrigin/api/v1/search" `
    -Headers $ragHeaders -ContentType 'application/json; charset=utf-8' `
    -Body ([Text.Encoding]::UTF8.GetBytes($ragBody))
```

如果检索服务与 ngrok 在同一台机器上，也可以把 `$ragOrigin` 改成 `http://127.0.0.1:9380`，并确认同一条请求能成功。后面启动隧道时使用实际测通的地址。开启公网入口前，用相同的请求去掉 `-Headers $ragHeaders`，确认接口会拒绝缺少 API Key 的请求。

## 2. 安装 ngrok

注册 ngrok 账号，在 [ngrok 控制台](https://dashboard.ngrok.com/get-started/your-authtoken) 复制 Authtoken。在 PowerShell 执行以下命令，并替换第二行里的占位值。如果安装后找不到 `ngrok` 命令，重新打开 PowerShell。

```powershell
winget install ngrok -s msstore
ngrok config add-authtoken "替换成你的Authtoken"
```

Authtoken 供本机 ngrok 客户端登录使用。Dify 使用第 1 步的检索接口 API Key。[ngrok Windows 安装指南](https://ngrok.com/download/windows)

## 3. 启动 HTTPS 隧道

在第 1 步的 PowerShell 窗口创建临时配置文件。

```powershell
$ragPolicyPath = Join-Path $env:TEMP 'dify-rag-policy.yml'
if (-not (Test-Path -LiteralPath $ragPolicyPath)) {
    New-Item -ItemType File -Path $ragPolicyPath | Out-Null
}
notepad $ragPolicyPath
```

用以下内容覆盖策略文件并保存。ngrok 只转发 `POST /api/v1/search`，其他请求直接返回 `404`。检索服务负责校验转发过来的 `Authorization: Bearer ...`。[ngrok 路径规则](https://ngrok.com/docs/gateway/traffic-policy/actions/custom-response)

```yaml
on_http_request:
  - expressions:
      - "req.method != 'POST' || req.url.path != '/api/v1/search'"
    actions:
      - type: custom-response
        config:
          status_code: 404
          body: "Not found"
```

在同一个 PowerShell 窗口运行以下命令，复制终端 `Forwarding` 一栏的 `https://...` 地址。联调期间保持检索服务和 ngrok 都在运行。同机使用回环地址时无需修改服务监听配置。Dify 发起的是服务端请求，无需修改 CORS。[ngrok HTTP/S 隧道](https://ngrok.com/docs/gateway/endpoints/http)

```powershell
ngrok http $ragOrigin --traffic-policy-file $ragPolicyPath
```

## 4. 填写 Dify 的 HTTP 请求节点

在 Dify 云平台的 Chatflow 或 Workflow 中添加 **HTTP 请求**节点，连接到开始节点并按表填写。[Dify HTTP 请求节点文档](https://docs.dify.ai/zh/cloud/use-dify/nodes/http-request)

| 字段 | 填写内容 |
| --- | --- |
| 方法 | `POST` |
| URL | `https://你的ngrok域名/api/v1/search`。域名用第 3 步复制的 HTTPS 地址，路径末尾不加 `/` |
| 鉴权 | 选「无认证」，在 Headers 里手动设置鉴权请求头 |
| Headers 第 1 行 | 键 `Content-Type`，值 `application/json` |
| Headers 第 2 行 | 键 `Authorization`，值为 `Bearer <检索接口API Key>`。可将 API Key 存为 Dify 的 Secret 环境变量，在 `Bearer ` 后用变量选择器插入 |
| Params | 留空 |
| Body | 选 `JSON`，粘贴下方内容 |

也可以使用节点内置的「API 密钥 → Bearer」，密钥框只填 API Key，`Authorization` 由节点生成。[Dify 鉴权配置](https://docs.dify.ai/zh/cloud/use-dify/nodes/http-request#身份验证)

先用固定问题试跑。`top_k` 填数字 `3`。

```json
{
  "query": "替换成测试问题",
  "top_k": 3
}
```

## 5. 验证并接入工作流

1. 单步运行 HTTP 请求节点，检查 HTTP 状态码和输出 `body`，确认与第 1 步的内网请求返回一致，并包含预期的检索结果。
2. 固定问题跑通后，在 JSON 编辑器里用 Dify 的变量选择器替换 `query` 的值。按截图选择 **用户输入 → query**。Workflow 中如果还没有这个变量，在开始节点添加一个名为 `query` 的文本输入。
3. 如需将结果交给下游 LLM，按 `/api/v1/search` 实际返回的 JSON 结构，从 HTTP 节点的 `body` 中提取检索正文。

| 现象 | 检查项 |
| --- | --- |
| `401` 或 `403` | 检查 API Key 是否有效，以及是否只发送了一条 `Authorization: Bearer ...` |
| `404` | 检查请求方法是否为 `POST`，路径是否为 `/api/v1/search`，末尾是否多了 `/`。再用第 1 步确认内网服务也有这条路由 |
| `502` 或隧道离线 | 检查检索服务和 ngrok 是否仍在运行，并确认 ngrok 指向已测通的内网地址及端口 |
| 请求成功但无命中 | 检查 Dify 实际发出的 `query` 是否有值，并用已知能命中文档的问题对照内网结果 |

联调结束后，在 ngrok 窗口按 `Ctrl+C` 关闭公网入口。

# QwQ

> 把自然语言需求转换为可校验、可运行的 Workflow IR，并在本机完成编辑、试运行、复用与导出。

QwQ 是一个可本地部署的工作流应用：用户描述需求后，系统通过 OpenAI-compatible 模型生成 **Workflow IR**，由 Python 确定性校验器检查结构与节点参数，再由本地执行器运行。它支持多用户登录与邀请制、按用户隔离的 API Key 加密存储、可视化流程画布、防呆预检、SSE 流式生成/运行、MCP 网关工具和独立 HTML 导出。

## 功能概览

- 需求 → Workflow IR 生成：支持流式内容、思考过程展示、自动结构修复与目标交付物防跑偏（例如要求教案时不替换成思维导图）。
- 运行前防呆：孤立节点、环、分支 label、工具白名单、必填 config、模板路径、MCP 参数与权限检查；未通过不调用运行模型。
- 五类节点：`llm`、`tool`、`transform`、`condition`、`validation`；支持受限表达式、点路径模板、条件跳过与 Execution Context。
- LLM 输出可用性：自动解开二次编码 JSON；多字段输出缺失时明确报错并按策略重试，不以 `null` 冒充成功；教案类长文支持干净正文展示、复制与通用 `.docx` / Markdown 下载（.docx 在 macOS 可用 Pages、WPS 或 Word 打开，Windows 可用 Word/WPS 打开）。
- 工具：内置 `echo`、`now`、`calculator`、`json_pick`、`http_get`（默认拦截内网/回环目标），以及 `tool_name: "mcp"` 网关工具（stdio MCP `tools/list` / `tools/call`）。
- 工作流复用：工作流库本地保存；可导出双模式 `.html`（独立页面离线运行，或按需连接本机 QwQ 服务运行 MCP）。
- 本地多用户安全：PBKDF2 密码哈希、哈希会话令牌、HttpOnly/SameSite Cookie、邀请制注册、配额、角色隔离、AES-256-GCM 凭据加密与主密钥 0600 权限。

## 断网与本地模型边界（请先了解）

“本地部署”与“所有功能都无需任何模型服务”是两回事。下表说明真实边界：

| 能力 | 完全不联网能否使用 | 说明 |
|---|---|---|
| 网页界面、登录/邀请、用户隔离、配额、工作流库 | **可以** | 所有 HTML/CSS/JS/图片均为本地静态资源，无外部 CDN、字体或遥测脚本 |
| 防呆静态校验、非 LLM 工作流（transform / 内置 tool 等） | **可以** | 在本地 Python 进程执行，不调用模型 API |
| 离线演示生成 | **可以** | 未配置模型 Key 时返回合法示例 IR，用于学习和测试流程；它不是真实 AI 备课/写作模型 |
| 真实 LLM 生成与 `llm` 节点 | 需要模型服务 | 可选公网模型 API（需要互联网和 Key），或本机/局域网 Ollama 等 OpenAI 兼容服务（不需要互联网） |
| `http_get`、MCP 网页抓取等外部工具 | 取决于目标 | 访问公网网址需要互联网；默认禁止抓内网/回环地址以防 SSRF |

本机 Ollama 的 OpenAI 兼容地址通常为 `http://127.0.0.1:11434/v1`。在本机多用户模式中请用 **owner（管理员）账号**配置；成员账号默认只允许公网 HTTPS 模型地址，不能通过自定义 Base URL 探测服务器内网。

## 方式一：本地一键启动（无 Docker，推荐）

要求 **Python 3.12+**（macOS 自带 3.9 不适用；脚本会自动寻找 3.12/3.13）。

### macOS / Linux

```bash
# 已有依赖或允许首次安装依赖时：
./scripts/start-local.sh --port 8765

# 使用附带 wheels/ 的离线包、完全无网络安装并启动：
./scripts/start-local.sh --offline --port 8765
```

### Windows PowerShell

```powershell
# 在线依赖安装（若 .venv 尚未装依赖）：
powershell -ExecutionPolicy Bypass -File .\scripts\start-local.ps1 -Port 8765

# 离线包断网安装：
powershell -ExecutionPolicy Bypass -File .\scripts\start-local.ps1 -Offline -Port 8765
```

脚本行为：

- 只绑定 `127.0.0.1`，**强制多用户登录**（`QWQ_AUTH_DISABLED=0`），默认关闭成员 MCP 和本地 HTML 跨域调用。
- 在项目目录创建 `.venv/`（已被 Git 忽略）并安装固定版本依赖 `cryptography==51.0.1`；如果虚拟环境中已有依赖则直接启动。
- 数据默认写入项目目录下的 `data/`（已被 Git 忽略，权限 0700），不会混入你机器上已有的 `~/.qwq`。
- 首次打开 `http://127.0.0.1:8765` 会进入 `/setup` 创建管理员；随后在「API 设置」中配置模型。不配置模型也能使用离线演示和非 LLM 节点。

### 纯手动 Python 启动

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
QWQ_DATA_DIR="$PWD/data" .venv/bin/python src/web/server.py --host 127.0.0.1 --port 8765
```

### 离线依赖包怎么获得

仓库源码本身不提交二进制 wheel。如果你要为某台无网机器准备安装包，可在**有网打包机**上执行：

```bash
python scripts/build_packages.py --offline-wheels --output dist/open-source
```

这会生成 `QwQ-Offline-Kit-<平台>-<Python版本>.zip`。离线包内 `wheels/` 与该包标注的平台/Python 版本匹配（本次提供的 macOS arm64 包同时包含 Python 3.12 和 3.13 轮子）。拿到离线包解压后使用 `--offline`（Windows 用 `-Offline`）即可完全无网安装。

## 方式二：Docker 本地部署

```bash
docker compose up -d --build
# 打开 http://127.0.0.1:8765 ，首次进入 /setup 创建管理员
```

- 默认映射 `127.0.0.1:8765:8765`，不会直接暴露到局域网；端口可用 `QWQ_PORT=18080 docker compose up -d` 修改。
- 容器内以非 root 用户（`qwq`，UID 10001）运行；镜像内置健康检查。
- 数据（账号库、加密凭据、主密钥和工作流）保存在 Docker 命名卷 `qwq-data`；`docker compose down` 不会删除它，只有 `docker compose down -v` 才清空数据（慎用）。
- `APP_MASTER_KEY` 不填时自动生成并保存在卷内 `/data/app_master_key`。跨机器备份时请同时备份数据卷与主密钥。
- 镜像内默认可用内置 `local_tools` MCP 服务；官方 npx 示例服务 `official_everything` 需要 Node/npx，Docker 镜像未内置 Node，界面会标记不可用。
- **Docker 首次构建**需要拉取基础镜像并安装 Python 依赖；断网机器必须预先导入构建好的镜像，不能把在线构建等同于断网安装。

常用命令：

```bash
docker compose logs -f
docker compose down
```

## 安全模型与默认策略

### 默认开启的保护

- **认证与邀请制**：默认必须登录；首个用户通过 `/setup` 成为 owner，之后普通用户只能凭邀请注册。`QWQ_AUTH_DISABLED=1` 只允许绑定 `127.0.0.1`、`::1` 或 `localhost`，绑定其他地址会在启动前被拒绝。
- **密码与会话**：PBKDF2-SHA256（20 万次迭代）加盐哈希；数据库只存会话 token 哈希；Cookie 带 HttpOnly、SameSite=Lax，HTTPS 下支持 Secure；会话有期限并可退出撤销。
- **登录限流**：同一 IP+用户名和同一账号均有限流；`X-Forwarded-For` / `CF-Connecting-IP` 只有来自 `QWQ_TRUSTED_PROXIES` 指定代理时才采信，直连伪造头不能绕过。
- **API Key 加密**：每条凭据独立 DEK 做 AES-256-GCM 加密，DEK 再由主密钥（KEK）包裹；文件里只存 `credential_id`，密文数据库与普通设置分离；日志、错误和 SSE 有脱敏处理。
- **防 SSRF**：成员模型 Base URL 只允许公网 HTTPS；`http_get` 与内置 MCP `fetch_web_text` 默认拒绝回环、内网、链路本地、保留地址，并校验重定向与连接地址（防 DNS 重绑定）。
- **子进程与跨域**：普通成员默认禁用 MCP；静态预检不启动子进程；本地 HTML 跨域运行默认关闭；CSRF 同源检查开启。
- **浏览器响应头**：`X-Content-Type-Options`、`X-Frame-Options: DENY`、`Referrer-Policy`、限制框架嵌入的 CSP 与权限策略。

### 高风险环境变量（默认全部关闭）

| 变量 | 风险与使用边界 |
|---|---|
| `QWQ_AUTH_DISABLED=1` | 关闭登录、明文存储本地设置中的 Key；仅限本机回环开发，脚本与普通本地部署都不要开启 |
| `QWQ_MCP_ALLOW_MEMBERS=1` | 允许普通成员启动本地 MCP 子进程；成员不可信时不要开启 |
| `QWQ_MCP_ALLOW_PRIVATE_FETCH=1` | 允许内置 MCP 抓取本机/内网地址；仅限本机开发测试 |
| `QWQ_EXPORT_LOCAL_CORS=1` | 允许 `Origin: null`（本地 HTML 文件）跨域调用 `/api/run`；只在本机回环监听且确实需要时开启 |
| `QWQ_TRUSTED_PROXIES` | 只有反向代理真实地址才填写；乱填会把伪造转发头当成可信客户端 IP |

## 模型 API 设置说明

- 在网页 `/settings` 中按用户保存 Base URL、模型 ID 和 API Key；多用户模式下各用户互不可见，也不会继承服务器上的 `QWQ_LLM_API_KEY`。
- 支持 OpenAI Chat Completions 兼容协议（以及服务商差异回退）。Claude 等可通过兼容网关调用；Ollama 使用其 `/v1` 兼容端点。
- 保存设置时 API Key 留空表示保留原密文；只有填写新 Key 才替换加密凭据。
- 支持流式与非流式接口；遇到服务商不支持某些流式参数、token 参数或 temperature 时按内置兼容策略回退。

## MCP 配置约定

Workflow IR 节点类型仍然是 `tool`，网关约定如下：

```json
{
  "tool_name": "mcp",
  "mcp_server": "local_tools",
  "mcp_tool": "text_stats",
  "arguments": { "text": "{payload}" }
}
```

- `tool_name` 固定写 `"mcp"`，外部工具名写 `mcp_tool`。
- `mcp_server` 必须在已配置的 `MCP_SERVERS` 列表中；`arguments` 必须是对象，字符串值支持 `{变量}` 和 `{a.b}` 模板渲染，空值报错且不重试。
- 默认内置 `local_tools`（纯标准库 `text_stats` 与网页正文提取 `fetch_web_text`）和实验性的 `official_everything`（需本机 `npx`）。
- MCP Phase 1 只支持 stdio 的 `list` / `call`，服务列表写死在 `src/core/mcp_client.py`，尚不支持页面配置任意第三方 MCP 命令。

## 导出 HTML 的两种运行模式

导出的 `.html` 内嵌 Workflow IR，不包含服务器 Key 或本机路径：

1. **离线模式（默认）**：在浏览器本地执行支持的非 MCP 节点；LLM 节点由打开文件的人在页面里临时填写自己的 API 地址与 Key（仅存页面内存）。跨域限制由模型服务商的 CORS 策略决定。
2. **连接本机 QwQ 服务**：请求本机 `/api/run/stream`，完整使用服务端执行器和 MCP。需要本机服务已启动并设置 `QWQ_EXPORT_LOCAL_CORS=1`；多用户服务还需要处理登录会话。

## 自检与持续集成

发布源码包刻意不携带 `tests/`、`qa/` 或历史测试运行数据。仓库提供运行时动态生成临时数据的自检脚本（在系统临时目录运行，结束后自动清理，不碰 `~/.qwq`）：

```bash
python scripts/smoke_check.py
find src/web/static -name '*.js' -exec node --check {} \;
```

GitHub Actions CI（`.github/workflows/ci.yml`）会在 Python 3.12 / 3.13 上运行自检与 JS 语法检查，并验证 Docker 构建。

## 目录结构

- `src/agents/workflow_ir_agent.py`：模型客户端、SSE 解析、生成提示词、离线演示 Agent。
- `src/core/pipeline.py`：生成、结构/config/目标一致性校验与修复反馈循环。
- `src/core/executor.py`：DAG 执行器、受限表达式、模板、LLM 输出解析与防 null 校验、工具与 MCP 执行。
- `src/core/net_guard.py`：出站 URL 公网/内网安全策略与防 DNS 重绑定连接保护。
- `src/core/accounts.py`、`src/core/credentials.py`：账号、会话、邀请、配额与凭据加密。
- `src/core/html_export.py`：自包含双模式 HTML 导出器。
- `src/web/server.py`、`src/web/static/`：标准库 HTTP 服务和原生 HTML/CSS/JS 页面。
- `scripts/`：本地启动、临时数据自检与白名单打包脚本。

更多契约见 `docs/WORKFLOW_IR_GUIDE.md`、`docs/ARCHITECTURE.md` 和 `docs/EXECUTION_CONTEXT_DESIGN.md`。安全漏洞报告与安全配置见 `SECURITY.md`。

## 许可证

MIT License，见 `LICENSE`。

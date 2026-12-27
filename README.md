# QwQ

> Build more, validate everything, improve continuously.

QwQ 将自然语言需求转换为平台无关的 **Workflow IR**，用确定性的 Python Validator 校验结构与语义，然后运行它。

## 最小可运行应用

```
需求输入 → 大语言模型生成 Workflow IR → Python Validator 校验
        → 试用页（流程图 + 运行）→ 决定是否保存到本机
```

- 生成由 OpenAI-compatible chat API 完成（默认 Moonshot `kimi-k3`）。
- 校验由 `src/validators/workflow_validator.py` 完成，不依赖 LLM 判断。
- 校验失败时，会把结构化错误反馈给模型自动修复一次（pipeline 最多 2 次尝试）。
- 生成成功后自动跳转到 `/try` 试用页：先看流程图、填输入并运行，再决定是否保存。
- 保存的工作流放在当前用户的本机目录 `~/.qwq/users/<user_id>/workflows/`，可在 `/workflows` 中再次打开、运行或删除。
- API Key / Base URL / 模型等可在 `/settings` 页面配置并保存在当前用户目录（默认 `~/.qwq/users/<user_id>/settings.json`，权限 0600），不会进入 Git。
- 未配置 API 时首页会主动引导去「API 设置」，并进入**离线演示模式**（返回合法示例 IR）。
- 节点支持可选的 `comment` 字段（代码注释式说明，不参与运行）；生成提示词会要求模型为每个模块写一句注释，旧工作流缺少注释时预览页会根据节点类型自动生成说明。
- 设置页内置服务商和主流模型预设（DeepSeek、Moonshot/Kimi、通义千问、智谱 GLM、OpenAI、Gemini、OpenRouter、Ollama），支持「测试连接 / 获取模型」。

### Docker 一键启动（推荐自托管）

要求本机已安装 Docker（含 Docker Compose）。无需手动生成主密钥、无需配置 Python 环境：

```bash
docker compose up -d --build
# 打开 http://127.0.0.1:8765 ，首次进入 /setup 创建管理员账号
# 然后在网页「API 设置」中填写自己的模型 API Key 即可
```

- 镜像内置 Python 3.12 与 `cryptography`，容器以非 root 用户（`qwq`，uid 10001）运行。
- 默认只映射到宿主机 `127.0.0.1:8765`。本机 8765 已被占用时可换端口：`QWQ_PORT=18080 docker compose up -d`。
- 数据（账号数据库、加密凭据、工作流以及自动生成的 `app_master_key`）全部保存在命名卷 `qwq-data` 中，删除并重建容器不会丢失。
- `APP_MASTER_KEY` 默认留空自动生成；也可以在 `.env` 或 shell 环境变量中显式指定（Docker Compose 会自动读取当前目录 `.env` 做变量替换）。
- 需要让局域网手机访问时：`QWQ_BIND_HOST=0.0.0.0 QWQ_PUBLIC_URL=http://你的局域网IP:8765 docker compose up -d`。
- 常用命令：`docker compose logs -f`（看日志）、`docker compose down`（停止并删除容器，数据保留；**加 `-v` 才会清空数据卷，慎用**）。

### 本地 Python 启动

需要 Python **3.12+**（代码使用了 3.12 语法；macOS 系统自带 3.9 无法运行）。

```bash
python3 -m pip install -r requirements.txt
python3 src/web/server.py            # 默认 http://127.0.0.1:8765
# 主密钥默认自动生成并保存在 ~/.qwq/app_master_key；也可手动指定：
# export APP_MASTER_KEY="$(python3 -c 'import base64,os; print(base64.b64encode(os.urandom(32)).decode())')"
# 可选：--host 127.0.0.1 --port 9000

# 让同一 Wi-Fi 下的手机访问（邀请链接会自动使用本机局域网 IP）
python3 src/web/server.py --host 0.0.0.0

# 通过公网隧道/域名访问时，指定公开地址（邀请链接会使用它）
python3 src/web/server.py --host 127.0.0.1 --public-url https://your-tunnel.example
```

打开 <http://127.0.0.1:8765>。首次运行会跳转到 `/setup`，先创建管理员账号；之后每个用户都需要登录。登录后点击「配置 API」，填写自己的 API Key、Base URL（OpenAI-compatible）和模型即可。

页面流程：
1. `/` 首页输入需求 → 流式生成 IR → 校验通过后跳转。
2. `/try` 试用页：查看流程图、填写输入并运行；点击节点可调整名称、注释和各类型参数，支持新增/删除节点、管理连线、拖动节点排版（修改后自动校验并同步流程图/JSON；布局保存在本机工作流记录中，不写入 Workflow IR）；满意后可「保存到我的工作流」或放弃。
3. `/workflows` 我的工作流：本机保存的工作流列表，可打开、运行或删除。
4. `/settings` API 设置：更换 API Key / Base URL / 模型，支持连接测试。

### 多用户与权限

应用默认启用多用户模式：

- **首次初始化**：打开 `/` 会跳转到 `/setup`，创建管理员账号；旧版根目录下的 `settings.json` 与 `workflows/` 会自动导入管理员账号。
- **登录与会话**：`/login` 登录，`/logout` 通过导航栏「退出」完成；会话使用 HttpOnly Cookie，密码用 PBKDF2 哈希存储。
- **邀请制注册**：只有管理员在 `/admin` 生成的邀请链接才能注册（`/register?invite=...`）。邀请链接可设置使用次数、有效期、默认每日生成/运行配额和最大保存工作流数，并可撤销。邀请链接会使用服务端计算的可达地址（局域网或 `QWQ_PUBLIC_URL`），若仍是 `127.0.0.1` 会在管理页提示。
- **用户隔离**：每个用户拥有独立的 `~/.qwq/users/<user_id>/settings.json` 和 `workflows/` 目录；API 配置与工作流互不可见。
- **配额**：管理员可以在 `/admin` 调整每位用户的每日生成次数、每日运行次数和最大工作流数；超额请求返回 429。
- **SQLite**：账号、会话、邀请、配额用量与用户元数据保存在 `~/.qwq/qwq.db`（权限 0600）。
- **管理员权限**：`/admin` 和 `/api/admin/*` 仅管理员可访问；普通用户可管理自己的 API 设置和工作流。
- 已登录用户不会继承服务器环境变量中的 `QWQ_LLM_API_KEY`；每人必须配置自己的 API 设置（否则使用离线演示模式）。

### API Key 加密与隔离

多用户模式下，用户的模型 API Key 不再写入 `settings.json`：

- 主密钥（KEK）：优先取环境变量 `APP_MASTER_KEY`（32 字节，base64 或 64 位 hex）；未设置或为空时，读取 `<QWQ_DATA_DIR>/app_master_key`，首次运行自动生成新密钥并以 `0600` 权限持久化到该文件。密钥不在数据库或代码仓库里。
- 每条凭据都有独立的随机 DEK，用 AES-256-GCM 加密 API Key；DEK 再用 KEK 包裹。数据库只保存 `ciphertext`、`iv`、`auth_tag`、包裹后的 DEK 和 `key_hint`。
- 用户设置文件只保存 `credential_id`，不保存 Key 明文；工作流 JSON 不包含 Key。
- 只有执行模型调用时才在服务端内存中解密；解密后的 Key 不进入 Workflow IR、执行上下文、SSE 事件或结果。
- 凭据 API 只返回 `id`、`name`、`provider`、`key_hint`、`created_at`：
  - `GET /api/credentials`（当前用户）
  - `DELETE /api/credentials/<id>`（强制带 `user_id` 条件）
  - `GET /api/admin/users/<id>/credentials`（管理员仅看元数据）
- 保存设置时 `api_key` 留空表示保留原密文；只有填写新 Key 才重新加密。首次启动会自动把旧的 `settings.json.api_key` 迁移为加密凭据，并从旧根目录配置里清掉明文。
- 请求日志、错误响应、Traceback 与 SSE 输出最后都会经过敏感信息脱敏（`sk-...`、`Bearer ...`、`api_key` 字段）。
- 多用户模式未配置 `APP_MASTER_KEY` 时会自动生成独立密钥文件持久化，不会回退到明文存储 API Key。跨机器迁移数据目录时请连同 `app_master_key` 一起备份（或用同一个 `APP_MASTER_KEY` 环境变量）。`QWQ_AUTH_DISABLED=1` 的本地单用户开发模式仍使用旧式 `settings.json`，不要用于公网部署。

开发或本地单人使用可用 `QWQ_AUTH_DISABLED=1` 关闭登录（仅限本机，不要用于对外部署）。部署在 HTTPS 反向代理后建议设置 `QWQ_COOKIE_SECURE=1`。

> 部署到公网前请先在本机完成 `/setup` 创建管理员并配置好邀请策略，否则首次访问者会抢占管理员账号。

### 公网灰度测试（Cloudflare 快速隧道）

在 Mac 上做朋友灰测时，推荐保持 QwQ 只监听本机，用 Cloudflare Tunnel 提供 HTTPS 入口：

```bash
# 1) 启动 QwQ（只监听本机；QWQ_PUBLIC_URL 填隧道地址）
QWQ_PUBLIC_URL="https://你的隧道地址" python3 src/web/server.py --host 127.0.0.1 --port 8765
# 2) 另一个终端启动快速隧道（需要先安装 cloudflared）
cloudflared tunnel --url http://127.0.0.1:8765
```

快速隧道不需要 Cloudflare 账号，但地址会变、不保证长期可用，且没有 Cloudflare Access 层；灰度期间仍由 QwQ 自己的登录和邀请制把关。登录页的邀请链接会自动使用隧道地址。重启隧道后地址变化，需要更新 `QWQ_PUBLIC_URL` 并重新启动 QwQ。

> Cloudflare 临时隧道可能被撤销或失效。临时替代可改用 SSH 隧道：`ssh -R 80:localhost:8765 nokey@localhost.run`，拿到新的 HTTPS 地址后同步更新 `QWQ_PUBLIC_URL` 并重启 QwQ；它同样不是长期稳定地址。

后续升级路径：

- **正式给朋友用**：换成 Cloudflare 命名隧道 + Access（限制邮箱/身份），地址固定，应用仍只监听 `127.0.0.1`。
- **以后迁移 VPS**：同一份 Python 代码可直接运行在常开服务器上，前面加 Caddy 提供 HTTPS，数据目录通过 `QWQ_DATA_DIR` 指向持久化位置；不需要改业务逻辑。

当前公共部署的安全基线已包含：登录限流（同一 IP/用户名 15 分钟内失败 5 次后临时锁定）、跨站请求来源检查、`http_get` 拒绝访问内网/回环/保留地址、每用户隔离与邀请制配额。HTTPS 下的会话 Cookie 由 `X-Forwarded-Proto` 自动加上 `Secure`。

### 模板、失败提示与调用费用

- 首页内置 6 个模板（用户反馈分析、合同审查、内容创作、会议纪要、简历筛选、竞品调研），点击即可把示例需求填入输入框，再按自己的情况修改。
- 生成失败时，页面会用普通中文说明原因（例如 API Key 不对、模型不存在、网络连不上、内容太长、工作流结构不完整），原始技术信息折叠在“技术详情”里供排查。
- 每次生成/运行请求都会记录模型调用次数、输入/输出字数与参考费用；试用页的「AI 调用花费」会逐个列出。
- 费用按内置参考价估算（当前内置 DeepSeek、Kimi、GPT-5.4、GLM-5.4 等部分模型），实际账单以模型服务商为准；没有内置单价的模型只显示调用次数和用量。

### 模型服务商与兼容性

`/settings` 中的「服务商」下拉会自动填入对应的 Base URL 和常用模型列表；也可以选择「自定义模型 ID」手动输入（例如 OpenRouter、Ollama 或自建服务）。点击「测试连接 / 获取模型」会请求 `<base_url>/models`，并把服务端实际返回的模型加入下拉列表。

为了兼容不同服务商的 OpenAI 兼容实现，客户端会自动处理这些差异：

- Base URL 规范化：去掉末尾斜杠，以及重复的 `/chat/completions` 后缀。
- 新 OpenAI 模型需要时，自动从 `max_tokens` 回退为 `max_completion_tokens`。
- 服务商拒绝 `temperature` 时，自动省略该参数重试。
- 服务商不支持流式时，自动回退为非流式请求。
- 兼容 SSE 错误事件、缺少 `[DONE]` 但有 `finish_reason` 的流，以及直接返回 JSON 的非 SSE 响应。
- 遇到 401 / 404 / 400 时，在错误信息中提示检查 Base URL、API Key 所属服务商和模型 ID。
- 模型 ID 不允许包含空格，避免把展示名（如 `deepseek v4.1flash`）当成 API 模型名。

> 说明：这里支持的是 **OpenAI Chat Completions 兼容协议**。Claude 可通过 OpenRouter 等兼容网关调用；Ollama 的本地 OpenAI 兼容端点是 `http://127.0.0.1:11434/v1`。

### 终端模式

```bash
python3 src/web/server.py --cli "设计一个用户反馈分析工作流：收集反馈、分类、判断是否需要人工复核、汇总报告。"
```

### 环境变量

完整环境变量清单与本地主密钥生成方法见仓库根目录的 `.env.example`（该文件只是参考模板，程序不会自动读取 `.env`；如需批量加载可复制为 `.env` 后执行 `set -a; source .env; set +a`）。`.env` 和 `.env.*` 已被 `.gitignore` 忽略（仅 `.env.example` 例外），请勿提交真实密钥。

| 变量 | 默认值 | 说明 |
|---|---|---|
| `QWQ_LLM_API_KEY` | — | API Key（也接受 `MOONSHOT_API_KEY`、`MOONSHOTAI_CN_API_KEY`） |
| `QWQ_LLM_BASE_URL` | `https://api.moonshot.cn/v1` | OpenAI-compatible chat base URL |
| `QWQ_LLM_MODEL` | `kimi-k3` | 模型名 |
| `QWQ_LLM_TIMEOUT` | `600` | 总超时（秒） |
| `QWQ_LLM_READ_TIMEOUT` | `60` | 流式/网络读取空闲超时（秒） |
| `QWQ_LLM_MAX_TOKENS` | `8192` | 单次生成/节点调用上限 |
| `QWQ_LLM_TEMPERATURE` | 未设置 | 不发送时使用模型默认值（`kimi-k3` 仅接受 1） |
| `QWQ_LLM_CAFILE` | `certifi`（若已安装） | 自定义 CA 证书路径 |
| `APP_MASTER_KEY` | 自动生成持久化 | 可选；32 字节主密钥（base64 或 64 位 hex）。未设置时读写 `<QWQ_DATA_DIR>/app_master_key` |
| `QWQ_DATA_DIR` | `~/.qwq` | 数据根目录（账号数据库、每用户配置与工作流） |
| `QWQ_AUTH_DISABLED` | 未设置 | 设为 `1` 进入本地单用户模式（仅限本机） |
| `QWQ_PUBLIC_URL` | 未设置 | 邀请链接使用的公开基地址（如局域网 IP、隧道域名） |
| `QWQ_COOKIE_SECURE` | 未设置 | 设为 `1` 强制会话 Cookie 加 `Secure`；HTTPS 隧道会自动识别 |

> 网页 `/settings` 中保存的配置优先于环境变量；多用户登录后不再使用环境变量作为 API Key 回退。

## 运行时语义（最小实现）

IR 契约没有规定节点 `config` 的语义（见 `docs/WORKFLOW_IR_GUIDE.md` §11）。本应用定义了以下最小约定，并让生成的提示词按这些约定产出可运行的工作流：

| 节点类型 | `config` 约定 |
|---|---|
| `llm` | `prompt`（或 `prompt_template`，同样支持点路径占位符）；声明了 `output_schema` 时要求模型返回同名 JSON 字段。只把 `input_schema` 声明的字段作为上下文发给模型（未声明则兼容传全量变量池）；声明为 `required: true` 的字段缺失或为 null 时直接报错不调模型；上下文超过 8000 字符时按字段/数组项/字符串粒度截断（保证 JSON 完整合法）并在末尾附中文截断提示 |
| `tool` | `tool_name` ∈ `echo`、`now`、`calculator`（`expression`）、`json_pick`（`path`）、`http_get`（`url`） |
| `transform` | `template`，支持 `{路径}` / `{{路径}}` 占位符（含点路径与数组下标如 `{book.chapters.0.title}`）；路径不存在、`null` 或空白字符串直接报错且不重试，模板变量拼写在上游输入/已知输出中找不到时运行前拦截 |
| `condition` | `expression` 布尔表达式；`true_label` / `false_label` 对应两条出边的 label |
| `validation` | `expression` 必须为真，否则运行失败 |

- 运行前配置校验（`src/validators/node_config_validator.py`，由 `/api/validate`、`/api/run`、`/api/run/stream` 和生成自修复 pipeline 共同执行）：`llm` 必须有非空 `prompt`（或 `prompt_template`）；`tool` 的 `tool_name` 必须在白名单（`echo`/`now`/`calculator`/`json_pick`/`http_get`）且对应参数非空（`http_get` 的 URL 需以 `http(s)://` 开头，支持模板变量）；`condition` 必须有非空 `expression`，且 `true_label` / `false_label` 必须出现在该节点的出边 `label` 中。校验不通过时在画布标红对应节点并给出中文原因，不调用模型也不扣运行配额。IR 契约校验本身（`validate_workflow`）仍不限制 `config` 自由格式。
- 节点按 DAG 拓扑顺序执行；成功节点的输出进入变量池供下游使用；条件未选中的分支标记为 `skipped`。
- 错误处理遵循 IR 契约：`fail_fast` 只尝试一次；`retry_then_fail` 对可重试错误最多重试 `max_retries` 次（缺省 3）。若 `error_handling` 整个省略，最小执行器默认使用 `fail_fast`（IR 本身不定义默认值）。
- 条件表达式使用受限 AST 求值器，不支持任意代码执行；支持比较、布尔运算、算术、`len`/`any`/`all` 以及简单字典属性访问。
- 每次运行输出一份符合 `src/schemas/execution_context.schema.json` 的 Execution Context，并由 `execution_context_validator` 复核（API 响应中带 `context_validation`）。

## 代码结构

| 路径 | 职责 |
|---|---|
| `src/agents/workflow_ir_agent.py` | LLM 调用、提示词、JSON 提取、离线演示 Agent |
| `src/core/pipeline.py` | 生成 → 校验 → 带错误反馈的一次修复循环 |
| `src/core/executor.py` | 确定性执行引擎：拓扑执行、条件分支、重试、变量池、Execution Context |
| `src/core/storage.py` | 本机持久化：按用户隔离的 API 设置与工作流（JSON 文件、0600 权限、上下文作用域） |
| `src/core/accounts.py` | SQLite 账号、会话、邀请链接、配额与用量 |
| `src/core/credentials.py` | AES-256-GCM 凭据库：KEK/DEK 包裹、按用户隔离的读写删与明文迁移 |
| `src/core/redaction.py` | 日志、错误响应、Traceback、SSE 的 Key 脱敏 |
| `src/core/model_catalog.py` | 服务商与主流模型预设（设置页下拉选项） |
| `src/validators/workflow_validator.py` | 既有确定性 Validator（契约 v0.2.0） |
| `src/validators/execution_context_validator.py` | Execution Context 校验器 |
| `src/web/server.py` | 标准库 HTTP 服务：静态页面、登录/邀请/管理员接口 + `/api/generate`、`/api/run`、`/api/validate`、`/api/settings`、`/api/settings/test`、`/api/workflows`、`/api/health` |
| `src/web/static/` | 多页面前端（首页、试用页、我的工作流、API 设置、登录/注册/初始化、管理员页），原生 JS + SVG 流程图 |
| `tests/test_minimal_app.py` | 不依赖网络的应用测试（解析、pipeline、HTTP） |
| `tests/test_storage_settings.py` | 本机设置、工作流存储与相关 HTTP 接口测试 |
| `tests/test_accounts.py` | 多用户登录、邀请注册、数据隔离、配额与管理员权限测试 |
| `tests/test_usage.py` | API 用量解析、流式/非流式用量采集与参考费用计算测试 |
| `tests/test_credentials.py` | 凭据加解密、用户隔离、空 Key 保留密文、迁移与脱敏测试 |
| `tests/test_executor.py` | 执行引擎测试（分支、重试、模板、表达式、Execution Context 合规） |

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```

## 文档

- `docs/WORKFLOW_IR_GUIDE.md` — Workflow IR 契约（v0.2.0）
- `docs/ARCHITECTURE.md` — 系统架构
- `docs/PROJECT_CHARTER.md` — 项目章程
- `docs/EXECUTION_CONTEXT_DESIGN.md` — Execution Context 设计

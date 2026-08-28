# KidBookAI 技术栈与学习地图

这是一份面向项目维护者的说明，不假设你已经会 Python、Docker 或服务器运维。目标不是记住所有名词，而是先理解：**一次“生成儿童绘本”的请求在系统里怎样流动**。

## 1. 项目在做什么

KidBookAI 是一个儿童定制绘本系统，提供三种入口：

- 网页端：浏览器访问网站，注册、下单、上传照片、查看绘本。
- 微信小程序：使用同一套后端 API 完成登录、下单、阅读和会员功能。
- 企业微信客服：通过对话收集需求、创建订单并通知用户。

它还包含支付、AI 文本与插画生成、PDF 排版、语音讲解、声音复刻、实体书配送报价、后台运营和隐私清理等能力。

## 2. 一张总览图

```text
用户浏览器 / 微信小程序 / 企业微信客服
                │ HTTP / HTTPS API
                ▼
       Flask Web 服务（腾讯云）
       ├─ 网页模板、静态文件、接口
       ├─ 身份、订单、支付、上传、进度查询
       └─ 将耗时绘本任务投入队列
                │
        ┌───────┴────────┐
        ▼                ▼
 PostgreSQL          Redis + RQ
 用户、订单、任务       排队与异步任务
        │                │
        └───────┬────────┘
                ▼
      Worker 后台进程（腾讯云）
      剧本 → 分镜 → 插画 → PDF → 音频
                │
                ▼
   DATA_DIR 媒体文件目录（NFS 挂载）
   图片、PDF、上传照片、音频、任务文件
                │ WireGuard 私网
                ▼
 自有服务器：PostgreSQL + 大容量磁盘 + NFS
```

## 3. 当前部署架构

当前线上已经把“计算”和“长期数据”拆开：

| 位置 | 运行内容 | 为什么这样放 |
|---|---|---|
| 腾讯云服务器 | Web、Worker、Redis、Docker | 对公网提供网站和 API，方便访问与扩容。 |
| 自有服务器 | PostgreSQL、`data/` 文件目录、NFS、WireGuard | 大磁盘保存媒体文件与数据库，降低腾讯云磁盘占用。 |
| WireGuard | 两台服务器之间的加密私网 | PostgreSQL 和 NFS 不直接暴露公网。 |

当前 WireGuard 私网地址：腾讯云为 `10.66.66.1`，自有服务器为 `10.66.66.2`。应用数据库使用自有服务器 PostgreSQL；媒体目录通过 NFS 挂载到腾讯云的 `/mnt/kidbook-data`，再挂进容器的 `/app/data`。

### 很重要：数据库和文件存储不是一回事

- PostgreSQL 保存结构化信息：用户、孩子、订单、支付事件、任务状态、文件路径等。
- `data/` 保存大文件：上传照片、插画、绘本 PDF、音频、临时任务文件等。
- 数据库中通常记录文件路径，而不是把 PDF/音频二进制内容直接塞进数据库。

因此，磁盘空间主要由 `data/` 消耗，不是 PostgreSQL。

## 4. 后端技术栈

### 4.1 Python 3.11

后端语言是 Python。Docker 镜像基于 `python:3.11-slim`，依赖清单在 `code/requirements.txt`。

学习重点：

1. Python 基础：函数、类、异常、文件读写、虚拟环境。
2. `import` 与包目录：理解 `backend/book/`、`backend/core/` 这样的模块如何被引用。
3. 环境变量：代码不把密码写死，而是从 `.env` 读取。

### 4.2 Flask：HTTP Web 框架

Flask 负责接收请求并返回网页或 JSON。入口文件是 `code/backend/app.py`。

你可以把 Flask 理解为“后端的接线员”：

```python
@app.route("/health")
def health():
    return {"status": "ok"}
```

当客户端访问 `/health` 时，Flask 调用对应函数。

本项目中的 Flask 还负责：

- 渲染网页模板：`frontend/templates/`。
- 提供静态文件：CSS、图片、浏览器端 JavaScript。
- 注册业务 API 蓝图：生产接口与小程序接口。
- Session Cookie、HTTP Basic Auth、Bearer Token 等认证方式。
- 限流、请求指标、健康检查、隐私清理监控。

相关目录：

```text
code/backend/app.py                 Web 入口与网页路由
code/backend/api/production_api.py  网页/生产业务 API
code/backend/api/miniapp.py         微信小程序 API
```

### 4.3 SQLAlchemy：数据库访问层（ORM）

`SQLAlchemy` 是 Python 操作数据库的工具。它让代码通过 Python 类来描述数据表，而不是到处手写 SQL。

核心文件：`code/backend/core/datastore.py`。

例如，`User` 对应 `users` 表，`Order` 对应 `orders` 表，`BookTask` 对应绘本生成任务表。

主要数据模型包括：

| 数据模型 | 对应业务 |
|---|---|
| `User`、`UserIdentity` | 用户与不同渠道身份。 |
| `Child` | 孩子资料。 |
| `Membership` | 普通用户、VIP、SVIP 权益。 |
| `Order`、`PaymentEvent` | 订单、支付回调与对账。 |
| `ChatSession`、`ChatMessage` | 网页/客服对话上下文。 |
| `BookTask`、`Asset` | 绘本任务、PDF/图片/音频等产物路径。 |
| `VoiceSlot`、`VoiceCloneRequest` | 声音复刻资源与申请。 |
| `Feedback`、`PrintShop`、`AuditEvent` | 反馈、实体书配送、审计。 |

开发环境可以退回 SQLite；生产环境使用 PostgreSQL。连接地址由 `DATABASE_URL` 决定。

### 4.4 PostgreSQL：生产数据库

PostgreSQL 是关系型数据库，适合订单、用户、支付状态这类需要一致性的业务数据。

当前服务端通过私网连接，例如：

```text
postgresql+psycopg://kidbook:密码@10.66.66.2:5432/kidbook
```

其中：

- `postgresql`：数据库类型。
- `psycopg`：Python 使用的 PostgreSQL 驱动。
- `10.66.66.2:5432`：WireGuard 私网中的数据库地址。
- `kidbook`：数据库名。

### 4.5 Redis + RQ：异步任务队列

生成一本绘本可能要数分钟，不能让网页请求一直等着。因此系统使用异步任务模式：

1. Web 服务创建订单/任务，写入 PostgreSQL。
2. Web 服务把任务投到 Redis 队列。
3. Worker 从队列取任务，在后台执行生成。
4. 客户端轮询任务/订单状态，看到进度与最终产物。

这里：

- Redis 是内存型键值服务，负责排队、缓存和限流计数。
- RQ（Redis Queue）是基于 Redis 的 Python 任务队列。
- `code/backend/worker.py` 是 Worker 入口。
- 队列名称为 `book-generation`。

这也是为什么 Docker Compose 中有两个同一镜像的服务：

- `web`：运行 Gunicorn + Flask，处理 HTTP。
- `worker`：运行 `python worker.py`，不直接对外提供网页。

### 4.6 Gunicorn：生产 Web 进程

Flask 自带开发服务器只适合本地调试。线上容器使用 Gunicorn：

```text
Gunicorn → Flask app
```

启动脚本是 `code/start.sh`。它会依据 `SERVICE_TYPE` 决定启动 Web 还是 Worker。

## 5. 绘本生成与 AI 技术栈

绘本生成不是一个 API 调用，而是一条流水线。核心目录是 `code/backend/book/`。

典型流程：

```text
用户输入/孩子资料
  → 内容审核
  → 大模型生成故事脚本
  → 生成分镜与每页提示词
  → 图像模型生成插画
  → Pillow/字体处理页面素材
  → ReportLab 生成 PDF
  → 可选：TTS 生成每页讲解音频
  → 保存产物路径、更新任务进度
```

涉及的主要服务：

| 能力 | 项目中的实现/依赖 |
|---|---|
| 剧本、分镜、对话 | DeepSeek 的 OpenAI 兼容接口。 |
| 插画生成 | 火山方舟（ARK）图像生成接口；代码也保留 DashScope 相关依赖/兼容能力。 |
| 图片处理 | Pillow。 |
| PDF 输出 | ReportLab；PyMuPDF 用于 PDF 处理。 |
| TTS、ASR、声音复刻 | 火山语音 WebSocket/API 协议。 |
| 内容审核 | `PhotoModerationService`，生产应使用真实严格审核。 |

相关文件示例：

```text
code/backend/book/script_agent.py       故事脚本
code/backend/book/storyboard_agent.py   分镜
code/backend/book/image_agent.py        插画生成
code/backend/book/pdf_generator.py      PDF 排版
code/backend/book/narration_service.py  页面讲解音频
code/backend/explain/                   ASR、TTS、声音复刻
```

AI 密钥一律放在 `.env`，例如 `DEEPSEEK_API_KEY_*`、`ARK_API_KEY_*`、`VOLCANO_TTS_API_KEY`。密钥不能提交到 Git，也不要截图或发到聊天中。

## 6. 网页前端技术栈

网页端**不是 React/Vue 项目**，而是 Flask 服务端渲染模板 + 原生 HTML/CSS/JavaScript。

目录：

```text
code/frontend/templates/  HTML 页面模板
code/frontend/static/     CSS、浏览器 JavaScript、图片、角色动画素材
```

典型页面包括：首页、订单确认、模拟支付、后台管理、隐私与法律页面。

这类前端的特点：

- 不需要 Node.js 打包步骤。
- HTML 模板可使用 Flask/Jinja 变量。
- 浏览器 JS 通过 `fetch`/表单请求后端 Flask API。
- 页面样式主要在 `static/style.css` 与 `static/ui-refresh.css`。

适合的学习顺序：HTML → CSS → JavaScript → 浏览器网络请求（Fetch）→ Flask 模板变量。

## 7. 微信小程序技术栈

小程序项目在 `Test/`，使用：

- TypeScript 5。
- 微信小程序原生框架与 `wx.*` API。
- 原生 WXML（页面结构）、WXSS（样式）、TS（逻辑）、JSON（页面配置）。
- Skyline 渲染器与 `glass-easel` 组件框架配置。

它不是 Vue/React 小程序框架，也没有引入复杂 UI 框架。

目录结构：

```text
Test/miniprogram/app.ts       小程序全局入口
Test/miniprogram/app.json     页面、TabBar、渲染器配置
Test/miniprogram/pages/       各业务页面
Test/miniprogram/utils/api.ts 统一 API 请求、Token、上传处理
Test/typings/                 微信小程序 TypeScript 类型定义
```

主要页面涵盖登录、书架、阅读器、创建绘本、孩子档案、订单、会员、地址和反馈。

### 小程序如何访问后端

`Test/miniprogram/utils/api.ts` 是最值得先阅读的文件。它负责：

1. 保存和读取 Bearer Token。
2. 统一调用 `wx.request`。
3. 统一处理 401、网络错误和提示信息。
4. 调用 `wx.uploadFile` 上传头像或照片。
5. 通过 `kidbook_api_base_v2` 配置 API 基础地址。

小程序请求路径形如：

```text
https://你的域名/api/miniapp/login
https://你的域名/api/miniapp/books
```

正式微信小程序通常要求配置 HTTPS 合法域名；直接使用公网 IP 加 `:5000` 仅适合临时调试。

类型检查命令：

```powershell
cd D:\KidBookAI\Test
npm.cmd run typecheck
```

## 8. 支付、短信与外部渠道

这些能力由“适配器”封装，意思是业务代码通过统一接口调用，不应把签名、证书或厂商细节散落在每个路由里。

| 外部能力 | 代码位置 | 关键配置 |
|---|---|---|
| 微信支付 | `backend/payment/payment_service.py` | 商户号、证书、APIv3 密钥、回调 URL。 |
| 支付宝 | `backend/payment/alipay_service.py` | AppID、商户 PID、应用私钥、支付宝公钥。 |
| 腾讯云短信 | `backend/user/sms_service.py` | SecretId、SecretKey、短信签名与模板。 |
| 企业微信客服 | `backend/feedback/`、`backend/api/` | CorpID、Secret、OpenKfID、回调验签参数。 |
| 高德地理编码 | 物流/配送模块 | 地址解析、运费报价。 |

开发环境的 Mock 开关可以模拟支付、短信、客服、图片生成等流程。生产必须关闭 Mock，并完整配置真实凭证与 HTTPS 回调。

## 9. Docker 与部署

### Dockerfile

`Dockerfile` 的职责是把 Python 代码和依赖做成可运行镜像：

1. 选 Python 3.11 基础镜像。
2. 安装 `requirements.txt`。
3. 复制 `code/` 到容器 `/app`。
4. 创建 UID 10001 的非 root 用户 `appuser`。
5. 用 `start.sh` 启动 Gunicorn 或 Worker。

非 root 用户是安全措施，因此宿主机/NFS 挂载目录必须允许 UID `10001` 读写。

### Docker Compose

根目录 `docker-compose.yml` 定义多个容器如何协作。标准本地/单机版本包括：

```text
postgres  PostgreSQL
redis     Redis
web       Gunicorn + Flask
worker    RQ Worker
```

线上腾讯云已经改为使用远程 PostgreSQL 和 NFS，因此它的 Compose 配置与仓库默认单机 Compose 会略有不同。这是正常的“部署环境差异”。

常用排查命令：

```bash
docker compose ps
docker compose logs --tail=100 web worker
curl http://127.0.0.1:5000/health
```

## 10. 配置与密钥：`.env`、`secrets/`、`.dockerignore`

### `.env`

`code/.env.example` 是配置模板；真正的 `code/.env` 包含运行配置和 API 密钥。

常见配置类别：

- 应用：`APP_ENV`、`FLASK_SECRET_KEY`、`PUBLIC_BASE_URL`。
- 数据：`DATABASE_URL`、`REDIS_URL`、`QUEUE_MODE`。
- 安全：管理员密码、内部 Token、限流、受信代理层数。
- AI：DeepSeek、ARK、火山语音密钥。
- 支付：微信支付与支付宝的证书/密钥/回调地址。
- 隐私：媒体保留天数与定时清理。

### `secrets/`

支付私钥、证书等不适合放进 `.env` 文本，应放在 `secrets/`，再由 Docker 只读挂载到 `/app/secrets`。

### `.dockerignore`

它决定哪些文件不进入 Docker 构建上下文。它的作用很重要：避免把 `.env`、证书、数据库文件、上传内容、虚拟环境和临时目录打进镜像。

## 11. 安全与隐私设计

项目包含多项值得学习的工程实践：

- 容器不以 root 运行。
- `.env`、证书和运行数据不进入镜像。
- 支付回调需验签；支付事件有唯一约束以避免重复处理。
- 反向代理场景通过 `TRUSTED_PROXY_COUNT` 安全读取真实客户端 IP。
- 对登录、短信、生成、语音、上传等接口做限流。
- 使用 `defusedxml` 解析不可信 XML 回调。
- 审计日志对电话、地址、照片、音频、Token 等字段脱敏。
- 有隐私数据保留期与定时清理机制。
- PostgreSQL/NFS 仅通过 WireGuard 私网暴露，而非公网端口。

## 12. 测试与代码质量

后端测试目录：`code/tests/`。

项目使用：

- `unittest`：业务流程测试。
- Ruff：快速检查 Python 语法/明显错误与格式。
- TypeScript 编译器：小程序类型检查。

本地常用命令：

```powershell
cd D:\KidBookAI\code
.\scripts\check.ps1 test
.\scripts\check.ps1 lint
.\scripts\check.ps1 format

cd D:\KidBookAI\Test
npm.cmd run typecheck
```

## 13. 建议的学习路线

不要同时学完所有东西。按下面顺序效果最好：

1. **先用项目**：走一遍网页创建绘本、查看任务、阅读成品的流程。
2. **看请求入口**：阅读 `backend/app.py`，理解“路由 → 服务 → 返回结果”。
3. **学数据库**：阅读 `core/datastore.py` 的 `User`、`Order`、`BookTask`，理解表与业务的对应关系。
4. **学异步任务**：阅读 `worker.py` 与 `core/` 中的队列代码，理解为什么生成不能放在 HTTP 请求中直接做。
5. **学生成流水线**：从 `book/book_service.py` 开始，跟踪任务怎样生成脚本、图片和 PDF。
6. **学网页前端**：看 `frontend/templates/index.html` 与 `frontend/static/`，理解页面怎样调用 API。
7. **学小程序**：先读 `Test/miniprogram/utils/api.ts`，再挑一个页面看 WXML/WXSS/TS 的配合。
8. **最后学部署**：Dockerfile、docker-compose、PostgreSQL、Redis、WireGuard、NFS、Nginx/HTTPS。

## 14. 修改代码时的实用原则

- 先定位功能属于网页、小程序、后端 API、Worker 还是数据库。
- 不要把密码、Token、证书、真实用户数据提交到 Git。
- 修改数据库模型前先备份 PostgreSQL。
- 修改生成流程后，用 Mock 配置测试，避免直接消耗 AI 和支付成本。
- 修改 Docker/部署配置后，先运行 `docker compose config -q`。
- 线上先看 `/health`、容器状态和日志，再猜问题原因。
- 新增大文件时优先放入 `DATA_DIR`，数据库只保存元数据或路径。

## 15. 术语速查

| 术语 | 简单解释 |
|---|---|
| API | 前端/小程序调用后端的接口。 |
| Flask | Python Web 框架。 |
| ORM | 用 Python 类操作数据库表的方式。 |
| PostgreSQL | 生产关系型数据库。 |
| Redis | 内存型数据服务；这里用于队列和限流。 |
| RQ Worker | 专门执行耗时后台任务的进程。 |
| Docker 镜像 | 打包好的运行环境模板。 |
| Docker 容器 | 正在运行的镜像实例。 |
| Docker Compose | 用一个 YAML 文件管理多容器应用。 |
| Gunicorn | 生产环境运行 Flask 的 Web 进程。 |
| NFS | 将另一台 Linux 服务器目录挂载成本地目录的文件共享协议。 |
| WireGuard | 两台服务器之间建立加密私网的 VPN。 |
| Nginx | 通常放在网站前面处理 HTTPS、域名和反向代理。 |
| Mock | 不调用真实第三方服务的模拟模式。 |

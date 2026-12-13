# SmartNAS

SmartNAS 是一个面向个人 NAS / 家庭服务器的智能网盘实验项目。核心服务使用 C++ 实现文件管理和 HTTP API，Agent 服务使用 Python 接入本地千问或 DeepSeek API，并通过 MarkItDown 解析文件，为网盘文件提供摘要、Markdown 转换和文件问答能力。

项目当前目标不是做一个复杂的企业网盘，而是先把“个人文件存储 + 局域网访问 + AI 理解文件内容”跑通，并逐步补齐安全、检索和自动化能力。

## 当前功能

页面样式和图标均在本地提供，运行时不依赖外部 CDN，也不需要 Node。
修改 HTML/JS 中的 Tailwind 类名后运行 `npm ci && npm run build:web`，将生成的
`web/vendor/tailwind.min.css`、字体资源和许可证一起纳入版本管理。

### 网盘核心

- 单用户个人 NAS：唯一使用者登录、JWT 鉴权，无开放注册。
- 文件上传、下载、预览。
- 支持一次选择多个文件上传、分片传输、断点续传和 SHA-256 合并校验。
- Worker 增量哈希、分片失败重试、取消上传及速度显示。
- 浏览器直连下载/Range 预览，使用单文件短期凭证。
- 文件列表、目录浏览、文件夹创建。
- 文件重命名、移动。
- 回收站：删除、恢复、彻底删除。
- 文件统计信息。
- 文件名、摘要、AI 标签的简单搜索和分类。
- SQLite 元数据存储，文件本体按内容 hash 存放在 `var/data`。
- 服务端文件分页、排序和搜索，完整摘要按需读取。
- 单页 Web UI，入口由核心服务直接提供。

### Agent / AI 能力

完整配置、接口、缓存与后台任务说明见 [Agent 功能说明](docs/agent-service.md)。
整体架构、目录约定和逐文件职责见 [整体架构说明](docs/architecture.md)。

- 使用 MarkItDown 将文件转换为 Markdown。
- 支持摘要的主要格式：
  - `pdf`
  - `docx`
  - `pptx`
  - `xlsx`
  - `txt`
  - `csv`
  - `json`
  - `html`
- 图片和部分媒体文件支持基础 Markdown/元信息摘要 fallback。
- 单文件异步摘要和标签任务。
- 批量为缺失摘要或标签的文件创建任务。
- 查看摘要和标签任务状态。
- 查看文件转换后的 Markdown。
- 基于文件内容进行问答。
- 大文件问答自动切换为文件内 RAG，小文件直接使用全文。
- 按文件增量持久化向量与索引状态（SQLite），查询使用同版本内存 FAISS 快照，并同步删除和重命名状态。
- 摘要任务持久化、按用户隔离，并支持去重、取消和重试。
- 用户操作和完整 Agent 结果写入轮转 JSONL 审计日志。
- Agent 统一检索问答，SSE 在来源核查完成后返回答案。
- 通过本地千问或 DeepSeek API 生成聊天、摘要和问答内容。

## 目录结构

```text
SmartNAS/
├── agent/                   # Python Agent 包
├── config/                  # Core 与 Agent 统一配置
├── include/smartnas/        # C++ 公开头文件
├── src/                     # C++ 核心服务
│   ├── api/                 # HTTP 路由
│   ├── config/              # Core 配置加载
│   ├── core/                # 文件存储逻辑
│   ├── db/                  # SQLite 元数据
│   └── utils/               # Hash 等工具
├── scripts/
│   ├── agent_service.py     # 兼容启动入口
│   ├── requirements-agent.txt
│   └── start_smartnas.sh    # 一键启动核心服务 + Agent
├── web/                     # HTML、CSS、JS 与浏览器依赖
├── tests/                   # 自动化测试
├── docs/                    # 架构与接口文档
├── var/
│   ├── data/                # 文件内容与上传分片
│   ├── db/                  # SQLite 数据库
│   └── cache/markdown       # Markdown 转换缓存
└── third_party/             # C++ 第三方依赖
```

## 运行环境

### 个人 NAS 的传输与资源控制

点击“上传文件”，可按住 Ctrl（macOS 用 Command）多选，或用 Shift 连选。整批文件上传到选择时所在的目录。上传面板显示当前序号、文件名、进度和速度。内容相同的文件沿用网盘已有记录。单个文件失败后继续上传其余文件。点击“取消全部”会停止当前及后续上传，保留已完成的文件。可在结果面板点击“重试未完成项”，关闭结果面板或刷新页面后需重新选择文件。

- 上传默认 8 MiB 分片、4 并发；前端按选择顺序逐个上传文件，哈希在 Worker 中增量计算，不将整个大文件读入页面内存。单次初始化/分片请求超时为 120 秒，合并请求为 15 分钟，覆盖读取响应体阶段。超时、瞬时网络错误和 429/5xx 最多尝试三次，每次使用独立取消信号；认证/参数错误和主动取消不重试。取消保留已传分片，重选同一文件恢复；取消客户端请求不保证终止已开始的服务端合并。
- 分片通过 `pwrite` 写入单个 `.uploads/<会话ID>/data.part`，不同偏移可并发写入；数据同步后才持久化完成标记。提交完整读取临时文件进行 SHA-256 校验，经硬链接和原子重命名发布，不再把所有分片复制成第二份完整文件。元数据成功入库后才移除临时链接；发布后的文件禁止再通过分片覆盖。目录存在性检查与元数据插入在同一 SQL 语句中完成，目录失效返回 409，可换目录重试。仅支持一个 Core 进程管理同一数据目录。
- 上传使用独立的分片和初始化/校验工作池，每池 4 个线程、最多 16 个在途请求；满载返回 503，由客户端退避重试。并发分片以约 1 ms 窗口合并数据和完成标记刷盘，仍在两者持久化后才确认成功；覆盖已确认分片前先同步失效标记，保留恢复顺序。
- 元数据采用一个串行写连接和 4 个只读连接。文件列表支持 `nextCursor`/`cursor` 游标分页，保留 `offset` 接口兼容；相同排序值用记录 ID 稳定排序，变更筛选条件需重置游标。按连接缓存计数并用 SQLite `data_version` 在提交变更后失效。支持 FTS5 trigram 时加速至少 3 个字符的子串搜索，最后仍以原子串条件校验；短词或缺少该扩展时回退原查询。
- 前端取消过期列表请求，任务每批最多查询 200 项精简状态，上一轮结束后再安排下一轮；隐藏标签页降低轮询频率。静态资源使用内存缓存与 ETag/304，内容摘要版本 URL 才使用长期 immutable 缓存，普通 URL 更新后重新校验。
- 秒传同时检查数据库归属、物理文件存在性和大小；文件丢失或大小异常时允许重新上传，经 SHA-256 校验后恢复本体，不新增重复记录、不改变原文件名、目录、摘要和标签。已有摘要时网页不自动重新生成；批量脚本仍可显式 `--force-summary`。秒传不逐次完整计算磁盘文件哈希，同大小内容损坏不在本次快速检查范围内。
- Core 重启后需重新初始化上传，新格式可从持久化完成标记恢复；改变分片大小会重建未发布的上传。旧版未完成分片不会导入新格式，升级后需重选文件重新上传。启动和后续上传初始化触发过期扫描（间隔至少 10 分钟）：只清理超过 7 天未活动的已识别上传临时数据及旧版临时分片，跳过正在处理的会话、未知文件和符号链接；不会删除最终 `.bin` 文件。无上传且不重启时不会定时唤醒磁盘清理。
- 文件系统与 SQLite 不是跨系统事务：中断仍可能留下已发布但尚未入库的 `.bin` 文件，重传可修复；没有自动最终孤儿文件回收或断电零丢失保证。单文件方案减少一次完整写入，但仍保留一次完整校验读取，实际吞吐需在 NAS 上实测。
- 下载/预览先用登录 JWT 申请 `/api/transfer-ticket?hash=...&purpose=download|preview`，再由浏览器直接请求文件。凭证有效 15 分钟，绑定用户、文件和用途，不可用于其他 API；每次读取仍检查文件权限。已开始的下载不会因到期自动中断；预览使用页内模糊背景弹窗，在到期前两分钟通过登录 JWT 续签单文件 HttpOnly Cookie，媒体 URL 不变，不因正常续期重置进度。恢复网络或页面重新可见时也检查续期；登录本身过期则提示重新登录，浏览器支持的音视频格式才可直接播放。旧式带 ticket 的直接预览 URL 不自动续期。部署反向代理时避免记录含 `ticket` 的完整 URL，并使用 HTTPS。
- `/api/list` 默认每页 100，最多 200；支持 `limit`、`offset`、`sort=name|size|time`、`desc=0|1`、`q`、`dir`、`deleted=1`。返回筛选总数、当前页已摘要数及最多 180 字摘要预览；完整摘要走 `/api/file-info?hash=...`。`/api/v1/files/all` 仍用于 Agent 全量元数据同步。子目录列表暂未分页，深分页采用 OFFSET。
- `embedding_threads=2`、`embedding_batch_size=8` 控制本地模型 CPU 线程和批大小；后台并发沿用 `summary_worker_count`，个人 NAS 建议保持 1。服务运行期间后台 AI 始终启用，收起侧栏不影响任务。

### 回归与本机基准

```bash
cmake --build build -j 2
PYTHONDONTWRITEBYTECODE=1 python3 tests/test_core_api.py build/bin/SmartNAS
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_agent*.py'
node tests/test_web_transfer.cjs
node tests/test_web_performance.cjs
PYTHONDONTWRITEBYTECODE=1 python3 scripts/benchmark_core.py --size-mib 32 --files 10000 --concurrency 4
```

Core 回归和基准启动隔离服务，数据库、合成文件都在临时目录，结束后关闭服务并清理，不访问现有 NAS 数据。基准报告上传速度、合并耗时、带完整性校验的下载速度、目录 P95、深分页 OFFSET/游标对照、子串搜索 P95、响应大小和采样 Core RSS。它测的是本机回环与热缓存，不是局域网带宽、真实机械盘持续吞吐或浏览器峰值内存；真实 NAS 仍需在目标硬件上分开测冷/热缓存、不同分片/并发、AI 开启/暂停。脚本客户端将测试文件保存在内存，默认 32 MiB，不适合直接作为超大文件压测器。

### C++ 核心服务

需要：

- Linux
- CMake
- C++17 编译器
- OpenSSL
- SQLite3
- Sogou Workflow

### Agent 服务

建议使用 Python 虚拟环境：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r scripts/requirements-agent.txt
```

Agent 依赖包括 FastAPI、Uvicorn、requests、MarkItDown、Pillow、sentence-transformers、FAISS 等。

## 启动

### 单用户初始化与兼容

现有数据库只有一个账号时，自动沿用该账号及原密码，无需重新初始化。文件、摘要、索引和任务的归属字段继续保留以兼容原数据，不执行删除或合并。

全新安装需在 NAS 本机初始化唯一使用者（默认用户名 `owner`）：

```bash
export SMARTNAS_OWNER=owner
read -rsp '设置 NAS 登录密码（至少 12 字节）: ' SMARTNAS_OWNER_PASSWORD
export SMARTNAS_OWNER_PASSWORD
./scripts/start_smartnas.sh
unset SMARTNAS_OWNER_PASSWORD
```

初始密码只从环境变量读取，哈希写入数据库，不放入配置文件；现有账号不会被这个变量重置密码。普通启动不需要再次设置初始密码。没有账号且未提供合格初始密码时，Core 拒绝启动，不开放网络注册或默认密码。

旧数据库存在多个账号时，必须通过 `SMARTNAS_OWNER` 或配置项 `owner` 明确选择一个已有账号，否则 Core 拒绝启动。未选账号的登录、旧 JWT、下载凭证均不可用，原数据保留，不自动转给选中账号。切换配置后应同时重启 Core 和 Agent，清除 Agent 的短期身份缓存。日常 UI 不提供切换账号或创建账号功能，退出登录仅用于锁定访问。

推荐使用一键脚本：

```bash
./scripts/start_smartnas.sh
```

默认服务地址：

- Web / Core API: `http://127.0.0.1:8080`
- Agent API: `http://127.0.0.1:8081`

本地向量模型默认使用 `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2`（384 维）。正文按 120 tokens 切块、重叠 24 tokens，并预留模型特殊 token 的空间；长元数据分窗口编码后聚合为一条向量。首次使用下载模型，之后使用本地缓存。

模型和分块配置各自对应独立索引目录，旧 BGE 索引保留。升级后刷新并登录页面，会自动检查和补齐新正文索引；原文件与已有摘要继续复用。元数据向量后台补齐，完成前文件名与关键词检索仍可使用。

可以通过环境变量覆盖：

```bash
export SMARTNAS_DEEPSEEK_API_KEY=sk-...
export SMARTNAS_DEEPSEEK_API_BASE=https://api.deepseek.com
export SMARTNAS_DEEPSEEK_MODEL=deepseek-chat
export SMARTNAS_CORE_API=http://127.0.0.1:8080
export SMARTNAS_GENERATION_TEMPERATURE=0.7
export SMARTNAS_GENERATION_TOP_P=0.8
export SMARTNAS_MAX_MARKDOWN_CHARS=12000
export SMARTNAS_SUMMARY_CHUNK_CHARS=7000
export SMARTNAS_CACHE_DIR=var/cache/markdown
export SMARTNAS_VECTOR_DIR=var/cache/vector
export SMARTNAS_EMBEDDING_MODEL=sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2
export SMARTNAS_RAG_CHUNK_TOKENS=120
export SMARTNAS_RAG_CHUNK_OVERLAP_TOKENS=24
export SMARTNAS_RAG_TOP_K=6
export SMARTNAS_RAG_MIN_SCORE=0.28
export SMARTNAS_FILE_QA_DIRECT_CHARS=30000
export SMARTNAS_TASK_DB=var/cache/agent_tasks.db
export SMARTNAS_AUDIT_LOG=var/log/agent_audit.jsonl
export SMARTNAS_AUDIT_LOG_MAX_BYTES=20971520
export SMARTNAS_AUDIT_LOG_BACKUPS=10
export SMARTNAS_AUDIT_LOG_FULL_CONTENT=0
export SMARTNAS_JWT_SECRET=change-me-to-a-long-random-secret
./scripts/start_smartnas.sh
```

### 本地千问

如果本机已经有提供 OpenAI 兼容接口的千问服务，在配置文件中加入以下字段。请按本机推理服务的实际端口和模型别名填写。

```json
{
  "llm_provider": "qwen-local",
  "qwen_api_base": "http://127.0.0.1:62187/v1",
  "qwen_model": "Qwen4-35B-A3B",
  "qwen_timeout": 300
}
```

本地模式直接调用回环地址的 `/v1/chat/completions`，不使用代理、不跟随重定向，也不会向千问传递云端密钥。千问不可用时不回退到云端。向量检索独立使用 `embedding_model`，离线部署时可填入已下载模型的绝对目录，并设置 `HF_HUB_OFFLINE=1`。修改配置后重启 Agent，可通过 `/api/agent/health` 核对 `llm_provider` 和 `llm_model`。

本地千问驱动的云吞助手可以按当前页面顺序和上轮卡片顺序找文件，浏览账号可见的网盘目录，搜索索引，读取文档正文和查看图片。问“左边第二张拍了什么”会参考当前列表，接着问“这张用的什么相机”可以沿用上轮结果。选中文件以卡片展示，支持预览的格式可在当前页面打开。助手可以查询本账号的操作记录、提出移动和删除请求。移动需要核对目标路径并点击确认。删除弹窗列出文件名和目录，确认后只会移入回收站。文件中的描述和模型推断仍可能有误。

照片预览先复用列表缩略图，再按屏幕尺寸加载长边最多 1440 或 2048 像素的高清图。点“查看原图”后可点击图片切换实际尺寸。小图（不超过 384 KiB）及动图直接显示原图。翻页时优先复用浏览器当前标签页内的高清图，重新核验访问权限。在上传、节省流量或 2G 模式下不启动相邻照片预加载。预览不改动原文件。

云吞支持流式回复。可以说“帮我删除旅行文件夹”，弹窗会显示完整路径、子文件夹数和文件数。确认时会再次核对目录内容，若发生变动，需要重新发起。可在回收站恢复整个文件夹，包括空子目录。

登录后选择顶部的“系统资源”查看 CPU、内存、网盘所在分区和 NVIDIA 显卡状态。页面可见时每 5 秒刷新。存储用量是整个分区的用量，个人文件用量见文件列表底部。

查看图片需要支持视觉输入的本地千问。处理 MP4 时，助手用 FFmpeg 和 FFprobe 读取四个采样画面，不转录音频。默认从 `/usr/bin` 查找这两个程序，安装在其他位置时，在配置文件中设置 `ffmpeg_dir` 为它们所在的绝对目录。

未指定 `llm_provider` 时沿用 DeepSeek，需要设置 `SMARTNAS_DEEPSEEK_API_KEY` 或 `DEEPSEEK_API_KEY`。

也可以手动构建核心服务：

```bash
cmake -S . -B build
cmake --build build
./build/bin/SmartNAS
```

然后单独启动 Agent：

```bash
python3 scripts/agent_service.py
```

## 流程精简与旧接口迁移

文件分享已移除，旧分享链接不再可用。新库不再创建 `shares` 表；旧库的表和记录保留但不再读取，不影响文件本体。

所有上传统一为 `init → chunk → merge`：小文件使用一个分片，空文件使用零分片并直接合并。旧 `POST /upload` 已移除。摘要统一调用 `POST /api/agent/summarize/start`，再查询任务状态，旧同步接口已移除。网页和批量上传脚本已适配。

## 常用接口

### 核心服务

- `GET /`：Web UI。
- `GET /ping`：健康检查。
- `POST /login`：唯一使用者登录；原 `/register` 接口已移除。
- `GET /api/upload/init`：分片上传初始化。
- `POST /api/upload/chunk`：上传分片。
- `POST /api/upload/merge`：合并分片。
- `GET /api/list`：文件列表。
- `GET /download`：下载文件。
- `GET /api/preview`：预览文件。
- `POST /api/delete`：移入回收站。
- `POST /api/restore`：恢复文件。
- `POST /api/purge`：彻底删除。
- `POST /api/rename`：重命名。
- `POST /api/move`：移动。
- `GET /api/folders`：列出目录。
- `POST /api/folders`：创建目录。
- `GET /api/folders/trash?path=...` 获取删除范围和版本，确认后以 POST 提交 path 和 version。
- `POST /api/folders/restore?batch=...` 从回收站恢复整个目录。
- `GET /api/agent/resources` 获取服务器资源快照，需要登录。
- `GET /api/stats`：统计信息。
- `GET /api/v1/files/search`：搜索文件。
- `GET /api/v1/files/all`：列出当前用户所有未删除文件，供 Agent 递归同步。
- `GET /api/v1/me`：返回当前 JWT 对应的用户身份。
- `POST /api/v1/files/summary`：更新文件摘要。
- `POST /api/v1/files/tags`：更新文件分类标签。

### Agent 服务

- `GET /api/agent/health`：Agent 健康检查和 DeepSeek/RAG 状态。
- `POST /api/agent/summarize/start`：统一创建后台摘要任务，返回任务 ID，通过状态接口获取结果。
- `GET /api/agent/summarize/status/{task_id}`：查询任务状态。
- `GET /api/agent/summarize/tasks`：查询最近任务。
- `POST /api/agent/summarize/cancel/{task_id}`：取消任务。
- `POST /api/agent/summarize/retry/{task_id}`：重试失败、部分完成或取消任务，只执行未完成阶段。
- `POST /api/agent/index/rebuild/retry/{task_id}`：重试索引任务失败的文件或关键词阶段。
- `POST /api/agent/summarize/missing`：为缺失摘要的文件创建任务。
- `GET /api/agent/markdown/{file_hash}`：查看转换后的 Markdown。
- `POST /api/agent/file_qa`：针对单个文件问答。
- `POST /api/agent/rag/query`：基于已索引原文片段进行 RAG 检索和回答。
- `POST /api/agent/chat`：Agent 聊天。
- `POST /api/agent/chat/stream`：SSE 流式 Agent 聊天。
- `POST /api/agent/clear_history`：清除会话历史。

## 已知限制

- 当前更适合局域网和个人实验环境，尚未按公网服务标准加固。
- JWT secret 优先从 `SMARTNAS_JWT_SECRET` 读取；未配置时会生成进程临时 secret，重启后旧 token 失效。
- 密码存储已从裸 SHA-256 升级为带 salt 的 PBKDF2-HMAC-SHA256；旧账号会在成功登录后自动迁移。
- 下载、Agent 转换和前端 hash 计算仍有大文件内存压力。
- 分片上传已有 hash、index、大小校验、持久化断点、临时数据过期清理；尚未实现带宽限速。
- 回收站仍需要持续验证恢复、永久删除及异常存储场景。
- Agent 聊天会优先使用 RAG 原文片段检索；如果向量依赖、embedding 模型或索引不可用，则回退到摘要关键词搜索。
- 图片摘要目前主要依赖元信息或 fallback，真正的 OCR / 视觉模型理解仍属于后续功能。
- 默认审计日志会截断长内容，并尝试使用 `0600` 权限；如果显式设置 `SMARTNAS_AUDIT_LOG_FULL_CONTENT=1`，会保存完整问答、Markdown 提取结果和模型输出。

## 预期功能

### 近期

- 修复高优先级安全问题：路径校验、上传归属、删除文件访问、JWT/密码安全。
- 大文件流式下载、流式 hash、Agent 流式转换。
- 目录递归操作：递归移动、删除、恢复、统计。
- UI 继续简化，减少重复按钮，提升移动端体验。

### 中期

- 图片 OCR、音视频转写和多模态摘要。
- 文件收藏和最近访问。
- 配额、限速、审计日志。
- 管理员页面和系统状态页面。

### 长期

- 更完整的本地智能数据管家能力。
- 自动分类、自动命名、重复文件清理。
- 多模型 API 路由和更细的任务策略。
- 更成熟的插件/任务系统。

## 技术选型

- C++17：核心服务、文件 I/O、路由和元数据操作。
- Sogou Workflow：HTTP 服务和异步网络框架。
- OpenSSL：SHA-256、JWT 签名相关加密能力。
- SQLite：轻量级本地元数据存储。
- jwt-cpp：JWT 编解码。
- FastAPI / Uvicorn：Agent HTTP 服务。
- MarkItDown：Office、PDF、文本类文件到 Markdown 的转换。
- DeepSeek API：聊天、摘要和文件问答生成。

## 项目定位

SmartNAS 的最终方向是一个自己掌控数据和服务边界的智能网盘：

- 文件保存在本地。
- 摘要和问答由独立 Agent 服务完成，可接入本地千问或 DeepSeek API。
- 网盘能力和 AI 能力解耦，核心服务即使没有 Agent 也能独立运行。
- 优先保证个人 NAS 场景下的可用性，再逐步补齐安全与规模化能力。

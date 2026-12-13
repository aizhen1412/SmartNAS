# SmartNAS Agent 功能说明

## 1. 服务定位

SmartNAS Agent 是独立运行的 Python/FastAPI 服务，默认监听 `8081`。它负责：

- 调用 DeepSeek OpenAI-compatible API；
- 普通对话与 SSE 流式对话；
- 文件转 Markdown、摘要和标签生成；
- 单文件全文问答和文件内 RAG 问答；
- Markdown 原子缓存、向量增量持久化和版本一致的 FAISS 内存快照；
- 摘要后台任务、取消、重试、去重与状态持久化；
- Agent 操作审计。

NAS Core 仍负责 JWT 鉴权、文件存储、下载、元数据和目录操作。Agent 不直接读取 Core 的 SQLite，而是携带用户 JWT 调用 Core HTTP API。

## 2. 启动与依赖

安装依赖：

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r scripts/requirements-agent.txt
```

单独启动 Agent：

```bash
export SMARTNAS_DEEPSEEK_API_KEY=sk-...
python3 scripts/agent_service.py
```

也可以同时启动 Core 和 Agent：

```bash
./scripts/start_smartnas.sh
```

Agent 默认通过 `http://127.0.0.1:8080` 访问 Core。

## 3. 配置项

默认参数统一存放在 `config/config.json`。下列环境变量用于部署时覆盖对应 JSON 值，优先级为：环境变量 > JSON 配置 > 代码默认值。

| 环境变量 | 默认值 | 用途 |
| --- | --- | --- |
| `SMARTNAS_CORE_API` | `http://127.0.0.1:8080` | Core API 地址 |
| `SMARTNAS_DEEPSEEK_API_KEY` | 空 | DeepSeek API Key，也兼容 `DEEPSEEK_API_KEY` |
| `SMARTNAS_DEEPSEEK_API_BASE` | `https://api.deepseek.com` | 模型 API 地址 |
| `SMARTNAS_DEEPSEEK_MODEL` | `deepseek-chat` | 模型名称 |
| `SMARTNAS_DEEPSEEK_TIMEOUT` | `60` | 模型请求超时秒数 |
| `SMARTNAS_GENERATION_TEMPERATURE` | `0.7` | 生成温度 |
| `SMARTNAS_GENERATION_TOP_P` | `0.8` | Top-P |
| `SMARTNAS_MAX_MARKDOWN_CHARS` | `12000` | 单次摘要输入长度 |
| `SMARTNAS_SUMMARY_CHUNK_CHARS` | `7000` | 长文摘要分块长度 |
| `SMARTNAS_FILE_QA_DIRECT_CHARS` | `30000` | 全文问答与 RAG 问答切换阈值 |
| `SMARTNAS_CACHE_DIR` | `var/cache/markdown` | Markdown 缓存目录 |
| `SMARTNAS_VECTOR_DIR` | `var/cache/vector` | 向量、关键词与元数据 SQLite 存储目录 |
| `SMARTNAS_EMBEDDING_MODEL` | `sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2` | 本地多语言 Embedding 模型，384 维，默认输入上限 128 tokens |
| `SMARTNAS_EMBEDDING_THREADS` | `2` | 本地模型 CPU 线程数 |
| `SMARTNAS_EMBEDDING_BATCH_SIZE` | `8` | Embedding 批大小，批间检查取消请求 |
| `SMARTNAS_RAG_CHUNK_TOKENS` | `120` | RAG 正文块 token 上限，另为特殊 token 留出空间，受模型输入上限约束 |
| `SMARTNAS_RAG_CHUNK_OVERLAP_TOKENS` | `24` | RAG 分块重叠 token 数，最大为实际块上限减一 |
| `SMARTNAS_RAG_TOP_K` | `6` | 默认召回数量 |
| `SMARTNAS_RAG_MIN_SCORE` | `0.28` | 最低相似度 |
| `SMARTNAS_RAG_CANDIDATES` | `24` | 每路候选召回及融合后的候选上限 |
| `SMARTNAS_RAG_CONTEXT_CHARS` | `12000` | 多文件检索证据文本总字符预算 |
| `SMARTNAS_RAG_MULTI_QUERY` | `false` | 额外生成至多两个查询表达 |
| `SMARTNAS_RAG_HYDE` | `false` | 内容查询生成假设段落，仅用于向量召回 |
| `SMARTNAS_RAG_RERANK` | `true` | 使用现有大模型精排，失败退回 RRF 排序 |
| `SMARTNAS_RAG_GROUNDING` | `true` | 对答案增加一次模型证据支持核查 |
| `SMARTNAS_TASK_DB` | `var/cache/agent_tasks.db` | 摘要任务数据库 |
| `SMARTNAS_AUDIT_LOG` | `var/log/agent_audit.jsonl` | 审计日志路径 |
| `SMARTNAS_AUDIT_LOG_MAX_BYTES` | `20971520` | 单个审计日志最大字节数 |
| `SMARTNAS_AUDIT_LOG_BACKUPS` | `10` | 审计日志保留数量 |
| `SMARTNAS_AUDIT_LOG_FULL_CONTENT` | `0` | 是否记录完整内容 |
| `SMARTNAS_AGENT_HOST` | `127.0.0.1` | Agent 监听地址 |
| `SMARTNAS_AGENT_PORT` | `8081` | Agent 监听端口 |
| `SMARTNAS_SUMMARY_WORKER_COUNT` | `1` | 摘要后台 worker 数 |

## 4. 单用户鉴权与旧数据兼容

Core 只允许配置选定的唯一使用者登录；Agent 继续通过 Core 验证 JWT，不提供账号注册。下列按身份保存的上下文、缓存和任务结构保留用于兼容已有数据，不代表仍开放多用户服务。更改 Core 的唯一账号配置后需同时重启 Agent，避免沿用短期身份缓存。

除健康检查外，接口都使用 Core 签发的 JWT：

```http
Authorization: Bearer <token>
```

- Agent 通过 `/api/v1/me` 向 Core 验证身份；
- 普通聊天上下文按用户隔离；
- 单文件问答上下文按“用户 + 文件 hash”隔离，并保留最近三轮问答；
- 向量缓存按用户命名空间隔离；
- 摘要任务只能由任务所属用户查看、取消或重试。

聊天和单文件问答上下文目前保存在 Agent 内存中，服务重启后会清空。摘要任务与向量索引会持久化。

## 5. HTTP API

### 健康检查

`GET /api/agent/health`

返回模型配置、依赖状态、缓存路径、RAG 参数和支持格式。

### 照片预览

`GET /api/agent/thumbnail/{file_hash}` 需要登录，长边参数 `edge` 仅允许 720（默认）、1440 和 2048。服务端按内容哈希和尺寸在内存中缓存最多 128 张、总计 64 MiB 的预览图，命中时仍向 Core 验证可见性。高清图遇到动画时返回 204 以便浏览器播放原文件。原图由 Core 的预览接口提供。浏览器保留最近最多 12 张、总计 16 MiB 的高清预览，仅在当前页面内使用。相邻图片预取不申请传输凭证，不会产生用户预览操作记录。

### 普通聊天

- `POST /api/agent/chat`：非流式聊天，请求体为 `{"prompt":"..."}`。
- `POST /api/agent/chat/stream`：SSE 流式聊天，请求体相同。
- `POST /api/agent/clear_history`：清空当前用户普通聊天上下文。

流式接口使用以下事件：

```text
data: {"type":"delta","content":"增量文本"}

data: {"type":"done"}

data: {"type":"error","message":"错误信息"}
```

`chat/stream` 先发送 `status`，云吞调用工具时会继续推送查询状态。本机千问生成的自然语言回答通过多个 `delta` 逐段追加，工具参数和内部 JSON 不展示。快速目录查询和确认请求可直接返回完整结果。若最终校正的文本与已发送的内容不同，客户端需按 `replace.content` 替换显示内容。最后的 `done` 包含 `mode`、`sources`、`grounding` 和可选的 `proposal`。只有收到有效提案后，客户端才可让用户确认操作。

### 文件摘要与标签

- `POST /api/agent/summarize/start`：统一创建后台摘要任务，请求体为 `{"hash":"...","force":false}`，返回任务 ID；通过状态接口取得最终结果。旧同步摘要接口已移除。
- `GET /api/agent/summarize/status/{task_id}`：查询任务。
- `GET /api/agent/summarize/tasks`：列出当前用户任务。
- `GET /api/agent/summarize/tasks?ids=id1,id2&compact=true`：批量查询最多 200 个指定任务，包含早于默认最近 100 条列表的任务；仍按账号校验，精简响应不包含大体积 `result`。Web 在请求完成后安排下一轮，隐藏标签页降低查询频率。
- `POST /api/agent/summarize/cancel/{task_id}`：取消任务。
- `POST /api/agent/summarize/retry/{task_id}`：重试失败、部分完成或取消任务，跳过已成功阶段。
- `POST /api/agent/index/rebuild/retry/{task_id}`：只重试失败文件和必要的关键词同步，不重新生成摘要。
- `POST /api/agent/summarize/missing`：为缺少摘要的支持文件批量排队；页面登录后会自动调用一次。

Web UI 在登录后会自动扫描并补齐缺失摘要；文件上传、恢复、重命名和移动成功后，也会静默调用 `summarize/start`。任务在后台完成 Markdown 转换、摘要、标签和向量索引，不阻塞文件操作。

### Markdown 与单文件问答

- `GET /api/agent/markdown/{file_hash}`：返回转换后的 Markdown。
- `POST /api/agent/file_qa`：非流式单文件问答，请求体为 `{"hash":"...","question":"..."}`。
- `POST /api/agent/file_qa/stream`：SSE 流式单文件问答，请求体相同。

文件长度不超过 `SMARTNAS_FILE_QA_DIRECT_CHARS` 时，模型接收全文；超过阈值时只召回该文件相关片段。后续问题会携带该文件最近三轮问答，大文件检索还会结合上一个问题处理“它、这个结论”等指代。

`file_qa/stream` 的事件格式与普通流式聊天一致，`done` 事件额外带有 `mode`，值为 `full` 或 `rag`。

### RAG 查询

`POST /api/agent/rag/query`

请求体：

```json
{"query":"检索问题","top_k":6,"file_hash":"可选文件 hash","directory":"可选目录"}
```

返回召回片段、文件名、hash、块序号、综合分数、召回来源和基于片段生成的回答。检索层会融合向量语义召回与本地 SQLite 关键词召回；关键词召回优先使用 FTS5，运行环境不支持 FTS5 时自动退回 `LIKE` 匹配。关键词索引用 `dirty` 状态驱动刷新：摘要索引和显式重建会刷新关键词库，临时补索引会标脏，查询只在索引缺失或标脏时补建。

`GET /api/agent/index/status` 返回当前用户索引 manifest 汇总，包括已记录文件数、状态计数、每个文件的 chunk 数、模型名、更新时间，以及关键词索引的 `dirty`、`indexed_chunks` 和 FTS 可用状态。

索引维护接口：

- `GET /api/agent/index/missing`：扫描当前用户文件，返回支持索引但缺少有效 chunk 的文件。
- `POST /api/agent/index/rebuild/start`：后台重建索引，请求体为 `{"hash":"可选文件 hash","force":false,"include_keyword":true}`；不传 `hash` 时扫描全部支持文件。
- `GET /api/agent/index/rebuild/status/{task_id}`：查询索引重建任务。
- `GET /api/agent/index/rebuild/tasks`：列出当前用户最近索引任务。

## 6. 文档处理与缓存

- MarkItDown 用于 PDF、Office、文本、网页、EPUB、ZIP、Notebook 等格式转换；
- 图片使用尺寸、EXIF、嵌入元数据和 SVG 文本生成 fallback Markdown；
- 音视频在无法提取转录时使用媒体元数据；
- Markdown 按文件 hash 缓存在 `var/cache/markdown`；
- RAG 块、embedding 和文件状态事务性保存在 `var/cache/vector/<namespace>/vectors.sqlite`；关键词、元数据仍使用各自 SQLite 库。FAISS 是由同一 revision 的块和向量生成的内存快照，不再独立读写磁盘 FAISS 文件；
- 摘要成功后会同时写回 Core 摘要与标签，并更新该用户向量索引；
- 查询前会对照 Core 当前文件列表，移除已删除文件的块并同步重命名后的文件名。

## 7. 后台任务与审计

`GET /api/agent/background` 返回 `{"paused": false}`。后台 AI 随服务运行，暂停写接口已移除，收起侧栏不会中断任务。

千问通过 `GET /api/v1/activity` 读取当前账号的操作记录。支持 `kind`、路径关键词 `q` 和 `offset`，每页最多 50 条。文件和目录变更由 SQLite 在同一事务中记录。预览、下载记录的是凭证请求，不能据此断言传输已完成。日志按 UTC 保存，页面按浏览器本地时间展示。日志从启用时开始，保留最近约 2 万条，不包含文件正文或访问凭证。

聊天响应或 SSE 的 `done` 事件可带有 `proposal`。移动和删除仅按用户界面核对的文件清单执行。客户端向 `POST /api/agent/actions/decision` 发送 `{"id":"提案标识","confirmed":true}` 确认，或传入 `false` 取消。标识绑定登录令牌，五分钟内有效，使用一次即失效。服务重新核对原文件路径和上传时间，不会覆盖同名文件。批量操作逐项执行，遇到失败会停止并报告已完成的数量。删除仅移入回收站。

`delete_folder` 提案显示 `target`、`fileCount`、`folderCount`（不含目标目录本身）。服务端在同一个事务内校验目录快照并移动整个目录，快照变动则拒绝执行。根目录不可删除。回收站列表的 `folders[].batch` 是字符串，客户端应原样传递。

`GET /api/agent/resources` 需要登录。Linux 系统资源数据按需采样并缓存两秒，存储空间取自数据目录所在分区。无法调用 nvidia-smi 时返回空显卡列表。

摘要任务使用单工作线程执行，避免多个文档转换和本地 embedding 同时挤占内存。相同用户、相同文件的待处理任务会去重。任务状态包括：

- `pending`
- `running`
- `cancel_requested`
- `cancelled`
- `success`
- `partial_success`（部分阶段完成，可从失败阶段重试）
- `failed`

任务记录保存在 `var/cache/agent_tasks.db`。正常关闭时，服务会取消排队任务并持久化取消状态，等待正在执行的阶段返回后关闭线程池；不会强杀转换线程或正在进行的远程请求。异常退出后重启时，残留的未完成任务标记为失败。两种情况均可通过重试接口重新排队。

审计日志采用轮转 JSONL，记录用户、操作、状态、耗时、线程及结果或错误。默认路径为 `var/log/agent_audit.jsonl`，文件权限会尝试设置为 `0600`。

## 8. 主要代码位置

- Agent 服务与全部 API：`agent/service.py`
- Agent 配置、请求模型、模型客户端和 SSE：`agent/`
- 兼容启动入口：`scripts/agent_service.py`
- Python 依赖：`scripts/requirements-agent.txt`
- Web 调用与流式渲染：`web/index.html`
- Core/Agent 边界：`docs/architecture.md`

## 9. 查询链路与边界

聊天接口使用统一链路：历史指代消解和路由 → 查询改写（保留原问题）→ 多路召回 → 按文件/块标识去重与 RRF 融合 → 大模型精排 → 同文件相邻块扩展 → 抽取式字符预算压缩 → 答案生成 → 引文原文匹配与模型支持性核查。

- 文件定位走元数据检索：文件名精确匹配、子串、FTS5/BM25、每文件一条的元数据向量。精确文件名优先保留；不会把所有摘要直接塞入模型。
- 内容问答走块级向量与关键词混合检索；返回模型前重新检查 Core 当前文件权限和过滤条件。HyDE 文本不作为答案证据。
- `/api/agent/metadata/query` 接受与 RAG 查询相同的请求字段，返回元数据候选，不做答案生成。`/api/agent/rag/query` 直接执行混合检索和验证回答，不做聊天式历史改写。
- 元数据向量、文本和指纹保存在用户向量命名空间的 `metadata.sqlite` 中。Core 数据库仍是事实来源；查询同步校对文本和删除项，缺失的文档向量交给后台生成，摘要或索引任务完成也会触发同步。后台编码不持有数据库锁，写回前校验指纹；向量未就绪时仍可进行文件名和关键词检索。
- 精排使用配置的 DeepSeek 兼容模型，不是独立 Cross-Encoder。通常一次完整问答包含规划、精排、生成、核查四次模型调用；无候选等分支会减少调用。
- 引文须能在提供给模型的文本中找到，核查失败返回证据不足；模型支持性核查仍是概率判断，不保证答案绝对正确。关闭 `RAG_GROUNDING` 仍保留引文编号与摘录匹配。
- 列表查询有候选上限并返回 `truncated`；未命中不能证明文件不存在。中文关键词仍受 SQLite 分词能力限制，向量召回作为补充。
- 本轮未加入知识图谱、Text-to-SQL、真正的父子分层索引和专用重排模型；相邻块扩展不等于完整父文档检索。

完整文件名精确命中、明确的文件列表和目录列表可直接使用 Core 当前记录生成带来源的结果，不调用模型。未精确命中会继续走原查询链路，不据此断言文件不存在；列表仍有数量上限。

### 存储迁移和失败恢复

默认使用本地多语言 MiniLM，正文按 tokenizer 的原文字符偏移切块，保留原文以支持引用校验。长元数据或长问题分窗口编码，将各窗口的归一化向量求和后再次归一化，每条记录仍保存一条向量，避免仅编码开头。该聚合是工程折中，效果需用实际语料评测。

索引位于 `var/cache/vector/<用户命名空间>/models/<模型与分块配置指纹>/`，正文向量、关键词和元数据索引按配置隔离。旧目录中的 BGE SQLite、JSON 和 FAISS 文件原样保留，不导入新的 MiniLM 空间。模型或分块配置改变后，登录页面会通过缺失索引检查重新排队生成正文索引，元数据向量在后台补齐；摘要和原文件继续复用。旧的按字符分块环境变量不再使用。首次模型加载需要下载权重，后续使用本地缓存。

分块、向量和文件状态在同一事务提交，Markdown 缓存采用原子替换。内存 FAISS 与分块共享同一版本，数据变化后的首次检索会重建该内存快照，热查询复用快照。任务重试检查模型与分块配置指纹，配置变更后重新执行索引阶段。

批量索引每 8 个文件提交一次，关键词按文件指纹增量更新。摘要任务分别记录摘要、标签、回写、向量和关键词阶段；失败返回 `partial_success` 或 `failed`，重试跳过已完成阶段。索引部分失败也可重试；仅关键词失败时不会重复生成文档向量。耗时同步接口由 FastAPI 工作线程执行，避免阻塞事件循环。

## 10. 回归与检索评测

离线回归（临时目录和模拟模型，不消耗在线模型调用）：

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -p 'test_agent*.py'
```

使用真实文件标注 JSONL，每行包含 `query` 和非空 `relevant_hashes`，设置当前用户 `SMARTNAS_EVAL_TOKEN` 后执行：

```bash
PYTHONDONTWRITEBYTECODE=1 python3 scripts/evaluate_retrieval.py /path/to/labeled.jsonl --mode hybrid --k 5
```

支持 `vector`、`keyword`、`hybrid`、`metadata` 模式，输出文件级 Recall、MRR、nDCG 及平均/P95 耗时。块级模式先取 K 个块再按文件去重，因此实际文件数可能少于 K；`hybrid` 包含精排与扩展，其他模式是直接召回，不能把耗时差异只归因于检索算法。耗时包含本次触发的缓存构建，应分开测冷启动和热缓存。该脚本不测生成答案正确性，也不包含聊天规划；真实收益需要同一标注集的对照实验。

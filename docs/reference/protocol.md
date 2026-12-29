# WebSocket 语音识别协议

本文说明 CapsWriter ASR Server 与下游客户端之间的 WebSocket、HTTP `/health` 与 HTTP 文件任务协议。新客户端应使用 v2；服务端保留 v1 上行兼容。Python 项目可优先使用 [SDK](../../sdk/README.md)，其他语言可按本文直接接入。

## 连接与健康检查

- 默认 WebSocket 地址为 `ws://<host>:6016`；proxy 使用自身配置的地址。连上后直接发送 JSON 文本帧，不需要 subprotocol 或握手配置帧。
- 同端口提供 `GET /health`。就绪时返回 HTTP 200 和 JSON，包含 `status`、`protocol_version`、`role`、`encodings`；服务端还返回当前 `model`。未就绪时返回 HTTP 503。
- SDK 要求健康检查报告 `protocol_version >= 2`，且 `encodings` 包含所选编码。它不会回退到 v1。
- 一条连接同一时刻只处理一个活动任务。活动任务收到最终结果后可以继续复用连接；一个任务失败时服务端先发送 `error`，再关闭连接。

服务端 `/health` 的其余字段用于判断运行状态和版本来源：

```json
{"status":"ok","protocol_version":2,"role":"server","encodings":["f32le","s16le","flac","ogg_opus"],"model":"paraformer","git_sha":"abc1234","llama_build":null,"worker_alive":true,"aligner":"native","active_tasks":0,"queued_segments":0}
```

`git_sha` 是服务进程启动时取得的版本标识；更新工作树不会改变已运行进程报告的值。`worker_alive` 表示识别子进程已就绪且存活，`aligner` 表示当前时间对齐器状态；`active_tasks` 与 `queued_segments` 是当前负载计数。`llama_build` 仅在相关 GGUF 模型或已加载对齐器时提供，其他情况为 `null`。proxy 的 `/health` 同样返回状态、协议版本、角色和 `git_sha`；`encodings` 是健康 v2 后端编码的并集，`backends` 逐项报告后端 URL、健康状态、协议版本、模型、编码和版本标识。服务端与 proxy 都会在没有可服务的健康 worker/backend 时返回 HTTP 503。

## 上行音频帧

每条上行消息都是 JSON 文本帧。必填字段如下：

| 字段 | 类型 | 说明 |
|---|---|---|
| `task_id` | string | 任务标识；同一任务所有帧保持一致 |
| `source` | `file` 或 `mic` | 文件或麦克风音频 |
| `data` | string | 每帧音频字节的 Base64 编码 |
| `is_final` | boolean | 末帧为 `true`；末帧可以携带音频数据 |
| `time_start` | number | 音频起始 Unix 时间戳，秒 |

可选字段：`seg_duration`（默认 15 秒，最小 5 秒）、`seg_overlap`（默认 2 秒，必须非负且小于 `seg_duration / 2`）、`language`（默认 `auto`）、`context`（默认空字符串）和 `model`。`model` 有值时必须与当前服务端模型相同。一个任务的分段参数与编码不能在帧间改变。对有单段长度限制的引擎，服务端还会把切点搜索延长量和 overlap 计入最长段长；Qwen3 GGUF 与 MLX 的上限为 80 秒，超限时返回 `bad_request`。

### v1 与 v2 上行

服务端以 `encoding` 是否出现区分上行版本：

- **v1**：不带 `encoding` 和 `samples_total`，音频按 16 kHz、单声道、little-endian float32 PCM (`f32le`) 解释。v1 客户端可继续连接支持 v1 的服务端，也可连接本服务端。
- **v2**：带 `encoding`；末帧必须带非负整数 `samples_total`。`samples_total` 是整段解码后 16 kHz 单声道 PCM 的样本数，服务端允许最多 16,000 个样本（1 秒）的解码差异。编码在一个任务内固定。

v2 示例末帧：

```json
{"task_id":"bcb785be-9f09-46e4-ad05-f64482ae8dd7","source":"file","encoding":"s16le","data":"AAABAAIA","is_final":true,"time_start":1780000000.0,"samples_total":3}
```

`data` 中示例字节仅用于说明字段格式，不构成有效语音样本。对于多帧任务，末帧可包含最后一段数据；若没有剩余数据，`data` 可以为空字符串。

## 音频编码

| `encoding` | 帧内容 | 服务端要求 |
|---|---|---|
| `f32le` | 16 kHz 单声道 float32 little-endian PCM；每帧字节数为 4 的倍数 | 原始 PCM |
| `s16le` | 16 kHz 单声道 int16 little-endian PCM；每帧字节数为 2 的倍数 | 原始 PCM，服务端转为 float32 |
| `flac` | 单条 FLAC 音频流，可任意分帧 | 服务端 PATH 中需有 `ffmpeg` |
| `ogg_opus` | 单条 Ogg/Opus 音频流，可任意分帧 | 服务端 PATH 中需有 `ffmpeg` |

单帧 Base64 解码后的数据上限为 64 MiB；任务解码后时长默认最多 14,400 秒，可由服务端 `CW_MAX_TASK_SECONDS` 调整。v2 客户端应分块发送：原始 PCM 每帧最多 60 秒，压缩流每帧不超过 256 KiB。发送的 `data` 必须是指定编码的裸音频字节，不能把 WAV 文件头放进 PCM 帧。

服务端资源上限和超时默认值如下；服务端操作说明与变量定义见[部署文档](../../deploy/README.md)和 `config_server.py`：

| 项目 | 默认上限 | 满载或超时时的处理 |
|---|---:|---|
| 单帧 Base64 解码后音频 | 64 MiB | 返回 `bad_request` |
| 单任务解码后时长 | `CW_MAX_TASK_SECONDS` = 14,400 秒 | 返回 `audio_too_long` |
| 每任务已提交未完成片段 | `CW_MAX_INFLIGHT_SEGMENTS` = 4 | 停止读取该连接，形成 TCP 背压 |
| 服务端全局活动任务 | `CW_MAX_TASKS` = 8 | 新任务返回 `overloaded` |
| Worker 每轮领取片段 | `CW_DRAIN_BATCH` = 16 | 后续片段留在队列中等待 |
| 每连接结果队列 | 256 条 | 队列满时尽力发送 `slow_consumer` 错误帧并关闭；错误帧也无法入队时直接关闭连接 |
| proxy 每任务上行队列 | 8 帧 | 暂停读取客户端，向上传递背压 |
| 上传空闲 | `CW_UPLOAD_IDLE_SECONDS` = 300 秒 | 返回 `decode_stalled`，服务端回收到该连接的接收协程与 ffmpeg 子进程 |
| 单段推理看门狗 | `CW_SEGMENT_TIMEOUT` = 600 秒 | 返回 `inference_timeout`；只终结该任务并关闭其连接，不影响其他任务 |

proxy 每 30 秒探测后端健康状态；探测请求超时为 5 秒。压缩编码还要求服务端 PATH 有 `ffmpeg`，否则 `/health.encodings` 不含 `flac` 和 `ogg_opus`，收到相应请求会返回 `unsupported_encoding`。

## 下行结果与错误

成功消息为 JSON 对象，具有 `type: "result"`。`is_final: false` 表示中间进度，`is_final: true` 表示该任务的最终结果。

| 字段 | 说明 |
|---|---|
| `task_id` | 对应的任务标识 |
| `text` | 识别文本 |
| `text_accu` | 按时间信息合并的文本 |
| `tokens` | 服务端输出的 token 列表 |
| `timestamps` | 与服务端 token 输出关联的时间，单位秒 |
| `duration` | 已处理音频时长，单位秒 |
| `time_start`、`time_submit`、`time_complete` | 音频起始、片段提交、任务完成的 Unix 时间戳 |

对文件任务的 `is_final: true` 结果，`tokens` 与 `timestamps` 是字幕权威数据，必须满足：

```python
assert len(message["tokens"]) == len(message["timestamps"])
assert "".join(message["tokens"]) == message["text_accu"]
```

下游应直接按相同下标配对这两个数组；空识别是合法结果，此时三个值都可以为空：
`tokens == []`、`timestamps == []`、`text_accu == ""`。正文中的空格和标点也属于拼接计数，
不能从 `text` 重新推导数组。例如，下面的最终消息中逗号和空格都占一个 token：

```json
{
  "is_final": true,
  "text": "普通回显稿",
  "text_accu": "你好，世界",
  "tokens": ["你好", "，", " ", "世界"],
  "timestamps": [0.20, 0.20, 0.20, 0.55]
}
```

`text` 是独立的普通回显稿，可能与 `text_accu` 不同，不能用它替换或校验
`text_accu` 的字符索引。不同模型可以输出不同粒度的 token；模型原生时间戳和外挂对齐器
都遵守上述数组契约，但不承诺固定的字/词粒度。每个 timestamp 是对应 token 的起点，
不是中心点或终点；协议不提供 token 结束时间，也不保证词尾时间。格式化产生的标点、
空格、ITN 或热词改写会继承相邻（替换时为被替换片段起点）的时间，因此时间戳可以重复。

最终文件结果统一收尾：少于 1600 samples 的片段不执行识别，但已有 session 的短尾或
空 EOF 仍会走最终格式化、同步和上述检查；此前没有结果的合法全空任务仍可成功。非 final
消息保持中间结果语义，不能拿来替代最终契约。麦克风在没有真实 token 时保留均分字符
回退：时间从 0 起按字符均分，起点不代表中心或终点；有真实 token 时不使用该回退。

### 4.2 error

任务失败消息的格式为：

```json
{"type":"error","task_id":"…","code":"inference_failed","message":"识别失败","retryable":true}
```

收到 `error` 即代表失败；客户端不能把随后连接关闭当作成功。`retryable` 是服务端给出的恢复建议，协议客户端不应无条件自动重试。

| code | 含义 |
|---|---|
| bad_request | JSON、必填字段或参数不合法 |
| unsupported_encoding | 服务端不支持该编码 |
| decode_failed | 音频字节、样本数或解码器处理失败 |
| decode_stalled | 上行停滞：任务在无在途片段的情况下超过 `CW_UPLOAD_IDLE_SECONDS` 没有任何进展（包括解码阶段停止推进），或连接建立后未在上限内开始上传 |
| task_conflict | 同一连接已有另一个活动任务 |
| audio_too_long | 音频超过服务端任务时长上限 |
| inference_failed | 识别或时间对齐失败 |
| inference_timeout | 单段识别超时 |
| overloaded | 服务端活动任务达到上限 |
| slow_consumer | 客户端读取结果过慢 |
| no_backend | proxy 没有支持该请求的健康后端 |
| internal | 其他服务端内部错误 |

服务端尽力将任务错误帧排入发送队列，并在冲刷队列后关闭对应连接；队列已满、错误帧无法入队时可能直接关闭。客户端收到 `error` 必须报告失败；连接在最终结果前关闭且没有收到错误帧时也必须报告失败（SDK 返回 `connection_lost`），不能把关闭当作成功。

客户端必须忽略自己不认识的 `type`（含服务端未来新增的消息类型），只按已知类型处理；未知 `type` 不是错误帧，也不改变任务的成功判定。

### 4.3 上行停滞看门狗（WS）

每个非终态 WS 任务在任意时刻**恰好有一个**看门狗负责，两者在片段边界处交接，不存在无人负责的时间窗：

| 任务状态 | 负责的看门狗 | 判定依据 | 到点动作 |
|---|---|---|---|
| 有已提交未确认的片段（`pending_segments` 非空） | 段推理看门狗 | 最老片段的提交时间超过 `CW_SEGMENT_TIMEOUT` | `inference_timeout`，只终结该任务并关闭其连接 |
| 无在途片段 | 上行停滞看门狗 | 最近一次进展距今超过 `CW_UPLOAD_IDLE_SECONDS` | `decode_stalled`，回收到该连接的接收协程与解码子进程后关闭连接 |

「进展」定义为服务端实际发生的四个事件，缺一不可：① 读到一帧上行数据；② 解码器吐出一块 PCM；③ 提交一个识别片段；④ 确认一个片段结果。任一事件发生即刷新最近进展时刻，**任何状态都不推迟判定**：服务端因每任务在途片段上限（`CW_MAX_INFLIGHT_SEGMENTS`）而暂停读取时，该任务必然已有在途片段，此时由段推理看门狗负责，不会被上传停滞误杀。

停滞点写在 `decode_stalled` 的 `message` 里，包含两个阶段：最后进展发生的阶段（`上传` / `解码` / `片段提交` / `结果回传`）与任务当前所处的阶段（`上传` / `解码`，压缩任务的解码器启动后恒为 `解码`）。客户端可据此区分「客户端没发数据」与「服务端解码卡住」：两者若发生在同一个任务的不同阶段，message 里的两个阶段会分别指向上传侧与解码侧。

接收中断的语义：

- 客户端中途断开连接 → 任务置 `FAILED`，服务端立即回收到该连接的接收协程与解码子进程。
- 协议不提供续传：断线后同一音频必须作为新任务重发。
- 服务端因在途片段上限或出站队列满而停止读取属于**正常背压**，不是失败；客户端应并发发送音频与接收结果，而不是先发完整段再开始读取。

## 兼容性与流控

| 客户端请求 | v1 服务端 | 本服务端 / v2 proxy |
|---|---|---|
| v1 上行（省略 `encoding`） | v1 行为 | 兼容处理 |
| v2 上行（带 `encoding`） | 不支持；客户端应先检查 `/health` | 按编码和 `samples_total` 校验 |

proxy 对带 `encoding` 的 v2 任务只选择协议版本不低于 2 且支持该编码的健康后端；找不到时返回 `no_backend`。不带 `encoding` 的 v1 请求保留旧路由行为。

服务端会在读取或推理背压时减慢上行读取，并限制任务数、待处理片段和每连接的结果队列。服务端可通过 `CW_UPLOAD_IDLE_SECONDS` 配置上传停滞上限，默认 300 秒，判定规则见 [4.3 上行停滞看门狗](#43-上行停滞看门狗ws)。客户端应并发发送音频并接收结果，避免先发完整段再开始读取。

## Python SDK

SDK 默认编码为 `flac`，因此服务端也必须在 PATH 中安装 `ffmpeg` 且健康检查需列出 `flac`。首次部署可选 `s16le` 避免服务端压缩解码依赖；SDK 客户端本机始终只需要 `ffmpeg`。SDK 每个任务前检查 `/health`，并发上传和接收。SDK 本地转码对 ffmpeg 显式传 `-map 0:a:0`，多音轨文件只转录第一条音轨（视频轨与字幕轨不进入解码图）；文件无音轨时 ffmpeg 非零退出并抛出 `AsrError('decode_failed')`。默认时限分两段计时：本地准备阶段（`/health` 检查、转码、样本计数）受入口的 120 秒上限约束；本地阶段结束后，转录预算 `音频时长 × 4 + 120 秒` 从那一刻重新起算，转码耗时不再计入该预算，其中音频时长由 SDK 解码自己发出的字节流得出。显式传入 `deadline_total` 时不自动放宽，它是整个 `transcribe_file` 调用的墙钟上限（含本地准备阶段），从进入函数起算。自动预算是 watchdog（挂死检测），不是识别时限 SLA：它只在服务端不再推进时把调用救回来，正常识别远快于它；确需更长预算请显式传 `deadline_total`。超时消息按路径如实点明被超过的预算（默认路径是自动预算，显式传参才是 `deadline_total`），并写明卡在「本地准备」还是「远端转录」阶段。`idle_timeout` 默认 300 秒，语义是**距上一次真实进展**的上限，从连接建立起就生效并覆盖上传阶段：真实进展只包括上传阶段成功发出的一帧，以及收到一条解析后与本次 `task_id` 匹配的已知消息（`result` / `error`）。因此服务端停止读取但仍在回中间结果的正常背压不会被误杀，而协议未定义的 `type` 与其它 `task_id` 的消息会被忽略且不刷新该计时，停滞会在 idle 上暴露而不是被拖到绝对墙钟预算才失败。停滞消息只陈述 SDK 掌握的事实（阶段、已发送/总帧数、中间结果条数、距最近进展秒数），不推断网络或服务端责任。越过截止时间或连续无进展时会抛出 `AsrError`。它不自动重试。完整安装与调用示例见 [SDK 文档](../../sdk/README.md)。

## HTTP 文件任务

HTTP 文件任务是与 WebSocket 并列的独立入口，只有在同时显式提供 `CW_HTTP_PORT` 和稳定绝对路径 `CW_HTTP_DATA_DIR` 时才启用；两者必须成对出现，HTTP 端口不得与 WebSocket 端口相同，监听地址沿用 `CW_ADDR`。端口非法、数据目录不可用、数据目录被另一个 server 实例独占等情况一律启动失败并非零退出，不自动选端口、不退回关闭状态。运行时依赖 `aiohttp==3.14.3`（Python ≥ 3.10），仅在显式启用时按需导入。启用后服务端会同时装配文件推理 runner，把 commit 受理的原文件用固定参数 ffmpeg 解码为 16 kHz 单声道 PCM，再复用与 WebSocket 相同的分段与识别链；因此启用 HTTP 还要求服务端 `PATH` 中有 `ffmpeg`，缺失同样启动失败。

### 鉴权

每个请求都必须携带 `Authorization: Bearer <token>`，缺失返回 401 `unauthorized`。令牌由客户端自行生成（SDK 用 `secrets.token_hex(32)`），服务端只保存其 SHA-256 指纹并用常量时间比较，日志与数据库都不出现明文。同一令牌必须用于该上传/任务的全部请求（建上传、PATCH、commit、查状态、取结果）；令牌只存在于客户端，服务端无法找回，丢失令牌即无法继续上传或取回结果。上传与任务编号仅用于查找、不赋权：未知资源与错误令牌一律 404 `not_found`，不区分泄露。

### 提交参数 options

`POST /v1/uploads` 的小 JSON 中 `options` 可整体省略；受理时按下列字段归一化并冻结，此后不可修改。出现未知字段或类型不符返回 400 `invalid_options`：

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `model` | string 或 null | null | 有值时必须与服务端当前模型一致；不符的任务在开始执行时以 `bad_request` 失败 |
| `language` | string 或 null | null | 识别语言；执行时缺省按 `auto` |
| `context` | string 或 null | null | 热词上下文；执行时缺省按空字符串 |
| `seg_duration` | number | 15.0 | 名义分段时长，必须 ≥ 5 |
| `seg_overlap` | number | 2.0 | 分段重叠，必须 ≥ 0 且 < `seg_duration / 2` |

三个字符串字段必须可被 UTF-8 表示；两个数字字段必须是有限非负数，不接受布尔值。`seg_duration`/`seg_overlap` 在受理前按与 WebSocket 共用的同一条规则校验，含引擎单段上限预算（切点搜索延长量与 overlap 计入最长段长，Qwen3 系引擎上限 80 秒），违规同为 400 `invalid_options`。

| 方法/route | 成功 | 失败 |
|---|---|---|
| `POST /v1/uploads` | 小 JSON（≤16 KiB）：`size_bytes>0`、`sha256`（64 hex）、`options`；`Idempotency-Key` + Bearer。首次 201；相同 key+token+同身份参数返回 200 同一 `upload_id` | 400 参数、409 同 key 不同内容、411 未声明长度、413 体积、415 编码/媒体类型、429 会话数、507 容量 |
| `GET /v1/uploads/{id}` | 200：`upload_id`/`state`/`size_bytes`/`sha256`/`confirmed_offset`/`expires_at`（UTC ISO）/`job_id?` | 404 未知或错 token、410 过期、503 存储不可读 |
| `PATCH /v1/uploads/{id}` | 原字节、确定 `Content-Length`、`Upload-Offset`；仅在字节 fsync 与 offset 事务成功后 204 + 新 `Upload-Offset` | 409 旧/超前 offset 或非 UPLOADING 并带可信 `confirmed_offset`、413 超块或超长、415 编码/媒体类型、507 磁盘余量不足 |
| `POST /v1/uploads/{id}/commit` | offset=size 且实际长度与 hash 相同后同一事务建立唯一 Job，首次 202；重复 200 同一 `job_id` | 411 未声明长度、409 未写完、410 过期、422 完整性错、429/507 准入满、503 `inference_unavailable`（见下） |
| `GET /v1/jobs/{id}` | 200：`job_id`/`state`（`QUEUED`/`RUNNING`/`DONE`/`FAILED`）/`error_code`/`result_available`/`source_available`/`time_start`/`time_submit`/`time_complete` | 404 未知/无权、503 查询不可用 |
| `GET /v1/jobs/{id}/result` | DONE 时 200 完整识别结果 | 409 `result_not_ready` / `job_failed` |

上传状态为 `UPLOADING`/`COMMITTED`（过期对外表现为 410），任务状态为 `QUEUED`→`RUNNING`→`DONE`/`FAILED`。错误体为 `{"code", "message", "request_id"}`，offset 冲突额外带 `confirmed_offset`，FAILED 任务的查询会额外带已持久化的 `error_code`。请求体不接受 Base64/JSON 包装或任何额外 `Content-Encoding`。

推理已随服务端装配：commit 即受理并调度识别，正常情况下不会出现 `inference_unavailable`。503 `inference_unavailable` 只发生在受理边界：commit 时识别协调者恰好不可用（服务端正在停机，或 ffmpeg 不再可用）则不受理该上传，upload 仍为 `UPLOADING`，可修复后重试；已受理但立即调度失败时，任务在同一时刻被置为 `FAILED`（`error_code=inference_unavailable`）并返回 503。同一已受理 upload 重复 commit 不重跑，始终幂等返回同一 `job_id`。

### 结果格式

`GET /v1/jobs/{id}/result` 仅在 `DONE` 时返回 200 JSON，字段如下：

| 字段 | 类型 | 说明 |
|---|---|---|
| `task_id` | string | 等于 `job_id` |
| `type` | string | 恒为 `"file"` |
| `socket_id` | string | 恒为空字符串（HTTP 任务没有 socket） |
| `owner_kind` | string | 恒为 `"http"` |
| `is_final` | boolean | 恒为 `true` |
| `text` | string | 普通回显稿，语义独立于 `text_accu` |
| `text_accu` | string | 按时间信息合并的文本；`"".join(tokens) == text_accu` |
| `tokens` | string[] | 与 `timestamps` 等长，按下标配对 |
| `timestamps` | number[] | 各 token 的起点时间，单位秒 |
| `duration` | number | 已处理音频时长，单位秒 |
| `time_start` / `time_submit` / `time_complete` | number | 受理、片段提交、任务完成的 Unix 时间戳 |

时间单位均为秒；时间轴按服务端解码后的 16 kHz 单声道 PCM 采样计（与 WebSocket 文件任务同一口径），不是源文件的容器时长。`tokens`/`timestamps`/`text_accu` 遵守「下行结果与错误」一节的同一份字幕契约。结果 JSON 整体上限 64 MiB，超限时任务以 `result_too_large` 失败。

### curl 流程示例

不依赖 SDK 的最小流程（`UPLOAD_ID`、`JOB_ID` 取自前一步响应；HTTP 端口由 `CW_HTTP_PORT` 单独配置，不是 WebSocket 端口）：

```sh
BASE=http://127.0.0.1:7017
TOKEN=$(openssl rand -hex 32)
KEY=$(openssl rand -hex 32)
SIZE=$(wc -c < meeting.m4a)
SHA=$(sha256sum meeting.m4a | awk '{print $1}')

# 1) 建上传：Idempotency-Key 由客户端生成并保存，响应丢失后凭同一个 key 幂等重试
curl -X POST "$BASE/v1/uploads" \
  -H "Authorization: Bearer $TOKEN" -H "Idempotency-Key: $KEY" \
  -H "Content-Type: application/json" \
  -d "{\"size_bytes\":$SIZE,\"sha256\":\"$SHA\",\"options\":{\"seg_duration\":15}}"
# 201 → {"upload_id":"…","state":"UPLOADING","confirmed_offset":0,"expires_at":"…"}

# 2) 按块 PATCH 原始字节：每块 ≤1 MiB，Upload-Offset 等于服务端已确认位置（从 0 起）
head -c 1048576 meeting.m4a | curl -X PATCH "$BASE/v1/uploads/$UPLOAD_ID" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/octet-stream" \
  -H "Upload-Offset: 0" --data-binary @-
# 204 → 响应头 Upload-Offset 返回新确认位置；循环直到确认位置等于 size_bytes

# 3) commit：核对完整性与长度后建立任务；无体请求也显式发送空体，避免 HTTP 411
curl -X POST "$BASE/v1/uploads/$UPLOAD_ID/commit" \
  -H "Authorization: Bearer $TOKEN" -d ''
# 202 → {"job_id":"…","state":"QUEUED",…}

# 4) 轮询任务状态，直到 DONE 或 FAILED
curl "$BASE/v1/jobs/$JOB_ID" -H "Authorization: Bearer $TOKEN"

# 5) 取结果：仅 DONE 时返回 200；FAILED 返回 409 job_failed 并带 error_code
curl "$BASE/v1/jobs/$JOB_ID/result" -H "Authorization: Bearer $TOKEN"
```

服务端持久化语义：单目录 OS 独占锁、SQLite（WAL + `synchronous=FULL` + `foreign_keys=ON` + `busy_timeout=0`）、提交顺序固定为「字节 → fsync → offset 记录 → ACK」，SQLite busy 不重试也不假装 ACK。重启只把旧 `QUEUED`/`RUNNING` 标为 `FAILED`（`server_restarted`），已确认前缀与已完成结果不动。资源起点（1 GiB/file、1 MiB/PATCH、64 KiB/read、16 KiB JSON、16 handler、2 同时 body、32 未完成上传、HTTP 持久化队列上限 http_job_budget(max_tasks)=max_tasks-WS_RESERVED_SLOTS（当前默认 6，仅限 SQLite 中 QUEUED+RUNNING，与 WS 实时准入的 CW_MAX_TASKS 内存执行槽位分开计算；运行中的 HTTP 任务仍占执行槽位）、64 MiB 结果、16 GiB source 声明预留、2 GiB DB/WAL 整体 guard、2 GiB 剩余磁盘余量、32 I/O mailbox）见 [`HttpStore`](../../core/server/http_store.py) 与设计文档。

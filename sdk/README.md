# CapsWriter ASR Python SDK

SDK 支持 Python 3.11 及以上版本。服务端推荐 Python 3.12。它将音频文件转为服务端可接收的格式，检查 `/health`，通过 WebSocket 上传并返回识别结果。

## 安装与系统依赖

SDK 依赖 `ffmpeg`，必须能从 `PATH` 找到，用于音频转码与压缩流的样本计数。请先按操作系统安装 FFmpeg，并确认 `ffmpeg -version` 能运行。SDK 不依赖 `ffprobe`：音频长度由 SDK 自己解码已发出的字节流得出，不读取源文件的容器元数据。

在仓库根目录安装本地 SDK：

```bash
python -m pip install ./sdk
```

也可以直接从 GitHub 安装：

```bash
python -m pip install "git+https://github.com/zj1123581321/CapsWriter-ASR-Server.git#subdirectory=sdk"
```

## 首次识别

先按[入门指南](../docs/guides/getting-started.md)启动服务，并确认服务端已下载所选模型。默认地址是 `ws://127.0.0.1:6016`。下面的代码转录本地音频文件：

```python
import asyncio
from capswriter_asr import AsrError, transcribe_file


async def main():
    try:
        result = await transcribe_file(
            "meeting.m4a", "ws://127.0.0.1:6016", encoding="s16le"
        )
    except AsrError as exc:
        print(f"识别失败 [{exc.code}]: {exc.message}")
        raise
    print(result.text)


asyncio.run(main())
```

上面的首次示例显式选用 `s16le`，服务端无需安装 FFmpeg 即可接收。SDK 默认编码是 `flac`；若使用默认值，服务端也必须在 `PATH` 中安装 FFmpeg，且 `/health` 的 `encodings` 必须包含 `flac`。无论客户端选择何种编码，SDK 都只需要客户端本机的 `ffmpeg`：压缩编码会先转码，再从已发出的压缩字节流解码累计出 `samples_total` 供服务端对账，不使用源文件的容器时长。服务端必须报告协议版本 2 和所选编码；SDK 不会降级到 v1，也不会自动重试。同步程序可调用 `transcribe_file_sync(path, url, ...)`。

转码时 SDK 对 ffmpeg 显式传 `-map 0:a:0`：**多音轨文件只转录第一条音轨**，视频轨、字幕轨和数据轨都不会被拉进 ffmpeg 的解码图。若文件没有任何音轨，ffmpeg 会非零退出，SDK 抛 `AsrError('decode_failed')`，不会静默产出空音频。

`transcribe_file` 和同步入口还接受 `encoding`（`flac`、`ogg_opus`、`f32le`、`s16le`）、`language`、`context`、`seg_duration`、`seg_overlap`、`deadline_total`、`idle_timeout`、`model` 与 `on_progress(result_dict)`。异步接口会并发上传和接收结果；失败时抛出 `AsrError`。识别结果的字段见[服务协议](../docs/reference/protocol.md)。

`deadline_total` 不传时是自动预算，分两段计时：本地准备阶段（`/health` 检查、转码、样本计数）受入口的 120 秒上限约束，转码耗时不算进转录预算；本地阶段结束后，远端转录的预算为 `音频时长 × 4 + 120 秒`，从那一刻起算。显式传入 `deadline_total` 则是整个调用的墙钟上限（含本地准备阶段），从进入函数起算，超时按同一条预算裁决。超时消息按路径如实点明被超过的预算（默认路径写「自动预算」，显式传参写 `deadline_total`）与它的秒数，并写明卡在「本地准备」还是「远端转录」阶段；本地准备阶段超时还没有音频时长，消息里不会出现音频秒数。

自动预算是 watchdog（挂死检测），不是识别时限 SLA。它只在服务端不再推进时把调用救回来，正常识别远快于它，因此不必（也不应）把它当成「超过即失败」的性能承诺。系数按实测留足余量：93 秒音频的一次真实识别约需 306 秒（~3.3× 实时因子），旧公式 `max(120 秒, 音频时长 + 60 秒)` 给到的 153 秒会在识别仍在跑时就误杀长音频（[#69](https://github.com/zlxlabs/CapsWriter-ASR-Server/issues/69)）。若你的音频确实需要远超 `时长 × 4 + 120` 的预算，请显式传 `deadline_total`，它不受自动预算公式约束。

`idle_timeout`（默认 300 秒）与 `deadline_total` 是两种不同的判据，不要混用：

- `idle_timeout` 是**距上一次真实进展**的上限，从连接建立起就生效，覆盖上传阶段。SDK 认的「真实进展」只有两种：上传阶段有一帧真的发送成功，或收到一条解析后与本次 `task_id` 匹配的已知消息（`result` / `error`，协议未定义的 `type` 和别的 `task_id` 的消息一律忽略，也不刷新这个计时）。因此服务端停止读取、但仍在回中间结果时（正常背压）不会被误杀；反过来，只发噪声消息也掩盖不了停滞。
- `deadline_total` / 自动预算是**绝对墙钟**，与进展无关：即使双方一直在正常推进，只要越过预算就照样终止。

停滞时抛出的 `AsrError(code="timeout")` 只陈述 SDK 自己掌握的事实——卡在「上传」还是「等待结果」阶段、已发送多少帧 / 共多少帧、收到多少条中间结果、距最近一次进展多少秒——不推断网络状况或服务端责任。

SDK 也提供命令行字幕导出，默认写入 SRT：

```bash
python -m capswriter_asr meeting.m4a --url ws://127.0.0.1:6016 --encoding s16le --out-dir subtitles --format srt,txt,json
```

## HTTP 文件任务（显式提交与恢复）

HTTP 文件入口直接连接固定的 ASR HTTP 地址，上传的是原文件二进制，不会在客户端
额外转码或把文件改成有损格式。它使用 HTTPX 0.28.1，并关闭环境代理、重定向和库级
重试；网络失败后不会自动重发，也不会回退到 WebSocket。服务端需显式启用 HTTP 文件
入口（`CW_HTTP_PORT` 与 `CW_HTTP_DATA_DIR` 成对配置）；HTTP 端口与 WebSocket 端口
相互独立，`--url` 必须写 HTTP 端口，不是 WS 端口。协议细节与不依赖 SDK 的 curl
接入流程见[服务协议的 HTTP 文件任务一节](../docs/reference/protocol.md#http-文件任务)。

HTTP 文件 SDK 的连接、读、写和连接池等待超时均为 30 秒；commit 响应读取另设 600 秒
（10 分钟）上限，以覆盖服务端对最大 1 GiB 文件进行完整校验的耗时。此值是 SDK 固定
策略，不是对外 timeout 参数；commit 的连接、写入和连接池等待仍为 30 秒。超时会抛出
`AsrError(code="timeout")`，SDK 不会自动重试。

提交前 SDK 会以用户私有权限独占创建恢复文件，写入领取凭据后才发起上传；路径已被占用时
返回 `recovery_exists`，不会上传或覆盖凭据。取得路径后，进度更新仍采用原子替换。该文件
是恢复上传、查询状态和领取结果的唯一凭据，应放在安全位置，不要提交到版本库、复制到
日志或发给他人。成功提交只表示文件已被服务端受理，不表示识别已经完成：

```bash
python -m capswriter_asr http submit meeting.m4a \
  --url http://127.0.0.1:7017 \
  --resume-file ~/.capswriter/meeting.resume.json

python -m capswriter_asr http resume meeting.m4a \
  --url http://127.0.0.1:7017 \
  --resume-file ~/.capswriter/meeting.resume.json

python -m capswriter_asr http status \
  --url http://127.0.0.1:7017 \
  --resume-file ~/.capswriter/meeting.resume.json

python -m capswriter_asr http result \
  --url http://127.0.0.1:7017 \
  --resume-file ~/.capswriter/meeting.resume.json \
  --out-dir subtitles --format srt,txt,json
```

`resume` 是用户在失败后明确执行的恢复动作：它会重新核对源文件大小和 SHA-256，
查询服务端确认的 offset，只上传未确认的原始字节，且不能替换原地址或提交参数。
`status` 只查一次，`result` 只领取 DONE 的完整结果，不会后台轮询。如果任何输出文件
与 `--resume-file` 指向同一文件，`result` 会报 `output-collides-recovery-file` 并退出，
不会写出任何结果；请换一个输出文件名或用 `--out-dir` 指定其他目录。服务端源音频按
协议保留终端任务后的 7 天，任务记录和结果不因源文件清理而删除。

## 直接使用 WebSocket

非 Python 客户端可直接按[协议 v2](../docs/reference/protocol.md)接入。仓库提供了一个只接受 16 kHz、单声道、PCM16 WAV 短音频的[最小 Python 示例](../examples/websocket_transcribe.py)，展示末帧样本数、并发收发与服务端错误处理。

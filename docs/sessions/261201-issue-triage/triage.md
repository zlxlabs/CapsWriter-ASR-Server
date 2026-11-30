# 261201 缺陷 issue 分诊与分批根治

- 仓库：zlxlabs/CapsWriter-ASR-Server（本地克隆），`risk-tier: internal`，手工部署（无 deploy.yml）：全绿即合并，生产部署先问用户。
- 开场简报：`批次简报 brief-CapsWriter-ASR-Server.md（本机，未入库）`
- 基线：`origin/master = f20b28937e4d1d4df0bf1563b7e8c9cb8d97048e`（12-01 用 `gh api repos/zlxlabs/CapsWriter-ASR-Server/commits/master` 读回）。**全部深审 issue（#113–#126）的基线就是这个 SHA**，且深审主脑已在该 SHA 干净检出上复跑 `rerun.sh` 通过；因此「在最新 main 上仍成立」由 SHA 相等直接成立，逐条 file:line 复核由只读卡 R1/R2/R3 补证。
- 开工现场：collab-status 无他会话在修本仓、无 open PR；`docs/sessions/` 下无旧 triage 目录（`261006-issue-root-fixes` 是 10 月单次修复会话，不含本批 issue）。

## 范围

open issue 15 个，全部纳入：

| issue | 标签 | 内容 | 处置 |
|---|---|---|---|
| #112 | 无 | CI upload-artifact 缺 retention-days | 缺陷（gate 寿命 lint 上线后变红），补纳入；PR #127 |
| #113 | 无 | overlap=0 仍按文字去重，重复短语丢一份 | 缺陷（静默丢字），补 `bug` 标签纳入 |
| #114 | bug | proxy 未校验后端 task_id；connect 挂起泄漏槽位 | 纳入 |
| #115–#126 | bug | 深审 12 片汇总单（缺陷 + 减法 + 测试缺口） | 纳入；按条目拆子 issue 派卡 |

深审汇总单的三类条目处置口径：
- **缺陷（D/F）**：全部纳入修复。
- **减法（S，死代码/废弃装配/伪测试）**：纳入（汇总单关单需全部条目落地，减法本身就是根治手段）。
- **测试缺口（Test Gap Map）**：与本批修复直接相关的随修复卡锁定；其余属改进类，不在缺陷范围，关单时在评论里列明「未处理的测试缺口转改进」。

## 只读调研卡

| 卡 | 问题 | 执行器 | 派发 |
|---|---|---|---|
| R1 | vendored llama.cpp 导出工具链（三份 export/）与旧副本的运行时可达性、可删清单 | minimax-pi（--class big） | dlg-20261130-172132-2a5827，报告 `派发报告目录 20261130-172145-big-minimax-pi-CapsWriter-Offline-with-AI` |
| R2 | 引擎失败→成功 final 的统一通道 | codex-pi-sol | dlg-20261130-172139-81f902 |
| R3 | proxy / HTTP 文件任务 / 合并 / SDK 缺陷根因与文件边界 | codex-pi-sol | dlg-20261130-172143-b2ac94 |

## 根因归并

证据：R2 报告 `派发报告目录 20261130-172151-big-codex-pi-sol-CapsWriter-Offline-with-AI`（dlg-20261130-172139-81f902）、R3 报告 `派发报告目录 20261130-172154-big-codex-pi-sol-CapsWriter-Offline-with-AI`（dlg-20261130-172143-b2ac94）、R1 报告（见下）。R2/R3 在 f20b2893 上逐条复跑，全部条目成立；#114 C2 收窄为「Router 自身无建连时限，靠 websockets 库默认 open_timeout=10s 兜底释放，注入永不完成的 connect 才会长占」。

### G1 vendored 上游导出工具链与旧副本

- **条目**：#115 全部（D1–D3、S1–S3）、#117 全部（F1–F5、S1）、#119 全部（D1–D4、S1–S4）、#124 全部（D1/D2、S1–S3）、#125 全部（D1/D2、S1/S2）、#126 全部（S1/S2）、#116 F3/F4、#118 F4、#120 D4（约 35 条，全部落在上游副本里）；旧副本与死装配：#116 S1/S2/S3、#118 D1–D4、#120 S1/S2/S3、#121 S2、#123 S4。
- **事实（R1）**：三份 `export/convert_hf_to_gguf.py` + `export/gguf/`（18 文件）逐字相同，git blob 与上游 llama.cpp tag b7740–b7760 逐字相同，零本仓改动；运行时 import 图实测不加载任何 `export/` 模块，运行时 `gguf` 是 pip 包；docs/deploy/tests/scripts/workflows 零引用。项目自有导出代码（`qwen3_asr_custom/`、`fun_asr_gguf/export/model_definition.py`）对转换器零依赖。三份 `inference/llama.py` 运行时不加载（实际用共享 `core/server/engines/llama/llama.py`，`tests/test_llama_binding.py:143–159` 锁身份）；两份 `asr_worker.py` 零引用。
- **根因**：上游工具被整套拷入三个引擎目录，本仓承担了不属于自己的约 7.3 万行维护面；拷入后无人清理（旧 llama.py、asr_worker 同理）。
- **根治**：按文件清单（不按目录）删除 3 份上游副本（57 文件），保留项目自有导出代码；文档写明「GGUF 转换用上游 llama.cpp tag b7750 的 `convert_hf_to_gguf.py`」；删 `scripts/_reachability.py:110` 对 export/ 的豁免。旧副本/死装配另卡删除。不逐行修上游 bug。pip gguf 0.19 仍有其中 3 个上游缺陷（metadata license、temp_file 分片、Arctic 映射），均在转换路径，不在运行时用到的 `constants`/`quants.dequantize`，对应条目按「本仓副本已移除」结案。
- **只修症状会漏**：逐条修上游副本 = 三份同步打补丁、下次升级上游全部丢失，且与上游分叉。

### G2 引擎已知失败被发布为成功 final

- **条目**：#116 F1（对齐超长均分时间 degraded 仍作正常 final）、#116 F2（FunASR 熔断耗尽诊断成正文）、#118 F1（FunASR 逐 token 原生非零只 break，前缀当正常）、#118 F2 = #120 D2（Qwen3 熔断耗尽，同一机制）、#120 D1（Qwen3 预填充/逐 token 非零被忽略）、#123 D1（CT-Transformer 标点运行时异常被吞）、#120 D3（Qwen 离线 transcribe 缺省 duration=0.0 读零帧）、#122 F5（MLX 验证脚本对超长拒绝的预期过期）。
- **根因**：`core/server/engines/base.py:29–36,65–73` 的 `decode_stream` 契约是「就地更新 `stream.result`、不要求返回值」，`BaseAlignEngine.align` 默认 `Any/None`、`BasePuncEngine.punctuate` 有默认实现。成功的唯一证据是「字段被写过」，失败只能靠适配器自觉检查 `is_aborted`/原生返回码/`degraded`——各适配器都没检查。`core/server/worker/pipeline.py:156–202` 的 final 只校验数组等长与 `join(tokens)==text_accu`，不是成功证明。
- **为何反复出现**：每新增一个引擎都要自己记得把内部失败信号翻译成异常；忘了就是静默成功。错误通道 `inference_failed`（`task_handler.py:187–210`）早已存在，缺的是 producer 侧「未显式成功就不能发布」。
- **根治**：引擎接口改为显式返回 `RecognitionResult`（或对齐结果 / 标点字符串）或抛异常，删掉侧写；pipeline 在合并前运行时校验返回类型，适配器把原生非零、熔断耗尽、对齐超预算一律上抛到既有 `inference_failed`。不新增错误码、不新增重试、去掉诊断字符串拼进正文。
- **只修症状会漏**：只在 final 前查空文本/诊断字符串/is_aborted，挡不住标点失败返回原文、Qwen 原生失败无痕迹、均分时间数组自洽这三类「形状完全正常的失败」；下一个新引擎还会再犯。
- #120 D3（离线 API 缺省语义）、#122 F5（脚本预期）不进 worker 通道，但改在同一批文件，随 G2 同卡收口。

### G3 HTTP 文件任务：输入完整性与运行闸门失序

- **条目**：#121 D2（P1，PCM16 WAV 结构截断仍 DONE/200）、#121 D5（解码失败在 fail_job 落库前已释放运行闸门）。
- **根因**：上传完整性（字节数+SHA）≠ 容器完整性，`http_file_runner.py:103–110,137–167` 只看 FFmpeg 退出码与 float32 对齐；闸门由内层 `_run_under_gate` 的 finally 释放（`:535–541`），失败落库在外层 `_run_job`（`:463–472`），两层各自宣称收尾。
- **根治**：`FileSourceDecoder` 在末段边界按 RIFF chunk 校验 data 声明与实际 EOF，失败走既有 `JobFailure('decode_failed')`；获闸后的失败先落库再释放闸门。同文件，一张卡。
- **只修症状会漏**：只看正文非空/粗略时长，合法静音与截断无法区分；只改 owner 清理挡不住 B 先启动。

### G4 proxy 会话所有权（#114 C1/C2、#123 D2）

- **根因**：`router.py` 的 `task_sessions` 同时表示「正在转发」与「是否首次见到」，建连中的占用不在表里；后端帧先转发后校验归属；正常 EOF 与异常分支收尾不对称（正常 EOF 不通知客户端，同 task_id 后续帧被当首帧重开后端）。
- **根治**：Router 三个边界各立约：转发/计量前校验 task_id 归属；connect 统一 deadline，失败沿原清理释放预占；未见匹配 final 就失去后端时向客户端交付 error，且该 task_id 后续帧不得重开。不另造状态机。
- **只修症状会漏**：只加 timeout 不防错发与重开；只释放槽位不等于客户端收到终态。

### G5 发布对象与聚合状态共用同一可变对象（#121 D1）

- **根因**：`task_handler.py:208` `queue_out.put(result)` 把会话累计 `Result` 的引用交给 multiprocessing feeder 线程异步序列化，pipeline 随后就地改写。
- **根治**：put 前建独立快照（含 tokens/timestamps 列表）。

### G6 合并/后处理把「合法零值或不相交区间」当成可去重

- **条目**：#113（overlap=0 仍按文字/20 字窗口去重）、#121 D4（SenseVoice 正重叠合并两边都丢跨中点 token）、#121 D3（ITN 成语保护绑到首次出现）、#118 F3（Paraformer `bpe_ts or ts` 把 0.0 当缺失）、#118 F5（CTC 贪心与雷达两套 blank ID）、#120 D5（schema 自动填充写到无人消费的字段）。
- **判断**：R3 证实 #113 与 #121 D4 不是同一根因（前者不该去重，后者该择一却删光），各自独立修；其余是各自局部的「身份/存在性用错判据」，共同不变式是「只能删除已证明重复的内容、存在性用 is None 判」，但没有可共享的修复层，按文件分卡。#118 F3 与 G2 同改 `paraformer_onnx/asr_engine.py`，并入 G2 卡。

### G7 SDK 恢复凭据无独占（#122 F1 P1、#122 F2）+ SDK 减法（#122 S1/S2）

- **根因**：CLI 和 SDK 都把唯一恢复凭据当普通可替换文件：导出不避让凭据路径（F1），首次创建用 exists+replace 而非独占创建（F2）。
- **根治**：输出写入前拒绝与恢复文件同址（含别名/同 inode）；首个远端请求前原子独占创建凭据文件。S1/S2 与 F2 同文件，同卡。

### G8 SDK 同步入口 deadline 不覆盖线程回收（#122 F3）

- 健康检查改为可取消的异步 I/O，不在默认执行器留阻塞线程。

### G9 验证脚本自实现、断言超出覆盖（#122 F4、#122 S3）

- 脚本先量化总毫秒再拆时分秒；`_verify_proxy_concurrent.py` 删除夸大的「隔离」声明（真隔离由 G4 回归锁）。

### G10 迁移后遗留死代码 / 废弃装配（非 vendored）

- #121 S1/S3/S4、#123 S1（merger/token_sync/worker/ws_recv 四处独立删除）；#123 S2/S3（proxy `cooldown_seconds`、`max_probe_interval` 配置→构造器两端删除，同步删专测该无行为字段的断言）。

## 双顾问意见与裁决

载荷 `本机临时目录 consult/payload.md（未入库）`（根因草案 + 分批草案）；Codex astra 输出 `本机临时目录 consult/astra.md（未入库）`，CC fable5 输出 `本机临时目录 consult/fable.md（未入库）`。

| # | 意见 | 来源 | 裁决 | 理由 |
|---|---|---|---|---|
| 1 | G2 不要重写引擎接口（显式返回值契约）；在适配器/内核拿到失败信号的那一行抛到既有 `inference_failed` | astra + fable | **采纳** | 两家独立指出：显式返回值挡不住「形状正常的伪成功」（诊断串满足 join==text_accu、均分时间长度合法），只多挡「忘写 stream.result」一种；而失败通道已存在。原 K3 的接口重构（K3c）取消。 |
| 2 | K3 拆小；K5（对齐/标点）不再依赖 K3 | astra + fable | **采纳** | 不改 base.py/pipeline.py 后，K3a（fun/qwen GGUF）与 K5（force_aligner + ct_transformer）文件不重叠，可并行。Paraformer 0.0 并入 K9、MLX 脚本并入 K11，各自保留独立验收。 |
| 3 | K8（#113 零重叠）提到第一波 | fable | **采纳** | 拆分后 K3a 不碰 pipeline.py，K8 无文件冲突；#113 是用户可见丢字，优先级高于纯删除的 K4。 |
| 4 | K4 保留在第一波 | astra | **驳回（改为补位第一张）** | 并行上限 4，P1×2 + 根因 K3a + 丢字 K8 优先；K4 无用户可见行为，第一个空槽即派。 |
| 5 | 熔断耗尽/对齐超预算改为抛异常后整任务失败，长文件一段失败全作废；K5 前先确认正常输入是否会触发对齐超预算 | fable | **采纳（行为后果接受，K5 加前置核查）** | 现状是把诊断串/伪时间当成功交付，属静默出错，失败是正确语义；不加分段级降级（新功能）。K5 卡要求执行器先核实 HTTP/WS 分段最大时长与对齐器 n_ctx 预算关系，若正常分段即可触发则停下报告。PR 正文写明行为后果。 |
| 6 | G1 按文件清单删，不按目录；文档钉上游具体 tag，不写 `gguf>=0.18` | fable | **采纳** | export/ 内混有自有代码；R1 已给逐文件清单与 tag b7740–b7760。 |
| 7 | K4 删除前用实际离线转换入口核对保留的自有导出代码依赖 | astra | **部分采纳** | R1 已证自有导出代码对转换器零依赖（AST+文本 0 命中）、仓内无转换入口；K4 卡要求对保留文件做 import 冒烟（不需 torch 的部分），不做真实 HF→GGUF 端到端（本机无 torch）。 |
| 8 | pip gguf 加上界 / 运行时版本单独判断 | astra + fable | **驳回** | 运行时只用 `GGML_QUANT_SIZES`/`GGMLQuantizationType`/`quants.dequantize`，0.16.3 起稳定；残留 3 个上游缺陷不在运行时路径。无第二消费者需要钉版本。 |
| 9 | K8 与 K9 共享一组「合并性质」断言 | fable | **驳回** | R3 证实 #113（不该去重）与 #121 D4（该择一却删光）不是同一根因，断言方向相反（两份 vs 一份），共享夹具无收益。 |
| 10 | G5 只改 `task_handler.py:208` 一处，不改 pipeline.py | fable | **采纳** | 写入 K7 修改边界。 |
| 11 | 测试文件与共享夹具也计入「文件不重叠」，逐卡指定归属 | fable + astra | **采纳** | 每张卡的 Scope-Globs 显式列测试文件；共享夹具（`tests/harness/fake_engine.py` 等）本批无卡改动。 |
| 12 | K10（SDK deadline）与 K1 同在 SDK，需核对文件 | fable | **采纳** | K1 改 `cli.py/outputs.py/http_client.py`，K10 只改 `client.py` 及其测试，无重叠，可并行。 |

两家无冲突意见；分歧只在 K4 是否进第一波（见 #4）。

## 分批计划

上限：本仓在途实现卡 ≤4（含续修）。实现卡一律 `--executor codex-pi-sol`；终审 `delegate --executor codex`；draft CI 一绿即审。所有卡 Base = `b6be448317761485887d4954b7bc03ae86980ff5`（#127 合并后 master）。

| 卡 | 子 issue | 覆盖条目 | 生产写集 | 依赖 | 验收判据（摘要） |
|---|---|---|---|---|---|
| K1 SDK 凭据 | #129 | #122 F1(P1)/F2/S1/S2 | `sdk/capswriter_asr/{cli,outputs,http_client,recovery_file}.py` | 无 | 导出撞凭据路径→非零退出、凭据字节不变；并发 submit 恰一成功 |
| K2 HTTP runner | #128 | #121 D2(P1)/D5 | `core/server/http_file_runner.py`(+`wav_integrity.py`) | 无 | 截断 WAV→FAILED[decode_failed]；失败落库先于放闸 |
| K3a GGUF 失败上抛 | #130 | #116 F2、#118 F1/F2、#120 D1/D2/D3 | `fun_asr_gguf/{asr_engine,inference/llm_decoder,inference/pipeline,inference/transcriber}.py`、`qwen_asr_gguf/{asr_engine,inference/asr}.py` | 无 | 父端只收 inference_failed、无成功 final；恢复路径仍成功 |
| K8 零重叠 | #113 | #113 | `core/server/worker/pipeline.py`、`core/server/merger/token_merger.py` | 无 | overlap=0 重复短语保留两份 |
| K4 删 vendored | #133 | G1 上游副本 35 条 | 删 3×(`export/convert_hf_to_gguf.py`+`export/gguf/**`)；`scripts/_reachability.py`；`docs/reference/models.md` | 无 | 运行时 import 冒烟；全测试绿；文档写上游 tag |
| K5 对齐/标点上抛 | #131 | #116 F1、#123 D1 | `force_aligner_gguf/{inference/aligner,align_engine}.py`、`ct_transformer/punc_engine.py` | 无（前置核查分段时长 vs n_ctx） | 超预算/标点异常→inference_failed |
| K6 proxy | #134 | #114 C1/C2、#123 D2/S2/S3 | `core/proxy/router.py`、`core/proxy/proxy_server.py`、`config_proxy.py` | 无 | 异任务帧不外发；connect 有 Router 级时限；无 final 的 EOF→客户端 error 且不重开 |
| K7 IPC 快照 | #135 | #121 D1 | `core/server/worker/task_handler.py` | 无 | 父端读到的每条消息是发布时快照 |
| K9 后处理局部 | #136 | #121 D3/D4、#118 F3/F5 | `sensevoice_onnx/inference/engine.py`、`core/tools/chinese_itn/replacer.py`、`fun_asr_gguf/inference/ctc_decoder.py`、`paraformer_onnx/asr_engine.py` | 无 | 各自正反对照 |
| K10 SDK deadline | #137 | #122 F3 | `sdk/capswriter_asr/client.py` | 无 | 同步入口在 deadline 内返回 |
| K11 脚本与死代码 | #138 | #122 F4/F5/S3、#121 S1/S3/S4、#123 S1 | `scripts/_verify_{file_transcribe,proxy_concurrent,mlx_asr}.py`、`core/server/merger/{utils,__init__}.py`、`core/tools/token_sync.py`、`core/server/worker/worker.py`、`core/server/connection/ws_recv.py` | 无 | SRT 进位正确；死代码删除后全测试绿 |
| K12 旧副本减法+schema | #139 | #116 S1/S2/S3、#118 D1–D4、#120 S1/S2/S3/D5、#121 S2、#123 S4 | `*/inference/llama.py`×3、`*/inference/asr_worker.py`×2、`qwen_asr_gguf/inference/schema.py`、`force_aligner_gguf/__init__.py`、`fun_asr_gguf/inference/hotword/{hot_rule,algo_calc}.py`、`fun_asr_gguf/export/model_definition.py`、`*/export/qwen3_asr_custom/modeling_qwen3_asr_onnx.py`×2、`sensevoice_onnx/export/model.py` | 无 | 自动填充 dml_pad_to 到真实消费者；删除后全测试绿 |

- 全部卡两两生产写集不重叠，均可并行，只受在途上限约束。
- 第一波：K1、K2、K3a、K8（12-01 派发）。补位顺序：K4 → K5 → K6 → K12 → K7 → K9 → K10 → K11。
- 汇总 issue 关闭：其全部条目所在卡都合并后，主脑带证据手工关闭；测试缺口（Test Gap Map）中未随修复锁定的，在关单评论列明转改进。

## 落地进度

| 卡 | 派发 | PR | head | draft CI | 终审 | 合并 |
|---|---|---|---|---|---|---|
| K1 | dlg-20261130-175608-bc5a75 | #140 | 50dfc469 | 绿 | APPROVE（dlg-20261130-184756-5b7a18），3 项非阻塞 P2 候选记 #153（改进） | 2ab367c2；预检 green；记分卡已记 |
| K2 | dlg-20261130-175609-88d60a | #141 | fce965df | 绿 | APPROVE | e8189a76；预检 green；记分卡已记 |
| K3a | dlg-20261130-175931-e49406 | #142 | ca311743 | 绿 | APPROVE（dlg-20261130-184156-994537） | 1832a002；预检 green；记分卡已记 |
| K8 | dlg-20261130-180115-3bb466 | #143 | 907785bb | 绿 | REQUEST_CHANGES → 续修 1 轮补测试，主脑红验通过 | 0bbb5af1；gate 主审误报经 false-positive 处置；记分卡已记 |
| K4 | dlg-20261130-181940-5f33fe | #144 | 3a9cadfa | 拆分后绿 | REQUEST_CHANGES（文档时序）→ 合并顺序解决 | ba993499；预检 green；记分卡已记 |
| K4b（拆分） | 主脑机械拆分 | #148 | 5b4da876 | 绿 | APPROVE | 1e15b6c7（无派发，不记分） |
| K5 | dlg-20261130-182334-9767fc | #147 | 254af92c | 绿 | APPROVE | 275ec86d；预检 green；记分卡已记 |
| K6 | dlg-20261130-182411-2aaea6 | #145 | ca235aa3 | 绿 | REQUEST_CHANGES → 续修 1 轮（改生产代码）→ codex 复审 APPROVE（71 项通过） | 05266303；ready gate 主审 3 轮意见：py3.10 `timeout_at`、构造参数删除两条 major 经 false-positive 处置，重复错误帧为 minor 不阻塞；预检 red_on_base 反向补丁失败，逐维 ack 后记分 |
| K12 | dlg-20261130-182524-5b2f0e | #146 | e0ff3bb3 | 绿 | REQUEST_CHANGES → 续修 1 轮补非 7 分段，主脑红验通过 | 2bbe42bc；预检 red_on_base 判红为显式值对照组，逐维 ack 后记分 |
| K10 | dlg-20261130-184430-b98458（kimi） | #149 | 1ecfc87e | 绿 | REQUEST_CHANGES → 续修 1 轮加 `follow_redirects`，主脑注入红验通过 | 7f4859b4；预检 red_on_base 反向补丁失败、verify_on_merged_main 无主干 workflow，逐维 ack 后记分 |
| K7 | dlg-20261130-184309-9d632a（kimi） | #151 | d572b301 | 绿 | REQUEST_CHANGES → 续修 1 轮只改测试，主脑三项注入（撤 tokens 拷贝 / 撤 timestamps 拷贝 / final 重复 put）均红 | 89cbaa72；预检 green；记分卡已记 |
| K9 | dlg-20261130-184348-9055b1（kimi） | #150 | 98b6c8a6 | 绿 | 两轮续修修自身测试污染 → codex 终审 REQUEST_CHANGES（3×P2）→ kimi 续修上限用满，记分 escalated | 升档新卡 K9b（dlg-20261130-215055-b68b62，codex-pi-sol）a73145ee：F1–F3 解决，主脑三项注入红验通过；第二次终审 F4（单字符重叠截断后缀时间倒序）→ 续修 1 轮 6bc1348e，主脑注入红验通过；第三次终审 F4 残留（两片时间矛盾时锚点交叉）由主脑裁定不阻塞，转 #155 | 92a6e0a8；#136/#118/#121 已附证据关闭 |
| K11 | dlg-20261130-184532-1f5d38（kimi） | #152 | 2ef095d3 | 绿 | REQUEST_CHANGES（3×P2）→ 续修 1 轮（kimi 5h 在途闸排队 3 次），主脑注入红验通过 | 263cd26e；预检 red_on_base 反向补丁失败，逐维 ack 后记分；#138 已附证据关闭 |
| 派发说明 | K7/K9/K10/K11 因 codex 池 30/30 被拦，按简报改 `--class big` 兜底派发（落 kimi） | | | | | |

**K5 前置核查**：默认分段最长 80 s 段占对齐器 1040 个音频向量，n_ctx 4096 下需约 12.7 字/秒才越界，正常语速不触发，按卡实施（证据见 #147 报告「前置核查」）。

**终审内容过滤**：K1 首轮终审（dlg-20261130-183108-1f91f9）在执行器自写凭据/路径别名对抗探针时被 OpenAI 网络安全内容过滤中断（`turn.failed: flagged for possible cybersecurity risk`），report 为空；终审卡模板加「只读 diff + 跑仓内既有/新增测试取证，不另写对抗性探针」后重派，仍用原生 codex。

**终审执行档降级说明**：`delegate --executor codex` 对 `Exec-Profile: readonly` 预检报 `readonly_profile_unsupported`，按简报改用原生 codex + default 执行档 + 卡面写明「禁止修改仓库任何文件、禁止 git/gh 写操作」；未降到 grok/glm。

## 打回明细

| 卡号 | PR | 第几轮 | 打回来源 | 问题类型 | 一句话原因 | 返修方式 |
|---|---|---|---|---|---|---|
| #112 主脑直改 | #127 | 1 | draft CI 红 | 机械：测试（计时抖动） | py3.12 `tests/test_decoder_abort.py::test_ws_compressed_audio_too_long_is_delivered_with_backpressure[flac]` 5s 终态超时，改动只动 ci.yml 产物保留期，与失败无关；主干 10 月以来 15 次全绿，首次出现 | `gh run rerun --failed`（run 46472545233 attempt 2） |
| K4 | #144 | 1 | draft CI 红（gate/quality） | 机械：PR 体积 | 三份 vendored 副本纯删除 40846 可审行 > 预检硬上限 32000（`convert_hf_to_gguf.py` 单文件 >5000 行已按 R3 排除） | 主脑机械拆分：#144 追加提交恢复 `qwen_asr_gguf/export` 19 个文件（3a9cadfa），新开 #148 单独删除（5b4da876），无新写代码 |
| K8 | #143 | 1 | codex 终审 REQUEST_CHANGES（dlg-20261130-183303-4532a4） | 测试缺口 | 正重叠（overlap>0）正文去重分支无仓内断言，误走直接追加时无测试变红；head 未复现回归，P1=0 | `delegate resume` 原执行器只补 `tests/test_pipeline_final_contract.py` 正重叠表征用例 |
| K9 | #150 | 1 | draft CI 红（py3.12 单测） | 测试环境依赖 | 新增 `test_funasr_ctc_blank.py`/`test_paraformer_tokens.py` 顶层导入 CI 未装的 `pypinyin`/`sherpa_onnx`，收集期失败（run 46489315388） | `delegate resume` 原执行器（kimi）在原生依赖边界注入桩，禁 skip |
| K9 | #150 | 2 | draft CI 红（py3.12 单测） | 测试间全局污染 | 第 1 轮返修把桩放在模块顶层改 `sys.modules`（含原有 `onnxruntime` 空桩），收集期即全局生效，`test_segmenter.py::test_vad_pipeline_smoke` 的 SileroVAD 拿到空桩失败（run 46499250776） | `delegate resume` 第 2 轮（kimi 上限）：桩移入 `monkeypatch.setitem` 作用域，同会话串跑验证 |
| K6 | #145 | 1 | codex 终审 REQUEST_CHANGES（dlg-20261130-184843-fe999c） | 实现缺口 + 测试缺口 | P2-1 后端发不可解析帧时只清理不交付终态，客户端永久等待；P2-2 卡面验收 1/2 缺真实 WebSocket 断言 | `delegate resume` 原执行器：复用失败终态出口 + 集成测试补三场景 |
| K12 | #146 | 1 | codex 终审 REQUEST_CHANGES | 测试缺口 | 自动填充用例 chunk_size 固定为 7，实现写死常量 7 时测试仍绿 | `delegate resume` 原执行器只改 `tests/test_qwen_asr_config.py` 补非 7 分段 |
| K4 | #144 | 2 | codex 终审 REQUEST_CHANGES | 文档时序 | #144 单独先合时 qwen 副本仍在，`docs/reference/models.md` 与 PR 正文提前宣称全部移除 | 不改代码：定合并顺序 #148→#144，主脑改 #144 正文为「两套 + 第三套见 #148」；不占续修名额 |
| K10 | #149 | 1 | codex 终审 REQUEST_CHANGES | 兼容性回归 | 健康检查改 httpx 后默认不跟随 301/302，反代重定向 `/health` 时可用 v2 服务被误判 `server_too_old` | `delegate resume` 原执行器（kimi）开启跟随重定向 + 补 302 环回用例（K8 返修完成腾位后派） |
| K8 | #143 | 2 | gate 主审 primary_findings（run 46505222595） | 误报 | `compatibility.simple-merge-signature`：称私有方法新增参数无默认值会崩旧调用方；`git grep` 证实 core 下唯一调用点 `pipeline.py:107` 已同步 | `gate-disposition` false-positive（run 46505790834）+ 重跑失败 job，attempt 2 通过 |
| K7 | #151 | 1 | codex 终审 REQUEST_CHANGES | 测试缺口 | 撤掉 tokens/timestamps 列表拷贝测试仍绿；只读两条结果未锁 final 唯一性 | `delegate resume` 原执行器（kimi）只改 `tests/test_owner_ipc.py` |
| K12 | #146 | 2 | gate 主审 primary_findings（run 46507522765） | 误报×2 | `frozen_config_assignment`：称 ASREngineConfig 冻结——实为普通 `@dataclass`；`hotword_start_state_initialization`：称删首行初始化漏检——被删段是重复块，同函数 428 行等价初始化仍在 | `gate-disposition` false-positive×2（run 46508100399 / 46508109039，签发成功；pointer 行号偏 1 未被拒）+ `ci-watch --rerun --failed` |
| K11 | #152 | 1 | codex 终审 REQUEST_CHANGES | 实现缺口 + 测试缺口 + 文档 | MLX 脚本 `except ValueError` 吞全部同类异常且测试未锁 80/100 秒输入与入口退出；测试夹具 teardown 还原成脚本改写后的全局值；代理脚本声称跨连接覆盖无据 | `delegate resume` 原执行器（kimi）：只认适配器上限拒绝 + 入口级断言 + 导入前快照还原 + 收缩注释 |
| K9 | #150 | 3 | codex 终审 REQUEST_CHANGES | 测试缺口 + 实现缺口 | F1 SenseVoice 测试收集期写空 onnxruntime 桩、先收集时 VAD 冒烟失败；F2 重叠两侧切词不同时左右切口不对齐，合并出重复字（`请确认认`）；F3 CTC 雷达实参改坏测试仍绿 | kimi 续修上限 2 轮已满 → 升档新卡 K9b 派 codex-pi-sol，推回同分支 |
| K6 | #145 | 2 | ready gate 主审（attempt 2） | 误报×1 + minor×1 | 称删 `cooldown_seconds`/`max_probe_interval` 会让旧调用方崩溃——两参数只存不读且卡面授权删，仓内调用点均未传；重复错误帧 minor 不阻塞 | false-positive 处置；minor 处置被拒（非阻塞项不需处置） |
| K9b | #150 | 1 | codex 第二次终审 REQUEST_CHANGES | 实现缺口 | F4：重叠只有 1 个字符且无共同边界时，右侧 token 截掉前缀后沿用原起点，时间数组倒序（`明天@3.12` 后接 `见@3.0`） | `delegate resume` 原执行器（codex-pi-sol）只改 SenseVoice 拼接时间 + 一组夹具 |
| K9b | #150 | 2 | codex 第三次终审 REQUEST_CHANGES | 边界残留 | 两片对同一字时间互相矛盾（左 `明天@3.24`、右 `天见@3.0`）时左右完整锚点交叉，夹逼区间为空，起点仍倒序 | 主脑裁定不再续修：codex 续修上限已满、三轮每轮更窄、仅时间矛盾输入触发、文本正确且下游无单调校验、修复前同类输入丢字；转 #155 跟踪后合并 |
| K9 | #150 | 2 | — | 工具使用 | 第 2 轮 `delegate resume` 用了根派发号，报 `resume_non_leaf` | 改用 leaf `dlg-20261130-194125-cb811c` 重派 |

## 待用户批准

（无）

## 流程摩擦记录

- **在途上限越闸（主脑调度失误）**：上限 4 张含续修。codex 池满后 K7/K9/K10/K11 改 `--class big` 兜底时只把新卡算进在途，后续 K8/K9/K6/K12 四次 `delegate resume` 未计入，峰值达 6 张（返修 K6/K8/K9/K12 + 执行中 K7/K11），由盯守会话纠偏。处置：已在跑的不撤，降到 4 张以内前不派新实现卡或新返修；此后每次派发或续修前先数在途（终审不计入）。
- **codex 池满（30/30）**：首批终审与实现卡被拦。终审用排队脚本（每 120 s 重试）等名额；实现卡 K7/K9/K10/K11 按简报降为 `--class big`，落到 kimi。kimi 随后也撞上 5 小时在途闸（`gated_5h_inflight`），K11 返修排队 3 次才派出。`delegate resume` 的 `--capacity-auto` 与 `--rework-origin` 互斥，只能自写有界重试（12 次 × 300 s）。
- **终审被 OpenAI 网络安全内容过滤中断**：K1 首轮终审执行器自写凭据/路径别名对抗探针，触发 `flagged for possible cybersecurity risk`，报告为空。终审卡模板加了「只读 diff + 跑仓内既有测试，禁写对抗性探针」后重派通过。
- **只读执行档不可用**：`delegate --executor codex` 对 `Exec-Profile: readonly` 预检报 `readonly_profile_unsupported`，改用 default 执行档，并在卡面写明禁止写操作。
- **ci-watch 在 draft 阶段报 gh_failure**：draft PR 的检查改用自写 `gh pr checks` 轮询脚本盯。
- **gate 体积预检**：#144（删 vendored 副本）超出 hard_lines 32000，拆出 #148 机械删除，按 #148→#144 顺序合并。
- **resume 必须接叶子派发**：K9 第 2 轮用根派发号续修，报 `resume_non_leaf`；工具提示里给出了正确的叶子派发号，按它重派即可。
- **gate 重跑方式**：误报处置签发后，`ci-watch --rerun --failed` 不会补跑被 skip 的上游作业（`gate / quality`、`gate / advisor`），失败会原样复现。改用不带 `--failed` 的整轮重跑。
- **gate 主审误报**：K8、K12、K6 共 5 条 major 误报，全部用 `gate-disposition` false-positive 加 `git grep` 反证处置。pointer 行号偏 1 也被接受。主审每轮会换新意见：K6 整轮重跑后又出 2 条新的，处置后第 3 次重跑才绿。minor 级意见不阻塞，提交处置反而会被拒（`gate_action must be block or must_respond`）。
- **CI 机器网络抖动**：#145 两张处置首跑都因 runner 访问 api.github.com 超时失败，用 ci-watch 重跑后恢复。
- **验收预检 red_on_base 判不出**：返修改动同一段代码，或首轮提交带尾随空白，预检反向打补丁失败，判据不可用。逐维 `--precheck-ack`，用主脑注入红验作证据（K6、K10、K11）。K12 的判红是显式值对照组本就在旧代码上通过，属预期。
- **记分卡 task_type 须与 auto 行一致**：与卡面「任务类型」不同时拒绝 amend，要另带 `--correct-field`。
- **偶发失败用例**：#132 文档 PR 的 CI 中 `test_decoder_abort` flac 背压用例 5 s 终态超时，重跑通过，主干同代码为绿；开 #154 跟踪，不靠重跑掩盖。
- **终审边界逐轮收窄**：K9 三轮 codex 终审每轮都挖出更窄的 SenseVoice 切口边界（双删 → 切词不同重复字 → 单字重叠时间倒序 → 两片时间矛盾锚点交叉），到第三轮由主脑按收益递减裁定，最后一处残留转 #155。
- **执行器测试污染**：K9 两轮 kimi 续修都在修自己引入的模块级 `sys.modules` 桩污染，用满续修上限后，终审又发现 3 条 P2，只好升档改派 codex-pi-sol（K9b）。教训：卡面「禁止模块顶层改 `sys.modules`」应从首轮就写进锁定决策，不该等 CI 红了再补。

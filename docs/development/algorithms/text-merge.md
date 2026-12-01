# 当前文本拼接算法

服务端根据是否有可用的 token 时间戳选择合并路径；有时间戳时，以音频分片的已知重叠区间为准，而不是独立对两段文本做相似度裁切。旧版客户端算法另见[历史文档](../../archive/legacy-client/text_merge_algorithm.md)。

## 有时间戳：先配对，再去重

`TaskPipeline.process` 调用 `merge_tokens_by_sequence_matcher`（保留旧函数名），将本段起点换算成全局时间。共享的 `merge_overlapping_tokens` 也用于 SenseVoice 引擎的内部分片合并。

1. 只有两侧起点都在半开重叠窗 `[start, end)` 内、整 token 内容相同、起点相差不超过 250 毫秒，才考虑配对。优先配对起点最接近的候选，每个 token 最多配对一次。
2. 交接点选在靠近重叠窗中点的共同 token 边界；不可用时取中点。每对至多删除一个副本：优先保留跨越交接点或重叠窗末端的副本，其余按 token 中心所在的侧选择；两侧偏好相同时保留前片副本。
3. 未配对的整 token 和窗外 token 都保留，不切词，不改时间戳。不同分词边界或识别内容可能让结果出现重复，不能据此丢掉一侧的独有正文。

字幕正文 `Result.text_accu` 由保留的 token 拼接。若引擎本段正文及已有回显都能与对应 token 对应，`Result.text` 也使用保留的 token；对应不全时不裁回显，主输出可能保留重复。SenseVoice 从保留的识别项生成正文，拆分空格时沿用原时间。

## 无时间戳：只裁可确认的后段前缀

`TaskPipeline._process_simple_merge` 在纯文本路径调用 `merge_by_text`。零重叠直接追加。有重叠时，以每秒 5 个字符计算比较预算（向下取整），只比较前段后缀和后段前缀的完全相同字符，最短匹配 3 字。前段允许跳过最多两个末尾标点，标点也计入预算但不会删除。

命中时只移除后段匹配的前缀，不删除前段任何字符。没有符合预算的端点匹配时，保留两段原文并记录 `overlap-merge-unanchored` 调试日志。

## 代码位置

- 共享 token 合并：`core/server/merger/overlap_merge.py`。
- 服务端 token 和纯文本入口：`core/server/merger/token_merger.py`、`core/server/merger/text_merger.py`。
- 调用和生成正文：`core/server/worker/pipeline.py`；SenseVoice 分片：`core/server/engines/sensevoice_onnx/inference/engine.py`。

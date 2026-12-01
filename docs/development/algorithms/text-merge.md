# 当前文本拼接算法

服务端根据是否有可用的 token 时间戳选择合并路径；有时间戳时，以音频分片的已知重叠区间为准，而不是独立对两段文本做相似度裁切。旧版客户端算法另见[历史文档](../../archive/legacy-client/text_merge_algorithm.md)。

## 有时间戳：按完整 token 块对齐

`TaskPipeline.process` 调用 `merge_tokens_by_sequence_matcher`（保留旧函数名），将本段起点换算成全局时间。共享的 `merge_overlapping_tokens` 也用于 SenseVoice 引擎的内部分片合并。

1. 比较时只去掉空白字符；输出仍用原始 token 和时间。候选从两侧非空 token 的起点逐字比较，在两侧首次同时到达 token 边界时成块；不同字符、纯空白 token 或窗外 token 中断比较。块内所有 token 起点须在半开重叠窗 `[start, end)` 内，且两侧块首实测起点相差不超过 250 毫秒。不推算 token 内的字符时间。
2. 用动态规划寻找最大字符覆盖的对齐：允许跳过 token，选中的块在两侧均保持顺序且不能重叠。只有两侧位置都出现在每个最优对齐中的同一个块才去重；例如一个「哈」等价匹配两个「哈」时，两侧都留。
3. 交接点取靠近窗中点的估计共同间隙（等距时取较晚者），没有共同间隙则取中点。交接点只用于在一个已确认的块内选择保留哪侧：用首尾实测起点的中心判断，两份中心都在交接点或之后时留后片，否则留前片。下一 token 的起点不代表本 token 的结束，不作为删除依据。
4. 公共块整块只保留一侧。块间归并两侧未匹配 token，全保留且不改变各片内部顺序；窗外和纯空白 token 也原样保留。存在时间漂移时不按起点全局重排，以免把未匹配内容移过公共块。

字幕正文 `Result.text_accu` 由保留的 token 拼接。若引擎本段正文及已有回显都能与对应 token 对应，`Result.text` 也使用保留的 token；对应不全时不裁回显，主输出可能保留重复。SenseVoice 从保留的识别项生成正文，拆分空格时沿用原时间。

## 无时间戳：只裁可确认的后段前缀

`TaskPipeline._process_simple_merge` 在纯文本路径调用 `merge_by_text`。零重叠直接追加。有重叠时，以每秒 5 个字符计算比较预算（向下取整），只比较前段后缀和后段前缀的完全相同字符，最短匹配 3 字。前段允许跳过最多两个末尾标点，标点也计入预算但不会删除。

命中时只移除后段匹配的前缀，不删除前段任何字符。没有符合预算的端点匹配时，保留两段原文并记录 `overlap-merge-unanchored` 调试日志。

## 代码位置

- 共享 token 合并：`core/server/merger/overlap_merge.py`。
- 服务端 token 和纯文本入口：`core/server/merger/token_merger.py`、`core/server/merger/text_merger.py`。
- 调用和生成正文：`core/server/worker/pipeline.py`；SenseVoice 分片：`core/server/engines/sensevoice_onnx/inference/engine.py`。

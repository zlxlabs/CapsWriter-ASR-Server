from .schema import RecognitionStream
from .text_merge import merge_transcription_results


class AudioTranscriber:
    """音频转录器：负责长短音频 PCM 的分段、流式处理以及结果合并"""
    def __init__(self, pipeline, sample_rate: int = 16000):
        self.pipeline = pipeline
        self.sample_rate = sample_rate

    def _process_audio(self, audio, result, language, context, verbose, segment_size, overlap, reporter, base_offset,
                       temperature=0.8, top_p=1.0, top_k=50):
        audio_duration = len(audio) / self.sample_rate
        
        segments_info = list(self._generate_segments(audio_duration, segment_size, overlap))
        is_multi = len(segments_info) > 1

        if is_multi:
            reporter.print(f"    检测到长音频，开启分段识别模式...", force=True)
            reporter.skip_technical = True

        segment_results = []

        for idx, (s_s, e_s) in enumerate(segments_info):
            if is_multi:
                reporter.set_segment(idx + 1, len(segments_info))
                reporter.print(f"\n--- 处理分段 [{s_s:.1f}s - {e_s:.1f}s] ---", force=True)
            
            chunk = audio[int(s_s * self.sample_rate):int(e_s * self.sample_rate)]
            stream = RecognitionStream()
            stream.accept_waveform(self.sample_rate, chunk)
            
            # 单段保持用户传入的 verbose 设定，多段统一在分段内部进行 detailed logging
            d_res = self.pipeline.decode_stream(stream, language, context, verbose if not is_multi else True, reporter,
                                               temperature=temperature, top_p=top_p, top_k=top_k)
            
            segment_results.append({
                'text': d_res.text,
                'segments': d_res.aligned,
                'duration': e_s - s_s,
                'hotwords': d_res.hotwords,
                'ctc_text': "".join([r.text for r in d_res.ctc_results]) if d_res.ctc_results else ""
            })
            
            # Accumulate timings
            result.timings += d_res.timings

        # 结果收尾与合并
        if len(segments_info) > 1:
            reporter.set_segment(0, 0)
            reporter.skip_technical = False
        
        # 统一的单分段与多分段合并逻辑
        offsets = [s[0] + base_offset for s in segments_info]
        full_text, full_segs = merge_transcription_results(segment_results, offsets, overlap)
        result.text = full_text
        result.segments = full_segs
        
        all_h = set()
        all_ctc = []
        for r in segment_results:
            all_h.update(r['hotwords'])
            if r['ctc_text']: all_ctc.append(r['ctc_text'])
        result.hotwords = list(all_h)
        result.ctc_text = "".join(all_ctc)

    def _generate_segments(self, duration: float, segment_size: float, overlap: float):
        """生成音频切片的起止时间产生器"""
        if duration <= segment_size + 2.0:
            yield (0.0, duration)
            return

        step = segment_size - overlap
        curr = 0.0
        while curr < duration:
            end = min(curr + segment_size, duration)
            yield (curr, end)
            if end >= duration: break
            curr += step


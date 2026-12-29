# coding: utf-8
"""测试识别子进程入口：构造真实 TaskHandler 并注入假引擎。"""
import hashlib
import json
import os
from pathlib import Path

from core.server.schema import Result, SegmentResult
from core.server.worker.task_handler import TaskHandler
from tests.harness.fake_engine import ProgrammableFakeEngine


class IpcRecords:
    """Append-only test observations, readable even after the producer is killed."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.touch(exist_ok=False)

    def append(self, item):
        payload = (json.dumps(item) + '\n').encode()
        with self.path.open('ab', buffering=0) as stream:
            # One append syscall per record, including when several workers share a log.
            if os.write(stream.fileno(), payload) != len(payload):
                raise OSError(f'Short write to {self.path}')

    def __iter__(self):
        records = self.path.read_bytes().rpartition(b'\n')[0]
        return iter(json.loads(line) for line in records.splitlines())

    def __len__(self):
        return self.path.read_bytes().count(b'\n')

    def __getitem__(self, index):
        return list(self)[index]


def _configure_fake_pipeline(options):
    options = dict(options)
    if options.pop("break_final_sync", False):
        from core.server.worker import pipeline as pipeline_module

        pipeline_module.sync_tokens_from_text = lambda tokens, timestamps, text: ([], [])
    return options


def _release_barrier_on_failure(options):
    for key in ("barrier_release", "barrier_completed"):
        event = options.get(key)
        if event is not None:
            event.set()


def run_fake_worker(queue_in, queue_out, options, calls):
    try:
        handler = TaskHandler(queue_in, queue_out)
        handler.set_engine(
            ProgrammableFakeEngine(
                calls=calls, **_configure_fake_pipeline(options)
            )
        )
        queue_out.put(True)
        handler.loop()
    except BaseException:
        _release_barrier_on_failure(options)
        raise


def run_health_fake_worker(queue_in, queue_out, options, calls):
    """提供与生产 worker 相同的跨进程模型就绪负载。"""
    try:
        handler = TaskHandler(queue_in, queue_out)
        handler.set_engine(
            ProgrammableFakeEngine(
                calls=calls, **_configure_fake_pipeline(options)
            )
        )
        queue_out.put({"loaded": True, "aligner": "loaded"})
        handler.loop()
    except BaseException:
        _release_barrier_on_failure(options)
        raise


def received_task_record(task) -> dict:
    """识别子进程**真实收到**的 Task 摘要（跨 multiprocessing 序列化之后）。

    字段全部取自收到的对象本身，不接受调用方手造 dict 顶替。
    """
    return {
        "type": task.type,
        "owner_kind": task.owner_kind,
        "task_id": task.task_id,
        "socket_id": task.socket_id,
        "offset": task.offset,
        "overlap": task.overlap,
        "is_final": task.is_final,
        "samplerate": task.samplerate,
        "data_bytes": len(task.data),
        "samples": len(task.data) // 4,
        "language": task.language,
        "context": task.context,
        "time_start": task.time_start,
        "time_submit": task.time_submit,
        "data_sha256_prefix": hashlib.sha256(task.data).hexdigest()[:16],
        # 完整摘要：段内容的唯一证据。只留前缀时，「同长度全零 PCM」会与真实段
        # 算出同样的长度/sample_count，逐段内容比对必须能区分二者。
        "data_sha256": hashlib.sha256(task.data).hexdigest(),
    }


def result_payload(result) -> dict:
    """父进程 ReorderMerger **真实产出**的 Result 字段（sink 消费前的原样字段）。"""
    assert isinstance(result, Result), type(result)
    return {
        "task_id": result.task_id,
        "socket_id": result.socket_id,
        "owner_kind": result.owner_kind,
        "type": result.type,
        "duration": result.duration,
        "time_start": result.time_start,
        "time_submit": result.time_submit,
        "time_complete": result.time_complete,
        "text": result.text,
        "text_accu": result.text_accu,
        "tokens": list(result.tokens),
        "timestamps": list(result.timestamps),
        "is_final": result.is_final,
        "error_code": result.error_code,
        "error_message": result.error_message,
    }


def segment_payload(segment) -> dict:
    """识别子进程**真实发出**的单段增量 SegmentResult 字段（父进程消费前的原样字段）。"""
    assert isinstance(segment, SegmentResult), type(segment)
    return {
        "task_id": segment.task_id,
        "socket_id": segment.socket_id,
        "owner_kind": segment.owner_kind,
        "type": segment.type,
        "seq_no": segment.seq_no,
        "offset": segment.offset,
        "overlap": segment.overlap,
        "duration_delta": segment.duration_delta,
        "time_start": segment.time_start,
        "time_submit": segment.time_submit,
        "time_complete": segment.time_complete,
        "raw_text": segment.raw_text,
        "tokens": list(segment.tokens),
        "timestamps": list(segment.timestamps),
        "is_final": segment.is_final,
        "skipped_empty": segment.skipped_empty,
        "error_code": segment.error_code,
        "error_message": segment.error_message,
    }


def start_recording_worker(queue_in, queue_out, stdin_fn, drain_batch=None, *, options, calls, received):
    queue_in._writer.close()
    run_recording_worker(queue_in, queue_out, options, calls, received, drain_batch)


def run_recording_worker(queue_in, queue_out, options, calls, received, drain_batch=None):
    """真实 TaskHandler 子进程：额外记录实际收到的 Task 与实际发出的 Result。

    记录发生在队列的两侧，字段直接取自对象，断言因此覆盖真实
    multiprocessing 序列化边界，而不是在测试里手造协议 payload。
    """
    try:
        handler = TaskHandler(queue_in, queue_out, drain_batch)
        handler.set_engine(
            ProgrammableFakeEngine(
                calls=calls, **_configure_fake_pipeline(options)
            )
        )
        real_get = queue_in.get
        real_put = queue_out.put

        def recording_get(*args, **kwargs):
            task = real_get(*args, **kwargs)
            if hasattr(task, "task_id"):
                received.append({"event": "task", **received_task_record(task)})
            return task

        def recording_put(item, *args, **kwargs):
            if isinstance(item, SegmentResult):
                # 真实跨队列单段增量载荷：Worker 不再累计整篇，只回传本段自身 token
                received.append({"event": "segment", **segment_payload(item)})
            elif isinstance(item, Result):
                received.append({"event": "result", **result_payload(item)})
            return real_put(item, *args, **kwargs)

        queue_in.get = recording_get
        queue_out.put = recording_put
        queue_out.put({"loaded": True, "aligner": "loaded"})
        handler.loop()
    except BaseException:
        _release_barrier_on_failure(options)
        raise

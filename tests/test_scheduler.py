# coding: utf-8
"""The parent owns scheduling, including when its IPC queue is saturated."""

import queue
import threading
from types import SimpleNamespace

import pytest

from core.server.dispatcher import TaskDispatcher
from core.server.schema import Task
from core.server.state import make_task_key
from core.server.worker.task_handler import TaskHandler


def make_task(task_id, segment, source='file'):
    return Task(
        type=source,
        data=f'{task_id}{segment}'.encode(),
        offset=0.0,
        overlap=0.0,
        task_id=task_id,
        socket_id=f'socket-{task_id}',
        is_final=False,
        time_start=0.0,
        time_submit=0.0,
    )


class SaturatedQueue(queue.Queue):
    def __init__(self):
        super().__init__(maxsize=1)
        self.put('occupied')
        self.attempted = threading.Event()

    def put(self, item, *args, **kwargs):
        if isinstance(item, Task):
            self.attempted.set()
        super().put(item, *args, **kwargs)

    def release(self):
        assert self.get(timeout=1) == 'occupied'


def test_file_tasks_rotate_by_segment_fifo():
    downstream = SaturatedQueue()
    dispatcher = TaskDispatcher(downstream)
    try:
        for task_id in ('A', 'B', 'C'):
            for segment in (1, 2, 3):
                dispatcher.put(make_task(task_id, segment))
        assert downstream.attempted.wait(1)
        downstream.release()
        order = [downstream.get(timeout=1).data.decode() for _ in range(9)]
        assert order == ['A1', 'B1', 'C1', 'A2', 'B2', 'C2', 'A3', 'B3', 'C3']
    finally:
        dispatcher.close()


def test_microphone_task_is_next_even_when_files_are_waiting():
    downstream = SaturatedQueue()
    dispatcher = TaskDispatcher(downstream)
    try:
        for task_id in ('A', 'B', 'C'):
            dispatcher.put(make_task(task_id, 1))
        downstream.release()
        assert [downstream.get(timeout=1).data.decode() for _ in range(3)] == ['A1', 'B1', 'C1']
        downstream.put('occupied')
        for task_id in ('A', 'B', 'C'):
            dispatcher.put(make_task(task_id, 2))
        dispatcher.put(make_task('mic', 1, source='mic'))
        downstream.release()
        assert [downstream.get(timeout=1).data for _ in range(2)] == [b'mic1', b'A2']
    finally:
        dispatcher.close()


def test_late_mic_overtakes_file_waiting_for_a_queue_slot():
    downstream = SaturatedQueue()
    dispatcher = TaskDispatcher(downstream)
    try:
        dispatcher.put(make_task('A', 1))
        assert downstream.attempted.wait(1)
        dispatcher.put(make_task('mic', 1, source='mic'))
        downstream.release()
        assert [downstream.get(timeout=1).data for _ in range(2)] == [b'mic1', b'A1']
    finally:
        dispatcher.close()


@pytest.mark.parametrize('deactivate', ['disconnect', 'terminal', 'http_release'])
def test_segment_that_becomes_inactive_while_waiting_never_enters_queue(deactivate):
    downstream = SaturatedQueue()
    state = SimpleNamespace(tasks={}, sockets_id=['socket-A', 'socket-B'], active_http_jobs=['A'])
    dead, live = make_task('A', 1), make_task('B', 1)
    if deactivate == 'http_release':
        dead.owner_kind, dead.socket_id = 'http', ''
    for task in (dead, live):
        state.tasks[make_task_key(task.owner_kind, task.task_id, task.socket_id)] = SimpleNamespace(
            status='RECEIVING'
        )
    dispatcher = TaskDispatcher(downstream, state=state)
    try:
        dispatcher.put(dead)
        assert downstream.attempted.wait(1)
        if deactivate == 'disconnect':
            state.sockets_id.remove(dead.socket_id)
        elif deactivate == 'terminal':
            state.tasks[make_task_key('ws', 'A', 'socket-A')].status = 'FAILED'
        else:
            state.active_http_jobs.remove('A')
        dispatcher.put(live)
        downstream.release()
        assert downstream.get(timeout=1).data == b'B1'
        dispatcher.close(num_sentinels=1)
        assert downstream.get(timeout=1) is None
    finally:
        dispatcher.close()


def test_multiple_microphone_tasks_rotate_ahead_of_files():
    downstream = SaturatedQueue()
    dispatcher = TaskDispatcher(downstream)
    try:
        dispatcher.put(make_task('A', 1))
        for task_id in ('mic-a', 'mic-b'):
            for segment in (1, 2):
                dispatcher.put(make_task(task_id, segment, source='mic'))
        downstream.release()
        assert [downstream.get(timeout=1).data.decode() for _ in range(5)] == [
            'mic-a1', 'mic-b1', 'mic-a2', 'mic-b2', 'A1',
        ]
    finally:
        dispatcher.close()


def test_drain_queue_with_nonempty_buffer_uses_nowait(monkeypatch):
    handler = TaskHandler(SimpleNamespace(), SimpleNamespace())
    handler.buffer.append(make_task('A', 1))
    calls = {'get': 0, 'get_nowait': 0}

    def fake_get(*args, **kwargs):
        calls['get'] += 1
        raise queue.Empty()

    def fake_get_nowait():
        calls['get_nowait'] += 1
        raise queue.Empty()

    monkeypatch.setattr(handler.queue_in, 'get', fake_get, raising=False)
    monkeypatch.setattr(handler.queue_in, 'get_nowait', fake_get_nowait, raising=False)

    assert handler.drain_queue() is True
    assert calls == {'get': 0, 'get_nowait': 1}

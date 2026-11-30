"""线程安全的后台执行注册表与 SSE 事件分发器，支持 Last-Event-ID 断线续流与协作取消。"""
import asyncio
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
import json
from threading import Event, Lock, Thread
from typing import Any, Literal


RunKind = Literal["chat", "report_task", "resume_report_task"]


@dataclass
class ActiveRun:
    turn_id: str
    user_id: str
    session_id: str
    db_path: str
    kind: RunKind
    cancellation: Event = field(default_factory=Event)
    done: bool = False
    final_record: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    _lock: Lock = field(default_factory=Lock, repr=False)
    _history: list[tuple[int, str, dict[str, Any]]] = field(default_factory=list, repr=False)
    _subscribers: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = field(default_factory=set, repr=False)

    def publish(self, event_name: str, payload: dict[str, Any]) -> int:
        with self._lock:
            seq = len(self._history) + 1
            entry = (seq, event_name, payload)
            self._history.append(entry)
            subscribers = list(self._subscribers)
        for loop, queue in subscribers:
            if not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(queue.put_nowait, entry)
                except RuntimeError:
                    pass
        return seq

    def finish(self, *, final_record: dict[str, Any] | None = None, error: dict[str, Any] | None = None) -> None:
        with self._lock:
            if self.done:
                return
            self.final_record = final_record
            self.error = error
            seq = len(self._history) + 1
            done_entry = (seq, "run_done", {"turn_id": self.turn_id, "record": final_record, "error": error})
            self._history.append(done_entry)
            self.done = True
            subscribers = list(self._subscribers)
        for loop, queue in subscribers:
            if not loop.is_closed():
                try:
                    loop.call_soon_threadsafe(queue.put_nowait, done_entry)
                    loop.call_soon_threadsafe(queue.put_nowait, None)
                except RuntimeError:
                    pass

    def cancel(self) -> bool:
        if self.done:
            return False
        self.cancellation.set()
        self.publish("cancel_requested", {"turn_id": self.turn_id})
        return True

    async def stream(self, *, last_event_id: int = 0, heartbeat_seconds: float = 15.0) -> AsyncIterator[str]:
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue()
        with self._lock:
            backlog = [entry for entry in self._history if entry[0] > last_event_id]
            already_done = self.done
            if not already_done:
                self._subscribers.add((loop, queue))
        try:
            for seq, name, payload in backlog:
                yield format_sse(seq, name, payload)
            if already_done:
                return
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=heartbeat_seconds)
                except asyncio.TimeoutError:
                    yield ": heartbeat\n\n"
                    continue
                if item is None:
                    break
                seq, name, payload = item
                yield format_sse(seq, name, payload)
        finally:
            with self._lock:
                self._subscribers.discard((loop, queue))


def format_sse(seq: int, event_name: str, payload: dict[str, Any]) -> str:
    data = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    return f"id: {seq}\nevent: {event_name}\ndata: {data}\n\n"


class RunBroker:
    """管理所有活跃及近期结束的运行实例，实现请求与长耗时 Agent 执行解耦。"""

    def __init__(self, *, max_retained: int = 200):
        self._max_retained = max_retained
        self._lock = Lock()
        self._runs: dict[str, ActiveRun] = {}
        self._order: list[str] = []

    def get(self, turn_id: str) -> ActiveRun | None:
        with self._lock:
            return self._runs.get(turn_id)

    def active_for_session(self, *, user_id: str, session_id: str, db_path: str) -> list[dict[str, Any]]:
        with self._lock:
            return [
                {"turn_id": run.turn_id, "kind": run.kind, "cancelled": run.cancellation.is_set()}
                for run in self._runs.values()
                if not run.done and run.user_id == user_id and run.session_id == session_id and run.db_path == db_path
            ]

    def start(self, turn_id: str, *, user_id: str, session_id: str, db_path: str,
              kind: RunKind, target: Callable[[ActiveRun], None]) -> tuple[ActiveRun, bool]:
        with self._lock:
            existing = self._runs.get(turn_id)
            if existing is not None and not existing.done:
                return existing, False
            run = ActiveRun(
                turn_id=turn_id, user_id=user_id, session_id=session_id,
                db_path=db_path, kind=kind,
            )
            self._runs[turn_id] = run
            self._order = [tid for tid in self._order if tid != turn_id]
            self._order.append(turn_id)
            self._prune_locked()

        def worker():
            try:
                target(run)
            except BaseException as exc:
                run.finish(error={"error_type": type(exc).__name__, "message": str(exc)})
                if not isinstance(exc, Exception):
                    raise

        thread = Thread(target=worker, name=f"agent-run-{turn_id[:8]}", daemon=True)
        thread.start()
        return run, True

    def cancel(self, turn_id: str) -> bool:
        run = self.get(turn_id)
        return run.cancel() if run is not None else False

    def _prune_locked(self) -> None:
        while len(self._order) > self._max_retained:
            oldest = self._order[0]
            item = self._runs.get(oldest)
            if item is not None and not item.done:
                break
            self._order.pop(0)
            self._runs.pop(oldest, None)

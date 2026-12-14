"""回合归档：身份、提交认领、检查点、派生展示与会话恢复。"""
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from pathlib import Path
from threading import RLock
from time import monotonic
from uuid import uuid4

from infrastructure.settings import PROJECT_ROOT
from infrastructure.storage.sqlite_store import SQLiteStore
from infrastructure.storage.session_store import SessionStore
from memory.types.working import WorkingMemory
from tools.types import ToolExecution
from tools.report_tool import saved_reports
from tools.web_search_tool import web_citation_report
from rag.context import citation_report, retrieval_reports


DEFAULT_USER_ID = "default-user"
DEFAULT_DB_PATH = "data/agent_workspace.db"


@dataclass(frozen=True)
class RunOptions:
    vectors: bool = False
    graph: bool = False
    auto_recall: bool = True
    auto_write: bool = False
    rag: bool = False
    rag_mode: str = "lexical"
    web_search: bool = False
    shell: bool = False
    stream: bool = False
    multi_agent: bool = False

    def __post_init__(self):
        if any(type(getattr(self, name)) is not bool for name in (
            "vectors", "graph", "auto_recall", "auto_write", "rag", "web_search", "shell", "stream", "multi_agent"
        )):
            raise ValueError("功能开关必须是布尔值")
        if self.rag_mode not in ("lexical", "vector", "hybrid"):
            raise ValueError("文档检索模式无效")


@dataclass(frozen=True)
class SessionScope:
    user_id: str
    session_id: str
    db_path: str = DEFAULT_DB_PATH

    def __post_init__(self):
        for name in ("user_id", "session_id", "db_path"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} 不能为空")
            object.__setattr__(self, name, value.strip())
        if self.db_path == ":memory:":
            raise ValueError("工作区需要持久 SQLite 文件")
        path = Path(self.db_path).expanduser()
        path = path if path.is_absolute() else PROJECT_ROOT / path
        object.__setattr__(self, "db_path", str(path.resolve()))


@dataclass
class TurnRecord:
    turn_id: str
    prompt: str
    options: RunOptions
    state: str = "running"
    answer: str | None = None
    elapsed_seconds: float = 0
    error_type: str | None = None
    observations: list[dict] = field(default_factory=list)
    recall: dict | None = None
    consolidation: dict | None = None
    context_chars: int = 0
    sources: list[dict] = field(default_factory=list)
    reports: list[dict] = field(default_factory=list)
    rag_reports: list[dict] = field(default_factory=list)
    reading_progress: list[dict] = field(default_factory=list)
    unknown_citations: list[str] = field(default_factory=list)
    initialization_errors: dict[str, str] = field(default_factory=dict)
    events: list[dict] = field(default_factory=list)
    callback_errors: int = 0
    task: dict | None = None
    verification: dict | None = None
    task_reviews: list[dict] = field(default_factory=list)
    map_stage: dict | None = None
    research_tasks: list[dict] = field(default_factory=list)
    usage: dict | None = None
    execution_budget: dict | None = None
    budget_policy: dict | None = None

    @classmethod
    def restore(cls, payload):
        values = dict(payload)
        values["options"] = RunOptions(**values["options"])
        return cls(**values)


@contextmanager
def session_store(scope):
    with SQLiteStore(scope.db_path) as store:
        yield SessionStore(store)


@dataclass
class AgentSession:
    scope: SessionScope
    working: WorkingMemory = field(default_factory=WorkingMemory)
    turns: list[TurnRecord] = field(default_factory=list)
    # 不保存 SQLite/HTTP/LLM 客户端，支持跨后台线程安全访问。
    lock: RLock = field(default_factory=RLock, repr=False)
    receipts: dict[str, TurnRecord] = field(default_factory=dict, repr=False)
    _context_turns: tuple[str, ...] = field(default=(), repr=False)

    def refresh(self):
        """Reload public history; only completed visible Q&A become model context."""
        with self.lock:
            with session_store(self.scope) as store:
                store.ensure(self.scope.user_id, self.scope.session_id)
                rows = store.turns(self.scope.user_id, self.scope.session_id)
            visible = []
            for shown, payload in rows:
                restored = TurnRecord.restore(payload)
                record = self.receipts.get(restored.turn_id)
                if record is None:
                    record = restored
                    self.receipts[record.turn_id] = record
                else:
                    vars(record).update(vars(restored))
                if shown:
                    visible.append(record)
            self.turns = visible
            completed = [record for record in visible if record.state == "completed" and record.answer]
            signature = tuple(record.turn_id for record in completed)
            if signature != self._context_turns or (signature and not self.working.recent(
                    user_id=self.scope.user_id, session_id=self.scope.session_id)):
                self.working.clear_session(user_id=self.scope.user_id, session_id=self.scope.session_id)
                # Reopening starts a fresh working-memory TTL; archive timestamps remain unchanged.
                capacity = self.working.config.working_max_items // 2
                for record in (completed[-capacity:] if capacity else []):
                    self.working.add_turn(record.prompt, record.answer,
                        user_id=self.scope.user_id, session_id=self.scope.session_id)
                self._context_turns = signature

    def save(self, record):
        with session_store(self.scope) as store:
            store.save(self.scope.user_id, self.scope.session_id, asdict(record))

    def clear_recent(self):
        with self.lock:
            with session_store(self.scope) as store:
                store.clear(self.scope.user_id, self.scope.session_id)
            self.working.clear_session(user_id=self.scope.user_id, session_id=self.scope.session_id)
            self.turns.clear()
            self._context_turns = ()
            # 保留持久执行收据，重启后重放旧提交也不会再次执行。


class AgentWorkspace:
    """工作区会话管理器，聊天档案与长期记忆通过 SQLite 共享。"""

    def __init__(self):
        self.sessions: dict[SessionScope, AgentSession] = {}
        self.active: AgentSession | None = None

    def activate(self, user_id: str, session_id: str | None = None, db_path=DEFAULT_DB_PATH):
        scope = SessionScope(user_id, session_id if session_id is not None else str(uuid4()), db_path)
        session = self.sessions.get(scope) or AgentSession(scope)
        session.refresh()
        self.sessions[scope] = session
        self.active = session
        return session

    def history(self, user_id: str, db_path=DEFAULT_DB_PATH, *, limit=100):
        scope = SessionScope(user_id, "history", db_path)
        with session_store(scope) as store:
            return store.sessions(scope.user_id, limit=limit)



class TurnJournal:
    """归档真实执行事实；页面通知不能决定记录是否持久化。"""
    def __init__(self, session, record, *, replayed=False):
        self.session, self.record, self.replayed = session, record, replayed
        self.started = monotonic()
        self._receipts = []

    @classmethod
    def open(cls, session, prompt, options, turn_id=None, *, task_request=None, task_factory=None):
        if not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("问题不能为空")
        turn_id = str(uuid4()) if turn_id is None else turn_id
        if not isinstance(turn_id, str) or not turn_id.strip():
            raise ValueError("turn_id 不能为空")
        prompt, turn_id = prompt.strip(), turn_id.strip()
        session.refresh()
        record = session.receipts.get(turn_id)
        if record is not None:
            cls._verify_submission(record, prompt, options, task_request)
            return cls(session, record, replayed=True)
        record = TurnRecord(turn_id, prompt, options)
        if task_factory is not None:
            record.task = task_factory()
        # Claim before constructing a model or executing tools, including across workspaces.
        with session_store(session.scope) as store:
            claimed, _ = store.claim(session.scope.user_id, session.scope.session_id, asdict(record))
        if not claimed:
            session.refresh()
            record = session.receipts[turn_id]
            cls._verify_submission(record, prompt, options, task_request)
            return cls(session, record, replayed=True)
        session.receipts[turn_id] = record
        session.turns.append(record)
        return cls(session, record)

    @classmethod
    def resume(cls, session, turn_id: str):
        """显式恢复未完成的 Map-Reduce 报告任务；保留已完成分片检查点与历史审核记录。"""
        if not isinstance(turn_id, str) or not turn_id.strip():
            raise ValueError("turn_id 不能为空")
        turn_id = turn_id.strip()
        session.refresh()
        record = session.receipts.get(turn_id)
        if record is None or record.task is None:
            raise ValueError("报告任务不存在")
        if record.task.get("resolved_mode") != "map_reduce":
            raise ValueError("仅 Map-Reduce 报告任务支持断点续跑")
        if record.state == "running":
            raise ValueError("该任务当前正在运行中")
        if record.verification and record.verification.get("status") in ("passed", "needs_review"):
            raise ValueError("该报告任务已完成验收或待审核，无需续跑")
        record.state = "running"
        record.answer = None
        record.error_type = None
        record.observations = []
        record.reports = []
        record.sources = []
        record.rag_reports = []
        record.reading_progress = []
        record.unknown_citations = []
        record.events = []
        record.callback_errors = 0
        record.verification = None
        session.save(record)
        return cls(session, record)

    @staticmethod
    def _verify_submission(record, prompt, options, task_request=None):
        old_request = record.task.get("request") if record.task else None
        if record.prompt != prompt or record.options != options or old_request != task_request:
            raise ValueError("同一提交 ID 不能改变问题或配置")

    def observe(self, event):
        """进度保留在内存，随下一个工具检查点或结束记录归档。"""
        self.record.events.append(asdict(event))
        if event.kind == "reading_progress":
            self.record.reading_progress = deepcopy(event.details["progress"])
        elif event.kind == "context_completed":
            self.record.context_chars = event.details["context_chars"]

    @staticmethod
    def _all_citations(answer, observations):
        rag_sources, rag_unknown = citation_report(answer, observations)
        web_sources, web_unknown = web_citation_report(answer, observations)
        return rag_sources + web_sources, rag_unknown + web_unknown

    def _append_receipt(self, receipt):
        self._receipts.append(deepcopy(receipt))
        self.record.observations.append(asdict(receipt))
        self.record.reports.extend(saved_reports((receipt,)))
        sources, _ = self._all_citations(None, (receipt,))
        known = {row["citation"] for row in self.record.sources}
        self.record.sources.extend(row for row in sources if row["citation"] not in known)
        self.record.rag_reports.extend(retrieval_reports((receipt,)))

    def capture_tool(self, receipt: ToolExecution):
        """工具返回后、通知页面前保存完整收据；失败直接中止后续执行。"""
        if self.replayed or not isinstance(receipt, ToolExecution):
            raise ValueError("检查点需要本次执行的完整工具收据")
        self._append_receipt(receipt)
        self._persist()

    def capture_research(self, records):
        """Called only by the parent thread, including intermediate child receipts."""
        self.record.research_tasks = deepcopy(records)
        self._persist()

    def accept_result(self, result):
        record = self.record
        record.answer, record.state, record.error_type = result.answer, result.status, result.error_type
        record.usage = asdict(result.usage) if result.usage else None
        record.budget_policy = deepcopy(result.budget_policy)
        if tuple(self._receipts) != result.observations:
            # Reconcile a result produced without all checkpoints, rather than reading live Agent state.
            self._receipts = []
            record.observations, record.reports, record.sources, record.rag_reports = [], [], [], []
            for receipt in result.observations:
                self._append_receipt(receipt)
        # Only the completed answer can determine which verified sources were cited.
        record.sources, record.unknown_citations = self._all_citations(result.answer, self._receipts)
        record.recall = result.recall.model_dump(mode="json") if result.recall is not None else None
        record.consolidation = result.consolidation.model_dump(mode="json") if result.consolidation is not None else None
        record.context_chars = result.context_chars
        record.reading_progress = [deepcopy(row) for row in result.reading_progress]

    def fail(self, error, *, interrupted=False):
        self.record.state = "interrupted" if interrupted else "failed"
        self.record.error_type = type(error).__name__

    def _invalidate_context(self):
        self.session.working.clear_session(user_id=self.session.scope.user_id,
                                           session_id=self.session.scope.session_id)
        self.session._context_turns = ("",)

    def _persist(self):
        self.record.elapsed_seconds = round(monotonic() - self.started, 2)
        try:
            self.session.save(self.record)
        except Exception as exc:
            self.fail(exc)
            self._invalidate_context()
            raise

    def finish(self, *, callback_errors=0):
        self.record.callback_errors = callback_errors
        self._persist()
        if self.record.state == "completed":
            self.session._context_turns = tuple(row.turn_id for row in self.session.turns
                if row.state == "completed" and row.answer)
        else:
            # Model completion followed by cleanup failure must not enter the next model request.
            self._invalidate_context()
            self.session.refresh()

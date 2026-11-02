"""候选生命周期：统一身份范围、状态迁移、轮次遗忘与记忆原子提交。"""
import hashlib
import json
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, ValidationError

from memory.base import MemoryItem, MemoryForgottenError, MemoryStorageError
from memory.extractor import MemoryCandidate, SemanticCandidate
from memory.facts import normalize_fact_text
from memory.repository import MemoryRepository


CandidateState = Literal["pending", "stored", "deduplicated", "needs_review", "not_configured", "failed", "rejected"]
REVIEWABLE_STATES = frozenset({"pending", "needs_review", "failed", "not_configured"})
_AUTOMATIC_STATES = frozenset({"pending", "failed"})
_AUTOMATIC_DECISIONS = frozenset({"stored", "needs_review", "not_configured", "failed"})


class CandidateRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    candidate_id: str
    turn_id: str | None = None
    candidate: MemoryCandidate
    state: CandidateState
    reason: str | None = None
    memory_id: str | None = None


def candidate_id(turn, candidate) -> str:
    """同身份、同证据的不同概括只对应一个候选。"""
    identity = (candidate.kind, normalize_fact_text(candidate.evidence_quote),
                None if isinstance(candidate, SemanticCandidate) else candidate.observation_index)
    return hashlib.sha256(repr((turn.user_id, turn.session_id, turn.turn_id, identity)).encode()).hexdigest()


def candidate_memory_id(identity: str) -> str:
    return str(uuid5(NAMESPACE_URL, "memory-candidate:" + identity))


class CandidateRepository:
    def __init__(self, repository: MemoryRepository):
        self.repository = repository

    def _scope(self, user_id, session_id, turn_id=None):
        values = [user_id, session_id] + ([turn_id] if turn_id is not None else [])
        return [self.repository._identity(value) for value in values]

    def scope(self, turn):
        return self._scope(turn.user_id, turn.session_id, turn.turn_id)

    @staticmethod
    def _record(row):
        try:
            return CandidateRecord.model_validate(dict(candidate_id=row["candidate_id"], turn_id=row["turn_id"],
                candidate=json.loads(row["payload"]), state=row["state"], reason=row["reason"], memory_id=row["memory_id"]))
        except (ValidationError, ValueError, TypeError) as exc:
            raise MemoryStorageError("候选台账格式无效") from exc

    def begin(self, turn):
        with self.repository._transaction(write=True) as connection:
            row = connection.execute("""SELECT * FROM memory_consolidation_turns
                WHERE user_id=? AND session_id=? AND turn_id=?""", self.scope(turn)).fetchone()
            if row:
                if row["input_hash"] != turn.fingerprint():
                    raise ValueError("同一 turn_id 不能对应不同轮次内容")
                return dict(row)
            now = self.repository._time(self.repository._clock())
            connection.execute("""INSERT INTO memory_consolidation_turns
                (user_id,session_id,turn_id,input_hash,state,created_at,updated_at)
                VALUES (?,?,?,?,'extracting',?,?)""", self.scope(turn) + [turn.fingerprint(), now, now])
            return {"state": "extracting"}

    def save(self, turn, candidates):
        with self.repository._transaction(write=True) as connection:
            self._assert_active(connection, self.scope(turn))
            now = self.repository._time(self.repository._clock())
            for identity, candidate in candidates:
                connection.execute("""INSERT OR IGNORE INTO memory_candidates
                    (candidate_id,user_id,session_id,turn_id,payload,state,created_at,updated_at)
                    VALUES (?,?,?,?,?,'pending',?,?)""",
                    [identity, *self.scope(turn), candidate.model_dump_json(), now, now])
            connection.execute("""UPDATE memory_consolidation_turns SET state='processing',error_type=NULL,updated_at=?
                WHERE user_id=? AND session_id=? AND turn_id=?""", [now, *self.scope(turn)])

    def records(self, *, user_id, session_id, turn_id=None, limit=100):
        args = self._scope(user_id, session_id)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("limit 必须是 1 到 100 的整数")
        clause = "user_id=? AND session_id=?"
        if turn_id is not None:
            clause += " AND turn_id=?"
            args.append(self.repository._identity(turn_id))
        # The same reviewable states drive both scheduling and state transitions.
        placeholders = ",".join("?" for _ in REVIEWABLE_STATES)
        with self.repository._transaction() as connection:
            rows = connection.execute(f"""SELECT * FROM memory_candidates WHERE {clause}
                ORDER BY CASE WHEN state IN ({placeholders}) THEN 0 ELSE 1 END,
                         created_at DESC,candidate_id LIMIT ?""",
                args + sorted(REVIEWABLE_STATES) + [limit]).fetchall()
            return [self._record(row).model_dump(mode="json") for row in rows]

    def decide(self, turn, candidate_id, *, state, reason=None, item: MemoryItem | None = None,
               target: MemoryRepository | None = None):
        """自动准入规则由调用者决定；存储及状态规则与人工审核共用。"""
        if state not in _AUTOMATIC_DECISIONS or (state == "stored") != (item is not None):
            raise ValueError("自动候选决定与待保存记忆不一致")
        result = self._transition(candidate_id, user_id=turn.user_id, session_id=turn.session_id,
            turn_id=turn.turn_id, state=state, reason=reason, allowed_from=_AUTOMATIC_STATES,
            prepare_memory=(lambda record: item) if item is not None else None,
            targets={item.memory_type: target} if item is not None else {})
        return result["state"], result["memory_id"]

    def review(self, candidate_id, *, user_id, session_id, action, prepare_memory=None, targets=None):
        """只为未处理候选执行准入回调；重复处理不会再次验证或保存正文。"""
        if action not in ("approve", "reject"):
            raise ValueError("请选择批准或拒绝")
        return self._transition(candidate_id, user_id=user_id, session_id=session_id,
            state="stored" if action == "approve" else "rejected",
            reason="human_approved" if action == "approve" else "human_rejected",
            allowed_from=REVIEWABLE_STATES,
            prepare_memory=prepare_memory if action == "approve" else None, targets=targets or {})

    def _transition(self, candidate_id, *, user_id, session_id, state, reason, allowed_from,
                    prepare_memory, targets, turn_id=None):
        candidate_id = self.repository._identity(candidate_id)
        scope = self._scope(user_id, session_id)
        with self.repository._transaction(write=True) as connection:
            if turn_id is not None:
                self._assert_active(connection, self._scope(user_id, session_id, turn_id))
            row = connection.execute("""SELECT * FROM memory_candidates
                WHERE candidate_id=? AND user_id=? AND session_id=?""", [candidate_id, *scope]).fetchone()
            if row is None or (turn_id is not None and row["turn_id"] != turn_id):
                raise ValueError("当前会话中找不到这条候选，请刷新列表")
            self._assert_active(connection, [*scope, row["turn_id"]])
            record = self._record(row)
            if record.state not in allowed_from:
                return dict(changed=False, state=record.state, memory_id=record.memory_id)
            memory_id = None
            if state == "stored":
                if prepare_memory is None:
                    raise ValueError("保存候选必须提供经准入规则确认的记忆")
                # The callback prepares data only: no model/remote calls inside this transaction.
                item = prepare_memory(record)
                if not isinstance(item, MemoryItem):
                    raise ValueError("候选准入规则必须返回 MemoryItem")
                if (item.user_id, item.session_id, item.memory_type, item.id) != (
                        scope[0], scope[1], record.candidate.kind, candidate_memory_id(candidate_id)):
                    raise ValueError("候选记忆的身份、类型或 ID 与候选不一致")
                target = targets.get(record.candidate.kind)
                if target is None or target.store is not self.repository.store:
                    raise ValueError("候选台账与目标记忆必须使用同一 SQLiteStore")
                memory_id = target._insert(item, connection)
                state = "stored" if memory_id == item.id else "deduplicated"
            connection.execute("""UPDATE memory_candidates SET state=?,reason=?,memory_id=?,updated_at=?
                WHERE candidate_id=? AND user_id=? AND session_id=?""",
                [state, reason, memory_id, self.repository._time(self.repository._clock()), candidate_id, *scope])
            return dict(changed=True, state=state, memory_id=memory_id)

    def finish(self, turn, *, state, error_type=None):
        if state not in ("completed", "failed"):
            raise ValueError("无效的候选整理轮次结束状态")
        with self.repository._transaction(write=True) as connection:
            connection.execute("""UPDATE memory_consolidation_turns SET state=?,error_type=?,updated_at=?
                WHERE user_id=? AND session_id=? AND turn_id=? AND state<>'forgotten'""",
                [state, error_type, self.repository._time(self.repository._clock()), *self.scope(turn)])

    def _assert_active(self, connection, scope):
        row = connection.execute("SELECT state FROM memory_consolidation_turns WHERE user_id=? AND session_id=? AND turn_id=?",
                                 scope).fetchone()
        if row is None or row["state"] == "forgotten":
            raise MemoryForgottenError("轮次已被清除或不存在，不能继续保存候选")

"""绑定用户的维护入口。默认预览；本地删除与远端同步分别报告。"""

from memory.repository import MemoryRepository
from memory.synchronization import MemorySyncBusyError, BUSY_MESSAGE


class MemoryMaintenance:
    def __init__(self, manager):
        self.manager = manager
        self.services = {name: service for name, service in (
            ("episodic", manager.episodic_memory), ("semantic", manager.semantic_memory)) if service is not None}
        stores = {id(service.repository.store) for service in self.services.values()}
        if len(stores) > 1:
            raise ValueError("维护需要长期服务共享同一个 SQLiteStore")

    def cleanup_expired(self, *, before=None, limit=100, apply=False, memory_type=None):
        MemoryRepository._maintenance_options(apply, limit)
        names = self._names(memory_type)
        if not names:
            return {}
        repository = self.services[names[0]].repository
        with repository._transaction(write=apply) as connection:
            return {name: self.services[name].repository.cleanup_expired(
                user_id=self.manager.user_id, before=before, limit=limit, apply=apply, _connection=connection) for name in names}

    def forget(self, memory_id, *, memory_type="episodic", purge_audit=False, apply=False):
        if memory_type is None:
            raise ValueError("遗忘必须指定 episodic 或 semantic 类型")
        name = self._names(memory_type)[0]
        return self.services[name].repository.forget(memory_id, user_id=self.manager.user_id,
                                                    purge_audit=purge_audit, apply=apply)

    def purge_turn(self, turn_id, *, apply=False):
        if not self.services:
            raise ValueError("清除候选需要长期记忆仓库")
        repository = next(iter(self.services.values())).repository
        return repository.purge_turn(user_id=self.manager.user_id, session_id=self.manager.session_id,
                                     turn_id=turn_id, apply=apply)

    def clear_session(self, *, apply=False):
        MemoryRepository._maintenance_options(apply)
        working = self.manager.working_memory
        if working is None:
            return dict(dry_run=not apply, state="not_configured", selected=0, deleted=0)
        count = len(working.recent(user_id=self.manager.user_id, session_id=self.manager.session_id))
        if apply:
            working.clear_session(user_id=self.manager.user_id, session_id=self.manager.session_id)
        return dict(dry_run=not apply, state="completed", selected=count, deleted=count if apply else 0)

    def _names(self, memory_type):
        if memory_type is None:
            return tuple(self.services)
        if memory_type not in self.services:
            raise ValueError("请选择已配置的 episodic 或 semantic 类型")
        return (memory_type,)

    def sync_indexes(self, *, limit=100, apply=False):
        """只同步已有已配置目标，旧目标保持待处理；一路失败不阻断其他路。"""
        MemoryRepository._maintenance_options(apply, limit)
        reports = {}
        for name, service in self.services.items():
            before = service.repository.index_inventory(user_id=self.manager.user_id)
            for kind in ("vector", "graph"):
                index = service.vector_index if kind == "vector" else getattr(service, "graph_index", None)
                target = index.target if index is not None else None
                counts, error_type = {"synced": 0, "failed": 0}, None
                state = "preview" if not apply else "not_configured"
                if apply and index is not None:
                    try:
                        counts = index.sync_pending(user_id=self.manager.user_id, limit=limit)
                        state = "partial_failure" if counts["failed"] else "completed"
                        setattr(service, "last_sync_report" if kind == "vector" else "last_graph_sync_report", counts)
                    except MemorySyncBusyError:
                        state = "busy"
                    except Exception as exc:
                        state, error_type = "error", type(exc).__name__
                after = service.repository.index_inventory(user_id=self.manager.user_id)[kind] if apply else before[kind]
                pending_after = sum(row["pending"] for row in after)
                if state == "completed" and pending_after:
                    state = "pending"
                reports[f"{name}.{kind}"] = dict(dry_run=not apply, state=state, target=target,
                    pending_before=sum(row["pending"] for row in before[kind]),
                    pending_after=pending_after,
                    synced=counts["synced"], failed=counts["failed"],
                    superseded=counts.get("superseded", 0), error_type=error_type,
                    message=BUSY_MESSAGE if state == "busy" else None,
                    targets=[{**row, "configured": row["target"] == target} for row in after])
        return reports

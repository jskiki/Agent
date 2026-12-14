"""Plain display rows shared by live and archived execution timelines."""


_LABELS = {
    "run_started": "开始运行", "preparation_started": "准备模型与工具",
    "preparation_completed": "准备完成", "preparation_failed": "准备失败",
    "context_started": "准备上下文", "context_completed": "上下文就绪",
    "model_started": "请求模型", "model_completed": "模型返回", "model_failed": "模型请求失败",
    "tool_started": "调用工具", "tool_completed": "工具返回", "reading_progress": "阅读进度",
    "reading_continuation": "继续阅读未完成范围",
    "plan_created": "规划阅读分片", "shard_started": "开始阅读分片",
    "shard_completed": "分片阅读完成", "shard_failed": "分片阅读失败",
    "reduce_started": "汇总证据撰写报告", "reduce_completed": "报告撰写完成",
    "semantic_audit_started": "语义一致性核验", "semantic_audit_completed": "语义核验完成",
    "research_started": "委派研究任务", "research_task_started": "研究子任务开始",
    "research_progress": "子助手研究中", "research_task_completed": "研究子任务结束",
    "research_completed": "研究证据汇总",
    "budget_updated": "更新执行预算", "budget_extended": "按进展追加额度",
    "budget_phase_changed": "调整执行阶段", "research_budget_updated": "更新子任务预算",
    "commit_started": "保存对话与整理记忆",
    "commit_completed": "对话处理完成", "run_finished": "运行结束",
}
_STATUSES = {
    "completed": "完成", "failed": "失败", "incomplete": "阅读未完成", "cancelled": "已取消",
    "timed_out": "超时", "step_limit": "模型次数达到上限", "tool_limit": "工具次数达到上限",
    "context_limit": "上下文达到上限",
}
_OUTCOMES = {"success": "成功", "failure": "失败", "unknown": "结果未声明成功状态"}
_PHASES = {"research": "研究", "replan": "调整研究策略", "finalize": "收尾"}
_BUDGET_REASONS = {"initial_allowance": "初始额度", "progress_extension": "持续取得新证据或完成实际操作",
    "progress_resumed": "恢复进展", "no_progress_replan": "连续无新增证据，尝试换策略",
    "no_progress": "换策略后仍无新增证据", "soft_allowance_spent": "阶段额度已用完",
    "model_reserve": "保留汇总调用", "tool_reserve": "工具额度不足",
    "time_reserve": "预留收尾时间", "token_reserve": "预留回答 token"}


def event_row(event: dict) -> dict:
    kind, details = event["kind"], event["details"]
    summary = ""
    if kind.startswith("tool_"):
        summary = details["tool_name"]
        if kind == "tool_completed":
            summary += " · " + _OUTCOMES[details["outcome"]]
            summary += f" · {details['duration_seconds']:.2f} 秒"
            if details["truncated"]:
                summary += " · 反馈已截断"
    elif kind == "model_completed":
        summary = f"请求 {details['requested_tools']} 个工具 · {details['duration_seconds']:.2f} 秒"
        if details.get("usage"):
            summary += f" · {details['usage']['total_tokens']} tokens"
    elif kind == "reading_progress":
        summary = "；".join(f"{p['filename']} · 已读 {p['read_chars']}/{p['total_chars']} 字符 · {p['state']}"
                            for p in details["progress"])
    elif kind == "context_completed":
        summary = f"记忆上下文 {details['context_chars']} 字符"
    elif kind == "research_started":
        summary = f"第 {details['batch']} 批 · {details['task_count']} 个独立子任务"
    elif kind in ("budget_updated", "budget_extended", "budget_phase_changed", "research_budget_updated"):
        prefix = f"子任务 #{details['task_id'].rsplit(':', 1)[-1]} · " if details.get("task_id") else ""
        summary = (prefix + _PHASES.get(details["phase"], details["phase"])
                   + f" · 阶段模型/工具额度 {details['model_allowance']}/{details['tool_allowance']}"
                   + f" · 余 {details['remaining_seconds']:.0f} 秒 · 来源 {details['unique_sources']} 个"
                   + " · " + _BUDGET_REASONS.get(details["reason"], details["reason"]))
    elif kind in ("research_task_started", "research_progress", "research_task_completed"):
        source = "知识库" if details["source"] == "knowledge" else "公开网页"
        summary = f"子任务 #{details['task_id'].rsplit(':', 1)[-1]} · {source}"
        if details.get("tool_name"):
            summary += " · " + details["tool_name"]
        if details.get("status"):
            summary += " · " + _STATUSES.get(details["status"], details["status"])
    elif kind == "research_completed":
        summary = f"完成 {details['completed_tasks']}/{details['task_count']} 个子任务 · {details['status']}"
    elif kind == "plan_created":
        summary = f"共 {details['total_shards']} 片 · 复用 {details['reused_shards']} 片 · 待读 {details['pending_shards']} 片"
    elif kind == "shard_started":
        summary = f"分片 #{details['shard_index'] + 1} · {details['filename']} 行 {details['start_line']}–{details['end_line']}"
    elif kind in ("shard_completed", "shard_failed"):
        summary = f"分片 #{details['shard_index'] + 1} · {details['filename']} · 证据 {details.get('cards', 0)} 条"
    elif kind == "reduce_started":
        mode_label = "分层章节汇总" if details.get("reduce_mode") == "hierarchical" else "直接汇总"
        summary = f"{mode_label} · 证据 {details.get('evidence_count', 0)} 条"
    elif kind == "reduce_completed":
        summary = f"状态：{details.get('status', '')}"
    elif kind == "semantic_audit_completed":
        counts = details.get("counts") or {}
        if details.get("status") == "completed":
            summary = (f"共 {details.get('total_claims', 0)} 条 · 矛盾 {counts.get('contradicted', 0)}"
                       f" · 无依据 {counts.get('unsupported', 0)} · 缺引用 {counts.get('uncited_claim', 0)}")
        else:
            summary = f"状态：{details.get('status', '')}"
    elif kind == "run_finished":
        summary = _STATUSES.get(details["status"], details["status"])
    elif kind == "commit_completed" and details.get("consolidation_state"):
        summary = "记忆整理：" + details["consolidation_state"]
    if details.get("error_type"):
        summary += " · " + details["error_type"]
    return {"序号": event["sequence"], "经过秒数": round(event["elapsed_seconds"], 2),
            "模型步数": event["step"], "阶段": _LABELS.get(kind, kind), "说明": summary}

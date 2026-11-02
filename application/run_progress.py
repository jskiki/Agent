"""Plain display rows shared by live and archived execution timelines."""


_LABELS = {
    "run_started": "开始运行", "preparation_started": "准备模型与工具",
    "preparation_completed": "准备完成", "preparation_failed": "准备失败",
    "context_started": "准备上下文", "context_completed": "上下文就绪",
    "model_started": "请求模型", "model_completed": "模型返回", "model_failed": "模型请求失败",
    "tool_started": "调用工具", "tool_completed": "工具返回", "reading_progress": "阅读进度",
    "reading_continuation": "继续阅读未完成范围", "commit_started": "保存对话与整理记忆",
    "commit_completed": "对话处理完成", "run_finished": "运行结束",
}
_STATUSES = {
    "completed": "完成", "failed": "失败", "incomplete": "阅读未完成", "cancelled": "已取消",
    "timed_out": "超时", "step_limit": "模型次数达到上限", "tool_limit": "工具次数达到上限",
    "context_limit": "上下文达到上限",
}
_OUTCOMES = {"success": "成功", "failure": "失败", "unknown": "结果未声明成功状态"}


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
    elif kind == "run_finished":
        summary = _STATUSES.get(details["status"], details["status"])
    elif kind == "commit_completed" and details.get("consolidation_state"):
        summary = "记忆整理：" + details["consolidation_state"]
    if details.get("error_type"):
        summary += " · " + details["error_type"]
    return {"序号": event["sequence"], "经过秒数": round(event["elapsed_seconds"], 2),
            "模型步数": event["step"], "阶段": _LABELS.get(kind, kind), "说明": summary}

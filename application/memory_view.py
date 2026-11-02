"""记忆工作区：展示、人工审核及长期记录管理。"""
import hashlib

import streamlit as st
from pydantic import ValidationError

from application.agent_service import RunOptions
from memory.facts import FactConflictError
from memory.candidate_repository import REVIEWABLE_STATES


STATE_LABELS = {"pending": "待审核", "needs_review": "待审核", "failed": "处理失败",
    "not_configured": "等待配置", "stored": "已保存", "deduplicated": "已合并", "rejected": "已拒绝"}
REASONS = {"human_confirmation_required": "等待你的确认", "inferred_fact": "包含模型推测，请核对是否属实",
    "non_verbatim_fact": "提取内容经过概括，请对照原文", "missing_user_evidence": "未找到完整的用户原文证据",
    "unsupported_user_statement": "原文可能包含引用、假设或临时请求", "unverified_fact_key": "事实分类需要核对",
    "fact_conflict": "与已有事实存在冲突，请先编辑对应的长期记忆", "memory_forgotten": "关联记忆已删除",
    "missing_tool_evidence": "缺少对应工具记录", "non_verbatim_tool_evidence": "工具证据不完整",
    "unsupported_tool_outcome": "工具结果状态需要核对", "memory_tool_not_event_evidence": "记忆读写本身不作为经历",
    "memory_type_not_configured": "该记忆类型未启用", "human_approved": "由你确认保存", "human_rejected": "由你拒绝"}


def scope_key(session):
    return hashlib.sha256(repr(session.scope).encode()).hexdigest()[:16]


def notify(session, message):
    st.session_state["memory_notice"] = (scope_key(session), message)
    st.session_state.pop("search_report", None)


def show_notice(session):
    notice = st.session_state.pop("memory_notice", None)
    if notice and notice[0] == scope_key(session):
        st.success(notice[1])


def action_error(exc):
    if isinstance(exc, FactConflictError):
        st.warning("已有同类事实与这条候选不同。请在“长期记忆”中编辑已有事实，再处理这条候选。")
    elif isinstance(exc, ValidationError):
        st.warning("内容或重要程度格式不正确，请检查后重试。")
    elif isinstance(exc, ValueError):
        st.warning(str(exc))
    else:
        st.error(f"操作未完成（{type(exc).__name__}），请刷新后重试。")


def render_memory_item(service, session, item):
    version = hashlib.sha256(item["updated_at"].encode()).hexdigest()[:10]
    key = f"memory_{scope_key(session)}_{item['id']}_{version}"
    kind = item["memory_type"]
    with st.container(border=True):
        st.caption(("偏好与事实" if kind == "semantic" else "经历与事件") +
                   f" · 重要程度 {item['importance']:.0%} · 更新于 {item['updated_at'][:10]}")
        st.write(item["content"])
        with st.expander("编辑与管理"):
            st.caption(f"来源：{item.get('source') or '未标注'}")
            if item.get("metadata", {}).get("relations"):
                st.caption("修改正文会清除旧的关联关系，避免继续引用已过时的关系。")
            with st.form(key + "_edit"):
                content = st.text_area("记忆内容", value=item["content"], max_chars=20000, key=key + "_content")
                importance = st.slider("重要程度", 0.0, 1.0, float(item["importance"]), 0.05,
                                       key=key + "_importance", help="越重要的内容，在整理上下文时越值得保留。")
                if st.form_submit_button("保存修改", type="primary"):
                    try:
                        service.update_memory(session, item["id"], memory_type=kind, content=content,
                            importance=importance, expected_updated_at=item["updated_at"])
                        notify(session, "记忆已更新。索引变更已登记，可在高级设置中同步。")
                        st.rerun()
                    except (ValueError, RuntimeError) as exc:
                        action_error(exc)
            if kind == "semantic" and st.button("查看变更历史", key=key + "_history"):
                try:
                    history = service.history(session, item["id"])
                    for row in history:
                        st.json(row, expanded=False)
                except (ValueError, RuntimeError) as exc:
                    action_error(exc)
            with st.form(key + "_delete"):
                confirmed = st.checkbox("确认删除这条长期记忆", key=key + "_confirm")
                purge = st.checkbox("同时清除事实历史", key=key + "_purge") if kind == "semantic" else False
                st.caption("删除后不再召回这条记忆；关联轮次的候选会一并清理，其他已保存记忆保留。聊天原文仍保留，远端索引待同步清理。")
                if st.form_submit_button("删除记忆"):
                    if not confirmed:
                        st.warning("请先勾选确认删除。")
                    else:
                        try:
                            result = service.delete_memory(session, item["id"], memory_type=kind, purge_history=purge)
                            notify(session, "记忆已删除。" if result["found"] else "这条记忆已不存在。")
                            st.rerun()
                        except (ValueError, RuntimeError) as exc:
                            action_error(exc)


def render_candidate(service, session, row):
    candidate = row["candidate"]
    reviewable = row["state"] in REVIEWABLE_STATES
    key = f"candidate_{scope_key(session)}_{row['candidate_id']}"
    with st.container(border=True):
        kind = "偏好与事实" if candidate["kind"] == "semantic" else "经历与事件"
        st.caption(f"{STATE_LABELS.get(row['state'], row['state'])} · {kind}")
        st.write(candidate["content"])
        if row.get("reason"):
            st.caption(REASONS.get(row["reason"], "请核对内容与来源"))
        with st.expander("查看原文依据", expanded=reviewable):
            st.text(candidate["evidence_quote"])
            record = session.receipts.get(row.get("turn_id"))
            if record:
                st.caption("对应的用户消息")
                st.text(record.prompt)
            if candidate.get("fact_key"):
                st.caption("事实标识：" + candidate["fact_key"])
        if reviewable:
            with st.form(key + "_review"):
                content = st.text_area("确认后的记忆内容", value=candidate["content"], max_chars=20000,
                                       key=key + "_content")
                confirmed = st.checkbox("我已核对原文，同意将上述内容保存为长期记忆", key=key + "_confirm")
                left, right = st.columns(2)
                approve = left.form_submit_button("批准并保存", type="primary", use_container_width=True)
                reject = right.form_submit_button("拒绝", use_container_width=True)
                if approve or reject:
                    if approve and not confirmed:
                        st.warning("请核对原文并勾选确认后再保存。")
                    else:
                        try:
                            result = service.review_candidate(session, row["candidate_id"],
                                action="approve" if approve else "reject", content=content if approve else None)
                            state = STATE_LABELS.get(result["state"], result["state"])
                            notify(session, f"候选{state}。" if result["changed"] else f"这条候选已处理：{state}。")
                            st.rerun()
                        except (ValueError, RuntimeError) as exc:
                            action_error(exc)


def render_memory(service, session):
    st.subheader("记忆")
    st.caption("管理助手记住的偏好、事实和经历。长期记忆在同一用户的不同会话间共享。")
    key = scope_key(session)
    first, second, third = st.columns([2, 2, 1])
    current_only = first.checkbox("只看本次会话", key=f"current_only_{key}")
    limit = second.selectbox("每类加载条数", [10, 30, 100], index=1, key=f"memory_limit_{key}")
    third.button("刷新", key="refresh_memory", use_container_width=True)
    try:
        snapshot = service.inspect(session, limit=limit, current_session_only=current_only)
    except Exception as exc:
        action_error(exc)
        return
    memories = snapshot["memories"]
    pending = [row for row in snapshot["candidates"] if row["state"] in REVIEWABLE_STATES]
    metrics = st.columns(3)
    metrics[0].metric("已加载的事实", len(memories.get("semantic", [])))
    metrics[1].metric("已加载的经历", len(memories.get("episodic", [])))
    metrics[2].metric("待审核候选", len(pending))
    st.caption("以上为当前加载范围内的数量；候选最多加载 100 条，优先展示待审核内容。")
    view = st.radio("记忆视图", ["长期记忆", "候选审核", "近期对话", "索引状态"],
                    horizontal=True, label_visibility="collapsed", key="memory_view")
    if view == "长期记忆":
        col1, col2 = st.columns([1, 2])
        category = col1.selectbox("记忆类型", ["全部", "偏好与事实", "经历与事件"], key="memory_category")
        query = col2.text_input("搜索长期记忆", placeholder="输入关键词，搜索当前用户的全部长期记忆…", key=f"memory_filter_{key}").strip()
        names = {"全部": ("semantic", "episodic"), "偏好与事实": ("semantic",), "经历与事件": ("episodic",)}[category]
        if query:
            try:
                report = service.search(session, query, RunOptions(), current_session_only=current_only)
                if report["errors"]:
                    st.warning("部分类型的搜索未完成，请稍后重试。")
                groups = report["results"]
                items = [result["memory"] for name in names for result in groups.get(name, [])]
                st.caption("按原文关键词搜索全部长期记忆，每类最多返回 10 条。")
            except (ValueError, RuntimeError) as exc:
                action_error(exc)
                return
        else:
            items = [item for name in names for item in memories.get(name, [])]
        items.sort(key=lambda item: item["updated_at"], reverse=True)
        if not items:
            st.info("暂无匹配的长期记忆。可以在对话中要求助手记住，或在候选审核中确认保存。")
        for item in items:
            render_memory_item(service, session, item)
    elif view == "候选审核":
        st.caption("自动提取的内容先留在这里；批准前不会进入长期记忆。明确要求助手保存时，仍会通过工具直接保存。")
        show_done = st.checkbox("显示已处理候选", key=f"candidate_show_done_{key}")
        rows = snapshot["candidates"] if show_done else pending
        if not rows:
            st.info("当前没有待审核候选。在侧栏开启“自动提取记忆候选”，对话后可来这里确认。")
        for row in rows:
            render_candidate(service, session, row)
    elif view == "近期对话":
        st.caption("用于理解当前对话的临时上下文；需要重新开始时，可在侧栏清空近期对话。")
        items = memories.get("working", [])
        if not items:
            st.info("当前没有近期对话。")
        for item in items:
            with st.container(border=True):
                st.caption("你的消息" if item.get("metadata", {}).get("role") == "user" else "助手回复")
                st.write(item["content"])
    else:
        st.caption("记忆修改立即写入本地数据库；已登记的向量和关系索引任务可在侧栏高级设置中同步。")
        st.json(snapshot["indexes"], expanded=False)

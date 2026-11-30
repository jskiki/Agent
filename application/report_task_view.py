"""报告任务的输入、实际交付物、双层验收证据、断点续跑与人工审核界面。"""
from dataclasses import asdict
from uuid import uuid4

import streamlit as st

from application.memory_view import scope_key
from application.report_task import DocumentSelection, ReportTaskRequest, now
from application.run_progress import event_row


STATUS = {"passed": "业务完成", "needs_review": "待人工审核", "needs_input": "待补充或重新确认资料",
          "failed": "验收未通过"}

VERDICT_META = {
    "contradicted": ("❌ 与原文矛盾", "error"),
    "unsupported": ("⚠️ 原文未提及", "warning"),
    "uncited_claim": ("❓ 关键论断缺引用", "warning"),
    "weakly_supported": ("🟡 含推断待复核", "info"),
    "supported": ("✅ 原文支持", "success"),
}


def _render_semantic_audit(service, session, record, result, key):
    audit = result.get("semantic_audit")
    status = result["status"]
    if audit is None:
        if status == "needs_review" and st.button("运行第二层语义一致性核验", key=key + "-run-audit"):
            try:
                with st.spinner("正在对照原文逐条核验报告论断…"):
                    service.run_report_semantic_audit(session, record.turn_id, expected_id=result["id"])
                st.rerun()
            except Exception as exc:
                st.error(str(exc))
        return 0

    st.markdown("##### 第二层语义一致性核验（辅助人工审核）")
    if audit["status"] != "completed":
        st.warning(f"语义核验未完成（{audit.get('error_type') or audit['status']}）：{audit.get('message', '')}")
        if status == "needs_review" and st.button("重试语义一致性核验", key=key + "-retry-audit"):
            try:
                with st.spinner("正在重新核验…"):
                    service.run_report_semantic_audit(session, record.turn_id, expected_id=result["id"])
                st.rerun()
            except Exception as exc:
                st.error(str(exc))
        return 0

    counts = audit.get("counts") or {}
    contradicted = counts.get("contradicted", 0)
    unsupported = counts.get("unsupported", 0)
    uncited = counts.get("uncited_claim", 0)
    weak = counts.get("weakly_supported", 0)
    supported = counts.get("supported", 0)
    cols = st.columns(5)
    cols[0].metric("矛盾 ❌", contradicted)
    cols[1].metric("无依据 ⚠️", unsupported)
    cols[2].metric("缺引用 ❓", uncited)
    cols[3].metric("含推断 🟡", weak)
    cols[4].metric("原文支持 ✅", supported)
    caption = audit.get("message", "")
    if audit.get("discarded_items"):
        caption += f" · 已自动过滤 {audit['discarded_items']} 条未通过反幻觉校验的审稿输出。"
    st.caption(caption)

    audits = audit.get("audits") or []
    risky = [item for item in audits if item["verdict"] != "supported"]
    safe = [item for item in audits if item["verdict"] == "supported"]
    if risky:
        with st.expander(f"风险句与原文并排对照（{len(risky)} 条）", expanded=(contradicted + unsupported > 0)):
            for item in risky:
                label, level = VERDICT_META.get(item["verdict"], (item["verdict"], "info"))
                with st.container(border=True):
                    left, right = st.columns(2)
                    with left:
                        getattr(st, level)(f"{label} · 章节：{item['section']}")
                        st.markdown(item["claim_text"])
                        st.caption("审稿说明：" + item["reason"])
                    with right:
                        excerpts = item.get("evidence_excerpts") or []
                        if excerpts:
                            for ex in excerpts:
                                st.caption(f"{ex['citation']} {ex['filename']} · 版本 {ex['revision']} · "
                                           f"行 {ex['start_line']}–{ex['end_line']}")
                                st.text(ex["context_content"])
                        else:
                            st.caption("该句未标注可回查的原文引用编号。")
    if safe:
        with st.expander(f"已核对原文支持的论断（{len(safe)} 条）", expanded=False):
            for item in safe:
                st.markdown(f"- **[{item['section']}]** {item['claim_text']}")
                st.caption("说明：" + item["reason"])
    return contradicted


def render_task_result(service, session, record, options=None):
    key = scope_key(session) + "-report-" + record.turn_id
    with st.container(border=True):
        notice = st.session_state.pop(key + "-error", None)
        if notice:
            st.error(notice)
        st.markdown("**" + record.prompt[:100].replace("\n", " ") + "**")
        resolved_mode = (record.task or {}).get("resolved_mode", "single")
        mode_text = "Map-Reduce 多分片并发" if resolved_mode == "map_reduce" else "单轮阅读"
        st.caption(f"模式：{mode_text} · 执行状态：" + ("执行已结束" if record.state == "completed" else f"未完成（{record.state}）"))

        if record.map_stage:
            ms = record.map_stage
            reduce_label = {"direct": "直接汇总", "hierarchical": "分层章节汇总", "none": "未进入汇总"}.get(
                ms.get("reduce_mode", ""), ms.get("reduce_mode", ""))
            mcols = st.columns(4)
            mcols[0].metric("阅读分片", f"{ms.get('completed_shards', 0)}/{ms.get('total_shards', 0)}")
            mcols[1].metric("复用分片", ms.get("reused_shards", 0))
            mcols[2].metric("核验证据卡", ms.get("evidence_count", 0))
            mcols[3].metric("汇总模式", reduce_label)
            if ms.get("total_tokens"):
                st.caption(f"流水线累计 Token：{ms['total_tokens']}（输入 {ms.get('prompt_tokens', 0)} / 输出 {ms.get('completion_tokens', 0)}）")

        result = record.verification
        can_resume = (
            resolved_mode == "map_reduce"
            and record.state != "running"
            and (result is None or result["status"] not in ("passed", "needs_review"))
        )
        if can_resume:
            if st.button("从断点继续执行（复用已完成分片）", key=key + "-resume", type="primary"):
                try:
                    with st.status("正在从断点继续执行 Map-Reduce 报告任务…", expanded=True):
                        timeline, text = st.empty(), st.empty()
                        rows, parts = [], []

                        def progress(event):
                            rows.append(event_row(asdict(event)))
                            timeline.dataframe(rows, hide_index=True)

                        def delta(value):
                            parts.append(value)
                            text.markdown("".join(parts))

                        stream = bool(options.stream) if options is not None else False
                        service.resume_report_task(
                            session, record.turn_id, stream=stream,
                            on_event=progress, on_text=delta if stream else None,
                        )
                    st.rerun()
                except Exception as exc:
                    st.error("续跑未能完成：" + str(exc))

        if result is None:
            st.warning("任务曾被中断，尚无验收结果；如为 Map-Reduce 任务可从断点继续，否则请新建任务。")
            return
        status = result["status"]
        display = st.success if status == "passed" else st.info if status == "needs_review" else st.warning
        display(STATUS.get(status, status) + "：" + result["message"])
        st.caption("验收时间：" + result["checked_at"])
        st.dataframe([{"检查项": row["message"], "状态": "通过" if row["status"] == "passed" else "未通过",
                       "对象": row["evidence"].get("title") or row["evidence"].get("filename") or row["code"]}
                      for row in result["checks"]], hide_index=True)

        contradicted_count = _render_semantic_audit(service, session, record, result, key)

        with st.expander("任务要求与验收证据"):
            st.json(record.task)
            st.json(result)
        with st.expander(f"核对原文与证据卡（{len(record.sources)} 条）"):
            for source in record.sources:
                section = f" · 章节 {source['heading']}" if source.get("heading") else ""
                st.text(f"{source['citation']} {source['filename']} · 版本 {source['revision']} · "
                        f"行 {source['start_line']}–{source['end_line']}{section}")
                st.text(source["content"])
        if result.get("report"):
            st.caption("交付文件：" + result["report"]["filename"])
            if st.button("加载并复核报告", key=key + "-load"):
                try:
                    payload = service.report_task_download(session, record.turn_id, expected_id=result["id"])
                    st.session_state[key + "-preview"] = (record.verification["id"], payload, now())
                except Exception as exc:
                    st.session_state.pop(key + "-preview", None)
                    st.session_state[key + "-error"] = str(exc)
                    st.rerun()
            preview = st.session_state.get(key + "-preview")
            if preview and preview[0] == record.verification["id"]:
                with st.expander("报告正文", expanded=True):
                    st.text(preview[1].decode("utf-8"))
                st.download_button("下载报告（" + STATUS.get(status, status) + "）", data=preview[1],
                    file_name=result["report"]["filename"], mime="text/markdown", key=key + "-download")
                st.caption("下载内容是已验证的文件快照，复核时间：" + preview[2])
        if status == "needs_review":
            with st.form(key + "-review-" + result["id"]):
                if contradicted_count:
                    st.warning(f"语义核验发现 {contradicted_count} 条与原文矛盾的风险句，请先核对上方并排对照后再决定批准或退回。")
                checked = st.checkbox("我已核对报告的分析结论与原文，确认满足任务要求")
                risk_ack = (
                    st.checkbox("我已逐条复核上述标红矛盾项并确认处理")
                    if contradicted_count else True
                )
                comment = st.text_area("审核意见（拒绝时必填）", max_chars=2000)
                approved = st.form_submit_button("确认验收通过")
                rejected = st.form_submit_button("退回修改")
            if approved or rejected:
                if approved and (not checked or not risk_ack):
                    st.error("请先完成原文及风险项复核并勾选全部确认框")
                    return
                try:
                    service.review_report_task(session, record.turn_id, expected_id=result["id"],
                        action="approve" if approved else "reject", comment=comment)
                    st.rerun()
                except Exception as exc:
                    st.error(str(exc))
        if st.button("重新验收（需重新人工审核）", key=key + "-recheck"):
            try:
                service.recheck_report_task(session, record.turn_id, expected_id=result["id"])
                st.rerun()
            except Exception as exc:
                st.error(str(exc))
        if record.task_reviews:
            with st.expander("审核记录"):
                st.json(record.task_reviews)


def render_report_tasks(service, session, options):
    st.subheader("资料分析与报告交付")
    st.caption("选择资料并明确要求。≤5 份且 ≤24,000 字符自动走单轮阅读；超出后自动切换 Map-Reduce 多分片并发流水线（最多 20 份、300,000 字符）。")
    key = scope_key(session) + "-report-task"
    documents = service.documents(session)
    lookup = {row["id"]: row for row in documents}
    selected = st.multiselect("选择分析资料（最多 20 份，显示最近 100 份）", list(lookup),
        format_func=lambda identity: lookup[identity]["filename"] + " · 版本 " + str(lookup[identity]["revision"]),
        max_selections=20, key=key + "-documents")
    if not documents:
        st.info("先到“知识库”导入 UTF-8 TXT 或 Markdown 资料。")
    with st.form(key + "-create"):
        objective = st.text_area("分析要求", placeholder="例如：比较两份方案的差异，分析风险并提出建议。", max_chars=6000)
        sections = st.text_area("必需章节（每行一个，可修改）", value="差异\n风险\n建议", max_chars=1500)
        filename = st.text_input("交付文件名", value="分析报告.md", max_chars=100)
        col_mode, col_audit = st.columns([2, 1])
        mode_labels = {
            "自动（按规模切换单轮 / Map-Reduce）": "auto",
            "Map-Reduce 多分片并发（最高 30 万字符）": "map_reduce",
            "单轮阅读（最多 5 份且 2.4 万字符）": "single",
        }
        chosen_mode = col_mode.selectbox("执行模式", list(mode_labels), key=key + "-mode")
        semantic_audit = col_audit.checkbox(
            "启用第二层语义一致性核验", value=True, key=key + "-semantic-audit",
            help="第一层硬验收通过后，调用独立审稿模型逐条对照原文标出矛盾、无依据和缺引用论断；不替代人工终审。",
        )
        selections = []
        with st.expander("必读行范围（默认全文，Map-Reduce 合计最多 300,000 字符）"):
            for identity in selected:
                st.text(lookup[identity]["filename"])
                start = st.number_input("起始行", min_value=1, value=1, step=1, key=key + identity + "-start")
                end = st.number_input("结束行（0 表示文末）", min_value=0, value=0, step=1, key=key + identity + "-end")
                selections.append((identity, start, end))
        st.caption("所选资料版本、必读范围、分片和章节会在执行前固定；代码硬验收与可选语义核验通过后进入人工审核。")
        submitted = st.form_submit_button("生成并验收报告", disabled=not selected)
    if submitted:
        try:
            request = ReportTaskRequest(
                objective=objective,
                documents=tuple(DocumentSelection(document_id=identity, start_line=start, end_line=end or None)
                                for identity, start, end in selections),
                required_sections=tuple(sections.splitlines()), filename=filename,
                execution_mode=mode_labels[chosen_mode], semantic_audit=semantic_audit,
            )
            pending_key = key + "-pending"
            serialized = request.model_dump_json()
            pending = st.session_state.get(pending_key)
            if pending is None or pending["request"] != serialized:
                pending = {"turn_id": str(uuid4()), "request": serialized}
                st.session_state[pending_key] = pending
            with st.status("正在执行资料分析与验收…", expanded=True):
                timeline, text = st.empty(), st.empty()
                rows, parts = [], []

                def progress(event):
                    rows.append(event_row(asdict(event)))
                    timeline.dataframe(rows, hide_index=True)

                def delta(value):
                    parts.append(value)
                    text.markdown("".join(parts))

                service.run_report_task(session, request, turn_id=pending["turn_id"], stream=options.stream,
                                        on_event=progress, on_text=delta if options.stream else None)
            st.session_state.pop(pending_key, None)
            st.rerun()
        except Exception as exc:
            st.error("任务未能提交或完成：" + str(exc))
    records = [record for record in reversed(session.turns) if record.task is not None]
    if records:
        st.divider()
        st.write("本会话的报告任务")
        for record in records:
            render_task_result(service, session, record, options=options)

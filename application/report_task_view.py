"""报告任务的输入、实际交付物、验收证据和人工审核界面。"""
from uuid import uuid4

import streamlit as st

from application.memory_view import scope_key
from application.report_task import DocumentSelection, ReportTaskRequest, now
from application.run_progress import event_row
from dataclasses import asdict


STATUS = {"passed": "业务完成", "needs_review": "待人工审核", "needs_input": "待补充或重新确认资料",
          "failed": "验收未通过"}


def render_task_result(service, session, record):
    key = scope_key(session) + "-report-" + record.turn_id
    with st.container(border=True):
        notice = st.session_state.pop(key + "-error", None)
        if notice:
            st.error(notice)
        st.markdown("**" + record.prompt[:100].replace("\n", " ") + "**")
        st.caption("执行状态：" + ("执行已结束" if record.state == "completed" else "执行未完成"))
        result = record.verification
        if result is None:
            st.warning("任务曾被中断，尚无验收结果；请新建任务，页面不会自动续跑。")
            return
        status = result["status"]
        display = st.success if status == "passed" else st.info if status == "needs_review" else st.warning
        display(STATUS.get(status, status) + "：" + result["message"])
        st.caption("验收时间：" + result["checked_at"])
        st.dataframe([{"检查项": row["message"], "状态": "通过" if row["status"] == "passed" else "未通过",
                       "对象": row["evidence"].get("title") or row["evidence"].get("filename") or row["code"]}
                      for row in result["checks"]], hide_index=True)
        with st.expander("任务要求与验收证据"):
            st.json(record.task)
            st.json(result)
        with st.expander("核对原文"):
            for source in record.sources:
                st.text(f"{source['citation']} {source['filename']} · 版本 {source['revision']} · "
                        f"行 {source['start_line']}–{source['end_line']}")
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
                checked = st.checkbox("我已核对报告的分析结论与原文，确认满足任务要求")
                comment = st.text_area("审核意见（拒绝时必填）", max_chars=2000)
                approved = st.form_submit_button("确认验收通过")
                rejected = st.form_submit_button("退回修改")
            if approved or rejected:
                if approved and not checked:
                    st.error("请先核对原文并勾选确认")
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
    st.caption("选择资料并明确要求。代码检查文件、章节、出处及阅读范围，分析结论由你审核。")
    key = scope_key(session) + "-report-task"
    documents = service.documents(session)
    lookup = {row["id"]: row for row in documents}
    selected = st.multiselect("选择分析资料（最多 5 份，显示最近 100 份）", list(lookup),
        format_func=lambda identity: lookup[identity]["filename"] + " · 版本 " + str(lookup[identity]["revision"]),
        max_selections=5, key=key + "-documents")
    if not documents:
        st.info("先到“知识库”导入 UTF-8 TXT 或 Markdown 资料。")
    with st.form(key + "-create"):
        objective = st.text_area("分析要求", placeholder="例如：比较两份方案的差异，分析风险并提出建议。", max_chars=6000)
        sections = st.text_area("必需章节（每行一个，可修改）", value="差异\n风险\n建议", max_chars=1500)
        filename = st.text_input("交付文件名", value="分析报告.md", max_chars=100)
        selections = []
        with st.expander("必读行范围（默认全文，合计最多 24,000 字符）"):
            for identity in selected:
                st.text(lookup[identity]["filename"])
                start = st.number_input("起始行", min_value=1, value=1, step=1, key=key + identity + "-start")
                end = st.number_input("结束行（0 表示文末）", min_value=0, value=0, step=1, key=key + identity + "-end")
                selections.append((identity, start, end))
        st.caption("所选资料版本、必读范围和章节会在执行前固定；代码检查通过后进入人工审核。")
        submitted = st.form_submit_button("生成并验收报告", disabled=not selected)
    if submitted:
        try:
            request = ReportTaskRequest(objective=objective,
                documents=tuple(DocumentSelection(document_id=identity, start_line=start, end_line=end or None)
                                for identity, start, end in selections),
                required_sections=tuple(sections.splitlines()), filename=filename)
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
            render_task_result(service, session, record)

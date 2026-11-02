"""个人知识助手：python -m streamlit run app.py。"""

from dataclasses import asdict
from uuid import uuid4

import streamlit as st

from rag import RAGInputError
from application.run_progress import event_row
from application.memory_view import render_memory, scope_key, show_notice
from application.report_task_view import render_report_tasks

from application.agent_service import (
    AcceptanceWorkspace, AgentService, RunOptions,
)


def show_error(error_type):
    st.error(f"操作失败（{error_type}）。检查 .env 中的模型/数据库配置和服务是否可用。")


def render_turn(record):
    with st.chat_message("user"):
        st.markdown(record.prompt)
    with st.chat_message("assistant"):
        if record.answer is not None:
            st.markdown(record.answer)
            if record.state == "failed":
                show_error(record.error_type)
        elif record.state == "failed":
            show_error(record.error_type)
            st.caption("本轮可能已执行部分工具；可查看详情确认。页面不会自动重试。")
        elif record.state in ("incomplete", "step_limit", "tool_limit", "context_limit", "timed_out", "cancelled"):
            descriptions = {"step_limit": "已达到模型调用次数上限", "tool_limit": "已达到工具调用次数上限",
                            "context_limit": "已达到上下文大小上限", "timed_out": "本轮执行超时",
                            "cancelled": "本轮已取消", "incomplete": "指定文档范围尚未读完"}
            st.warning(descriptions[record.state])
            st.caption("本轮可能已执行部分工具；详情保留执行记录，页面不会自动重试。")
        else:
            st.warning("本轮未完成或曾被中断，请先查看记忆记录，再决定是否重新提问。")
        st.caption(f"轮次 {record.turn_id} · {record.elapsed_seconds:.2f} 秒")
        if record.task is not None:
            labels = {"passed": "业务完成", "needs_review": "待人工审核", "needs_input": "待补充或重新确认资料",
                      "failed": "验收未通过"}
            state = record.verification["status"] if record.verification else "未验收"
            st.info("报告任务：" + labels.get(state, state) + "。详情与审核请进入“报告任务”。")
        if record.initialization_errors:
            st.warning("部分索引未能初始化，本轮使用可用的记忆服务。")
        for report in record.rag_reports:
            if report["errors"]:
                st.warning("本轮文档检索存在失败或降级：" + str(report["errors"]))
            if report["pending_jobs"]:
                st.warning("本轮查询时有文档向量待同步，检索结果可能不完整。")
        if record.unknown_citations:
            st.warning("回答包含无法对应实际检索结果的引用：" + "、".join(record.unknown_citations))
        for report in record.reports:
            display = st.info if record.task is not None else st.success
            display(f"报告已保存：{report['filename']}（{report['size_bytes']} 字节）")
            st.text(report["path"])
        for progress in record.reading_progress:
            if progress["state"] not in ("complete", "superseded"):
                st.warning(f"文档未读完：{progress['filename']} · 版本 {progress['revision']} · "
                           f"行 {progress['start_line']}–{progress['end_line']} · "
                           f"已读 {progress['read_chars']}/{progress['total_chars']} 字符；"
                           f"续读偏移 {progress['next_offset']}（{progress['error'] or progress['state']}）。")
        if record.sources:
            with st.expander("本轮文档来源"):
                for source in record.sources:
                    state = "回答已引用" if source["cited"] else (
                        "已读取" if source["retrieval_method"] == "document_read" else "已检索")
                    st.text(f"{source['citation']} {source['filename']} · 行 {source['start_line']}–{source['end_line']} · {state}")
                    st.text(f"来源：{source['source']} · 版本 {source['revision']}")
                    st.caption(f"检索方式：{source['retrieval_method']}")
                    if source["heading"]:
                        st.text(source["heading"])
                    st.text(source["content"])
                    if source["excerpt_truncated"]:
                        st.caption("这是所选范围的部分原文。" if source["retrieval_method"] == "document_read"
                                   else "这是该分块的部分片段。")
        if record.events:
            with st.expander("执行过程", expanded=record.state != "completed"):
                st.dataframe([event_row(event) for event in record.events], hide_index=True)
        if record.callback_errors:
            st.warning(f"本轮有 {record.callback_errors} 次进度回调失败，执行结果与工具收据已保留。")
        with st.expander("查看本轮详情"):
            st.write("实际工具调用")
            if record.observations:
                st.json(record.observations)
            else:
                st.caption("本轮没有执行已注册工具。")
            st.write("回答前召回（工具修改记忆后可能刷新）")
            if record.recall is not None:
                st.json(record.recall)
            else:
                st.caption("自动召回未执行。")
            st.write("回答后候选整理")
            if record.consolidation is not None:
                st.json(record.consolidation)
            else:
                st.caption("本轮未执行自动整理；显式 memory 工具保存仍可生效。")
            st.json({"state": record.state, "context_chars": record.context_chars,
                     "options": asdict(record.options), "error_type": record.error_type,
                     "initialization_errors": record.initialization_errors})


def render_documents(service, session, options):
    st.subheader("知识库")
    st.caption("支持 UTF-8 TXT、Markdown（单文件最多 5 MiB）。文档按用户保存，跨同用户会话可用。")
    uploads = st.file_uploader("选择文档", type=["txt", "md"], accept_multiple_files=True, key="rag_uploads")
    if st.button("导入文档", key="rag_ingest", disabled=not uploads):
        for upload in uploads:
            try:
                report = service.ingest_document(session, upload.getvalue(), filename=upload.name)
                statuses = {"created": "已导入", "updated": "已更新", "skipped": "内容未变化，已跳过"}
                st.success(f"{upload.name}：{statuses[report['status']]}，{report['chunks']} 个分块")
            except RAGInputError as exc:
                st.error(str(exc))
            except Exception as exc:
                show_error(type(exc).__name__)
    try:
        documents = service.documents(session)
    except Exception as exc:
        show_error(type(exc).__name__)
        return
    if documents:
        st.dataframe([{key: doc[key] for key in ("filename", "source", "revision", "chunks")} for doc in documents],
                     hide_index=True)
        st.caption("显示最近最多 100 份文档。相同来源重复导入不建新文档；内容修改后替换旧分块。")
        with st.expander("删除文档"):
            st.caption("删除后不会再出现在查询结果中；远端向量在下一次同步时清理。")
            document_id = st.selectbox("选择文档", [doc["id"] for doc in documents],
                format_func=lambda value: next(doc["filename"] for doc in documents if doc["id"] == value),
                key="rag_delete_id")
            if st.button("删除所选文档", key="rag_delete"):
                try:
                    service.delete_document(session, document_id)
                    st.rerun()
                except Exception as exc:
                    show_error(type(exc).__name__)
    else:
        st.info("当前用户尚未导入文档。")
    with st.form("rag_search"):
        query = st.text_input("搜索你的资料", key="rag_query")
        submitted = st.form_submit_button("搜索资料")
    if submitted:
        try:
            report = service.retrieve_documents(session,query,mode=options.rag_mode)
            results = report["hits"]
            if report["errors"]:
                st.warning("部分检索未完成：" + str(report["errors"]))
            if report["pending_jobs"]:
                st.warning("部分文档待同步，请点击“同步文档向量”后再查询。")
            if not results and not report["errors"]:
                st.info("知识库中未找到相关片段。")
            for hit in results:
                with st.expander(f"{hit['filename']} · 行 {hit['start_line']}–{hit['end_line']}", expanded=True):
                    st.text(hit["source"])
                    st.caption(f"检索方式：{hit['retrieval_method']}")
                    if hit["heading"]:
                        st.text(hit["heading"])
                    st.text(hit["content"])
        except RAGInputError as exc:
            st.warning(str(exc))
        except Exception as exc:
            show_error(type(exc).__name__)
    if st.button("同步文档向量",key="rag_sync",disabled=options.rag_mode == "lexical"):
        try:
            report = service.sync_document_vectors(session)
            if report.get("errors") or report["failed"]:
                st.warning("本批同步存在失败，任务已保留；服务恢复后可重试。")
            st.json(report)
        except Exception as exc:
            show_error(type(exc).__name__)
    with st.expander("文档向量同步状态"):
        try:
            st.json(service.document_index_status(session))
        except Exception as exc:
            show_error(type(exc).__name__)
    st.caption("导入只保存本地正文。语义及组合检索和向量同步会连接 Embedding/Qdrant；切换模式不自动同步。文档问答会调用回答模型。")


def reset_workspace_view():
    for name in ("search_report", "sync_report", "memory_notice"):
        st.session_state.pop(name, None)


def render_sidebar(workspace, service):
    with st.sidebar:
        st.header("我的工作区")
        session = workspace.active
        session.refresh()
        st.caption(f"当前用户 · {session.scope.user_id}")
        if st.button("＋ 新建对话", key="new_session", type="primary", use_container_width=True):
            workspace.activate(session.scope.user_id, db_path=session.scope.db_path)
            reset_workspace_view()
            st.rerun()
        history = workspace.history(session.scope.user_id, session.scope.db_path)
        by_id = {row["session_id"]: row for row in history}
        choices = list(by_id)
        if session.scope.session_id not in by_id:
            choices.insert(0, session.scope.session_id)
        selected = st.selectbox("历史对话", choices, index=choices.index(session.scope.session_id),
            key="history_" + scope_key(session),
            format_func=lambda value: (f"{by_id[value]['title'][:28]} · {by_id[value]['turn_count']} 轮"
                                       if value in by_id else "新的对话"))
        if st.button("打开对话", key="restore_session", use_container_width=True):
            workspace.activate(session.scope.user_id, selected, session.scope.db_path)
            reset_workspace_view()
            st.rerun()
        st.divider()
        st.subheader("助手偏好")
        recall = st.toggle("参考长期记忆", value=True, key="auto_recall", help="回答前寻找与你的问题相关的记忆。")
        extract = st.toggle("自动提取记忆候选", key="auto_write", help="对话后提出候选，等待你在记忆页面确认。会增加一次模型请求。")
        rag = st.toggle("使用文档知识库", key="rag_enabled")
        stream = st.toggle("流式显示回答", value=True, key="stream_enabled")
        with st.expander("高级设置"):
            modes = {"关键词": "lexical", "语义": "vector", "组合": "hybrid"}
            mode = st.selectbox("文档检索方式", list(modes), key="rag_mode")
            vectors = st.checkbox("记忆向量检索 · Qdrant", key="vectors")
            graph = st.checkbox("记忆关系检索 · Neo4j", key="graph")
            shell = st.checkbox("允许本地 Shell 命令", key="shell_enabled")
            if shell:
                st.caption("命令以当前进程权限运行，可访问本机文件和网络。")
            options = RunOptions(vectors=vectors, graph=graph, auto_recall=recall, auto_write=extract,
                                 rag=rag, rag_mode=modes[mode], shell=shell, stream=stream)
            st.caption("远端索引在查询或同步时连接；本地记忆管理无需连接模型或远端服务。")
            if st.button("同步记忆索引", key="sync_indexes", disabled=not (vectors or graph), use_container_width=True):
                try:
                    with st.spinner("正在同步…"):
                        st.session_state.sync_report = service.sync_indexes(session, options)
                except Exception as exc:
                    show_error(type(exc).__name__)
            if "sync_report" in st.session_state:
                sync_report = st.session_state.sync_report
                states = {row["state"] for row in sync_report["indexes"].values()}
                if "busy" in states:
                    st.info("部分索引目标正在同步，请稍后重试；待处理任务已保留。")
                if states.intersection({"error", "partial_failure"}) or sync_report["initialization_errors"]:
                    st.warning("部分索引未能同步，待处理任务已保留。")
                elif "pending" in states:
                    st.info("本批已处理，仍有待同步任务，可稍后再次同步。")
                st.json(sync_report, expanded=False)
        with st.expander("用户与存储"):
            st.caption("本地用户 ID 用于分开存放数据，不是登录认证。")
            with st.form("session_form"):
                user_id = st.text_input("用户 ID", value=session.scope.user_id, key="user_id")
                session_id = st.text_input("会话 ID（留空新建）", key="session_id")
                db_path = st.text_input("数据库文件", value=session.scope.db_path, key="db_path")
                if st.form_submit_button("切换工作区"):
                    try:
                        workspace.activate(user_id, session_id.strip() or None, db_path)
                        reset_workspace_view()
                        st.rerun()
                    except Exception as exc:
                        show_error(type(exc).__name__)
            st.caption(f"会话：{session.scope.session_id}")
        with st.expander("清空近期对话"):
            with st.form("clear_recent_form"):
                confirmed = st.checkbox("确认清空当前对话及临时上下文", key="clear_recent_confirm")
                st.caption("长期记忆与候选仍会保留。")
                if st.form_submit_button("清空近期对话"):
                    if confirmed:
                        session.clear_recent()
                        reset_workspace_view()
                        st.rerun()
                    else:
                        st.warning("请先勾选确认。")
        st.caption("对话自动保存，可在下次打开时继续。")
        return session, options


def render_chat(service, session, options):
    st.subheader("对话")
    active = [label for enabled, label in ((options.auto_recall, "长期记忆"),
              (options.rag, "文档知识库"), (options.auto_write, "记忆候选")) if enabled]
    st.caption("本次启用：" + (" · ".join(active) if active else "普通对话"))
    if not session.turns:
        st.markdown("### 从一个问题开始")
        st.write("讨论你的资料，延续上次的想法，或告诉助手一条值得记住的偏好。")
        examples = st.columns(3)
        for column, title, text in zip(examples,
                ("记住偏好", "理解资料", "整理成果"),
                ("请记住：我喜欢先讲原理，再看代码示例。", "根据已导入的资料，解释这个项目的主要流程。", "比较这些资料的差异，整理一份带来源的总结。")):
            with column.container(border=True):
                st.markdown(f"**{title}**")
                st.caption(text)
    for record in session.turns:
        render_turn(record)
    prompt = st.chat_input("输入问题，或告诉助手你希望记住什么…", key="prompt")
    if not prompt:
        return
    with st.chat_message("user"):
        st.markdown(prompt)
    with st.chat_message("assistant"):
        answer_preview = st.empty()
    text_parts = []

    def show_text(delta):
        text_parts.append(delta)
        answer_preview.markdown("".join(text_parts) + " ▌")

    with st.status("正在准备回答…", expanded=False) as status:
        timeline = st.empty()
        rows = []

        def show_progress(event):
            if (event.kind in ("model_started", "model_failed", "reading_continuation")
                    or (event.kind == "model_completed" and event.details["requested_tools"])
                    or (event.kind == "run_finished" and event.details["status"] != "completed")):
                text_parts.clear()
                answer_preview.empty()
            row = event_row(asdict(event))
            rows.append(row)
            timeline.dataframe(rows, hide_index=True)
            label = row["阶段"] + ("：" + row["说明"] if row["说明"] else "")
            if event.kind == "run_finished":
                status.update(label=label, state="complete" if event.details["status"] == "completed" else "error")
            else:
                status.update(label=label)

        try:
            service.chat(session, prompt, options, turn_id=str(uuid4()), on_event=show_progress,
                         on_text=show_text if options.stream else None)
        except Exception as exc:
            answer_preview.empty()
            show_error(type(exc).__name__)
            st.stop()
    st.rerun()


def main():
    st.set_page_config(page_title="个人知识助手", page_icon="🧠", layout="wide")
    st.markdown("""<style>
        .block-container {max-width: 1180px; padding-top: 2rem; padding-bottom: 3rem;}
        [data-testid="stMetric"] {border: 1px solid rgba(128,128,128,.18); border-radius: 12px; padding: 16px;}
        [data-testid="stSidebar"] {border-right: 1px solid rgba(128,128,128,.12);}
        [data-testid="stChatMessage"] {border-radius: 12px;}
        [data-testid="stForm"] {border-radius: 12px;}
        @media (max-width: 640px) {.block-container {padding: 1.2rem .9rem 3rem;}}
    </style>""", unsafe_allow_html=True)
    if "acceptance_workspace" not in st.session_state:
        workspace = AcceptanceWorkspace()
        try:
            history = workspace.history("acceptance-user-a")
            workspace.activate("acceptance-user-a", history[0]["session_id"] if history else None)
        except Exception as exc:
            show_error(type(exc).__name__)
            st.stop()
        st.session_state.acceptance_workspace = workspace
    workspace = st.session_state.acceptance_workspace
    service = AgentService()
    try:
        session, options = render_sidebar(workspace, service)
    except Exception as exc:
        show_error(type(exc).__name__)
        st.stop()
    st.title("个人知识助手")
    st.caption("与你的资料对话，管理值得长期保留的信息。")
    view = st.radio("工作区", ["对话", "报告任务", "记忆", "知识库"], horizontal=True,
                    label_visibility="collapsed", key="workspace_view")
    st.divider()
    show_notice(session)
    if view == "对话":
        render_chat(service, session, options)
    elif view == "报告任务":
        render_report_tasks(service, session, options)
    elif view == "记忆":
        render_memory(service, session)
    else:
        render_documents(service, session, options)


if __name__ == "__main__":
    main()

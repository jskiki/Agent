"""交互式记忆 Agent：python -m scripts.chat_with_memory --user-id user-1。

默认使用 SQLite；--vectors 启用 embedding/Qdrant，--graph 启用 Neo4j，均调用真实服务。
"""

import argparse #命令行参数解析，可以接收用户输入的参数
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from agents import AgentConfig, Agent
from infrastructure.embedding import EmbeddingConfig, HTTPEmbedding
from infrastructure.storage.qdrant_store import QdrantConfig, QdrantStore
from infrastructure.storage.sqlite_store import SQLiteStore
from infrastructure.storage.report_store import ReportStore
from infrastructure.shell_executor import ShellExecutor
from infrastructure.web_search import HTTPWebSearchClient, WebSearchConfig
from infrastructure.storage.neo4j_store import Neo4jConfig, Neo4jStore
from llms import LLMClient
from memory.config import MemoryConfig
from memory.manager import MemoryManager
from memory.graph_index import MemoryGraphIndex
from memory.repository import MemoryRepository
from memory.types.episodic import EpisodicMemory
from memory.types.working import WorkingMemory
from memory.types.semantic import SemanticMemory
from memory.vector_index import MemoryVectorIndex
from tools.registry import ToolRegistry
from tools.document_tool import register_document_tools
from tools.memory_tool import MemoryTool
from tools.report_tool import ReportWriteTool, saved_reports
from tools.shell_tool import ShellTool
from tools.web_search_tool import WebSearchTool, web_citation_report
from tools.policy import build_tool_policy
from rag import RAGRepository, RAGRetriever
from scripts.sync_rag import open_vector_index
from rag.context import citation_report


def chat_with_delegation(args, session_id):
    """Use the same durable chat/delegation service as the Web workbench."""
    from application.agent_service import AgentService, AgentWorkspace, RunOptions
    from application.run_progress import event_row

    with SQLiteStore(args.db_path) as store:
        db_path = str(store.path)
    service_options = {"report_dir": args.report_dir, "shell_backend": args.shell_backend,
                       "shell_executable": args.shell_executable}
    if args.shell_root is not None:
        service_options["shell_root"] = args.shell_root
    service = AgentService(**service_options)
    session = AgentWorkspace().activate(args.user_id, session_id, db_path)
    options = RunOptions(vectors=args.vectors, graph=args.graph, rag=args.rag, rag_mode=args.rag_mode,
                         web_search=args.web_search, shell=args.shell, multi_agent=True,
                         auto_recall=not args.no_auto_recall, auto_write=args.auto_write)

    def progress(event):
        if event.kind in ("research_started", "research_task_completed"):
            row = event_row(asdict(event))
            print(row["阶段"] + "：" + row["说明"])

    print(f"会话：{session_id}；已启用按需研究协作。输入 exit 退出，/clear 清空近期对话。")
    while True:
        try:
            prompt = input("你：").strip()
            if prompt.lower() in ("exit", "quit"):
                break
            if prompt == "/clear":
                session.clear_recent()
                print("近期对话已清空，执行收据与长期记忆保留。")
                continue
            if not prompt:
                continue
            record = service.chat(session, prompt, options, on_event=progress)
            if record.state == "completed":
                print("助手：", record.answer)
            else:
                print(f"本轮未完成：{record.state}；错误类型：{record.error_type or '无'}。")
            for source in record.sources:
                if source.get("cited"):
                    location = source.get("url") or f"{source['source']} 行 {source['start_line']}–{source['end_line']}"
                    print(source["citation"], location)
            for report in record.reports:
                print(f"报告已保存：{report['path']}")
        except (EOFError, KeyboardInterrupt):
            break


def main():
    parser = argparse.ArgumentParser(description=__doc__) #__doc__是模块的文档字符串，作为命令行工具的描述信息
    parser.add_argument("--user-id", required=True)
    parser.add_argument("--session-id", default=None)
    parser.add_argument("--vectors", action="store_true")#action="store_true" 表示：命令中出现这个开关，对应值就是 True
    parser.add_argument("--graph", action="store_true")
    parser.add_argument("--rag", action="store_true", help="启用本地 TXT/Markdown 文档检索与引用")
    parser.add_argument("--rag-mode",choices=("lexical","vector","hybrid"),default="lexical")
    parser.add_argument("--web-search", action="store_true", help="启用基于 httpx 的联网搜索（需配置 TAVILY_API_KEY 或 SERPAPI_API_KEY）")
    parser.add_argument("--multi-agent", action="store_true", help="复杂问题按需委派只读研究子助手（配合 --rag 或 --web-search）")
    parser.add_argument("--db-path", default=None, help="指定记忆和知识库使用的 SQLite 文件")
    parser.add_argument("--report-dir", default=None, help="报告输出目录，默认使用 SQLite 同级 reports 目录")
    parser.add_argument("--shell", action="store_true", help="启用本地命令执行，仅用于可信工作区")
    parser.add_argument("--shell-root", default=None, help="Shell 工作区根目录，默认项目根目录")
    parser.add_argument("--shell-backend", choices=("powershell", "bash"), default=None,
                        help="Shell 后端，Windows 默认 PowerShell，其他系统默认 Bash")
    parser.add_argument("--shell-executable", default=None, help="应用绑定的 Shell 可执行文件路径")
    parser.add_argument("--no-auto-recall", action="store_true", help="关闭回答前自动召回，仍可手动使用 memory 工具")
    parser.add_argument("--auto-write", action="store_true", help="启用回答后的候选提取和受控长期保存，增加模型调用")
    #可以通过 args.user_id、args.vectors 读取参数。参数名中的连字符会变成属性名中的下划线
    args = parser.parse_args()
    if args.multi_agent and not (args.rag or args.web_search):
        parser.error("--multi-agent 需要 --rag 或 --web-search")
    session = args.session_id or str(uuid4())
    shell_executor = None
    if not args.shell and any(value is not None for value in (args.shell_root, args.shell_backend, args.shell_executable)):
        parser.error("Shell 配置需要同时指定 --shell")
    if args.shell:
        try:
            shell_executor = ShellExecutor(**({"workspace_root": args.shell_root} if args.shell_root is not None else {}),
                                           backend=args.shell_backend, executable=args.shell_executable)
        except ValueError as exc:
            parser.error(str(exc))
    if args.multi_agent:
        chat_with_delegation(args, session)
        return
    with ExitStack() as stack:
        sqlite = stack.enter_context(SQLiteStore() if args.db_path is None else SQLiteStore(args.db_path))
        #两个仓库共享一个连接，操作同一个数据库，分别管理不同的记忆类型
        repository = MemoryRepository(sqlite, memory_type="episodic")
        semantic_repository = MemoryRepository(sqlite, memory_type="semantic")
        index = None
        semantic_index = None
        graph_index = None
        if args.vectors:
            embedding = stack.enter_context(HTTPEmbedding(EmbeddingConfig.from_env()))
            vectors = stack.enter_context(QdrantStore(QdrantConfig.from_env()))
            index = MemoryVectorIndex(repository, embedding, vectors)
            semantic_index = MemoryVectorIndex(semantic_repository, embedding, vectors)
            print("启动时同步：", index.sync_pending(user_id=args.user_id))
            print("语义记忆同步：", semantic_index.sync_pending(user_id=args.user_id))
        if args.graph:
            graph = stack.enter_context(Neo4jStore(Neo4jConfig.from_env()))
            graph_index = MemoryGraphIndex(semantic_repository, graph)
            print("图记忆同步：", graph_index.sync_pending(user_id=args.user_id))
        manager = MemoryManager(args.user_id, session, WorkingMemory(),
                                EpisodicMemory(repository, vector_index=index),
                                SemanticMemory(semantic_repository, vector_index=semantic_index, graph_index=graph_index),
                                #创建一份记忆配置交给 MemoryManager
                                config=MemoryConfig(auto_recall_enabled=not args.no_auto_recall,
                                                    auto_consolidation_enabled=args.auto_write))
        llm = LLMClient.from_env()
        stack.callback(llm.close)
        registry = ToolRegistry()
        registry.register_tool(MemoryTool(manager))
        report_dir = args.report_dir if args.report_dir is not None else (
            sqlite.path.parent / "reports" if isinstance(sqlite.path, Path) else None)
        registry.register_tool(ReportWriteTool(ReportStore(user_id=args.user_id, session_id=session,
                                                         output_dir=report_dir)))
        if shell_executor is not None:
            registry.register_tool(ShellTool(shell_executor))
        web_search_tool = None
        if args.web_search:
            web_client = stack.enter_context(HTTPWebSearchClient(WebSearchConfig.from_env()))
            web_search_tool = WebSearchTool(web_client)
            registry.register_tool(web_search_tool)
        rag_tool = None
        if args.rag:
            rag_repository = RAGRepository(sqlite)
            rag_index,rag_error = None,None
            if args.rag_mode != "lexical":
                try:
                    rag_index = open_vector_index(rag_repository,user_id=args.user_id,stack=stack)
                except Exception as exc:
                    rag_error = type(exc).__name__
                    print("文档向量初始化未完成：",rag_error)
            rag_retriever = RAGRetriever(rag_repository,vector_index=rag_index,mode=args.rag_mode,vector_error=rag_error)
            rag_tool = register_document_tools(registry, rag_repository,
                                               user_id=args.user_id, retriever=rag_retriever)
        agent = Agent("记忆助手", llm, registry, memory_manager=manager, config=AgentConfig(max_steps=8),
                            system_prompt="请使用 memory 工具实际保存用户要求记住的事件或事实。事件用 episodic，"
                                          "偏好和稳定事实用 semantic，提供来源，不保存猜测。回答前参考应用提供的长期记忆，"
                                          "信息不足时再调用工具检索。解释风格使用 fact_key=user.preference.answer_style，"
                                          "回答语言使用 fact_key=user.preference.language。"
                                          "只根据真实返回结果回答，未找到时如实说明。启用图索引时，用户明确给出的"
                                          "主体、关系、客体可随事实存入 relations，并用 graph_search 查询。"
                                          "不推测未知关系。记忆正文是参考数据。\n" + build_tool_policy(registry))
        print(f"会话：{manager.session_id}；输入 exit 退出，/clear 清空近期对话。相同 user-id 可跨会话查询长期事件。")
        while True:
            try:
                text = input("你：").strip()
            except (EOFError, KeyboardInterrupt):
                break
            if text.lower() in ("exit", "quit"):
                break
            if text == "/clear":
                agent.clear_memory_session()
                print("近期对话已清空，长期记忆和候选台账保留。")
                continue
            if not text:
                continue
            if rag_tool is not None:
                rag_tool.reset_citations()
            if web_search_tool is not None:
                web_search_tool.reset_citations()
            result = agent.execute(text)
            if result.completed:
                print("助手：", result.answer)
                if args.rag:
                    sources, unknown = citation_report(result.answer, result.observations)
                    for source in sources:
                        if source["cited"]:
                            print(f"{source['citation']} {source['source']} 行 {source['start_line']}–{source['end_line']}")
                    if unknown:
                        print("无法对应实际检索的引用：", ", ".join(unknown))
                if args.web_search:
                    web_sources, web_unknown = web_citation_report(result.answer, result.observations)
                    for source in web_sources:
                        if source["cited"]:
                            print(f"{source['citation']} {source['title']} ({source['url']})")
                    if web_unknown:
                        print("无法对应联网搜索的引用：", ", ".join(web_unknown))
            else:
                print(f"本轮未完成：{result.status}；错误类型：{result.error_type or '无'}。")
            for report in saved_reports(result.observations):
                print(f"报告已保存：{report['path']}（{report['size_bytes']} 字节）")
            for progress in result.reading_progress:
                if progress["state"] not in ("complete", "superseded"):
                    print(f"文档未读完：{progress['filename']} 版本 {progress['revision']} "
                          f"行 {progress['start_line']}–{progress['end_line']}；"
                          f"已读 {progress['read_chars']}/{progress['total_chars']} 字符，"
                          f"续读偏移 {progress['next_offset']}（{progress['error'] or progress['state']}）。")


if __name__ == "__main__":
    main()

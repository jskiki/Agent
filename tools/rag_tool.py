"""把文档检索能力包装成模型可以调用的工具，工具名是 rag_search"""
from rag.context import render_results
from rag.repository import RAGRepository
from rag.retriever import RAGRetriever
from tools.base import Tool, ToolParameter


class RAGTool(Tool):
    #绑定检索依赖和用户范围，repository:文档仓库，user_id:当前工具允许检索哪个用户的文档，retriever:检索服务，协调关键词、向量或组合检索,strict:是否导出严格模式工具定义,citation_labels:保存片段与 [R1] 等引用编号的对应关系
    def __init__(self, repository: RAGRepository, *, user_id: str, retriever: RAGRetriever | None = None,
                 strict: bool = False, citation_labels: dict[str, str] | None = None):
        super().__init__("rag_search", "检索当前用户导入的 TXT/Markdown 知识库，返回片段和来源引用编号。"
                         "适合主题问答和寻找文档证据，不搜索本机源码；已知 ID 核对原文时使用原文阅读工具。"
                         "查询使用文档关键词，中文和英文均可；未命中时不能编造文档依据。", strict=strict)
        self.repository = repository
        self.retriever = retriever or RAGRetriever(repository)
        if self.retriever.repository is not repository:
            raise ValueError("RAG tool and retriever must share a repository")
        self._user_id = repository._user(user_id)
        self._labels = {} if citation_labels is None else citation_labels

    #清空引用编号表，这个编号用于把模型回答中的结论，与实际检索到的文档片段对应起来，方便查看依据
    def reset_citations(self):
        """Start a new turn when reusing this tool in an interactive session."""
        self._labels.clear()

    #声明模型可以传哪些参数
    def get_parameters(self):
        return [ToolParameter(name="query", type="string", description="文档关键词或问题",
                              json_schema={"type": "string", "minLength": 1,
                                           "maxLength": self.repository.config.max_query_chars}),
                ToolParameter(name="limit", type="integer", description="片段数量，1 到 10", required=False,
                              default=self.repository.config.search_limit,
                              json_schema={"type": "integer", "minimum": 1, "maximum": 10}),
                ToolParameter(name="document_id", type="string", description="可选：仅检索指定文档 ID", required=False,
                              json_schema={"type": "string", "minLength": 1})]
    #执行检索并整理反馈
    def run(self, parameters):
        if not isinstance(parameters, dict) or set(parameters) - {"query", "limit", "document_id"}:
            raise ValueError("Unsupported RAG arguments")
        report = self.retriever.search(parameters.get("query"), user_id=self._user_id,
            limit=parameters.get("limit"), document_id=parameters.get("document_id"))
        return render_results(report.hits, self._labels, self.repository.config, query=parameters["query"],
            mode=report.mode, errors=report.errors, degraded=report.degraded, pending_jobs=report.pending_jobs)

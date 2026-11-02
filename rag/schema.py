"""Document, chunk, and search metadata independent of memory records."""
from dataclasses import dataclass, field
from typing import Literal


#RAG输入不符合要求
class RAGInputError(ValueError):
    """Invalid document input or browsing range."""


class DocumentChangedError(RAGInputError):
    """The requested document exists in scope, but its revision has changed."""

    def __init__(self, revision: int):
        super().__init__("Document revision changed; restart reading the current version.")
        self.revision = revision


@dataclass(frozen=True)
class DocumentExcerpt:
    document_id: str
    source: str
    filename: str
    media_type: str
    content_hash: str
    revision: int
    content: str
    start_char: int
    end_char: int
    start_line: int
    end_line: int
    total_lines: int
    range_start_line: int
    range_end_line: int
    range_start_char: int
    range_end_char: int


#表示已经读取出来的完整文档
@dataclass(frozen=True) #把类变成一个方便存放数据、创建后不允许直接修改字段的类。
class LoadedDocument:
    source: str #文档来源，为路径
    filename: str #文件名
    media_type: Literal["txt", "md"] #文件类型
    content: str #解码，统一换行后的完整正文
    content_hash: str #正文的SHA-256哈希，用来判断内容是否发生变化


#表示从文档中切出来的一个分块
@dataclass(frozen=True)
class Chunk:
    index: int #该块在文档中的顺序
    content: str #这一块的实际正文
    heading: str | None #所属标题，没有就为None
    start_char: int #在完整正文中的起始位置
    end_char: int #在完整正文中的结束位置
    start_line: int #起始行号
    end_line: int #结束行号


#表示一次导入操作的结果
@dataclass(frozen=True)
class IngestReport:
    document_id: str #数据库中的文档唯一ID
    source: str #文档来源
    content_hash: str #本次文档内容的哈希
    status: Literal["created", "updated", "skipped"] #状态
    revision: int #文档版本
    chunks: int #当前文档的分块数量


#表示一次检索命中的分块
@dataclass(frozen=True)
class SearchHit:
    chunk_id: str 
    document_id: str
    source: str
    filename: str
    content_hash: str
    revision: int
    chunk_index: int
    content: str
    heading: str | None
    start_char: int
    end_char: int
    start_line: int
    end_line: int
    score: float
    retrieval_method: str = "fts5_bm25"
    lexical_score: float | None = None
    vector_score: float | None = None
    lexical_rank: int | None = None
    vector_rank: int | None = None

#一次检索的完整结果报告
@dataclass(frozen=True)
class RetrievalReport:
    #命中的分块列表
    hits: list[SearchHit]
    #本次采用的检索模式
    mode: Literal["lexical", "vector", "hybrid"]
    #各条检索路线的错误
    errors: dict[str, str] = field(default_factory=dict)
    #是否发生降级
    degraded: bool = False
    #尚未完成的向量同步任务数量
    pending_jobs: int = 0

"""Limits for local TXT/Markdown ingestion and lexical retrieval."""
from dataclasses import dataclass
import math
from typing import Literal


@dataclass(frozen=True, kw_only=True)
class RAGConfig:
    #普通文本分块目标上限
    chunk_chars: int = 1200
    #完整代码块允许的最大字符数
    max_block_chars: int = 12000
    #单个文件的最大字节数
    max_file_bytes: int = 5 * 1024 * 1024
    #一次查询允许输入的最大字符数
    max_query_chars: int = 500
    #把用户问题拆成检索词，去重后最多取前64个
    max_query_terms: int = 64
    #默认最多返回五个命中的分块
    search_limit: int = 5
    #RAG工具返回的真个JSON的字符预算
    max_context_chars: int = 9000
    #每个命中分块最多返回1500字符正文
    excerpt_chars: int = 1500
    #默认检索方式：通过SQLite FTS5进行关键词（lexical）检索，通过Qdrant检索语义相近的分块，混合检索再通过RRF合并排名
    retrieval_mode: Literal["lexical", "vector", "hybrid"] = "lexical"
    #向量检索的最低分数
    vector_score_threshold: float = 0.5
    #词法检索最小匹配词数（查询词数 >= 4 时生效，抑制单词偶发命中）
    lexical_min_match_terms: int = 2
    #查询含英文技术锚点词时，候选分块需命中的最低英文锚点比例（与语料规模无关）
    lexical_min_ascii_ratio: float = 0.5
    #当中英文混排查询未命中英文锚点时，若整体词项覆盖率达到该强匹配阈值仍予以保留（支持中英同义表达）
    lexical_strong_coverage: float = 0.3
    #候选分块数量的倍数，检索时会多取一些候选再选择最终结果
    candidate_multiplier: int = 4
    #RRF排名融合的平滑参数
    rrf_k: int = 60
    #一次向量同步（一个分块向量的写入或删除）的任务上限
    vector_sync_limit: int = 100

    #配置对象后自动执行检查
    def __post_init__(self):
        for name, value in vars(self).items():
            if name in ("retrieval_mode", "vector_score_threshold",
                        "lexical_min_ascii_ratio", "lexical_strong_coverage"):
                continue
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if self.chunk_chars > self.max_block_chars:
            raise ValueError("chunk_chars must not exceed max_block_chars")
        if self.search_limit > 10 or self.max_context_chars < 1000:
            raise ValueError("search_limit must be <= 10 and max_context_chars >= 1000")

        if self.retrieval_mode not in ("lexical", "vector", "hybrid"):
            raise ValueError("Unknown retrieval_mode")
        value = self.vector_score_threshold
        if type(value) not in (int, float) or not math.isfinite(value) or not -1 <= value <= 1:
            raise ValueError("vector_score_threshold must be between -1 and 1")
        for ratio_name in ("lexical_min_ascii_ratio", "lexical_strong_coverage"):
            ratio = getattr(self, ratio_name)
            if type(ratio) not in (int, float) or not math.isfinite(ratio) or not 0 <= ratio <= 1:
                raise ValueError(f"{ratio_name} must be between 0 and 1")
        if self.vector_sync_limit > 100:
            raise ValueError("vector_sync_limit must be <= 100")

    @property
    def splitter_key(self):
        return f"paragraph-v1:{self.chunk_chars}:{self.max_block_chars}"

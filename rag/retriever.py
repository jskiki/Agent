"""生成全文检索词和查询表达式，并协调关键词、向量与混合检索。"""
import re

from rag.config import RAGConfig
from rag.schema import RAGInputError

#定义如何从文本中提取连续字符
TOKEN = re.compile(r"[a-z0-9]+|[\u3400-\u9fff]+", re.IGNORECASE)

#过滤对文档检索帮助较小的词
STOPWORDS = frozenset("a an and are as at be can do for how i in is it of on or the to what with".split())
CJK_STOP = frozenset(("什么", "怎么", "如何", "可以", "一下", "的是", "是否"))

#用来判断字符串的第一个字符，是否位于代码指定的汉字Unicode范围内
def _is_cjk(value):
    return "\u3400" <= value[0] <= "\u9fff"


#把文本转换成检索词列表，供正文建索引(在数据中建立索引）或用户查询使用
def lexical_tokens(text: str, *, query: bool = False) -> list[str]:
    tokens = []
    for match in TOKEN.finditer(text.casefold()):
        word = match.group()
        if not _is_cjk(word):
            if not query or word not in STOPWORDS:
                tokens.append(word)
            continue
        # Encode overlapping CJK pairs as ASCII tokens so unicode61 needs no Chinese segmenter.
        if not query or len(word) == 1:
            tokens.extend(f"h{ord(char):x}" for char in word)
        tokens.extend("b" + "".join(f"{ord(char):x}" for char in word[i:i+2])
                      for i in range(len(word) - 1) if not query or word[i:i+2] not in CJK_STOP)
    return tokens


#把用户输入的问题转换成SQLite全文检索可以使用的查询表达式
def query_expression(query: str, config: RAGConfig) -> str:
    if not isinstance(query, str) or not query.strip() or len(query) > config.max_query_chars:
        raise RAGInputError(f"查询必须是 1 到 {config.max_query_chars} 字符的文本")
    tokens = list(dict.fromkeys(lexical_tokens(query, query=True)))[:config.max_query_terms]
    # User text never becomes FTS syntax: every generated term is alphanumeric and quoted.
    return " OR ".join(f'"{token}"' for token in tokens)


def query_anchor_terms(query: str, config: RAGConfig) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """提取去重后的查询词项与英文技术锚点词（长度 >= 2 且含拉丁字母），用于词法相关性过滤。"""
    all_terms = tuple(dict.fromkeys(lexical_tokens(query, query=True)))[:config.max_query_terms]
    ascii_anchors = []
    for match in TOKEN.finditer(query.casefold()):
        word = match.group()
        if not _is_cjk(word) and word not in STOPWORDS and len(word) >= 2 and any("a" <= ch <= "z" for ch in word):
            ascii_anchors.append(word)
    return all_terms, tuple(dict.fromkeys(ascii_anchors))


def passes_lexical_gate(
    query_terms: tuple[str, ...],
    ascii_anchors: tuple[str, ...],
    doc_text: str,
    config: RAGConfig,
) -> bool:
    """与语料规模无关的词法相关性门控：过滤单词偶发命中与英文专有词脱节的离题候选。"""
    if not query_terms:
        return False
    doc_tokens = set(lexical_tokens(doc_text, query=False))
    matched_terms = sum(1 for term in query_terms if term in doc_tokens)
    if matched_terms == 0:
        return False
    coverage = matched_terms / len(query_terms)
    # 1) 较长查询要求满足最低词项命中数（minimum_should_match），抑制单个高频双字偶发命中。
    if len(query_terms) >= 4 and matched_terms < config.lexical_min_match_terms:
        return False
    # 2) 当查询含英文技术锚点词（如 Kubernetes/GraphQL/ERR_GW）时，要求命中足够比例的锚点词；
    #    若文档采用纯中文同义表述（整体词项覆盖率足够强），则仍予以放行。
    if ascii_anchors:
        matched_ascii = sum(1 for term in ascii_anchors if term in doc_tokens)
        ascii_ratio = matched_ascii / len(ascii_anchors)
        if ascii_ratio < config.lexical_min_ascii_ratio and coverage < config.lexical_strong_coverage:
            return False
    return True


class RAGRetriever:
    """统一检索入口，通过结果报告区分未命中、检索失败和单路降级。"""

    def __init__(self, repository, *, vector_index=None, mode=None, vector_error=None):
        self.repository = repository
        self.vector_index = vector_index
        #本次检索采用的模式
        self.mode = repository.config.retrieval_mode if mode is None else mode
        if self.mode not in ("lexical", "vector", "hybrid"):
            raise ValueError("Unknown retrieval mode")
        self.vector_error = vector_error

    def search(self, query, *, user_id, limit=None, document_id=None):
        # 向量索引也使用本文件的 query_expression，延迟导入避免循环依赖。
        from infrastructure.storage.sqlite_store import SQLiteStorageError
        from rag.reranker import reciprocal_rank_fusion
        from rag.schema import RetrievalReport
        from rag.vector_index import RAGVectorError

        user_id = self.repository._user(user_id)
        config = self.repository.config
        limit = config.search_limit if limit is None else limit
        self.repository._limit(limit, 10)
        query_expression(query, config)
        if document_id is not None and (
            not isinstance(document_id, str) or not document_id.strip()
        ):
            raise ValueError("document_id must be non-empty")

        # 每条路线先取更多候选，最终返回数量仍由 limit 控制。100为上限，每个方法最多limit * config.candidate_multiplier，在config中配置
        budget = min(100, limit * config.candidate_multiplier)
        lexical, vector, errors = [], [], {}
        #是否执行关键词检索
        if self.mode in ("lexical", "hybrid"):
            try:
                lexical = self.repository.lexical_candidates(
                    query, user_id=user_id, limit=budget, document_id=document_id
                )
            except SQLiteStorageError as exc:
                errors["lexical"] = type(exc).__name__

        pending = 0
        #是否执行向量检索
        if self.mode in ("vector", "hybrid"):
            if self.vector_index is None:
                errors["vector"] = self.vector_error or "VectorNotConfigured"
            else:
                try:
                    vector = self.vector_index.search(
                        query, user_id=user_id, limit=budget, document_id=document_id
                    )
                    pending = sum(
                        row["jobs"]
                        for row in self.repository.vector_inventory(
                            user_id=user_id, target=self.vector_index.target
                        )
                        if row["state"] != "synced"
                    )
                except (RAGVectorError, SQLiteStorageError) as exc:
                    errors["vector"] = type(exc).__name__

        # 混合检索只有一条路线失败时，使用另一条路线并明确标记降级。
        degraded = self.mode == "hybrid" and len(errors) == 1
        if self.mode == "hybrid" and not errors:
            hits = reciprocal_rank_fusion(
                lexical, vector, limit=limit, k=config.rrf_k
            )
        else:
            hits = (lexical or vector)[:limit]
        return RetrievalReport(hits, self.mode, errors, degraded, pending)

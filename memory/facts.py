"""稳定事实的身份与证据约束，不使用向量分数判断事实相等。"""

import hashlib
import unicodedata

from memory.base import MemoryItem


class FactConflictError(ValueError):
    """已有事实需要显式纠正；自动整理只保留候选。"""

    def __init__(self, message: str, *, existing_memory_id: str | None = None, fact_key: str | None = None):
        super().__init__(message)
        self.existing_memory_id = existing_memory_id
        self.fact_key = fact_key


#文本规范化（规范化记忆正文），统一Unicode形式、去除多余空白、忽略大小写。用于生成事实指纹和 key。
def normalize_fact_text(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split()).casefold()


def fact_attributes(item: MemoryItem) -> tuple[str | None, str]:
    # 延迟导入，graph_schema 的 key 规范化也使用本模块。
    from memory.graph_schema import relations_for

    # 延迟导入，graph_schema 的 key 规范化也使用本模块。
    from memory.graph_schema import relations_for

    if item.memory_type != "semantic":
        raise ValueError("语义记忆只接收 semantic 类型")
    if item.source is None:
        raise ValueError("语义记忆必须提供 source，说明事实来源")
    evidence = item.metadata.get("evidence_type", "user_explicit")
    if evidence not in ("user_explicit", "verified_document"):
        raise ValueError("第一版只保存用户明确表达或已核实文档的事实；模型推测不能直接保存")
    relations_for(item)
    relations_for(item)
    key = item.metadata.get("fact_key")
    if key is not None:
        if not isinstance(key, str) or not key.strip():
            raise ValueError("fact_key 必须是非空字符串")
        key = normalize_fact_text(key)
    # 生成事实指纹，作为事实的唯一标识。用于判断事实是否重复或冲突。正文规范化->编码为UTF-8->SHA256哈希->十六进制字符串
    fingerprint = hashlib.sha256(normalize_fact_text(item.content).encode()).hexdigest()
    return key, fingerprint

"""Strict bounded UTF-8 text loading; imported text is never executed."""
import hashlib
from pathlib import Path

from rag.config import RAGConfig
from rag.schema import LoadedDocument, RAGInputError

#把文件内容转换成LoadeDocument对象
def load_bytes(data: bytes, *, filename: str, source: str | None = None,
               config: RAGConfig | None = None) -> LoadedDocument:
    config = config or RAGConfig()
    if not isinstance(filename, str) or not filename.strip():
        raise RAGInputError("文件名不能为空")
    filename = filename.replace("\\", "/").rsplit("/", 1)[-1]
    #取文件扩展名转成小写
    suffix = Path(filename).suffix.lower()
    if suffix not in (".txt", ".md"):
        raise RAGInputError("当前只支持 .txt 和 .md 文件")
    if not isinstance(data, bytes) or not data or len(data) > config.max_file_bytes:
        raise RAGInputError(f"文件必须非空且不超过 {config.max_file_bytes} 字节")
    try:
        content = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise RAGInputError("请将文件保存为 UTF-8 编码后导入") from None
    if not content.strip() or any(ord(c) < 32 and c not in "\n\r\t" for c in content):
        raise RAGInputError("文件为空或包含二进制控制字符")
    source = filename if source is None else source
    if not isinstance(source, str) or not source.strip() or len(source) > 1000:
        raise RAGInputError("来源必须是 1 到 1000 字符的文本")
    content = content.replace("\r\n", "\n").replace("\r", "\n")
    # Hash decoded content (BOM does not create a different document).
    return LoadedDocument(source.strip(), filename, suffix[1:], content,
                          hashlib.sha256(content.encode("utf-8")).hexdigest())

#从磁盘读取文件再交给load_bytes()处理
def load_file(path: str | Path, *, config: RAGConfig | None = None) -> LoadedDocument:
    config = config or RAGConfig()
    path = Path(path).expanduser().resolve()
    # Read at most limit + 1, even if a file grows after stat().
    with path.open("rb") as stream:
        #加1是为了判断文件是否超过大小限制
        data = stream.read(config.max_file_bytes + 1)
    return load_bytes(data, filename=path.name, source=path.as_posix(), config=config)

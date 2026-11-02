"""Document ingestion entry point shared by CLI and uploaded files."""
from pathlib import Path

from rag.loaders import load_bytes, load_file
from rag.repository import RAGRepository
from rag.schema import IngestReport, LoadedDocument
from rag.splitter import split_document

#保存一次导入流程所需的仓库和用户身份
class DocumentIndexer:
    def __init__(self, repository: RAGRepository, *, user_id: str):
        self.repository = repository
        self.user_id = repository._user(user_id)

    #执行核心的“分块->保存"流程
    def ingest(self, document: LoadedDocument) -> IngestReport:
        chunks = split_document(document, config=self.repository.config)
        return self.repository.save(document, chunks, user_id=self.user_id)
    
    #从本地路径导入文档
    def ingest_file(self, path: str | Path) -> IngestReport:
        return self.ingest(load_file(path, config=self.repository.config))

    #从内从的字节数据中导入文档
    def ingest_bytes(self, data: bytes, *, filename: str, source: str | None = None) -> IngestReport:
        return self.ingest(load_bytes(data, filename=filename, source=source, config=self.repository.config))

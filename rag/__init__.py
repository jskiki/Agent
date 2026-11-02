"""Local document RAG API; importing opens no databases or model clients."""
from rag.config import RAGConfig
from rag.indexer import DocumentIndexer
from rag.repository import RAGRepository
from rag.schema import DocumentChangedError, DocumentExcerpt, IngestReport, RAGInputError, SearchHit

__all__ = ["RAGConfig", "DocumentIndexer", "RAGRepository", "IngestReport", "RAGInputError", "SearchHit",
           "DocumentChangedError", "DocumentExcerpt"]

from rag.retriever import RAGRetriever
from rag.vector_index import RAGVectorIndex, RAGVectorError, RAGVectorBusyError
from rag.schema import RetrievalReport
__all__ += ["RAGRetriever", "RAGVectorIndex", "RAGVectorError", "RetrievalReport", "RAGVectorBusyError"]

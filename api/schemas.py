"""FastAPI HTTP 请求与响应数据模型（自动生成 OpenAPI 文档）。"""
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from application.conversation import DEFAULT_DB_PATH, DEFAULT_USER_ID, RunOptions
from application.report_task import DocumentSelection, ReportTaskRequest


class StrictDTO(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RunOptionsDTO(StrictDTO):
    vectors: bool = False
    graph: bool = False
    auto_recall: bool = True
    auto_write: bool = False
    rag: bool = False
    rag_mode: Literal["lexical", "vector", "hybrid"] = "lexical"
    web_search: bool = False
    shell: bool = False
    stream: bool = True
    multi_agent: bool = False

    def to_domain(self) -> RunOptions:
        return RunOptions(
            vectors=self.vectors, graph=self.graph, auto_recall=self.auto_recall,
            auto_write=self.auto_write, rag=self.rag, rag_mode=self.rag_mode,
            web_search=self.web_search, shell=self.shell, stream=self.stream, multi_agent=self.multi_agent,
        )


class CreateSessionDTO(StrictDTO):
    user_id: str = Field(default=DEFAULT_USER_ID, min_length=1, max_length=128)
    session_id: str | None = None
    db_path: str = Field(default=DEFAULT_DB_PATH, min_length=1, max_length=500)


class ChatRequestDTO(StrictDTO):
    prompt: str = Field(min_length=1, max_length=20_000)
    turn_id: str | None = None
    options: RunOptionsDTO = Field(default_factory=RunOptionsDTO)


class DocumentSelectionDTO(StrictDTO):
    document_id: str = Field(min_length=1, max_length=128)
    start_line: int = Field(default=1, ge=1)
    end_line: int | None = Field(default=None, ge=1)


class ReportTaskCreateDTO(StrictDTO):
    objective: str = Field(min_length=1, max_length=6000)
    documents: list[DocumentSelectionDTO] = Field(min_length=1, max_length=20)
    required_sections: list[str] = Field(min_length=1, max_length=12)
    filename: str = Field(default="分析报告.md", min_length=1, max_length=100)
    execution_mode: Literal["auto", "single", "map_reduce"] = "auto"
    semantic_audit: bool = True
    stream: bool = True
    turn_id: str | None = None

    def to_domain(self) -> ReportTaskRequest:
        return ReportTaskRequest(
            objective=self.objective,
            documents=tuple(
                DocumentSelection(document_id=d.document_id, start_line=d.start_line, end_line=d.end_line)
                for d in self.documents
            ),
            required_sections=tuple(self.required_sections),
            filename=self.filename,
            execution_mode=self.execution_mode,
            semantic_audit=self.semantic_audit,
        )


class ReportResumeDTO(StrictDTO):
    stream: bool = True


class ReportReviewDTO(StrictDTO):
    expected_id: str = Field(min_length=1)
    action: Literal["approve", "reject"]
    comment: str = Field(default="", max_length=2000)


class ReportExpectedIdDTO(StrictDTO):
    expected_id: str = Field(min_length=1)


class DocumentSearchDTO(StrictDTO):
    query: str = Field(min_length=1, max_length=500)
    mode: Literal["lexical", "vector", "hybrid"] = "lexical"


class MemorySearchDTO(StrictDTO):
    query: str = Field(min_length=1, max_length=500)
    current_session_only: bool = False
    options: RunOptionsDTO = Field(default_factory=RunOptionsDTO)


class MemoryUpdateDTO(StrictDTO):
    content: str = Field(min_length=1, max_length=20_000)
    importance: float = Field(ge=0.0, le=1.0)
    expected_updated_at: str | None = None


class CandidateReviewDTO(StrictDTO):
    action: Literal["approve", "reject"]
    content: str | None = None


class SyncIndexesDTO(StrictDTO):
    options: RunOptionsDTO = Field(default_factory=RunOptionsDTO)

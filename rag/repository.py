"""Atomic per-user documents, chunks, and FTS5 indexes in separate RAG tables."""
from datetime import datetime, timezone
import hashlib
import re
from uuid import uuid4

from infrastructure.storage.sqlite_store import SQLiteStore
from rag.config import RAGConfig
from rag.retriever import lexical_tokens, passes_lexical_gate, query_anchor_terms, query_expression
from rag.schema import (Chunk, DocumentChangedError, DocumentExcerpt, IngestReport,
                        LoadedDocument, RAGInputError, SearchHit)

#负责Rag持久化管理
class RAGRepository:
    def __init__(self, store: SQLiteStore, *, config: RAGConfig | None = None, initialize: bool = True):
        if type(initialize) is not bool:
            raise ValueError("initialize must be a boolean")
        self.store = store
        self.config = config or RAGConfig()
        if not initialize:
            return
        with store.transaction(write=True) as conn:
            #表rag_documents，完整文档正文，以及用户、来源、哈希、版本等
            conn.execute("""CREATE TABLE IF NOT EXISTS rag_documents (
                id TEXT PRIMARY KEY, user_id TEXT NOT NULL, source TEXT NOT NULL,
                filename TEXT NOT NULL, media_type TEXT NOT NULL, content TEXT NOT NULL,
                content_hash TEXT NOT NULL, splitter_key TEXT NOT NULL,
                revision INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                UNIQUE(user_id, source))""")
            #表rag_chunks，每个分块的正文，所属文档、标题、字符位置和行号
            conn.execute("""CREATE TABLE IF NOT EXISTS rag_chunks (
                id TEXT PRIMARY KEY, document_id TEXT NOT NULL, user_id TEXT NOT NULL,
                chunk_index INTEGER NOT NULL, content TEXT NOT NULL, heading TEXT,
                start_char INTEGER NOT NULL, end_char INTEGER NOT NULL,
                start_line INTEGER NOT NULL, end_line INTEGER NOT NULL,
                UNIQUE(document_id, chunk_index))""")
            conn.execute("CREATE INDEX IF NOT EXISTS rag_chunks_scope ON rag_chunks(user_id, document_id)")
            #用于全文检索的标题词和正文词，通过chunk_id关联分块
            conn.execute("""CREATE VIRTUAL TABLE IF NOT EXISTS rag_fts USING fts5(
                chunk_id UNINDEXED, title_terms, body_terms, tokenize='unicode61')""")
            conn.execute("""CREATE TABLE IF NOT EXISTS rag_vector_targets (
                target TEXT PRIMARY KEY, model_key TEXT NOT NULL,
                collection TEXT NOT NULL, dimensions INTEGER NOT NULL)""")
            conn.execute("""CREATE TABLE IF NOT EXISTS rag_vector_jobs (
                target TEXT NOT NULL, user_id TEXT NOT NULL, chunk_id TEXT NOT NULL,
                document_id TEXT NOT NULL, revision INTEGER NOT NULL, action TEXT NOT NULL,
                state TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, error_type TEXT,
                updated_at TEXT NOT NULL, PRIMARY KEY(target, user_id, chunk_id))""")
            conn.execute("CREATE INDEX IF NOT EXISTS rag_vector_pending ON rag_vector_jobs(target,user_id,state)")

    #检查并规范化用户ID
    @staticmethod
    def _user(user_id):
        if not isinstance(user_id, str) or not user_id.strip():
            raise ValueError("user_id must be non-empty")
        return user_id.strip()

    #检查返回数量（文本块数量）
    @staticmethod
    def _limit(limit, maximum=100):
        if type(limit) is not int or not 1 <= limit <= maximum:
            raise ValueError(f"limit must be between 1 and {maximum}")

    #保存文档极其所有分块
    def save(self, document: LoadedDocument, chunks: list[Chunk], *, user_id: str) -> IngestReport:
        user_id = self._user(user_id)
        if not chunks:
            raise ValueError("document must contain at least one chunk")
        now = datetime.now(timezone.utc).isoformat()
        with self.store.transaction(write=True) as conn:
            old = conn.execute("SELECT * FROM rag_documents WHERE user_id=? AND source=?",
                               (user_id, document.source)).fetchone()
            if old and old["content_hash"] == document.content_hash and old["splitter_key"] == self.config.splitter_key:
                count = conn.execute("SELECT count(*) FROM rag_chunks WHERE document_id=?", (old["id"],)).fetchone()[0]
                return IngestReport(old["id"], document.source, document.content_hash, "skipped", old["revision"], count)
            document_id = old["id"] if old else uuid4().hex
            revision = old["revision"] + 1 if old else 1
            if old:
                self._remove_chunks(conn, document_id, user_id)
                conn.execute("""UPDATE rag_documents SET filename=?, media_type=?, content=?,
                    content_hash=?, splitter_key=?, revision=?, updated_at=? WHERE id=? AND user_id=?""",
                    (document.filename, document.media_type, document.content, document.content_hash,
                     self.config.splitter_key, revision, now, document_id, user_id))
            else:
                conn.execute("INSERT INTO rag_documents VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (document_id, user_id, document.source, document.filename, document.media_type,
                     document.content, document.content_hash, self.config.splitter_key, revision, now, now))
            for chunk in chunks:
                chunk_id = hashlib.sha256(f"{document_id}:{revision}:{chunk.index}".encode()).hexdigest()
                conn.execute("INSERT INTO rag_chunks VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (chunk_id, document_id, user_id, chunk.index, chunk.content, chunk.heading,
                     chunk.start_char, chunk.end_char, chunk.start_line, chunk.end_line))
                conn.execute("INSERT INTO rag_fts(chunk_id, title_terms, body_terms) VALUES (?,?,?)",
                    (chunk_id, " ".join(lexical_tokens(chunk.heading or "")),
                     " ".join(lexical_tokens(chunk.content))))
                self._queue_for_targets(conn, chunk_id, document_id, user_id, revision, "upsert")
        return IngestReport(document_id, document.source, document.content_hash,
                            "updated" if old else "created", revision, len(chunks))

    #删除某份文档的分块和对应全文索引
    @staticmethod
    def _remove_chunks(conn, document_id, user_id):
        rows = conn.execute("""SELECT c.id, d.revision FROM rag_chunks c JOIN rag_documents d ON d.id=c.document_id
            WHERE c.document_id=? AND c.user_id=?""", (document_id, user_id)).fetchall()
        for row in rows:
            RAGRepository._queue_for_targets(conn, row["id"], document_id, user_id, row["revision"], "delete")
        conn.execute("DELETE FROM rag_fts WHERE chunk_id IN (SELECT id FROM rag_chunks WHERE document_id=? AND user_id=?)",
                     (document_id, user_id))
        conn.execute("DELETE FROM rag_chunks WHERE document_id=? AND user_id=?", (document_id, user_id))

    #返回当前用户的文档列表
    def documents(self, *, user_id: str, limit=100, offset=0, document_ids=None) -> list[dict]:
        user_id = self._user(user_id)
        self._limit(limit)
        if type(offset) is not int or offset < 0:
            raise ValueError("offset must be a non-negative integer")
        condition, parameters = "", [user_id]
        if document_ids is not None:
            if not document_ids:
                return []
            if any(not isinstance(value, str) or not value for value in document_ids) or len(document_ids) > 100:
                raise ValueError("Invalid document scope")
            condition = " AND d.id IN (" + ",".join("?" for _ in document_ids) + ")"
            parameters.extend(document_ids)
        with self.store.transaction() as conn:
            rows = conn.execute("""SELECT d.id, d.source, d.filename, d.media_type, d.content_hash,
                d.revision, d.created_at, d.updated_at, count(c.id) AS chunks
                FROM rag_documents d LEFT JOIN rag_chunks c ON c.document_id=d.id
                WHERE d.user_id=?""" + condition + " GROUP BY d.id ORDER BY d.updated_at DESC, d.id LIMIT ? OFFSET ?",
                (*parameters, limit, offset)).fetchall()
        return [dict(row) for row in rows]

    def document_snapshot(self, document_id, *, user_id, start_line=1, end_line=None):
        """固定资料版本及精确必读范围；不把正文加入任务契约。"""
        excerpt = self.read_document(document_id, user_id=user_id, start_line=start_line,
                                     end_line=end_line, max_chars=1)
        if excerpt is None:
            return None
        if end_line is not None and end_line > excerpt.total_lines:
            raise RAGInputError("结束行超过文档范围")
        return {key: getattr(excerpt, key) for key in
                ("document_id", "filename", "source", "revision", "content_hash")} | {
                    "start_line": excerpt.range_start_line, "end_line": excerpt.range_end_line,
                    "start_char": excerpt.range_start_char, "end_char": excerpt.range_end_char}

    def plan_shards(self, document_id: str, *, user_id: str, start_line: int = 1,
                    end_line: int | None = None, max_shard_chars: int = 12_000,
                    revision: int | None = None) -> list[dict] | None:
        """按完整行边界将选定范围确定性切分为连续、无重叠的阅读分片。"""
        user_id = self._user(user_id)
        if not isinstance(document_id, str) or not document_id.strip():
            raise RAGInputError("document_id must be non-empty")
        if type(start_line) is not int or start_line < 1:
            raise RAGInputError("start_line must be a positive integer")
        if end_line is not None and (type(end_line) is not int or end_line < start_line):
            raise RAGInputError("end_line must be >= start_line")
        if type(max_shard_chars) is not int or max_shard_chars < 1:
            raise RAGInputError("max_shard_chars must be a positive integer")
        if revision is not None and (type(revision) is not int or revision < 1):
            raise RAGInputError("revision must be a positive integer")
        with self.store.transaction() as conn:
            row = conn.execute("""SELECT id AS document_id, source, filename,
                content_hash, revision, content FROM rag_documents WHERE id=? AND user_id=?""",
                (document_id, user_id)).fetchone()
        if row is None:
            return None
        if revision is not None and row["revision"] != revision:
            raise DocumentChangedError(row["revision"])
        text = row["content"]
        starts = [0] + [match.end() for match in re.finditer("\n", text) if match.end() < len(text)]
        total_lines = len(starts)
        if start_line > total_lines:
            raise RAGInputError("start_line exceeds document length")
        if end_line is not None and end_line > total_lines:
            raise RAGInputError("结束行超过文档范围")
        last_line = total_lines if end_line is None else end_line
        shards = []
        shard_start_line, shard_start_char = start_line, starts[start_line - 1]
        shard_end_line = start_line
        shard_end_char = starts[start_line] if start_line < total_lines else len(text)

        def emit(s_line, e_line, s_char, e_char):
            identity = hashlib.sha256(
                f"{row['document_id']}:{row['revision']}:{s_char}:{e_char}".encode()
            ).hexdigest()[:24]
            shards.append({
                "shard_id": identity, "shard_index": len(shards),
                "document_id": row["document_id"], "filename": row["filename"],
                "source": row["source"], "revision": row["revision"],
                "content_hash": row["content_hash"],
                "start_line": s_line, "end_line": e_line,
                "start_char": s_char, "end_char": e_char,
            })

        for line_no in range(start_line + 1, last_line + 1):
            line_start = starts[line_no - 1]
            line_end = starts[line_no] if line_no < total_lines else len(text)
            if line_end - shard_start_char <= max_shard_chars:
                shard_end_line = line_no
                shard_end_char = line_end
            else:
                emit(shard_start_line, shard_end_line, shard_start_char, shard_end_char)
                shard_start_line, shard_start_char = line_no, line_start
                shard_end_line, shard_end_char = line_no, line_end
        emit(shard_start_line, shard_end_line, shard_start_char, shard_end_char)
        return shards

    def read_document(self, document_id: str, *, user_id: str, start_line=1, end_line=None,
                      offset=0, revision=None, max_chars=9000) -> DocumentExcerpt | None:
        """Read normalized SQLite text. Lines are inclusive; offset is relative to that line range."""
        user_id = self._user(user_id)
        if not isinstance(document_id, str) or not document_id.strip():
            raise RAGInputError("document_id must be non-empty")
        if type(start_line) is not int or start_line < 1:
            raise RAGInputError("start_line must be a positive integer")
        if end_line is not None and (type(end_line) is not int or end_line < start_line):
            raise RAGInputError("end_line must be >= start_line")
        if type(offset) is not int or offset < 0:
            raise RAGInputError("offset must be a non-negative integer")
        if revision is not None and (type(revision) is not int or revision < 1):
            raise RAGInputError("revision must be a positive integer")
        if type(max_chars) is not int or max_chars < 1:
            raise RAGInputError("max_chars must be a positive integer")
        with self.store.transaction() as conn:
            row = conn.execute("""SELECT id AS document_id, source, filename, media_type,
                content_hash, revision, content FROM rag_documents WHERE id=? AND user_id=?""",
                (document_id, user_id)).fetchone()
        if row is None:
            return None
        if revision is not None and row["revision"] != revision:
            raise DocumentChangedError(row["revision"])
        text = row["content"]
        # Match ingestion/chunk citation positions: only normalized LF counts as a new line.
        starts = [0] + [match.end() for match in re.finditer("\n", text) if match.end() < len(text)]
        total_lines = len(starts)
        if start_line > total_lines:
            raise RAGInputError("start_line exceeds document length")
        last_line = total_lines if end_line is None else min(end_line, total_lines)
        range_start = starts[start_line - 1]
        range_end = starts[last_line] if last_line < total_lines else len(text)
        if offset >= range_end - range_start:
            raise RAGInputError("offset exceeds the selected line range")
        start = range_start + offset
        end = min(range_end, start + max_chars)
        return DocumentExcerpt(
            document_id=row["document_id"], source=row["source"], filename=row["filename"],
            media_type=row["media_type"], content_hash=row["content_hash"], revision=row["revision"],
            content=text[start:end], start_char=start, end_char=end,
            start_line=text.count("\n", 0, start) + 1, end_line=text.count("\n", 0, end - 1) + 1,
            total_lines=total_lines, range_start_line=start_line, range_end_line=last_line,
            range_start_char=range_start, range_end_char=range_end,
        )

    #删除指定用户的一份文档
    def delete(self, document_id: str, *, user_id: str) -> bool:
        user_id = self._user(user_id)
        with self.store.transaction(write=True) as conn:
            self._remove_chunks(conn, document_id, user_id)
            return conn.execute("DELETE FROM rag_documents WHERE id=? AND user_id=?", (document_id, user_id)).rowcount > 0

    #检索相关分块，返回list[SearchHit]
    def search(self, query: str, *, user_id: str, limit: int | None = None,
               document_id: str | None = None) -> list[SearchHit]:
        user_id = self._user(user_id)
        limit = self.config.search_limit if limit is None else limit
        self._limit(limit, 10)
        return self.lexical_candidates(query, user_id=user_id, limit=limit, document_id=document_id)

    def lexical_candidates(self, query: str, *, user_id: str, limit=20, document_id=None) -> list[SearchHit]:
        user_id = self._user(user_id)
        self._limit(limit)
        expression = query_expression(query, self.config)
        if not expression:
            return []
        query_terms, ascii_anchors = query_anchor_terms(query, self.config)
        fetch_limit = min(200, max(limit * 3, 30))
        where, parameters = "", [expression, user_id]
        if document_id is not None:
            if not isinstance(document_id, str) or not document_id.strip():
                raise ValueError("document_id must be non-empty")
            where = " AND d.id=?"
            parameters.append(document_id)
        parameters.append(fetch_limit)
        with self.store.transaction() as conn:
            #-bm25(rag_fts, 0.0, 2.0, 1.0) AS score 调用SQLite FTS5内置的bm25()函数（FTS5是SQLite的全文检索模块）
            rows = conn.execute("""SELECT c.id AS chunk_id, c.document_id, d.source, d.filename,
                d.content_hash, d.revision, c.chunk_index, c.content, c.heading,
                c.start_char, c.end_char, c.start_line, c.end_line,
                -bm25(rag_fts, 0.0, 2.0, 1.0) AS score 
                FROM rag_fts JOIN rag_chunks c ON c.id=rag_fts.chunk_id
                JOIN rag_documents d ON d.id=c.document_id AND d.user_id=c.user_id
                WHERE rag_fts MATCH ? AND c.user_id=?""" + where + " ORDER BY score DESC, c.id LIMIT ?",
                parameters).fetchall()
        hits: list[SearchHit] = []
        for row in rows:
            doc_text = f"{row['heading'] or ''} {row['content']}"
            if not passes_lexical_gate(query_terms, ascii_anchors, doc_text, self.config):
                continue
            hits.append(SearchHit(**dict(row)))
            if len(hits) >= limit:
                break
        return hits


    @staticmethod
    def _enqueue(conn, target, chunk_id, document_id, user_id, revision, action):
        now = datetime.now(timezone.utc).isoformat()
        conn.execute("""INSERT INTO rag_vector_jobs
            (target,user_id,chunk_id,document_id,revision,action,state,attempts,error_type,updated_at)
            VALUES (?,?,?,?,?,?,'pending',0,NULL,?)
            ON CONFLICT(target,user_id,chunk_id) DO UPDATE SET revision=excluded.revision,
              action=excluded.action,state='pending',attempts=0,error_type=NULL,updated_at=excluded.updated_at
            WHERE rag_vector_jobs.action!=excluded.action OR rag_vector_jobs.revision!=excluded.revision""",
            (target,user_id,chunk_id,document_id,revision,action,now))

    @staticmethod
    def _queue_for_targets(conn, chunk_id, document_id, user_id, revision, action):
        for row in conn.execute("SELECT target FROM rag_vector_targets").fetchall():
            RAGRepository._enqueue(conn,row["target"],chunk_id,document_id,user_id,revision,action)

    def register_vector_target(self, target, *, user_id, model_key, collection, dimensions):
        user_id = self._user(user_id)
        with self.store.transaction(write=True) as conn:
            conn.execute("INSERT OR IGNORE INTO rag_vector_targets VALUES (?,?,?,?)",
                         (target,model_key,collection,dimensions))
            rows = conn.execute("""SELECT c.id,c.document_id,d.revision FROM rag_chunks c
                JOIN rag_documents d ON d.id=c.document_id WHERE c.user_id=?""", (user_id,)).fetchall()
            for row in rows:
                self._enqueue(conn,target,row["id"],row["document_id"],user_id,row["revision"],"upsert")

    def pending_vector_jobs(self, target, *, user_id, limit=100):
        user_id = self._user(user_id)
        self._limit(limit)
        with self.store.transaction() as conn:
            rows = conn.execute("""SELECT * FROM rag_vector_jobs WHERE target=? AND user_id=? AND state!='synced'
                ORDER BY updated_at,chunk_id LIMIT ?""", (target,user_id,limit)).fetchall()
        return [dict(row) for row in rows]

    def finish_vector_job(self, job, *, error=None):
        with self.store.transaction(write=True) as conn:
            return conn.execute("""UPDATE rag_vector_jobs SET state=?,attempts=attempts+1,error_type=?,updated_at=?
                WHERE target=? AND user_id=? AND chunk_id=? AND revision=? AND action=? AND state!='synced'""",
                ("failed_pending" if error else "synced",error,datetime.now(timezone.utc).isoformat(),
                 job["target"],job["user_id"],job["chunk_id"],job["revision"],job["action"])).rowcount > 0

    def chunk(self, chunk_id, *, user_id):
        user_id = self._user(user_id)
        with self.store.transaction() as conn:
            row = conn.execute("""SELECT c.id AS chunk_id,c.document_id,d.source,d.filename,d.content_hash,d.revision,
                c.chunk_index,c.content,c.heading,c.start_char,c.end_char,c.start_line,c.end_line,
                0.0 AS score FROM rag_chunks c JOIN rag_documents d ON d.id=c.document_id AND d.user_id=c.user_id
                WHERE c.id=? AND c.user_id=?""", (chunk_id,user_id)).fetchone()
        return SearchHit(**dict(row)) if row else None

    def current_vector_chunk(self, chunk_id, *, user_id, target, revision):
        user_id = self._user(user_id)
        if type(revision) is not int:
            return None
        # The version and sync receipt are checked in the same snapshot as the current body.
        with self.store.transaction() as conn:
            row = conn.execute("""SELECT c.id AS chunk_id,c.document_id,d.source,d.filename,d.content_hash,d.revision,
                c.chunk_index,c.content,c.heading,c.start_char,c.end_char,c.start_line,c.end_line,
                0.0 AS score FROM rag_chunks c JOIN rag_documents d ON d.id=c.document_id AND d.user_id=c.user_id
                JOIN rag_vector_jobs j ON j.chunk_id=c.id AND j.user_id=c.user_id AND j.document_id=d.id
                WHERE c.id=? AND c.user_id=? AND d.revision=? AND j.target=? AND j.revision=d.revision
                  AND j.state='synced' AND j.action='upsert'""", (chunk_id,user_id,revision,target)).fetchone()
        return SearchHit(**dict(row)) if row else None

    def vector_inventory(self, *, user_id, target=None):
        user_id = self._user(user_id)
        with self.store.transaction() as conn:
            sql = """SELECT j.target,t.model_key,t.collection,t.dimensions,j.action,j.state,
                count(*) AS jobs FROM rag_vector_jobs j JOIN rag_vector_targets t ON t.target=j.target
                WHERE j.user_id=?"""
            params = [user_id]
            if target is not None:
                sql += " AND j.target=?"
                params.append(target)
            rows = conn.execute(sql + " GROUP BY j.target,j.action,j.state ORDER BY j.target,j.action,j.state", params).fetchall()
        return [dict(row) for row in rows]

"""Paragraph/heading splitter with exact offsets and indivisible code fences."""
from bisect import bisect_right
import re

from rag.config import RAGConfig
from rag.schema import Chunk, LoadedDocument, RAGInputError

#识别markdown中的标题和代码围栏行
HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.+?)\s*$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")

#把完整文档切分成多个Chunk
def split_document(document: LoadedDocument, *, config: RAGConfig | None = None) -> list[Chunk]:
    config = config or RAGConfig()
    text = document.content
    lines = text.splitlines(keepends=True)
    starts, offset = [], 0
    for line in lines:
        starts.append(offset)
        offset += len(line)
    blocks, headings = [], []
    heading = None
    paragraph_start = None
    fence_start, fence_marker = None, None

    #用于结束并记录当前普通段落
    def paragraph(end):
        nonlocal paragraph_start
        if paragraph_start is not None:
            blocks.append((paragraph_start, end, heading, False))
            paragraph_start = None

    for i, line in enumerate(lines):
        start = starts[i]
        end = start + len(line)
        if fence_start is not None:
            closing = re.fullmatch(r" {0,3}" + re.escape(fence_marker[0]) +
                                   "{" + str(len(fence_marker)) + r",}[ \t]*(?:\r?\n)?", line)
            if closing:
                blocks.append((fence_start, end, heading, True))
                fence_start, fence_marker = None, None
            continue
        fence = FENCE.match(line) if document.media_type == "md" else None
        if fence:
            paragraph(start)
            fence_start, fence_marker = start, fence.group(1)
            continue
        match = HEADING.match(line) if document.media_type == "md" else None
        setext = (document.media_type == "md" and paragraph_start is not None
                  and re.fullmatch(r" {0,3}(=+|-+)[ \t]*(?:\n)?", line))
        if setext:
            title_start = paragraph_start
            paragraph_start = None
            level = 1 if setext.group(1)[0] == "=" else 2
            title = " ".join(text[title_start:start].split())
            headings = [(depth, title) for depth, title in headings if depth < level]
            headings.append((level, title))
            heading = " > ".join(title for _, title in headings)
            blocks.append((title_start, end, heading, False))
        elif match:
            paragraph(start)
            level = len(match.group(1))
            headings = [(depth, title) for depth, title in headings if depth < level]
            headings.append((level, re.sub(r"[ \t]+#+[ \t]*$", "", match.group(2))))
            heading = " > ".join(title for _, title in headings)
            blocks.append((start, end, heading, False))
        elif not line.strip():
            paragraph(start)
        elif paragraph_start is None:
            paragraph_start = start
    if fence_start is not None:
        # An unclosed fence extends to EOF; preserve it rather than parsing headings inside.
        blocks.append((fence_start, len(text), heading, True))
    else:
        paragraph(len(text))

    pieces = []
    for start, end, title, fenced in blocks:
        if fenced:
            if end - start > config.max_block_chars:
                raise RAGInputError("单个代码块过长，请拆分后重新导入")
            pieces.append((start, end, title, True))
            continue
        while end - start > config.chunk_chars:
            boundary = start + config.chunk_chars
            # Prefer line/word/sentence boundaries in the latter half of the chunk.
            lower = start + config.chunk_chars // 2
            candidates = [text.rfind(char, lower, boundary) for char in ("\n", " ", "。", ".", "；")]
            point = max(candidates)
            cut = point + 1 if point >= lower else boundary
            pieces.append((start, cut, title, False))
            start = cut
        if start < end:
            pieces.append((start, end, title, False))

    ranges = []
    for start, end, title, fenced in pieces:
        if (ranges and ranges[-1][2] == title and not fenced and not ranges[-1][3]
                and end - ranges[-1][0] <= config.chunk_chars):
            previous = ranges[-1]
            ranges[-1] = (previous[0], end, title, False)
        else:
            ranges.append((start, end, title, fenced))
    chunks = []
    for start, end, title, _ in ranges:
        if not text[start:end].strip():
            continue
        chunks.append(Chunk(len(chunks), text[start:end], title, start, end,
                            bisect_right(starts, start), bisect_right(starts, end - 1)))
    return chunks

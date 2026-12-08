"""Pure helpers for converting parsed documents into chunkable text."""

from __future__ import annotations

# 1. Python 标准库
import csv
import re
from collections.abc import Callable
from dataclasses import dataclass
from io import StringIO
from typing import Any

# 3. 本地应用
from __001__rag.nlp.utils.indexing_tokenizer import estimate_token_count
from __001__rag.parse.base import ParsedDocument, ParsedElement

_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_QA_RE = re.compile(
    r"(?:^|\n)\s*(?:Q|Question|问题|问)[:：]\s*(?P<q>.+?)\s*(?:\n|\r\n)+\s*(?:A|Answer|答案|答)[:：]\s*(?P<a>.+?)(?=\n\s*(?:Q|Question|问题|问)[:：]|\Z)",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(slots=True)
class TextSection:
    """A chunkable section extracted from Markdown or parsed elements."""

    title: str | None
    content: str
    page: int | None = None
    metadata: dict[str, Any] | None = None


def document_text(document: ParsedDocument) -> str:
    """Join non-empty parsed elements into a single text body."""
    return "\n\n".join(element.content.strip() for element in document.elements if element.content and element.content.strip())


def document_sections(document: ParsedDocument) -> list[TextSection]:
    """Extract sections while preserving element title/page metadata where possible."""
    sections: list[TextSection] = []
    for element in document.elements:
        content = (element.content or "").strip()
        if not content:
            continue
        if element.element_type == "markdown":
            sections.extend(split_markdown_sections(content, default_page=element.page, metadata=element.metadata))
            continue
        title = element.title or (content if element.element_type == "title" else None)
        sections.append(
            TextSection(
                title=title,
                content=content,
                page=element.page,
                metadata={"element_type": element.element_type, **(element.metadata or {})},
            )
        )
    if sections:
        return sections
    text = document_text(document)
    return [TextSection(title=None, content=text)] if text else []


def split_markdown_sections(
    markdown_content: str,
    *,
    default_page: int | None = None,
    metadata: dict[str, Any] | None = None,
) -> list[TextSection]:
    """Split Markdown by headings, keeping each heading with its body."""
    lines = (markdown_content or "").splitlines()
    sections: list[TextSection] = []
    current_title: str | None = None
    current_lines: list[str] = []

    def flush() -> None:
        nonlocal current_lines
        content = "\n".join(line for line in current_lines).strip()
        if content:
            sections.append(
                TextSection(
                    title=current_title,
                    content=content,
                    page=default_page,
                    metadata=dict(metadata or {}),
                )
            )
        current_lines = []

    for line in lines:
        match = _HEADING_RE.match(line)
        if match:
            flush()
            current_title = match.group(2).strip()
            current_lines = [line]
        else:
            current_lines.append(line)
    flush()
    if sections:
        return sections
    text = (markdown_content or "").strip()
    return [TextSection(title=None, content=text, page=default_page, metadata=dict(metadata or {}))] if text else []


DEFAULT_CHUNK_OVERLAP = 64
_SENTENCE_BOUNDARY = re.compile(r"[。！？.!?](?:\s+|(?=[^\x00-\x7f]))|\n+")


def configured_chunk_overlap(config: dict[str, Any]) -> int:
    value = config.get("chunk_overlap")
    return DEFAULT_CHUNK_OVERLAP if value is None else max(0, int(value))


def _fitting_length(text: str, budget: int, count_tokens: Callable[[str], int], *, tail: bool = False) -> int:
    """Find a character boundary using the same token counter as the chunk."""
    # Grow from the relevant edge so a long document isn't retokenized for each block.
    low, high = 0, min(32, len(text))
    while high < len(text):
        candidate = text[-high:] if tail else text[:high]
        if count_tokens(candidate) > budget:
            break
        low, high = high, min(high * 2, len(text))
    while low < high:
        middle = (low + high + 1) // 2
        candidate = text[-middle:] if tail else text[:middle]
        if count_tokens(candidate) <= budget:
            low = middle
        else:
            high = middle - 1
    return low


def chunk_overlap_tail(
    text: str, budget: int, count_tokens: Callable[[str], int] = estimate_token_count
) -> str:
    if budget <= 0 or not text:
        return ""
    length = _fitting_length(text, budget, count_tokens, tail=True)
    tail = text[-length:].strip() if length else ""
    if length == len(text):
        return tail

    # Prefer a complete sentence when it retains a useful share of the overlap.
    for boundary in _SENTENCE_BOUNDARY.finditer(tail):
        suffix = tail[boundary.end():].strip()
        if count_tokens(suffix) >= budget // 2:
            return suffix
        break
    return tail


def split_text_by_token_budget(
    text: str,
    max_tokens: int,
    delimiter: str = "\n\n",
    *,
    overlap: int = DEFAULT_CHUNK_OVERLAP,
    count_tokens: Callable[[str], int] = estimate_token_count,
) -> list[str]:
    """Keep the previous chunk's tail inside the next chunk's token budget."""
    remaining = (text or "").strip()
    max_tokens = max(int(max_tokens or 0), 1)
    # Reserve room for new text even when a small chunk budget is configured.
    overlap = min(max(overlap, 0), max_tokens // 2)
    chunks: list[str] = []
    while remaining:
        prefix = chunk_overlap_tail(chunks[-1], overlap, count_tokens) if chunks else ""
        prefix = f"{prefix}\n" if prefix else ""
        if count_tokens(prefix + remaining[:1]) > max_tokens:
            prefix = ""

        end = _fitting_length(prefix + remaining, max_tokens, count_tokens) - len(prefix)
        if end >= len(remaining):
            chunks.append((prefix + remaining).strip())
            break

        # Prefer paragraph and sentence breaks before falling back to a character boundary.
        end = max(1, end)
        window = remaining[:end]
        paragraph = window.rfind(delimiter) + len(delimiter) if delimiter and delimiter in window else 0
        sentence = max((match.end() for match in _SENTENCE_BOUNDARY.finditer(window)), default=0)
        boundary = paragraph if paragraph >= end // 2 else sentence
        if boundary > 0 and boundary >= end // 2:
            end = boundary
        chunks.append((prefix + remaining[:end]).strip())
        remaining = remaining[end:].lstrip()
    return chunks


def extract_markdown_tables(markdown_content: str) -> list[TextSection]:
    """Extract simple pipe-style Markdown tables as sections."""
    lines = (markdown_content or "").splitlines()
    tables: list[TextSection] = []
    current: list[str] = []
    for line in lines:
        if "|" in line and line.strip().startswith("|"):
            current.append(line)
            continue
        if current:
            tables.append(TextSection(title="table", content="\n".join(current), metadata={"element_type": "table"}))
            current = []
    if current:
        tables.append(TextSection(title="table", content="\n".join(current), metadata={"element_type": "table"}))
    return tables


def extract_qa_sections(text: str) -> list[TextSection]:
    """Extract Q&A sections from Markdown/text."""
    sections: list[TextSection] = []
    for match in _QA_RE.finditer(text or ""):
        question = _compact_line(match.group("q"))
        answer = match.group("a").strip()
        if question and answer:
            sections.append(
                TextSection(
                    title=question,
                    content=f"Q: {question}\nA: {answer}",
                    metadata={"question": question, "answer": answer},
                )
            )
    return sections


def extract_tag_sections(text: str) -> list[TextSection]:
    """Extract content/tag pairs from CSV-like text."""
    sections: list[TextSection] = []
    reader = csv.reader(StringIO(text or ""))
    for row in reader:
        if len(row) < 2:
            continue
        content = (row[0] or "").strip()
        tags = [tag.strip() for tag in ",".join(row[1:]).replace("，", ",").split(",") if tag.strip()]
        if content and tags:
            sections.append(TextSection(title=None, content=content, metadata={"tag_kwd": tags}))
    return sections


def _compact_line(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())

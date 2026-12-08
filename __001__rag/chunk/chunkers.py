"""Concrete chunkers built on yf-rag ParsedDocument objects."""

from __future__ import annotations

# 1. Python 标准库
import re
from typing import Any

# 2. 第三方库
from django.conf import settings
from loguru import logger

# 3. 本地应用
from __001__rag.chunk.base import BaseChunker, ChunkContext, ChunkItem
from __001__rag.chunk.macbert import MacBERTChunker
from __001__rag.chunk.utils import (
    TextSection,
    build_token_metadata,
    document_sections,
    document_text,
    estimate_token_count,
    extract_markdown_tables,
    extract_qa_sections,
    extract_tag_sections,
    make_chunk_id,
    split_text_by_token_budget,
)
from __001__rag.chunk.utils.sectioning import chunk_overlap_tail, configured_chunk_overlap
from __001__rag.parse.utils.page_locations import PageLocations
from __001__rag.chunk.utils.pdf_llm import (
    chunk_section_with_llm,
    extract_gb_standard_from_filename,
    fix_clause_numbers,
    sections_with_parent,
    write_sections_to_file,
)
from __001__rag.chunk.utils.pdf_llm import PARSE_METHOD_MINERU
from __001__rag.parse.base import ParsedDocument
from __001__rag.parse.utils.mineru_split import split_by_headings, split_by_toc


# 通用 Markdown 和文本切分，按解析区段及 token 上限分块
class MarkdownChunker(BaseChunker):
    """通用 Markdown/文本切分器：保留解析出的区段，并按 token 上限继续切块。"""

    chunker_id = "naive"

    def chunk(self, document: ParsedDocument, context: ChunkContext) -> list[ChunkItem]:
        # 先取得策略对应的源区段，再统一走 token 预算切分流程。
        return self._sections_to_chunks(document, context, self._source_sections(document, context))

    def _source_sections(self, document: ParsedDocument, context: ChunkContext) -> list[TextSection]:
        # 默认沿用解析器产出的段落/标题区段，子类可覆盖此方法改变区段来源。
        return document_sections(document)

    def _sections_to_chunks(
        self,
        document: ParsedDocument,
        context: ChunkContext,
        sections: list[TextSection],
        *,
        extra_metadata: dict[str, Any] | None = None,
    ) -> list[ChunkItem]:
        # 优先使用 chunk_token_num，其次兼容旧配置 chunk_tokens，默认每块 512 tokens。
        max_tokens = int(context.config.get("chunk_token_num") or context.config.get("chunk_tokens") or 512)
        # 分块器尽量在该分隔符处切开，默认以空行作为区段边界。
        delimiter = str(context.config.get("delimiter") or "\n\n")
        overlap = configured_chunk_overlap(context.config)
        chunks: list[ChunkItem] = []
        for section in sections:
            # 每个源区段独立切分，避免跨标题拼接。
            parts = split_text_by_token_budget(section.content, max_tokens, delimiter, overlap=overlap)
            for part in parts:
                # 根据当前块及其来源区段组装检索元数据。
                metadata = self._metadata(document, context, section, part, len(chunks), extra_metadata)
                chunks.append(
                    ChunkItem(
                        content=part,
                        doc_id=context.doc_id,
                        kb_id=context.kb_id,
                        chunk_id=make_chunk_id(context.doc_id, len(chunks), part),
                        title=section.title,
                        page=section.page,
                        token_num=estimate_token_count(part),
                        metadata=metadata,
                    )
                )
        return chunks

    def _metadata(
        self,
        document: ParsedDocument,
        context: ChunkContext,
        section: TextSection,
        content: str,
        order: int,
        extra_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        # 先写入所有通用字段，再合并文档、区段和调用方提供的扩展字段。
        metadata: dict[str, Any] = {
            "docnm_kwd": document.filename,
            "parser_id": context.parser_id,
            "chunker_id": self.chunker_id,
            "chunk_order": order,
        }
        metadata.update(build_token_metadata(content, section.title))
        metadata.update(document.metadata or {})
        metadata.update(section.metadata or {})
        metadata.update(extra_metadata or {})
        # 解析器和切分器 ID 以当前执行上下文为准，避免被扩展元数据覆盖。
        metadata["parser_id"] = context.parser_id
        metadata["chunker_id"] = self.chunker_id
        return metadata


# 全文切分，将全文视为一个区段，再按 token 上限分块
class OneChunker(MarkdownChunker):
    """将全文视为一个区段后按 token 上限切块；长文档最终仍可能产生多个块。"""

    chunker_id = "one"

    def _source_sections(self, document: ParsedDocument, context: ChunkContext) -> list[TextSection]:
        # 忽略原有标题区段，把整篇解析文本包装成一个区段交给父类按 token 上限切分。
        text = document_text(document)
        return [TextSection(title=document.filename, content=text, metadata={"strategy": "one"})] if text else []


# 表格切分，优先提取表格，未识别到表格时按通用区段切分
class TableChunker(MarkdownChunker):
    """优先提取表格元素或 Markdown 表格切块；找不到表格时回退到通用区段。"""

    chunker_id = "table"

    def _source_sections(self, document: ParsedDocument, context: ChunkContext) -> list[TextSection]:
        sections: list[TextSection] = []
        for element in document.elements:
            # 空元素不产生切片；其余元素优先检查解析器是否已标记为表格。
            content = (element.content or "").strip()
            if not content:
                continue
            if element.element_type == "table":
                # 保留表格标题、页码和解析器附带的元数据。
                sections.append(
                    TextSection(
                        title=element.title or "table",
                        content=content,
                        page=element.page,
                        metadata={"element_type": "table", **(element.metadata or {})},
                    )
                )
            else:
                # 普通文本元素中也可能包含 Markdown 表格，因此继续尝试提取。
                sections.extend(extract_markdown_tables(content))
        # 全文没有提取到表格时，回退为解析器提供的普通区段。
        return sections or document_sections(document)


# 问答切分，优先按问答对分块，未识别到问答时按通用区段切分
class QAChunker(MarkdownChunker):
    """按问答对提取区段，并将问题写入元数据；未识别到问答时回退到通用区段。"""

    chunker_id = "qa"

    def _source_sections(self, document: ParsedDocument, context: ChunkContext) -> list[TextSection]:
        # 从全文中识别问答对；未识别到时保留通用切分行为。
        sections = extract_qa_sections(document_text(document))
        return sections or document_sections(document)

    def _metadata(
        self,
        document: ParsedDocument,
        context: ChunkContext,
        section: TextSection,
        content: str,
        order: int,
        extra_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        metadata = super()._metadata(document, context, section, content, order, extra_metadata)
        # 若当前区段带有问题文本，将其单独存储以支持问句检索。
        if section.metadata and section.metadata.get("question"):
            metadata["question_kwd"] = section.metadata["question"]
        return metadata


# 标签切分
class TagChunker(MarkdownChunker):
    """读取 CSV 类的“正文,标签...”行；第一列为正文，其余列作为标签，不解析 HTML/XML 标签。"""

    chunker_id = "tag"

    def _source_sections(self, document: ParsedDocument, context: ChunkContext) -> list[TextSection]:
        # 提取 CSV 类正文/标签行；无法提取时回退到普通解析区段。
        sections = extract_tag_sections(document_text(document))
        return sections or document_sections(document)


# 论文切分
class PaperChunker(MarkdownChunker):
    """沿用通用区段切分，并补充论文小节元数据；摘要区段会标记为重要内容。"""

    chunker_id = "paper"

    def _metadata(
        self,
        document: ParsedDocument,
        context: ChunkContext,
        section: TextSection,
        content: str,
        order: int,
        extra_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        metadata = super()._metadata(document, context, section, content, order, extra_metadata)
        if section.title:
            # 将标题作为论文小节路径，便于按章节过滤或检索。
            metadata["section_kwd"] = section.title
            if "摘要" in section.title or section.title.lower() in {"abstract", "summary"}:
                # 中英文摘要统一标记为 abstract 重要字段。
                metadata["important_kwd"] = ["abstract"]
        return metadata


# 书籍切分
class BookChunker(MarkdownChunker):
    """沿用通用区段切分，并将区段标题记录为章节元数据。"""

    chunker_id = "book"

    def _metadata(
        self,
        document: ParsedDocument,
        context: ChunkContext,
        section: TextSection,
        content: str,
        order: int,
        extra_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        metadata = super()._metadata(document, context, section, content, order, extra_metadata)
        if section.title:
            # 将区段标题保存为书籍章节字段。
            metadata["chapter_kwd"] = section.title
        return metadata


# 在book基础上补充章节标记的切分
class ManualChunker(BookChunker):
    """沿用书籍切分逻辑，并额外记录手册章节标记。"""

    chunker_id = "manual"

    def _metadata(
        self,
        document: ParsedDocument,
        context: ChunkContext,
        section: TextSection,
        content: str,
        order: int,
        extra_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        metadata = super()._metadata(document, context, section, content, order, extra_metadata)
        # 手册额外保留专用章节字段；无标题时写入空字符串以保持字段类型一致。
        metadata["manual_section_kwd"] = section.title or ""
        return metadata


# PDF-LLM 兼容的切分

class PdfLLMChunker(PaperChunker):
    """沿用论文/通用区段切分并补充路径、主题元数据；本类本身不调用 LLM 二次切分。"""

    chunker_id = "pdf_llm"

    def _metadata(
        self,
        document: ParsedDocument,
        context: ChunkContext,
        section: TextSection,
        content: str,
        order: int,
        extra_metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        metadata = super()._metadata(document, context, section, content, order, extra_metadata)
        if section.title:
            # PDF 路径和主题均使用区段标题，沿用 MinerU/PDF 检索字段约定。
            metadata["path_kwd"] = section.title
            metadata["topic_kwd"] = section.title
        return metadata


def _normalize_mineru_title(title: str) -> str:
    # 去掉标题中的括号附注，并将斜线统一成层级路径分隔符。
    title = re.sub(r"[（(][^）)]*[）)]", "", title).strip()
    return title.replace("/", ">")


def _mineru_weighted_content(std_no: str, title: str, content: str) -> str:
    # 有国标编号时把编号加到标题和正文前，便于检索时关联标准号。
    title_part = f"{title}\n\n{content}".strip()
    return f"{std_no}>{title_part}" if std_no else title_part


def _notify(callback: Any, progress: float, message: str) -> None:
    # 仅在调用方提供了进度回调时发送通知。
    if callable(callback):
        callback(progress, message)


# 按目录或标题分章节，再调用LLM二次分块
class MinerUChunker(PdfLLMChunker):
    """处理解析器生成的 MinerU Markdown：按目录或标题分节，再逐节调用 LLM 二次切分。"""

    chunker_id = "mineru"

    def chunk(self, document: ParsedDocument, context: ChunkContext) -> list[ChunkItem]:
        # 这里消费的是解析器输出的 Markdown，不负责调用 MinerU 解析服务。
        markdown_content = document_text(document)
        if not markdown_content.strip():
            return []

        # 按目录或标题还原章节结构；若完全找不到结构则明确报错，避免静默误切。
        sections = self._mineru_sections(markdown_content, context)
        if not sections:
            raise ValueError("MinerU 未解析到目录/标题，请选择其他解析方式")

        # 给章节补充父级标题上下文，并保存原始章节结构供排查。
        sections = sections_with_parent(sections)
        write_sections_to_file(document.filename, sections)
        # 再逐章节调用 LLM 进行语义二次切分。
        return self._llm_sections_to_chunks(document, context, sections)

    def _mineru_sections(self, markdown_content: str, context: ChunkContext) -> list[dict[str, Any]]:
        # 先修正条款编号，避免目录标题与正文编号不一致影响匹配。
        fixed_content = fix_clause_numbers(markdown_content)
        # 优先按 Markdown 目录切分；成功时不再走标题回退逻辑。
        sections = split_by_toc(fixed_content)
        if sections:
            logger.info("MinerU 按目录切分完成 section_count={}", len(sections))
            return sections

        # 目录不可用时，按配置的最大章节字符数回退到标题切分。
        max_section_chars = int(
            context.config.get("mineru_max_section_chars")
            or getattr(settings, "MINERU_MAX_SECTION_CHARS", None)
            or getattr(settings, "PDF_LLM_MAX_SECTION_CHARS", 20000)
        )
        sections = split_by_headings(fixed_content, max_section_chars=max_section_chars)
        logger.info("MinerU 按标题回退切分完成 section_count={}", len(sections))
        return sections

    def _llm_sections_to_chunks(
        self,
        document: ParsedDocument,
        context: ChunkContext,
        sections: list[dict[str, Any]],
    ) -> list[ChunkItem]:
        callback = context.config.get("callback")
        # 从标准文件名抽取国标编号，供后续拼入每个块的内容中。
        std_no = extract_gb_standard_from_filename(document.filename) or ""
        chunks: list[ChunkItem] = []
        total = len(sections)
        page_locations = PageLocations(document.page_sources)

        for idx, section in enumerate(sections):
            # 将章节级进度映射到任务进度区间，并通知上传/任务界面。
            progress = 0.45 + 0.35 * (idx / total) if total else 0.6
            _notify(callback, progress, f"mineru LLM 分块 {idx + 1}/{total}")
            # 每个章节独立请求 LLM，保留文档、知识库和解析方式用于缓存/追踪。
            llm_chunks = chunk_section_with_llm(
                section,
                callback=callback,
                doc_id=context.doc_id,
                kb_id=context.kb_id,
                file_name=document.filename,
                parse_method=PARSE_METHOD_MINERU,
            )
            # 将本章节的 LLM 结果转换为统一的 ChunkItem，并接续全局顺序编号。
            chunks.extend(self._build_llm_chunk_items(document, context, llm_chunks, std_no, len(chunks), page_locations))

        # 通知任务切分已完成，并记录本文件最终产生的块数。
        _notify(callback, 0.95, "mineru 分块完成")
        logger.info("MinerU 分块完成 filename={} chunk_count={}", document.filename, len(chunks))
        return chunks

    def _build_llm_chunk_items(
        self,
        document: ParsedDocument,
        context: ChunkContext,
        llm_chunks: list[dict[str, str]],
        std_no: str,
        start_order: int,
        page_locations: PageLocations | None = None,
    ) -> list[ChunkItem]:
        items: list[ChunkItem] = []
        overlap = configured_chunk_overlap(context.config)
        previous_content = ""
        for offset, llm_chunk in enumerate(llm_chunks):
            # 统一块序号，清洗标题和正文，再按需加上国标编号前缀。
            order = start_order + offset + 1
            title = _normalize_mineru_title(llm_chunk.get("title") or "")
            content = (llm_chunk.get("content") or "").strip()
            # Reuse raw text only within the current LLM section, including cached results.
            tail = chunk_overlap_tail(previous_content, overlap)
            previous_content = content
            prepend_tail = bool(content and tail and not content.startswith(tail))
            if prepend_tail:
                content = f"{tail}\n\n{content}"
            weighted_content = _mineru_weighted_content(std_no, title, content)
            # 把 LLM 返回的标题、主题、条款引用等信息写入检索元数据。
            metadata = self._mineru_metadata(document, context, llm_chunk, title, weighted_content, std_no, order)
            if page_locations is not None:
                pages = page_locations.locate(previous_content)
                if prepend_tail and pages:
                    tail_pages = page_locations.locate(tail)
                    pages = sorted(set(pages + tail_pages)) if tail_pages else []
                metadata["page_nums_int"] = pages
            items.append(
                ChunkItem(
                    content=weighted_content,
                    doc_id=context.doc_id,
                    kb_id=context.kb_id,
                    chunk_id=make_chunk_id(context.doc_id, order - 1, weighted_content),
                    title=title,
                    token_num=estimate_token_count(weighted_content),
                    metadata=metadata,
                )
            )
        return items

    def _mineru_metadata(
        self,
        document: ParsedDocument,
        context: ChunkContext,
        llm_chunk: dict[str, str],
        title: str,
        weighted_content: str,
        std_no: str,
        order: int,
    ) -> dict[str, Any]:
        subject = llm_chunk.get("subject") or ""
        # 组织 MinerU 专用定位字段，并补上块级 token 与文档元数据。
        metadata: dict[str, Any] = {
            "docnm_kwd": document.filename,
            "parser_id": context.parser_id,
            "chunker_id": self.chunker_id,
            "path_kwd": title,
            "subject_kwd": subject,
            "std_kwd": std_no,
            "topic_kwd": subject,
            "section_kwd": llm_chunk.get("section_ref") or "",
            "chunk_order": order,
        }
        metadata.update(build_token_metadata(weighted_content, document.filename))
        metadata.update(document.metadata or {})
        # 解析器和切分器标识必须反映本次实际执行上下文。
        metadata["parser_id"] = context.parser_id
        metadata["chunker_id"] = self.chunker_id
        return metadata


# 普通切分
class OCRFluxChunker(MarkdownChunker):
    """默认使用通用切分；配置 use_macbert 或 chunk_method=macbert 时改用 MacBERT 父子切分。"""

    chunker_id = "use_ocrflux"

    def chunk(self, document: ParsedDocument, context: ChunkContext) -> list[ChunkItem]:
        # 配置启用 MacBERT 时走父子分块，否则复用通用 Markdown 切分。
        if self._should_use_macbert(context):
            return self._macbert_chunks(document, context)
        return super().chunk(document, context)

    @staticmethod
    def _should_use_macbert(context: ChunkContext) -> bool:
        # 兼容布尔开关及旧式 chunk_method/chunker 字符串配置。
        method = str(context.config.get("chunk_method") or context.config.get("chunker") or "").lower()
        return bool(context.config.get("use_macbert")) or method == "macbert"

    def _macbert_chunks(self, document: ParsedDocument, context: ChunkContext) -> list[ChunkItem]:
        # 从配置构造 MacBERT 分块器，参数控制模型、子块长度和父块分组规模。
        macbert = MacBERTChunker(
            model_name=context.config.get("macbert_model_name"),
            chunk_token_num=context.config.get("macbert_chunk_token_num"),
            chunk_overlap=configured_chunk_overlap(context.config),
            parent_group_size=context.config.get("macbert_parent_group_size"),
        )
        items: list[ChunkItem] = []
        text = document_text(document)
        for macbert_chunk in macbert.chunk_text(text):
            # 将 MacBERT 的父子层级信息作为区段元数据，并转成统一的 ChunkItem。
            section = TextSection(title=document.filename, content=macbert_chunk.content, metadata=macbert_chunk.metadata)
            metadata = self._metadata(document, context, section, macbert_chunk.content, len(items))
            items.append(
                ChunkItem(
                    content=macbert_chunk.content,
                    doc_id=context.doc_id,
                    kb_id=context.kb_id,
                    chunk_id=make_chunk_id(context.doc_id, len(items), macbert_chunk.content),
                    title=document.filename,
                    token_num=macbert_chunk.token_num,
                    metadata=metadata,
                )
            )
        return items

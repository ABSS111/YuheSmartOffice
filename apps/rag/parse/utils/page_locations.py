"""Keep source pages for text that can be located unambiguously."""

import json
import re
from bisect import bisect_right
from collections import defaultdict
from unicodedata import normalize

_MARKUP = re.compile(r"<[^>]+>|\]\([^\n)]*\)")


def mineru_page_sources(payload: dict) -> dict[int, str]:
    """Read MinerU's optional content list, whose page indices start at zero."""
    results = payload.get("results")
    item = next(iter(results.values()), None) if isinstance(results, dict) else None
    blocks = item.get("content_list") if isinstance(item, dict) else None
    if isinstance(blocks, str):
        try:
            blocks = json.loads(blocks)
        except ValueError:
            return {}
    pages = defaultdict(list)
    for block in blocks if isinstance(blocks, list) else []:
        page = block.get("page_idx") if isinstance(block, dict) else None
        if type(page) is not int or page < 0:
            continue
        for field in ("text", "list_items", "img_caption", "table_caption", "table_body", "table_footnote"):
            value = block.get(field)
            if isinstance(value, str):
                pages[page + 1].append(value)
            elif isinstance(value, list):
                pages[page + 1].extend(item for item in value if isinstance(item, str))
    return {page: "\n".join(parts) for page, parts in pages.items() if any(parts)}


def pdf_page_sources(file_bytes: bytes) -> dict[int, str]:
    """Use the PDF's text layer when structured OCR output is unavailable."""
    import fitz

    with fitz.open(stream=file_bytes, filetype="pdf") as pdf:
        return {number: page.get_text() for number, page in enumerate(pdf, start=1)}


def _searchable(text: str) -> str:
    text = _MARKUP.sub(" ", text)
    return "".join(char for char in normalize("NFKC", text).casefold() if char.isalnum())


class PageLocations:
    """Map an exact normalized text span back to its physical pages."""

    def __init__(self, sources: dict[int, str]):
        self._pages: list[int] = []
        self._ends: list[int] = []
        parts = []
        for page, content in sorted(sources.items()):
            part = _searchable(content)
            if part:
                parts.append(part)
                self._pages.append(page)
                self._ends.append((self._ends[-1] if self._ends else 0) + len(part))
        self._text = "".join(parts)

    def locate(self, content: str) -> list[int]:
        needle = _searchable(content)
        if len(needle) < 4:
            return []
        position = self._text.find(needle)
        pages = []
        while position >= 0:
            first = bisect_right(self._ends, position)
            last = bisect_right(self._ends, position + len(needle) - 1)
            matched = self._pages[first:last + 1]
            if pages and matched != pages:
                return []  # Repeated text on different pages cannot identify its source.
            pages = matched
            position = self._text.find(needle, position + 1)
        return pages

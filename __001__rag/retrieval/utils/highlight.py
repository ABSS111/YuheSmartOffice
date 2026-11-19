"""Build display highlights from the literal question and retrieved text."""

from __future__ import annotations

import re

from __001__rag.nlp.tokenizer import tokenizer

_HAN = r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_CLAUSES = re.compile(r"[^\w\s-]+|[\r\n]+")
_QUESTION_WORDS = re.compile(
    r"请问(?:一下)?|请介绍|请说明|请解释|我想知道|能否|可以告诉我|是什么意思|是什么样的|"
    r"是什么|什么是|有什么|有哪些|有何区别|怎么办|怎么做|为什么|"
    r"(?:怎么|如何)(?:正确)?(?:进行)?|什么|哪些|哪个|是否|需要注意|应该注意|请比较|请区分"
)
_TERM_CHAR = rf"[{_HAN}A-Za-z0-9]"
_CONNECTORS = re.compile(rf"(?<={_TERM_CHAR}{{2}})[ \t]*(?:以及|或者|和|与|及|或)[ \t]*(?={_TERM_CHAR}{{2}})")
_HAN_RUN = re.compile(rf"[{_HAN}]+")
_ENGLISH_WORD = re.compile(r"[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)*")
_STOP_TERMS = {
    "区别", "分别", "的区别", "定义", "意思", "介绍", "这个", "那个",
    "what", "is", "are", "the", "a", "an", "how", "to", "do", "does", "and", "or",
    "of", "for", "in", "explain", "please", "tell", "me", "about", "difference", "between",
}
_HTML_TAG = re.compile(r"</?[A-Za-z][A-Za-z0-9:-]*(?:\s[^<>]*)?\s*/?>")
_TAG_BOUNDARY = "\ufffc"


def question_highlight_pattern(question: str) -> re.Pattern[str] | None:
    """Compile literal terms once per question, preferring the longest at each match."""
    question = re.sub(r"^@\S+\s+", "", question.strip())[:1000]
    terms: set[str] = set()
    for clause in _CLAUSES.split(_QUESTION_WORDS.sub("，", question)):
        for part in _CONNECTORS.split(clause):
            part = part.strip()
            if not part or part.casefold() in _STOP_TERMS:
                continue
            if _HAN_RUN.search(part):
                if len(part) >= 2:
                    terms.add(part)
                if len(part) > 2 and part[-1] in "吗呢吧":
                    terms.add(part[:-1].rstrip())
                # Dictionary segmentation helps with longer Chinese clauses when available.
                # The literal check excludes normalized, stemmed and expanded terms.
                if len(part) > 8 and len(tokenizer.trie_):
                    terms.update(
                        word for run in _HAN_RUN.findall(part) for word in tokenizer.tokenize(run).split()
                        if len(word) >= 2 and word in run and word not in _STOP_TERMS
                    )
            else:
                words = _ENGLISH_WORD.findall(part)
                terms.update(
                    word for word in words
                    if len(word) >= 2 and word.casefold() not in _STOP_TERMS
                )
                if len(words) > 1 and all(word.casefold() not in _STOP_TERMS for word in words):
                    terms.add(part)
    if not terms:
        return None

    alternatives = []
    for term in sorted(terms, key=lambda term: (-len(term), term)):
        literal = re.escape(term)
        if term[0].isascii() and term[0].isalnum():
            literal = r"(?<![a-z0-9_])" + literal
        if term[-1].isascii() and term[-1].isalnum():
            literal += r"(?![a-z0-9_])"
        alternatives.append(literal)
    return re.compile("|".join(alternatives), re.IGNORECASE)


def highlight_excerpt(content: str, pattern: re.Pattern[str] | None) -> str | None:
    """Wrap only literal matches in a short preview around the first matching phrase."""
    if pattern is None or not content:
        return None
    text = _HTML_TAG.sub(_TAG_BOUNDARY, content)
    first = pattern.search(text)
    if first is None:
        return None

    start = max(0, first.start() - 48)
    end = max(start + 160, first.end() + 32)
    matches = pattern.finditer(text, first.start())
    pieces = ["…" if start else ""]
    cursor = start
    for match in matches:
        if match.start() >= end:
            break
        pieces.extend((text[cursor:match.start()], f"<em>{match.group()}</em>"))
        cursor = match.end()
    pieces.append(text[cursor:end])
    if max(cursor, end) < len(text):
        pieces.append("…")
    return "".join(pieces).replace(_TAG_BOUNDARY, " ")

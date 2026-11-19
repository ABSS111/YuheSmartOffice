"""运行时可用的内置文本工具。"""

from collections import Counter

from __001__rag.nlp.utils.indexing_tokenizer import rag_tokenize


def count_words(text: str) -> int:
    """对输入文本分词并返回词数。"""
    return len(rag_tokenize(text))


def extract_keywords(text: str) -> list[str]:
    """返回文本中出现频率最高的十个词。"""
    return [word for word, _ in Counter(rag_tokenize(text.lower())).most_common(10)]


# 数据库只保存函数名，执行时仅解析这里显式注册的后端实现。
INTERNAL_TOOLS = {"demo_count_words": count_words, "demo_extract_keywords": extract_keywords}

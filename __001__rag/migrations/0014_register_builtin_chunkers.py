from django.db import migrations


CHUNKERS = (
    ("naive", "Naive 通用切分", "MarkdownChunker"),
    ("qa", "QA 问答切分", "QAChunker"),
    ("one", "全文切分", "OneChunker"),
    ("table", "表格切分", "TableChunker"),
    ("tag", "标签切分", "TagChunker"),
    ("paper", "论文切分", "PaperChunker"),
    ("book", "书籍切分", "BookChunker"),
    ("manual", "手册切分", "ManualChunker"),
    ("pdf_llm", "PDF 章节切分", "PdfLLMChunker"),
    ("mineru", "MinerU + LLM 章节切分", "MinerUChunker"),
    ("use_ocrflux", "OCRFlux 文本切分", "OCRFluxChunker"),
)


def register_methods(apps, schema_editor):
    methods = apps.get_model("rag", "ChunkMethod").objects.using(schema_editor.connection.alias)
    for method, display_name, class_name in CHUNKERS:
        methods.get_or_create(
            method_type="chunker",
            method=method,
            defaults={
                "display_name": display_name,
                "method_class": f"__001__rag.chunk.chunkers.{class_name}",
            },
        )

    methods.get_or_create(
        method_type="parser",
        method="use_ocrflux",
        defaults={
            "display_name": "OCRFlux PDF 解析",
            "method_class": "__001__rag.parse.ocrflux.OCRFluxParser",
        },
    )


class Migration(migrations.Migration):
    dependencies = [("rag", "0013_knowledgebase_answer_cache_version")]

    # 方法记录可以被管理员编辑或被知识库引用，回退时保留。
    operations = [migrations.RunPython(register_methods, migrations.RunPython.noop)]

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("rag", "0012_document_content_dedupe"),
    ]

    operations = [
        migrations.AddField(
            model_name="knowledgebase",
            name="answer_cache_version",
            field=models.PositiveBigIntegerField(
                default=1,
                help_text="知识库内容、索引或访问权限变化时递增",
                verbose_name="问答缓存版本",
            ),
        ),
    ]

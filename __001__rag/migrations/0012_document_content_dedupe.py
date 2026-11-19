from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("rag", "0011_alert_record_api_key_rotation_log"),
    ]

    operations = [
        migrations.AddField(
            model_name="document",
            name="content_sha256",
            field=models.CharField(
                blank=True,
                db_index=True,
                help_text="原始文件字节的 SHA-256，用于上传去重",
                max_length=64,
                null=True,
                verbose_name="原始文件 SHA-256",
            ),
        ),
        migrations.AddField(
            model_name="document",
            name="dedupe_key",
            field=models.CharField(
                blank=True,
                help_text="租户、知识库和文件 SHA-256 的组合摘要",
                max_length=64,
                null=True,
                unique=True,
                verbose_name="文档去重键",
            ),
        ),
    ]

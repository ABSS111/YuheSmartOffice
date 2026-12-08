from __001__rag.models import TimestampField
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("rag", "0014_register_builtin_chunkers")]

    operations = [
        migrations.CreateModel(
            name="DocumentUpload",
            fields=[
                ("create_date", TimestampField(
                    auto_create=True, db_index=True, help_text="创建时间(日期格式)",
                    null=True, verbose_name="创建时间",
                )),
                ("update_date", TimestampField(
                    auto_update=True, db_index=True, help_text="更新时间(日期格式)",
                    null=True, verbose_name="更新时间",
                )),
                ("id", models.CharField(max_length=32, primary_key=True, serialize=False)),
                ("tenant_id", models.CharField(max_length=64)),
                ("kb_id", models.CharField(max_length=64)),
                ("user_id", models.CharField(max_length=255)),
                ("file_name", models.CharField(max_length=255)),
                ("content_type", models.CharField(max_length=255)),
                ("size", models.PositiveBigIntegerField()),
                ("content_sha256", models.CharField(max_length=64)),
                ("confirmed_offset", models.PositiveBigIntegerField(default=0)),
                ("document_id", models.CharField(blank=True, default="", max_length=32)),
                ("duplicate", models.BooleanField(default=False)),
            ],
            options={"db_table": "document_upload"},
        ),
    ]

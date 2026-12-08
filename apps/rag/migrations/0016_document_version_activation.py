from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("rag", "0015_document_upload")]

    operations = [
        migrations.AddField("documentversion", "content_sha256", models.CharField(blank=True, default="", max_length=64)),
        migrations.AddField("documentversion", "activation_status", models.CharField(default="stored", max_length=16)),
        migrations.AddField("documentversion", "activation_id", models.CharField(blank=True, default="", max_length=32)),
        migrations.AddField("documentversion", "activation_error", models.TextField(blank=True, default="")),
        migrations.AddField("documentversion", "text_chunk_count", models.PositiveIntegerField(blank=True, null=True)),
        migrations.AddField("documentversion", "text_token_count", models.PositiveBigIntegerField(default=0)),
        migrations.AddField("documentupload", "target_document_id", models.CharField(blank=True, default="", max_length=64)),
        migrations.AddField("documentupload", "document_version_id", models.CharField(blank=True, default="", max_length=64)),
    ]

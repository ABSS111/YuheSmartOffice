"""让 Checkpoint 表与 MySQL 解析 JSON 通道时的排序规则一致。"""

from django.db import migrations


def align_checkpoint_collation(apps, schema_editor):
    connection = schema_editor.connection
    with connection.cursor() as cursor:
        # Saver 用 JSON_TABLE 的 utf8mb4 文本列关联这些表。
        cursor.execute("SELECT COLLATION(CAST(0 AS CHAR CHARACTER SET utf8mb4))")
        collation = cursor.fetchone()[0]
        cursor.execute(
            "SELECT TABLE_NAME FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_COLLATION <> %s "
            "AND TABLE_NAME IN ('checkpoints', 'checkpoint_blobs', 'checkpoint_writes')",
            (collation,),
        )
        tables = cursor.fetchall()
        for (table,) in tables:
            cursor.execute(
                f"ALTER TABLE {schema_editor.quote_name(table)} CONVERT TO CHARACTER SET utf8mb4 "
                f"COLLATE {schema_editor.quote_name(collation)}"
            )


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("agents", "0002_agent_chat_checkpoints")]
    operations = [migrations.RunPython(align_checkpoint_collation, migrations.RunPython.noop)]

"""初始化智能体会话所有的 LangGraph Checkpoint 表。"""

from hashlib import sha256

from django.db import migrations
from langgraph.checkpoint.mysql.pymysql import PyMySQLSaver


def setup_checkpoints(apps, schema_editor):
    connection = schema_editor.connection
    connection.ensure_connection()
    lock_name = sha256(f"agent-checkpoint-schema:{connection.settings_dict['NAME']}".encode()).hexdigest()
    # Web 与 Celery 都会执行迁移，串行化 Saver 的版本表初始化。
    with connection.cursor() as cursor:
        cursor.execute("SELECT GET_LOCK(%s, 30)", (lock_name,))
        if cursor.fetchone()[0] != 1:
            raise RuntimeError("未能获取智能体 Checkpoint 表的迁移锁。")
        try:
            PyMySQLSaver(connection.connection).setup()
        finally:
            cursor.execute("SELECT RELEASE_LOCK(%s)", (lock_name,))


class Migration(migrations.Migration):
    atomic = False
    dependencies = [("agents", "0001_initial")]
    # 回退应用迁移时保留已保存的对话。
    operations = [migrations.RunPython(setup_checkpoints, migrations.RunPython.noop)]

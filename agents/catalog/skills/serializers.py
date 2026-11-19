"""Skill 目录展示与文件上传校验。"""

from pathlib import PurePosixPath

from rest_framework import serializers

from ...models import STATUS_CHOICES, Skill


class SkillListItemSerializer(serializers.ModelSerializer):
    """返回 Skill 列表的展示字段。"""

    class Meta:
        model = Skill
        fields = ("skill_id", "name", "description", "version", "status")


class SkillCreateSerializer(serializers.Serializer):
    """校验 Skill 基本信息及保留相对路径的多文件上传。"""

    name = serializers.CharField(max_length=128)
    description = serializers.CharField(max_length=1024, allow_blank=True, default="")
    version = serializers.CharField(max_length=64, default="1.0.0")
    files = serializers.ListField(child=serializers.FileField(allow_empty_file=True), allow_empty=False)
    paths = serializers.ListField(child=serializers.CharField(trim_whitespace=False), allow_empty=False)
    entry_path = serializers.CharField(trim_whitespace=False)

    def validate(self, attrs):
        files, paths, entry_path = attrs["files"], attrs["paths"], attrs["entry_path"]
        if len(files) != len(paths):
            raise serializers.ValidationError("上传文件与相对路径数量不一致。")
        if len(set(paths)) != len(paths):
            raise serializers.ValidationError("Skill 文件包包含重复路径。")
        for path in paths:
            relative = PurePosixPath(path)
            if (
                not relative.parts or relative.is_absolute() or ".." in relative.parts or str(relative) != path
                or any(character in path for character in ("\\", ":", "\x00"))
            ):
                raise serializers.ValidationError("Skill 文件路径必须是有效的包内相对路径。")
            if any(str(parent) in paths for parent in relative.parents):
                raise serializers.ValidationError("Skill 文件路径与目录发生冲突。")

        if entry_path not in paths or PurePosixPath(entry_path).suffix.lower() not in {".md", ".markdown"}:
            raise serializers.ValidationError("请选择包内的 Markdown 入口文件。")
        if len(files) > 1 and [path for path in paths if path.lower() == "skill.md"] != [entry_path]:
            raise serializers.ValidationError("Skill 文件夹根目录必须包含一个 SKILL.md 入口文件。")

        entry_file = files[paths.index(entry_path)]
        try:
            content = entry_file.read().decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        except UnicodeDecodeError as exc:
            raise serializers.ValidationError("Skill 入口文件须使用 UTF-8 编码。") from exc
        finally:
            entry_file.seek(0)
        if not content.strip():
            raise serializers.ValidationError("Skill 的 Markdown 内容不能为空。")
        attrs["content"] = content
        return attrs


class SkillIdSerializer(serializers.Serializer):
    """校验现有 Skill 的主键。"""

    skill_id = serializers.IntegerField(min_value=1, max_value=2_147_483_647)


class SkillDeleteSerializer(SkillIdSerializer):
    """删除 Skill 的请求。"""


class SkillStatusSerializer(SkillIdSerializer):
    """启用或禁用 Skill 的请求。"""

    status = serializers.ChoiceField(choices=STATUS_CHOICES)

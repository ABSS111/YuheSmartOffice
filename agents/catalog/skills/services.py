"""Skill 元数据与 MinIO 文件包的持久化操作。"""

from shutil import copyfileobj
from tempfile import SpooledTemporaryFile
from urllib.parse import quote
from zipfile import ZIP_DEFLATED, ZipFile

from django.db import transaction
from loguru import logger

from __001__rag.models import Tenant
from __001__rag.ops import write_audit
from __001__rag.storage.minio_service import minio_service
from __001__rag.utils.ids import get_uuid

from ...models import Skill
from ..common import ensure_resource_is_unbound


class SkillDeleteConflict(Exception):
    """Skill 的文件包引用需要修正后才能删除。"""


class SkillPackageDeleteError(Exception):
    """MinIO 未确认删除 Skill 文件包。"""


class SkillPackageUploadError(Exception):
    """MinIO 未确认保存 Skill 文件包。"""


def create_skill(
    *, tenant_id: str, user_id: str, name: str, description: str, version: str,
    files: list, paths: list[str], entry_path: str, content: str,
) -> Skill:
    """将完整 Skill 文件包存入 MinIO，再提交它的元数据和文件引用。"""
    Tenant.objects.only("id").get(pk=tenant_id)
    bucket = minio_service.normalize_bucket("skill-packages")
    object_name = f"{quote(tenant_id, safe='')}/{get_uuid()}.zip"
    with SpooledTemporaryFile(max_size=8 * 1024 * 1024) as package:
        # 大文件包可溢写临时磁盘，逐文件复制以保留资源文件及其相对目录。
        with ZipFile(package, "w", compression=ZIP_DEFLATED) as archive:
            for path, uploaded_file in zip(paths, files):
                uploaded_file.seek(0)
                with archive.open(path, "w", force_zip64=True) as target:
                    copyfileobj(uploaded_file, target)
        size = package.tell()
        package.seek(0)
        try:
            try:
                minio_service.upload_file(bucket, object_name, package, size, "application/zip")
            except Exception as exc:
                raise SkillPackageUploadError("Skill 文件包上传失败，请重试。") from exc

            with transaction.atomic():
                skill = Skill.objects.create(
                    tenant_id=tenant_id, name=name, description=description, version=version,
                    content=content, package_ref=f"minio://{bucket}/{object_name}",
                )
                write_audit(
                    tenant_id=tenant_id, user_id=user_id, action="create", resource_type="skill",
                    resource_id=str(skill.pk), detail={"name": name, "version": version, "entry_path": entry_path},
                )
            return skill
        except Exception:
            # 上传响应丢失或数据库提交失败时，清理本次请求的唯一对象供后续重试。
            try:
                minio_service.rm(bucket, object_name, strict=True)
            except Exception:
                logger.exception("清理未完成的 Skill 上传失败 bucket={} object={}", bucket, object_name)
            raise


def delete_skill(*, tenant_id: str, user_id: str, skill_id: int) -> None:
    """删除未被智能体绑定的 Skill 及其专用文件包。"""
    with transaction.atomic():
        skill = Skill.objects.select_for_update().only("name", "package_ref").get(
            tenant_id=tenant_id, skill_id=skill_id,
        )
        ensure_resource_is_unbound(skill)
        package_ref = skill.package_ref
        if package_ref:
            # 文件包引用使用 minio://bucket/object，保留对象键的原始字符。
            bucket, separator, object_name = package_ref.removeprefix("minio://").partition("/")
            if (
                not package_ref.startswith("minio://") or not separator or not object_name
                or not bucket or minio_service.normalize_bucket(bucket) != bucket
            ):
                raise SkillDeleteConflict("Skill 文件包引用无效，请修正后再删除。")

        skill.delete()
        write_audit(
            tenant_id=tenant_id, user_id=user_id, action="delete", resource_type="skill",
            resource_id=str(skill_id), detail={"name": skill.name},
        )

        if not package_ref:
            return
        # 锁定共享引用以处理并发删除。MinIO 对象键区分大小写，需精确比较。
        refs = Skill.objects.select_for_update().filter(package_ref=package_ref).values_list("package_ref", flat=True)
        if any(ref == package_ref for ref in refs):
            return
        try:
            # MinIO 拒绝删除时回滚数据库，保留文件包引用供重试。
            minio_service.rm(bucket, object_name, strict=True)
        except Exception as exc:
            raise SkillPackageDeleteError("Skill 文件包删除失败，请重试。") from exc

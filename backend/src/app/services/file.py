import uuid
import re
import unicodedata
import aiofiles
from pathlib import Path
from typing import Optional
from datetime import datetime
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import UploadFile, HTTPException, status

from app.core.config import get_settings
from app.models import UploadedFile


def check_model_name(name: str) -> None:
    # 与 AccessHub 的模型名约束保持一致，兼容 Windows 客户端和 Linux 服务端。
    if (not name.lower().endswith(".ysm") or name.startswith(".") or ".." in name
            or name != name.strip() or len(name.encode("utf-8")) > 180
            or re.match(r"(?i)^(con|prn|aux|nul|com[1-9]|lpt[1-9])\.", name)
            or any(c in '\\/:*?"<>|' or unicodedata.category(c) in {"Cc", "Cf"} for c in name)):
        raise HTTPException(400, "需要安全的 .ysm 文件名")


def check_model_header(data: bytes) -> None:
    # 对齐上游 LegacyContainerHeader 的类型提示。完整加载仍交由隔离进程内的官方运行库。
    if len(data) < 16 or not data.startswith((b"YSGP\x00\x00\x00\x01", b"YSGP\x00\x00\x00\x02",
                                             b"\xef\xbb\xbfYSGP")):
        raise HTTPException(422, "无法识别 YSM 文件头，请核对文件和版本")


class FileService:
    """文件上传服务"""
    
    @staticmethod
    def get_upload_dir() -> Path:
        """获取上传目录"""
        settings = get_settings()
        upload_path = Path(settings.upload.path)
        upload_path.mkdir(parents=True, exist_ok=True)
        return upload_path
    
    @staticmethod
    def generate_filename(original_name: str) -> str:
        """生成唯一文件名"""
        ext = Path(original_name).suffix.lower()
        unique_id = uuid.uuid4().hex
        timestamp = datetime.now().strftime("%Y%m%d")
        return f"{timestamp}_{unique_id}{ext}"
    
    @classmethod
    async def save_file(
        cls,
        db: AsyncSession,
        file: UploadFile,
        submission_id: Optional[int] = None,
    ) -> UploadedFile:
        """保存上传的文件"""
        settings = get_settings()
        
        # 验证文件类型
        if file.content_type not in settings.upload.allowed_types:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"不支持的文件类型: {file.content_type}"
            )
        
        # 图片入口不能根据上传者声明的 MIME 保存其他后缀的文件。
        formats = {
            "image/jpeg": ((".jpg", ".jpeg"), (b"\xff\xd8\xff",)),
            "image/png": ((".png",), (b"\x89PNG\r\n\x1a\n",)),
            "image/gif": ((".gif",), (b"GIF87a", b"GIF89a")),
            "image/webp": ((".webp",), (b"RIFF",)),
        }
        extensions, headers = formats.get(file.content_type, ((), ()))
        if Path(file.filename or "").suffix.lower() not in extensions:
            raise HTTPException(400, "图片扩展名与类型不符")
        content = await file.read(16)
        if not content.startswith(headers) or (file.content_type == "image/webp" and content[8:12] != b"WEBP"):
            raise HTTPException(400, "图片格式不正确")
        return await cls._persist(db, file, settings.upload.max_size_bytes, submission_id)

    @classmethod
    async def save_attachment(
        cls,
        db: AsyncSession,
        file: UploadFile,
        submission_id: Optional[int] = None,
    ) -> UploadedFile:
        """保存文件题附件。

        与图片走两套把关: 附件按扩展名白名单判定 (浏览器给 .ysm/.zip 一律报
        application/octet-stream, MIME 白名单形同虚设), 体积走更宽的 max_file_size_mb。
        """
        settings = get_settings()

        ext = Path(file.filename or "").suffix.lower()
        allowed = [e.lower() for e in settings.upload.allowed_file_extensions]
        if not ext or ext not in allowed:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"不支持的文件格式, 仅接受 {' / '.join(allowed)}",
            )

        limit = settings.upload.max_file_size_bytes
        if ext == ".ysm":
            check_model_name(file.filename)
            limit = min(limit, 50 * 1024 * 1024)
        if file.size is not None and file.size > limit:
            raise HTTPException(413, "文件大小超过限制")
        if ext == ".ysm":
            check_model_header(await file.read(16))
        return await cls._persist(db, file, limit, submission_id)

    @classmethod
    async def _persist(
        cls,
        db: AsyncSession,
        file: UploadFile,
        limit: int,
        submission_id: Optional[int],
    ) -> UploadedFile:
        """落盘 + 建记录。图片与附件的差异只在前面的准入校验, 存储这一段必须共用。"""
        if not file.filename or len(file.filename) > 255:
            raise HTTPException(400, "文件名无效")
        if file.size is not None and file.size > limit:
            raise HTTPException(413, "文件大小超过限制")
        await file.seek(0)
        stored_name = cls.generate_filename(file.filename)
        upload_dir = cls.get_upload_dir()
        file_path = upload_dir / stored_name

        uploaded_file = UploadedFile(
            filename=file.filename,
            stored_name=stored_name,
            file_path=str(file_path),
            file_size=0,
            mime_type=file.content_type or "application/octet-stream",
            submission_id=submission_id,
        )

        created = False
        try:
            async with aiofiles.open(file_path, "xb") as f:
                created = True
                while chunk := await file.read(1024 * 1024):
                    uploaded_file.file_size += len(chunk)
                    if uploaded_file.file_size > limit:
                        raise HTTPException(413, "文件大小超过限制")
                    await f.write(chunk)
                if not uploaded_file.file_size:
                    raise HTTPException(400, "上传的文件是空的")
            db.add(uploaded_file)
            await db.commit()
        except BaseException:
            if created:
                file_path.unlink(missing_ok=True)
            raise
        await db.refresh(uploaded_file)

        return uploaded_file


    @staticmethod
    def get_file_url(stored_name: str) -> str:
        """获取文件访问 URL"""
        return f"/uploads/{stored_name}"

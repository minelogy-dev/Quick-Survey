"""模型附件只由上传记录决定磁盘路径，预览、下载、发布共用同一份校验。"""
import re
from pathlib import Path

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import Question, Submission, Survey, UploadedFile
from app.services import mod_client
from app.services.file import FileService, check_model_name

_MODEL = re.compile(r"/uploads/([A-Za-z0-9_-]{1,124}\.ysm)", re.IGNORECASE | re.ASCII)


def is_ysm_survey(survey: Survey | None) -> bool:
    code = get_settings().mod.ysm_survey_code
    return bool(code and survey and survey.code == code)


async def _entries(db: AsyncSession, submission: Submission) -> list[dict]:
    file_questions = set(await db.scalars(
        select(Question.id).where(Question.survey_id == submission.survey_id, Question.type == "file")
    ))
    return [entry for answer in submission.answers
            if answer.question_id in file_questions and isinstance(answer.content, dict)
            and isinstance(answer.content.get("files"), list)
            for entry in answer.content["files"] if isinstance(entry, dict)]


def _stored(entry: dict) -> str:
    url = entry.get("url")
    match = _MODEL.fullmatch(url) if isinstance(url, str) else None
    if not match or not isinstance(entry.get("name"), str) or type(entry.get("size")) is not int:
        raise HTTPException(422, "模型附件信息无效")
    check_model_name(entry["name"])
    return match.group(1)


async def bind_models(db: AsyncSession, submission: Submission, survey: Survey) -> None:
    """在同一提交事务内认领模型，禁止其他答卷复用已经绑定的上传。"""
    dedicated = is_ysm_survey(survey)
    if not dedicated and not any(a.content.get("files") for a in submission.answers):
        return
    entries = await _entries(db, submission)
    if dedicated and len(entries) != 1:
        raise HTTPException(422, "每次投稿只接受一个 .ysm 文件")
    for entry in entries:
        if not dedicated and not str(entry.get("url", "")).lower().endswith(".ysm"):
            continue
        name = _stored(entry)
        if not 0 < entry["size"] <= 50 * 1024 * 1024:
            raise HTTPException(422, "模型附件大小无效")
        result = await db.execute(
            update(UploadedFile).where(
                UploadedFile.stored_name == name, UploadedFile.submission_id.is_(None),
                UploadedFile.filename == entry["name"], UploadedFile.file_size == entry["size"],
            ).values(submission_id=submission.id)
        )
        if result.rowcount != 1:
            raise HTTPException(422, "模型附件已绑定或与上传记录不符，请重新上传")


async def model_attachment(db: AsyncSession, submission: Submission, stored_name: str) -> tuple[Path, UploadedFile]:
    if not _MODEL.fullmatch("/uploads/" + stored_name):
        raise HTTPException(404, "未找到该模型附件")
    upload = await db.scalar(select(UploadedFile).where(
        UploadedFile.stored_name == stored_name, UploadedFile.submission_id == submission.id
    ))
    if not upload:
        raise HTTPException(404, "未找到该模型附件")
    entries = [e for e in await _entries(db, submission) if e.get("url") == "/uploads/" + stored_name]
    if (len(entries) != 1 or _stored(entries[0]) != stored_name
            or upload.filename != entries[0]["name"] or upload.file_size != entries[0]["size"]
            or not 0 < upload.file_size <= 50 * 1024 * 1024):
        raise HTTPException(422, "投稿附件与上传记录不符")
    path = FileService.get_upload_dir().resolve() / stored_name
    if (path.is_symlink() or not path.is_file() or Path(upload.file_path).resolve() != path
            or path.stat().st_size != upload.file_size):
        raise HTTPException(422, "找不到完整的原始附件")
    return path, upload


async def publish_submission(db: AsyncSession, submission: Submission, token: str) -> None:
    survey = submission.survey
    if (not is_ysm_survey(survey) or survey.category != "collection"
            or not survey.review_required or survey.action_add_whitelist or survey.action_issue_code):
        raise HTTPException(409, "请检查 YSM 问卷设置，需启用人工审核并关闭加白")
    entries = await _entries(db, submission)
    if len(entries) != 1:
        raise HTTPException(422, "每次投稿只接受一个 .ysm 文件")
    path, upload = await model_attachment(db, submission, _stored(entries[0]))
    await mod_client.publish_ysm(path, upload.filename, token)

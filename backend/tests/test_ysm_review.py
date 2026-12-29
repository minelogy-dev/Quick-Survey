"""YSM 审核使用单独问卷和本次管理员凭证。测试文件不需要真实模型。"""
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import HTTPException, UploadFile
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.datastructures import Headers

from app.core.config import get_settings
from app.db import Base, get_db
from app.models import Answer, Submission, UploadedFile
from app.schemas import SurveyCreate, SurveyUpdate, SubmissionReview
from app.services import mod_client, ysm
from app.services.file import FileService
from app.services.survey import SurveyService, SubmissionService


# 只测试入口的格式初筛，完整模型解析由 AccessHub 负责。
MODEL = b"\xef\xbb\xbfYSGP" + b"x" * 24
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 24


def upload(name, data, mime="application/octet-stream"):
    return UploadFile(BytesIO(data), size=len(data), filename=name, headers=Headers({"content-type": mime}))


@pytest.fixture
async def example(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'qa.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        form = SurveyCreate(title="模型", category="collection", review_required=True,
                            questions=[{"title": "模型", "type": "file"}])
        survey = await SurveyService.create_survey(db, form)
        other = await SurveyService.create_survey(db, form)
        settings = get_settings()
        monkeypatch.setattr(settings.mod, "ysm_survey_code", survey.code)
        monkeypatch.setattr(settings.mod, "api_base", "http://127.0.0.1:22222")
        monkeypatch.setattr(settings.upload, "path", str(tmp_path))
        path = tmp_path / "abc_12.ysm"
        path.write_bytes(MODEL)
        entry = {"url": "/uploads/" + path.name, "name": "模型.ysm", "size": len(MODEL)}
        upload = UploadedFile(filename=entry["name"], stored_name=path.name, file_path=str(path),
                              file_size=len(MODEL), mime_type="application/octet-stream")
        own = Submission(survey_id=survey.id, status="pending")
        copy = Submission(survey_id=other.id, status="pending")
        db.add_all([own, copy, upload])
        await db.flush()
        upload.submission_id = own.id
        await db.commit()
        survey = await SurveyService.get_survey_by_id(db, survey.id)
        db.add(Answer(submission_id=own.id, question_id=survey.questions[0].id, content={"files": [entry]}))
        await db.commit()
        db.expire_all()
        yield db, path
    await engine.dispose()


async def decide(db, row, status="approved"):
    sub = await SubmissionService.get_submission_by_id(db, row)
    return await SubmissionService.review_submission(db, sub, SubmissionReview(status=status), 5, "review-token")


async def test_approved_uses_panel_login_and_real_upload(example, monkeypatch):
    db, path = example
    async def reply(client, url, *, files, headers):
        assert url == "http://127.0.0.1:22222/api/v1/ysm/models"
        assert headers == {"Authorization": "Bearer review-token"}
        assert files["file"][1].read() == path.read_bytes()
        return httpx.Response(202, json={"success": True, "data": {
            "filename": "模型.ysm", "reloadRequested": True}})
    monkeypatch.setattr(httpx.AsyncClient, "post", reply)
    assert (await decide(db, 1)).status == "approved"
    with pytest.raises(HTTPException) as e:
        await decide(db, 1)
    assert e.value.status_code == 409


async def test_separate_queue_reject_and_namesake_never_publish(example, monkeypatch):
    db, _ = example
    publish = AsyncMock()
    monkeypatch.setattr(mod_client, "publish_ysm", publish)
    for flag, row in [(True, 1), (False, 2)]:
        items, count = await SubmissionService.get_submissions(db, category="collection", ysm=flag)
        assert count == 1 and items[0].id == row
    assert (await decide(db, 1, "rejected")).status == "rejected"
    assert (await decide(db, 2)).status == "approved"
    publish.assert_not_awaited()


@pytest.mark.parametrize("code", [401, 409, 503, 202])
async def test_no_false_approval_when_mod_fails_or_does_not_confirm(example, monkeypatch, code):
    db, _ = example
    monkeypatch.setattr(httpx.AsyncClient, "post", AsyncMock(return_value=httpx.Response(code, json={})))
    with pytest.raises(HTTPException):
        await decide(db, 1)
    row = await SubmissionService.get_submission_by_id(db, 1)
    assert row.status == "pending" and row.reviewed_at is None


async def test_missing_file_and_disabling_review_are_rejected(example, monkeypatch):
    db, path = example
    spy = AsyncMock()
    monkeypatch.setattr(mod_client, "publish_ysm", spy)
    sub = await SubmissionService.get_submission_by_id(db, 1)
    with pytest.raises(HTTPException):
        await SurveyService.update_survey(db, sub.survey, SurveyUpdate(review_required=False))
    path.unlink()
    with pytest.raises(HTTPException):
        await decide(db, 1)
    spy.assert_not_awaited()


@pytest.mark.parametrize("name,data", [
    ("CON.ysm", MODEL),
    (" 角色.ysm", MODEL),
    ("模" * 60 + ".ysm", MODEL),
    ("角色.ysm", b"YSGP"),
    ("角色.ysm", PNG),
    ("角色.ysm", b"YSGP\x00\x00\x00\x04" + b"x" * 24),
])
async def test_reject_invalid_model_before_storage(example, name, data):
    db, path = example
    with pytest.raises(HTTPException) as error:
        await FileService.save_attachment(db, upload(name, data))
    assert error.value.status_code in (400, 422)
    assert list(path.parent.glob("*.ysm")) == [path]


@pytest.mark.parametrize("version", [1, 2, 3])
async def test_recognized_model_headers(example, version):
    db, _ = example
    data = MODEL if version == 3 else b"YSGP" + version.to_bytes(4, "big") + b"x" * 24
    saved = await FileService.save_attachment(db, upload("模型.YSM", data))
    assert saved.filename == "模型.YSM"
    assert saved.stored_name.endswith(".ysm")
    assert Path(saved.file_path).read_bytes() == data


async def test_model_size_limit_on_metadata_and_stream(example, monkeypatch):
    db, path = example
    monkeypatch.setattr(get_settings().upload, "max_file_size_mb", 1)
    oversized = MODEL.ljust(1024 * 1024 + 1, b"x")
    for size in (len(oversized), None):
        part = upload("模型.ysm", oversized)
        part.size = size
        with pytest.raises(HTTPException) as error:
            await FileService.save_attachment(db, part)
        assert error.value.status_code in (400, 413)
    assert list(path.parent.glob("*.ysm")) == [path]
    saved = await FileService.save_attachment(db, upload("模型.ysm", oversized[:-1]))
    assert saved.file_size == 1024 * 1024


async def test_image_upload_checks_type_extension_and_prefix(example):
    db, path = example
    for name, data, mime in (
        ("图.ysm", PNG, "image/png"),
        ("图.png", PNG, "image/jpeg"),
        ("图.png", MODEL, "image/png"),
        ("图.webp", b"RIFF" + b"x" * 20, "image/webp"),
    ):
        with pytest.raises(HTTPException) as error:
            await FileService.save_file(db, upload(name, data, mime))
        assert error.value.status_code == 400
    assert list(path.parent.glob("*.ysm")) == [path]
    saved = await FileService.save_file(db, upload("图.png", PNG, "image/png"))
    assert Path(saved.file_path).read_bytes() == PNG


async def test_public_uploads_and_private_model_route(example):
    from app.main import create_app

    db, path = example
    regular = await FileService.save_attachment(db, upload("说明.txt", b"hello", "text/plain"))
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.get("/uploads/" + path.name)).status_code == 404
        assert (await client.head("/uploads/" + path.name)).status_code == 404
        assert (await client.get("/uploads/" + regular.stored_name)).content == b"hello"
        response = await client.get(f"/api/v1/submissions/1/models/{path.name}")
        assert response.status_code == 401


async def test_model_attachment_requires_owning_submission(example, monkeypatch):
    db, path = example
    owning = await SubmissionService.get_submission_by_id(db, 1)
    resolved, uploaded = await ysm.model_attachment(db, owning, path.name)
    assert resolved == path.resolve() and uploaded.submission_id == owning.id

    # 同一问卷、同一题、完全相同的附件元数据也不能改变上传记录归属。
    original = owning.answers[0]
    other = Submission(survey_id=owning.survey_id, status="pending", answers=[
        Answer(question_id=original.question_id, content=original.content)
    ])
    db.add(other)
    await db.commit()
    other = await SubmissionService.get_submission_by_id(db, other.id)
    with pytest.raises(HTTPException):
        await ysm.model_attachment(db, other, path.name)
    publish = AsyncMock()
    monkeypatch.setattr(mod_client, "publish_ysm", publish)
    with pytest.raises(HTTPException):
        await decide(db, other.id)
    publish.assert_not_awaited()


async def test_binding_is_atomic_and_cannot_be_reused(example):
    from app.schemas import SubmissionCreate
    db, _ = example
    saved = await FileService.save_attachment(db, upload("角色.ysm", MODEL))
    survey = await SurveyService.get_survey_by_id(db, 1)
    entry = {"name": saved.filename, "url": "/uploads/" + saved.stored_name, "size": len(MODEL)}
    submission = SubmissionCreate(answers=[
        {"question_id": survey.questions[0].id, "content": {"files": [entry]}}
    ])
    first = await SubmissionService.create_submission(db, survey, submission)
    first_id, stored = first.id, saved.stored_name
    with pytest.raises(HTTPException) as exc:
        await SubmissionService.create_submission(db, survey, submission)
    assert exc.value.status_code == 422
    owning = await SubmissionService.get_submission_by_id(db, first_id)
    path, upload_record = await ysm.model_attachment(db, owning, stored)
    assert upload_record.submission_id == first_id and path.read_bytes() == MODEL
    assert await SubmissionService.get_submission_by_id(db, first_id + 1) is None


async def test_download_only_for_live_admin_and_original_submission(example, monkeypatch):
    from types import SimpleNamespace
    from app.core import get_current_user
    from app.main import create_app

    db, path = example
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=5)
    url = f"/api/v1/submissions/1/models/{path.name}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test",
                                 headers={"Authorization": "Bearer test-admin"}) as client:
        async def status(_self, method, endpoint, **kwargs):
            assert str(endpoint) == "http://127.0.0.1:22222/api/v1/admin/me"
            assert kwargs["headers"]["Authorization"] == "Bearer test-admin"
            return httpx.Response(reply, request=httpx.Request(method, endpoint), json={
                "success": True, "data": {"id": 5, "isAdmin": True}
            })
        original = httpx.AsyncClient.get

        async def check(self, endpoint, **kwargs):
            if self is client:
                return await original(self, endpoint, **kwargs)
            return await status(self, "GET", endpoint, **kwargs)
        monkeypatch.setattr(httpx.AsyncClient, "get", check)
        reply = 401
        assert (await client.get(url)).status_code == 401
        reply = 200
        assert (await client.get(url.replace("/1/models/", "/2/models/"))).status_code == 404
        result = await client.get(url)
        assert result.status_code == 200 and result.content == MODEL
        assert result.headers["content-disposition"].startswith("attachment;")
        assert result.headers["content-type"] == "application/octet-stream"
        assert result.headers["x-content-type-options"] == "nosniff"
        assert "no-store" in result.headers["cache-control"]
        sub = await SubmissionService.get_submission_by_id(db, 1)
        assert sub.status == "pending" and sub.first_viewed_at is None

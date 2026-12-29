"""
Convenient-access mod 后端客户端。

审核模型时仅使用审核请求的管理员 JWT。玩家凭 token 自助领码时，问卷后端以服务端身份 (X-API-Key) 调 mod 的
POST /api/v1/whitelist/regcode 为该玩家名签发一次性注册码。明文码经此一跳返回给玩家,
严禁写入日志。配置缺失或 mod 返回异常一律抛 HTTPException 自然冒泡, 不静默吞。
"""
import httpx
from pathlib import Path
from fastapi import HTTPException

from app.core.config import get_settings


async def verify_model_reviewer(token: str, admin_id: int) -> None:
    """使用 AccessHub 本次登录的实时账号状态，拒绝停用账号和服务密钥。"""
    base = get_settings().mod.api_base.rstrip("/")
    if not base or not token:
        raise HTTPException(503, "未配置模型审核服务")
    try:
        async with httpx.AsyncClient(timeout=6.0, trust_env=False, follow_redirects=False) as client:
            result = await client.get(f"{base}/api/v1/admin/me", headers={"Authorization": f"Bearer {token}"})
        if result.status_code in (401, 403):
            raise HTTPException(401, "审核登录已失效")
        result.raise_for_status()
        body = result.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, "无法确认审核权限") from exc
    info = body.get("data") if isinstance(body, dict) else None
    if (not isinstance(info, dict) or body.get("success") is not True
            or info.get("isAdmin") is not True or info.get("id") != admin_id):
        raise HTTPException(403, "当前账号无模型审核权限")


async def publish_ysm(path: Path, filename: str, token: str) -> None:
    """仅转发本次审核的管理员凭据给已配置的 MOD。禁止机器人密钥回退和重定向。"""
    base = get_settings().mod.api_base.rstrip("/")
    if not base or not token:
        raise HTTPException(503, "缺少 AccessHub 地址或管理员登录凭据")
    try:
        async with httpx.AsyncClient(timeout=100.0, trust_env=False, follow_redirects=False) as client:
            with path.open("rb") as stream:
                response = await client.post(
                    f"{base}/api/v1/ysm/models",
                    files={"file": (filename, stream, "application/octet-stream")},
                    headers={"Authorization": f"Bearer {token}"},
                )
    except (httpx.RequestError, OSError) as exc:
        raise HTTPException(502, "发布结果未确认，请核对模型目录和游戏日志后再试") from exc
    try:
        body = response.json()
    except ValueError:
        body = {}
    result = body.get("data") if isinstance(body, dict) else None
    if (response.status_code == 202 and isinstance(result, dict) and body.get("success") is True
            and result.get("reloadRequested") is True and result.get("filename") == filename):
        return
    messages = {
        400: "模型文件名无效", 401: "管理员登录已失效，请重新登录",
        409: "已有同名模型，未覆盖。请核对模型目录和日志",
        413: "模型超过预览或上传上限", 422: "模型无法载入，请核对文件和版本",
        429: "有模型正在处理，请稍后重试", 503: "YSM 未就绪或正在重载，请稍后重试",
        504: "处理超时，请核对模型目录和日志后再试",
    }
    raise HTTPException(502, messages.get(response.status_code, "未确认热重载，请核对游戏日志"))


async def issue_registration_code(player_name: str) -> dict:
    """
    向 mod 取得绑定 player_name 的一次性注册码。

    Returns:
        {"registration_code": str, "code_expires_minutes": int}

    Raises:
        HTTPException: mod 未配置 / 网络失败 / mod 返回非成功 / 响应缺少注册码。
    """
    settings = get_settings()
    base = settings.mod.api_base.rstrip("/")
    api_key = settings.mod.api_key

    if not base or not api_key:
        raise HTTPException(status_code=503, detail="领码功能未配置 (缺少 mod 后端地址或密钥)")

    url = f"{base}/api/v1/whitelist/regcode"
    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                url,
                json={"name": player_name},
                headers={"X-API-Key": api_key},
                timeout=10.0,
            )
    except httpx.RequestError as e:
        raise HTTPException(status_code=502, detail="无法连接发码服务, 请稍后重试") from e

    body = resp.json() if resp.content else {}
    if resp.status_code != 200 or not body.get("success"):
        # 透传 mod 的可读错误 (如认证未启用 409), 但不暴露内部细节
        msg = (body.get("error") or {}).get("message") if isinstance(body.get("error"), dict) else None
        raise HTTPException(status_code=502, detail=msg or "发码服务返回异常, 请联系管理员")

    data = body.get("data") or {}
    code = data.get("registration_code")
    if not code:
        raise HTTPException(status_code=502, detail="发码服务未返回注册码, 请联系管理员")

    return {
        "registration_code": code,
        "code_expires_minutes": data.get("code_expires_minutes"),
    }

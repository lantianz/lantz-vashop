import hmac
import logging
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

from cryptography.fernet import InvalidToken
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .login import LoginManager
from .qq import fetch_today_shop
from .store import UserStore

BASE_DIR = Path(__file__).resolve().parent.parent
logger = logging.getLogger(__name__)
bearer = HTTPBearer(auto_error=False)


class NewUser(BaseModel):
    label: str = Field(min_length=1, max_length=80)


class UserInfo(BaseModel):
    id: str
    label: str
    created_at: str
    qq_linked: bool
    linked_at: str | None


class UserWithToken(UserInfo):
    token: str


class LoginInfo(BaseModel):
    login_id: str | None
    state: Literal["idle", "linked", "starting", "waiting", "scanned", "success", "expired", "error"]
    message: str
    has_qr: bool
    qq_linked: bool


class GroupLoginStart(BaseModel):
    ticket: str = Field(pattern=r"^[A-Za-z0-9_-]{32}$")


class GroupLoginConfirm(BaseModel):
    code: str = Field(pattern=r"^[0-9a-f]{24}$")


class Skin(BaseModel):
    name: str


class ShopInfo(BaseModel):
    date: str
    skins: list[Skin]


def public_user(user: sqlite3.Row):
    return UserInfo(id=user["id"], label=user["label"], created_at=user["created_at"],
                    qq_linked=bool(user["qq_auth"]), linked_at=user["linked_at"])


def fail(status: int, code: str, message: str):
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return HTTPException(status, detail={"code": code, "message": message}, headers=headers)


def create_app(store: UserStore, admin_token: str, max_active: int = 32) -> FastAPI:
    app = FastAPI(title="无畏契约每日商店服务", version="1.0.0")
    manager = LoginManager(store, max_active=max_active)
    app.state.login_manager = manager

    @app.middleware("http")
    async def response_headers(request: Request, call_next):
        response = await call_next(request)
        if request.url.path.startswith("/api/") or request.url.path in {"/", "/qq-bind"}:
            response.headers["Cache-Control"] = "no-store"
        if request.url.path in {"/", "/qq-bind"}:
            response.headers["Content-Security-Policy"] = (
                "default-src 'self'; img-src 'self' blob:; object-src 'none'; "
                "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
            )
            response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    def get_token(credentials: HTTPAuthorizationCredentials | None = Depends(bearer)):
        if not credentials or not credentials.credentials.isascii() or len(credentials.credentials) > 128:
            raise fail(401, "unauthorized", "请使用有效的 Bearer Token")
        return credentials.credentials

    def require_admin(token: str = Depends(get_token)):
        if not hmac.compare_digest(token, admin_token):
            raise fail(403, "forbidden", "需要管理员令牌")

    def require_user(token: str = Depends(get_token)):
        user = store.authenticate(token)
        if user is None:
            raise fail(401, "unauthorized", "用户令牌无效")
        return user

    @app.get("/health", tags=["系统"])
    def health():
        with store.connect() as db:
            db.execute("SELECT 1").fetchone()
        return {"ok": True}

    @app.post("/api/v1/users", response_model=UserWithToken, status_code=201, tags=["管理员"], dependencies=[Depends(require_admin)])
    def create_user(body: NewUser):
        label = body.label.strip()
        if not label:
            raise fail(422, "invalid_label", "用户名称不能为空")
        user, token = store.create(label)
        return UserWithToken(**public_user(user).model_dump(), token=token)

    @app.get("/api/v1/users", response_model=list[UserInfo], tags=["管理员"], dependencies=[Depends(require_admin)])
    def list_users():
        return [public_user(user) for user in store.list()]

    @app.post("/api/v1/users/{user_id}/token", tags=["管理员"], dependencies=[Depends(require_admin)])
    def rotate_user_token(user_id: str):
        token = store.rotate_token(user_id)
        if token is None:
            raise fail(404, "user_not_found", "用户不存在")
        return {"id": user_id, "token": token}

    @app.get("/api/v1/me", response_model=UserInfo, tags=["用户"])
    def me(user=Depends(require_user)):
        return public_user(user)

    @app.post("/api/v1/qq/login", response_model=LoginInfo, tags=["QQ 登录"])
    def start_login(rebind: bool = False, user=Depends(require_user)):
        try:
            return manager.start(user["id"], rebind)
        except RuntimeError as exc:
            if str(exc) == "cooldown":
                raise fail(429, "login_cooldown", "请间隔十秒后重试") from exc
            if str(exc) == "busy":
                raise fail(429, "login_busy", "登录服务繁忙，请稍后重试") from exc
            raise

    @app.get("/api/v1/qq/login", response_model=LoginInfo, tags=["QQ 登录"])
    def login_status(user=Depends(require_user)):
        return manager.status(user["id"])

    @app.get("/api/v1/qq/login/{login_id}/qr", tags=["QQ 登录"],
             responses={200: {"content": {"image/png": {}}, "description": "QR code"}}, response_class=Response)
    def qr_code(login_id: str, user=Depends(require_user)):
        png = manager.qr(user["id"], login_id)
        if not png:
            raise fail(404, "qr_unavailable", "二维码尚未生成或已失效")
        return Response(png, media_type="image/png")

    @app.post("/api/v1/qq/group/ticket", tags=["QQ 群绑定"])
    def group_ticket(user=Depends(require_user)):
        return {"ticket": manager.group_ticket(user["id"])}

    @app.post("/api/v1/qq/group/start", tags=["QQ 群绑定"])
    def group_start(body: GroupLoginStart):
        try:
            browser_token = manager.group_start(body.ticket)
        except RuntimeError as exc:
            if str(exc) == "busy":
                raise fail(429, "login_busy", "登录服务繁忙，请稍后重试") from exc
            raise
        if not browser_token:
            raise fail(404, "ticket_expired", "入口已过期，请回群里发送 /瓦 登录")
        return {"browser_token": browser_token}

    @app.get("/api/v1/qq/group/status", tags=["QQ 群绑定"])
    def group_status(token: str = Depends(get_token)):
        status = manager.group_status(token)
        if status is None:
            raise fail(404, "login_expired", "扫码会话已失效，请重新打开绑定入口")
        return status

    @app.get("/api/v1/qq/group/qr", tags=["QQ 群绑定"], response_class=Response)
    def group_qr(token: str = Depends(get_token)):
        png = manager.group_qr(token)
        if not png:
            raise fail(404, "qr_unavailable", "扫码状态已更新或二维码已失效")
        return Response(png, media_type="image/png")

    @app.post("/api/v1/qq/group/confirm", tags=["QQ 群绑定"])
    def group_confirm(body: GroupLoginConfirm, user=Depends(require_user)):
        if not manager.group_confirm(user["id"], body.code):
            raise fail(409, "confirmation_invalid", "确认码无效或已过期，请使用自己扫码页面里的确认命令。")
        return {"ok": True}

    @app.delete("/api/v1/qq/session", tags=["QQ 登录"])
    def logout(user=Depends(require_user)):
        manager.logout(user["id"])
        return {"ok": True}

    @app.get("/api/v1/shop/today", response_model=ShopInfo, tags=["每日商店"])
    def today(user=Depends(require_user)):
        credential = user["qq_auth"]
        if not credential:
            raise fail(409, "login_required", "请先完成 QQ 扫码登录")
        try:
            auth = store.read_auth(user)
        except (InvalidToken, ValueError, KeyError) as exc:
            logger.error("Stored credential could not be decrypted or validated")
            raise fail(500, "credential_invalid", "服务器凭证无法读取，请联系管理员") from exc
        try:
            names = fetch_today_shop(auth)
        except PermissionError as exc:
            if store.clear_auth(user["id"], expected=credential):
                raise fail(409, "login_required", "QQ 凭证已失效，请重新扫码") from exc
            raise fail(409, "account_changed", "账号状态已更新，请重新查询") from exc
        except Exception as exc:
            logger.warning("Upstream shop request failed: %s", type(exc).__name__)
            raise fail(502, "upstream_error", "上游商店查询失败，请稍后重试") from exc
        if store.get(user["id"])["qq_auth"] != credential:
            raise fail(409, "account_changed", "账号状态已更新，请重新查询")
        return ShopInfo(date=datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat(),
                        skins=[Skin(name=name) for name in names])

    static = BASE_DIR / "static"
    app.mount("/static", StaticFiles(directory=static), name="static")

    @app.get("/", include_in_schema=False)
    def home():
        return FileResponse(static / "index.html")

    @app.get("/qq-bind", include_in_schema=False)
    def qq_bind():
        return FileResponse(static / "qq-bind.html")

    return app


def app_factory():
    load_dotenv(BASE_DIR / ".env")
    key = os.environ.get("STORE_ENCRYPTION_KEY", "")
    admin = os.environ.get("STORE_ADMIN_TOKEN", "")
    if not key or len(admin) < 32 or not admin.isascii():
        raise RuntimeError("请先运行 python init_config.py 或配置 STORE_ENCRYPTION_KEY 和 STORE_ADMIN_TOKEN")
    path = Path(os.environ.get("STORE_DB_PATH", str(BASE_DIR / "data" / "store.db")))
    limit = int(os.environ.get("STORE_MAX_ACTIVE_LOGINS", "32"))
    if limit < 1:
        raise RuntimeError("STORE_MAX_ACTIVE_LOGINS 必须大于0")
    return create_app(UserStore(path, key), admin, max_active=limit)

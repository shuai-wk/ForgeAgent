import asyncio
import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from uuid import UUID, uuid4

import jwt
import sqlalchemy as sa
from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from forgeagent.db.schema import refresh, sessions, users

from .common import Identity, Problem, Resources, resources

router = APIRouter(prefix="/v1/auth")
hasher = PasswordHasher()
dummy = hasher.hash(secrets.token_urlsafe())
INVALID = "登录状态无效，请重新登录"


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Credentials(Input):
    username: str = Field(pattern=r"^[a-zA-Z0-9_.-]{3,48}$")
    password: SecretStr = Field(min_length=10, max_length=128)


class Rotation(Input):
    refresh_token: SecretStr


def unauthorized() -> Problem:
    return Problem(401, "INVALID_SESSION", INVALID)


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def csrf(key: str, sid: UUID) -> str:
    return hmac.digest(key.encode(), b"csrf:" + sid.bytes, "sha256").hex()


def origin(request: Request, r: Resources) -> None:
    if request.headers.get("origin") != r.origin:
        raise Problem(403, "ORIGIN", "请求来源不受信任")


def verify_browser(request: Request, r: Resources, sid: UUID) -> None:
    origin(request, r)
    if not hmac.compare_digest(
        request.headers.get("x-csrf-token", "").encode(), csrf(r.key, sid).encode()
    ):
        raise Problem(403, "CSRF", "请求校验失败")


async def current(request: Request) -> Identity:
    r = resources(request)
    header = request.headers.get("authorization")
    browser = header is None
    raw = (
        request.cookies.get("access", "")
        if browser
        else header.removeprefix("Bearer ")
        if header and header.startswith("Bearer ")
        else ""
    )
    try:
        data = jwt.decode(
            raw,
            r.key,
            algorithms=["HS256"],
            issuer="forgeagent",
            audience="forgeagent-api",
            options={"require": ["sub", "sid", "iat", "exp", "iss", "aud"]},
        )
        identity = Identity(UUID(data["sub"]), UUID(data["sid"]), browser)
    except (jwt.InvalidTokenError, ValueError, TypeError, AttributeError):
        raise unauthorized() from None
    request.state.access_exp = int(data["exp"])
    await check_session(r, identity)
    if browser and request.method not in ("GET", "HEAD"):
        verify_browser(request, r, identity.session)
    await r.cache.limit(f"user:{identity.user}", 120)
    return identity


async def check_session(r: Resources, identity: Identity) -> None:
    async with r.db.connect() as conn:
        active = await conn.scalar(
            sa.select(sessions.c.id)
            .join(users)
            .where(
                sessions.c.id == identity.session,
                sessions.c.user_id == identity.user,
                users.c.enabled,
                sessions.c.browser == identity.browser,
                sessions.c.revoked_at.is_(None),
                sessions.c.expires_at > sa.func.now(),
            )
        )
    if not active:
        raise unauthorized()


Actor = Annotated[Identity, Depends(current)]


async def entry(request: Request) -> Resources:
    r = resources(request)
    if request.headers.get("origin"):
        origin(request, r)
    await r.cache.limit(
        "login:" + (request.client.host if request.client else "unknown"), 20, required=True
    )
    return r


@router.post("/register", status_code=201)
async def register(request: Request, body: Credentials) -> dict[str, Any]:
    r = await entry(request)
    if not r.registration:
        raise Problem(403, "REGISTRATION_DISABLED", "演示注册未启用")
    name = body.username.lower()
    hashed = await asyncio.to_thread(hasher.hash, body.password.get_secret_value())
    async with r.db.begin() as conn:
        uid = await conn.scalar(
            insert(users)
            .values(id=uuid4(), username=name, password_hash=hashed)
            .on_conflict_do_nothing()
            .returning(users.c.id)
        )
        if not uid:
            raise Problem(409, "NAME_TAKEN", "用户名不可用")
    return {"id": uid, "username": name}


async def issue(
    conn: AsyncConnection, r: Resources, identity: Identity, response: Response, expires: datetime
) -> tuple[str, dict[str, Any]]:
    now = datetime.now(UTC)
    lifetime = min(900, int((expires - now).total_seconds()))
    if lifetime <= 0:
        raise unauthorized()
    token = jwt.encode(
        {
            "sub": str(identity.user),
            "jti": str(uuid4()),
            "sid": str(identity.session),
            "iss": "forgeagent",
            "aud": "forgeagent-api",
            "iat": now,
            "exp": now + timedelta(seconds=lifetime),
        },
        r.key,
        algorithm="HS256",
    )
    secret = secrets.token_urlsafe(48)
    hashed = digest(secret)
    await conn.execute(refresh.insert().values(digest=hashed, session_id=identity.session))
    result: dict[str, Any] = {"user_id": identity.user, "expires_in": lifetime}
    if identity.browser:
        for key, value, age in (
            ("access", token, lifetime),
            ("refresh", secret, int((expires - now).total_seconds())),
        ):
            response.set_cookie(
                key,
                value,
                max_age=age,
                secure=True,
                httponly=True,
                samesite="strict",
                path="/v1/auth/refresh" if key == "refresh" else "/",
            )
        result["csrf"] = csrf(r.key, identity.session)
    else:
        result.update(access_token=token, refresh_token=secret, token_type="bearer")
    return hashed, result


@router.post("/login")
async def login(
    request: Request, response: Response, body: Credentials, browser: bool = False
) -> dict[str, Any]:
    r = await entry(request)
    if browser:
        origin(request, r)
    elif "origin" in request.headers:
        raise Problem(403, "BROWSER_REQUIRED", "浏览器须使用 Cookie 登录")
    async with r.db.connect() as conn:
        user = (
            (await conn.execute(sa.select(users).where(users.c.username == body.username.lower())))
            .mappings()
            .first()
        )
    try:
        await asyncio.to_thread(
            hasher.verify,
            user["password_hash"] if user else dummy,
            body.password.get_secret_value(),
        )
    except VerifyMismatchError:
        user = None
    if not user or not user["enabled"]:
        raise Problem(401, "INVALID_LOGIN", "用户名或密码错误")
    who = Identity(user["id"], uuid4(), browser)
    expires = datetime.now(UTC) + timedelta(days=7)
    async with r.db.begin() as conn:
        await conn.execute(
            sessions.insert().values(
                id=who.session, user_id=who.user, browser=browser, expires_at=expires
            )
        )
        _, result = await issue(conn, r, who, response, expires)
    return result


@router.post("/refresh")
async def rotate(
    request: Request, response: Response, body: Rotation | None = None
) -> dict[str, Any]:
    r = resources(request)
    token = (
        request.cookies.get("refresh", "") if not body else body.refresh_token.get_secret_value()
    )
    key = digest(token)
    async with r.db.begin() as conn:
        sid = await conn.scalar(sa.select(refresh.c.session_id).where(refresh.c.digest == key))
        if sid is None:
            raise unauthorized()
        session = (
            (
                await conn.execute(
                    sa.select(sessions)
                    .join(users)
                    .where(
                        sessions.c.id == sid,
                        sessions.c.revoked_at.is_(None),
                        users.c.enabled,
                        sessions.c.expires_at > sa.func.now(),
                    )
                    .with_for_update(of=sessions)
                )
            )
            .mappings()
            .first()
        )
        if not session or session["browser"] != (body is None):
            raise unauthorized()
        if session["browser"]:
            verify_browser(request, r, sid)
        used = await conn.scalar(sa.select(refresh.c.used_at).where(refresh.c.digest == key))
        if used is None:
            who = Identity(session["user_id"], sid, session["browser"])
            replacement, result = await issue(conn, r, who, response, session["expires_at"])
            await conn.execute(
                refresh.update()
                .where(refresh.c.digest == key)
                .values(used_at=sa.func.now(), replacement=replacement)
            )
            return result
        # Commit the revocation before raising 401.
        await conn.execute(
            sessions.update().where(sessions.c.id == sid).values(revoked_at=sa.func.now())
        )
    raise unauthorized()


@router.get("/me")
async def me(request: Request, who: Actor) -> dict[str, Any]:
    return {
        "user_id": who.user,
        "csrf": csrf(resources(request).key, who.session) if who.browser else None,
    }


@router.post("/logout")
async def logout(request: Request, response: Response, who: Actor) -> dict[str, bool]:
    async with resources(request).db.begin() as conn:
        await conn.execute(
            sessions.update().where(sessions.c.id == who.session).values(revoked_at=sa.func.now())
        )
    if who.browser:
        response.delete_cookie("access", secure=True, httponly=True, samesite="strict")
        response.delete_cookie(
            "refresh", path="/v1/auth/refresh", secure=True, httponly=True, samesite="strict"
        )
    return {"ok": True}

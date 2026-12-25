import hmac
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, Literal
from uuid import UUID, uuid4

import sqlalchemy as sa
from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import Field
from sqlalchemy.ext.asyncio import AsyncConnection

from forgeagent.db.schema import audit, members, projects, records, users
from forgeagent.qa.service import revoke as revoke_chat
from forgeagent.tasks.service import revoke, revoke_approver

from .auth import Actor, Input, digest
from .common import Problem, Resources, missing, resources

router = APIRouter(prefix="/v1/projects")
Role = Literal["Owner", "Developer", "Viewer"]
Name = Annotated[str, Field(min_length=1, max_length=128, pattern=r"\S")]
Size = Annotated[int, Query(ge=1, le=100)]
Row = dict[str, Any]


class Create(Input):
    name: Name


class Change(Input):
    name: Name | None = None
    archive: bool = False


class Member(Input):
    role: Role


class Add(Member):
    username: str = Field(min_length=3, max_length=48)


class Confirm(Input):
    confirm_name: Name


def permissions(role: str, status: str) -> dict[str, bool]:
    active = status == "active"
    return {
        "manage": active and role == "Owner",
        "delete": role == "Owner" and status != "deleting",
        "repair": active and role in ("Owner", "Developer"),
        "import": active and role in ("Owner", "Developer"),
    }


async def access(
    conn: AsyncConnection, pid: UUID, uid: UUID, *, owner: bool = False, delete: bool = False
) -> Row:
    # Serialize all project mutations before checking membership or counting owners.
    query = sa.select(
        projects.c.id, projects.c.name, projects.c.status, projects.c.permission_version
    ).where(projects.c.id == pid)
    row = (await conn.execute(query.with_for_update() if owner else query)).mappings().first()
    role = await conn.scalar(
        sa.select(members.c.role).where(members.c.project_id == pid, members.c.user_id == uid)
    )
    if not row or not role:
        raise missing()
    if owner and role != "Owner":
        raise Problem(403, "FORBIDDEN", "仅项目负责人可操作")
    if owner and not delete and row["status"] != "active":
        raise Problem(409, "READ_ONLY", "项目已停止写入")
    return dict(row, role=role, permissions=permissions(role, row["status"]))


async def log(
    conn: AsyncConnection, request: Request, uid: UUID, pid: UUID, action: str, target: UUID
) -> None:
    await conn.execute(
        audit.insert().values(
            id=uuid4(),
            actor=uid,
            project_id=pid,
            action=action,
            target=target,
            request_id=request.state.request_id,
            result="accepted",
        )
    )


async def page(
    request: Request,
    conn: AsyncConnection,
    query: sa.Select[Any],
    column: Any,
    scope: str,
    cursor: str | None,
    limit: int,
    *,
    position: bool = False,
) -> Row:
    def sign(value: str) -> str:
        return hmac.digest(
            resources(request).key.encode(), f"{scope}:{value}".encode(), "sha256"
        ).hex()

    if cursor:
        value, _, signature = cursor.partition(".")
        if not hmac.compare_digest(sign(value).encode(), signature.encode()):
            raise Problem(400, "INVALID_CURSOR", "分页游标无效")
        query = query.where(column > (int(value) if position else UUID(value)))
    rows = [
        dict(row)
        for row in (await conn.execute(query.order_by(column).limit(limit + 1))).mappings()
    ]
    more = len(rows) > limit
    next_cursor = None
    if more:
        last = str(rows[limit - 1]["position" if position else "id"])
        next_cursor = last + "." + sign(last)
    return dict(items=rows[:limit], has_more=more, next_cursor=next_cursor)


@router.get("")
async def listing(request: Request, who: Actor, cursor: str | None = None, limit: Size = 20) -> Row:
    query = (
        sa.select(projects.c.id, projects.c.name, projects.c.status, members.c.role)
        .join(members)
        .where(members.c.user_id == who.user)
    )
    async with resources(request).db.connect() as conn:
        return await page(
            request, conn, query, projects.c.id, f"projects:{who.user}", cursor, limit
        )


@router.post("", status_code=201)
async def create(request: Request, who: Actor, body: Create) -> Row:
    pid = uuid4()
    async with resources(request).db.begin() as conn:
        await conn.execute(
            projects.insert().values(
                id=pid, name=body.name.strip(), max_calls=0, max_tokens=0, max_cost=0
            )
        )
        await conn.execute(members.insert().values(project_id=pid, user_id=who.user, role="Owner"))
        await log(conn, request, who.user, pid, "create", pid)
        return await access(conn, pid, who.user)


async def authorized(request: Request, who: Actor, pid: UUID) -> Row:
    r = resources(request)
    async with r.db.connect() as conn:
        data = await access(conn, pid, who.user)
    await r.cache.limit(f"project:{pid}", 600)
    return data


scope = APIRouter(dependencies=[Depends(authorized)])
Project = Annotated[Row, Depends(authorized)]


@scope.get("/{pid}")
async def detail(project: Project) -> Row:
    return project


@scope.patch("/{pid}")
async def change(request: Request, who: Actor, pid: UUID, body: Change) -> Row:
    async with resources(request).db.begin() as conn:
        await access(conn, pid, who.user, owner=True)
        if not body.name and not body.archive:
            raise Problem(422, "EMPTY_CHANGE", "请选择修改内容")
        values: Row = {"permission_version": projects.c.permission_version + 1}
        if body.name:
            values["name"] = body.name.strip()
        if body.archive:
            values["status"] = "archived"
        await conn.execute(projects.update().where(projects.c.id == pid).values(**values))
        if body.archive:
            await revoke(conn, pid, None, who.user, request.state.request_id)
            await revoke_chat(conn, pid, None)
        await log(conn, request, who.user, pid, "archive" if body.archive else "rename", pid)
        return await access(conn, pid, who.user)


@scope.delete("/{pid}", status_code=202)
async def delete(
    request: Request,
    who: Actor,
    pid: UUID,
    body: Confirm,
    key: Annotated[str, Header(alias="Idempotency-Key", pattern=r"^[A-Za-z0-9_.-]{1,100}$")],
) -> Row:
    async with resources(request).db.begin() as conn:
        project = await access(conn, pid, who.user, owner=True, delete=True)
        scope = dict(project_id=pid, user_id=who.user, operation="delete", key=key)
        previous = (await conn.execute(sa.select(records).filter_by(**scope))).mappings().first()
        fingerprint = digest(body.model_dump_json())
        if previous:
            if previous["request_hash"] != fingerprint:
                raise Problem(409, "IDEMPOTENCY_CONFLICT", "相同键对应不同请求")
            return {"cleanup_id": previous["resource_id"], "status": "pending"}
        if project["status"] == "deleting" or body.confirm_name != project["name"]:
            raise Problem(409, "DELETE_CONFLICT", "请检查项目名称和删除状态")
        task = uuid4()
        await conn.execute(
            records.insert().values(
                **scope, request_hash=fingerprint, resource_id=task, first_status=202
            )
        )
        await conn.execute(
            projects.update()
            .where(projects.c.id == pid)
            .values(status="deleting", permission_version=projects.c.permission_version + 1)
        )
        await revoke(conn, pid, None, who.user, request.state.request_id)
        await revoke_chat(conn, pid, None)
        await log(conn, request, who.user, pid, "delete_requested", task)
        return {"cleanup_id": task, "status": "pending"}


def roster(pid: UUID) -> sa.Select[Any]:
    return (
        sa.select(users.c.id, users.c.username, members.c.role)
        .join(members)
        .where(members.c.project_id == pid)
    )


@scope.get("/{pid}/members")
async def member_list(
    request: Request, who: Actor, pid: UUID, cursor: str | None = None, limit: Size = 20
) -> Row:
    async with resources(request).db.connect() as conn:
        await access(conn, pid, who.user)
        return await page(
            request, conn, roster(pid), users.c.id, f"members:{pid}:{who.user}", cursor, limit
        )


@scope.get("/{pid}/members/{uid}")
async def member_detail(request: Request, pid: UUID, uid: UUID) -> Row:
    async with resources(request).db.connect() as conn:
        member = (await conn.execute(roster(pid).where(users.c.id == uid))).mappings().first()
    if not member:
        raise missing()
    return dict(member)


async def symbol_metadata(
    r: Resources,
    pid: UUID,
    uid: UUID,
    revision: UUID,
    generation: int,
    symbol: str,
    loader: Callable[[], Awaitable[Row | None]],
) -> Row | None:
    """Only for project-visible symbols at a server-resolved immutable revision."""
    async with r.db.connect() as conn:
        project = await access(conn, pid, uid)
    key = (
        f"fa:symbol:{pid}:{revision}:{generation}:{project['permission_version']}:{digest(symbol)}"
    )
    return await r.cache.lookup(key, loader)


async def mutate(
    request: Request,
    who: Actor,
    pid: UUID,
    uid: UUID | None,
    role: Role | None,
    username: str | None = None,
) -> Row:
    async with resources(request).db.begin() as conn:
        await access(conn, pid, who.user, owner=True)
        if username:
            uid = await conn.scalar(
                sa.select(users.c.id).where(users.c.username == username.lower(), users.c.enabled)
            )
        if not uid:
            raise missing()
        match = sa.and_(members.c.project_id == pid, members.c.user_id == uid)
        old = await conn.scalar(sa.select(members.c.role).where(match))
        if username:
            if old:
                raise Problem(409, "ALREADY_MEMBER", "成员已存在")
            await conn.execute(members.insert().values(project_id=pid, user_id=uid, role=role))
        else:
            if not old:
                raise missing()
            if old == "Owner" and role != "Owner":
                count = await conn.scalar(
                    sa.select(sa.func.count())
                    .select_from(members)
                    .where(members.c.project_id == pid, members.c.role == "Owner")
                )
                if count == 1:
                    raise Problem(409, "LAST_OWNER", "至少保留一位负责人")
            if role:
                await conn.execute(members.update().where(match).values(role=role))
            else:
                await conn.execute(members.delete().where(match))
        await conn.execute(
            projects.update()
            .where(projects.c.id == pid)
            .values(permission_version=projects.c.permission_version + 1)
        )
        if old == "Owner" and role != "Owner":
            await revoke_approver(conn, pid, uid, who.user, request.state.request_id)
        if old and role is None:
            await revoke_chat(conn, pid, uid)
        if old and role in (None, "Viewer"):
            await revoke(conn, pid, uid, who.user, request.state.request_id)
        await log(conn, request, who.user, pid, f"member:{old}:{role}", uid)
        return {"id": uid, "role": role}


@scope.post("/{pid}/members", status_code=201)
async def add(request: Request, who: Actor, pid: UUID, body: Add) -> Row:
    return await mutate(request, who, pid, None, body.role, body.username)


@scope.patch("/{pid}/members/{uid}")
async def update(request: Request, who: Actor, pid: UUID, uid: UUID, body: Member) -> Row:
    return await mutate(request, who, pid, uid, body.role)


@scope.delete("/{pid}/members/{uid}")
async def remove(request: Request, who: Actor, pid: UUID, uid: UUID) -> Row:
    return await mutate(request, who, pid, uid, None)


router.include_router(scope)

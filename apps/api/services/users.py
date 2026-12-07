"""使用者帳號（specs/api.md〈使用者〉）。

只有一個組織，人用專案分組。平台管理者什麼都能做；其他人在每個專案裡是 read（看）或 deploy（看 + 部署），
規則和限定權限的 token 一樣（`apps/api/auth.py` 判斷）。

- 邀請制：管理者產生一次性連結（7 天），對方打開設名字和密碼，帳號才建立。平台不寄信。
- 忘記密碼：管理者產生「重設密碼」連結，同一套機制。
- 密碼只存 scrypt 的結果；連結、登入狀態都只存 SHA-256，明文只出現在產生的那一次。
- 登入狀態存在伺服器（user_sessions）：登出、停用、改密碼時刪掉，下一個請求就 401。
  權限每個請求重讀，所以改權限不用重新登入就生效。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import asyncpg

from apps.api.enums import AccessTokenRole, ErrorCode
from apps.api.errors import ZentraError, not_found
from apps.api.ids import uuid7
from apps.api.rows import User, UserLink

#: 一次性連結（邀請 / 重設密碼）與登入狀態各自的前綴，貼到 log 裡分得出是哪一種。
LINK_PREFIX = "zl_"
SESSION_PREFIX = "zs_"
LINK_TTL = timedelta(days=7)
SESSION_TTL = timedelta(days=7)
MIN_PASSWORD = 10
#: 太長的密碼光是算 scrypt 就很久，擋在前面。
MAX_PASSWORD = 256
#: 最後一次看到的時間最多這麼久寫一次。
TOUCH_INTERVAL = timedelta(seconds=60)

# scrypt 參數：約 50 ms、16 MiB 記憶體。存進雜湊字串，之後要調高也認得舊的。
_SCRYPT_N, _SCRYPT_R, _SCRYPT_P = 2 ** 14, 8, 1
_SCRYPT_MAXMEM = 64 * 1024 * 1024
# 查無此人時也算一次 scrypt，回應時間不透露 email 存不存在。
_DUMMY_HASH: str | None = None

PROJECT_ROLES = (AccessTokenRole.READ, AccessTokenRole.DEPLOY)


# ── 密碼 ──────────────────────────────────────────────────────────────


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode()


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P,
                            maxmem=_SCRYPT_MAXMEM, dklen=32)
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = base64.b64decode(digest)
        actual = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                                maxmem=_SCRYPT_MAXMEM, dklen=len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(actual, expected)


async def hash_password_async(password: str) -> str:
    return await asyncio.to_thread(hash_password, password)


async def verify_password_async(password: str, stored: str | None) -> bool:
    """`stored` 是 None（查無此人）也照樣算一次，再回 False。"""
    global _DUMMY_HASH
    if stored is None:
        if _DUMMY_HASH is None:
            _DUMMY_HASH = await hash_password_async(secrets.token_urlsafe(16))
        await asyncio.to_thread(verify_password, password, _DUMMY_HASH)
        return False
    return await asyncio.to_thread(verify_password, password, stored)


def check_password_rules(password: str, *, email: str) -> None:
    if len(password) < MIN_PASSWORD:
        raise ZentraError(ErrorCode.VALIDATION_ERROR, f"the password must be at least {MIN_PASSWORD} characters",
                          422, details={"field": "password"})
    if len(password) > MAX_PASSWORD:
        raise ZentraError(ErrorCode.VALIDATION_ERROR, f"the password must be at most {MAX_PASSWORD} characters",
                          422, details={"field": "password"})
    if password.strip().lower() == email.lower():
        raise ZentraError(ErrorCode.VALIDATION_ERROR, "the password cannot be your email",
                          422, details={"field": "password"})


def normalize_email(email: str) -> str:
    return email.strip().lower()


def _hash(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode()).hexdigest()


# ── 使用者 ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Member:
    """一個人加上他在各專案的權限（{專案名稱: read | deploy}）。"""

    user: User
    projects: dict[str, AccessTokenRole]


async def memberships(conn: asyncpg.Connection, user_ids: list[uuid.UUID]) -> dict[uuid.UUID, dict[str, AccessTokenRole]]:
    rows = await conn.fetch(
        "SELECT up.user_id, p.name, up.role FROM user_projects up JOIN projects p ON p.id = up.project_id "
        "WHERE up.user_id = ANY($1::uuid[]) ORDER BY p.name", user_ids)
    out: dict[uuid.UUID, dict[str, AccessTokenRole]] = {uid: {} for uid in user_ids}
    for rec in rows:
        out[rec["user_id"]][rec["name"]] = AccessTokenRole(rec["role"])
    return out


async def list_users(conn: asyncpg.Connection) -> list[Member]:
    rows = await conn.fetch(f"SELECT {User.returning()} FROM users ORDER BY disabled_at IS NOT NULL, email")
    users = [User.from_row(rec) for rec in rows]
    roles = await memberships(conn, [u.id for u in users])
    return [Member(u, roles[u.id]) for u in users]


async def load(conn: asyncpg.Connection, user_id: str, *, for_update: bool = False) -> Member:
    try:
        uid = uuid.UUID(user_id)
    except ValueError:
        raise not_found("user") from None
    rec = await conn.fetchrow(
        f"SELECT {User.returning()} FROM users WHERE id = $1" + (" FOR UPDATE" if for_update else ""), uid)
    if rec is None:
        raise not_found("user")
    user = User.from_row(rec)
    return Member(user, (await memberships(conn, [user.id]))[user.id])


async def _project_ids(conn: asyncpg.Connection, wanted: dict[str, AccessTokenRole]) -> dict[str, uuid.UUID]:
    """專案名稱都要存在（打錯字當場發現）。"""
    if not wanted:
        return {}
    rows = await conn.fetch("SELECT id, name FROM projects WHERE name = ANY($1::text[])", sorted(wanted))
    found = {rec["name"]: rec["id"] for rec in rows}
    missing = sorted(set(wanted) - set(found))
    if missing:
        raise ZentraError(ErrorCode.VALIDATION_ERROR, f"no such project: {', '.join(missing)}", 422,
                          details={"field": "projects", "missing": missing})
    return found


def _check_access(is_admin: bool, projects: dict[str, AccessTokenRole]) -> None:
    if is_admin and projects:
        raise ZentraError(ErrorCode.VALIDATION_ERROR,
                          "an admin can do everything; leave projects empty", 422, details={"field": "projects"})
    for role in projects.values():
        if role not in PROJECT_ROLES:
            raise ZentraError(ErrorCode.VALIDATION_ERROR, "a project role is read or deploy", 422,
                              details={"field": "projects"})


async def _set_projects(conn: asyncpg.Connection, user_id: uuid.UUID, projects: dict[str, AccessTokenRole]) -> None:
    ids = await _project_ids(conn, projects)
    await conn.execute("DELETE FROM user_projects WHERE user_id = $1", user_id)
    if ids:
        await conn.executemany("INSERT INTO user_projects (user_id, project_id, role) VALUES ($1, $2, $3)",
                               [(user_id, ids[name], role.value) for name, role in projects.items()])


async def update(conn: asyncpg.Connection, member: Member, *, actor_user_id: uuid.UUID | None,
                 name: str | None = None, is_admin: bool | None = None, disabled: bool | None = None,
                 projects: dict[str, AccessTokenRole] | None = None) -> Member:
    """改名字、權限、停用 / 恢復。停用時他的登入全部刪掉。

    自己不能停用自己、不能拿掉自己的管理者（避免把自己鎖在外面；真的要改請另一位管理者做）。
    """
    user = member.user
    myself = actor_user_id is not None and actor_user_id == user.id
    if myself and disabled:
        raise ZentraError(ErrorCode.VALIDATION_ERROR, "you cannot disable yourself", 422,
                          details={"field": "disabled"})
    if myself and is_admin is False and user.is_admin:
        raise ZentraError(ErrorCode.VALIDATION_ERROR, "you cannot remove your own admin role", 422,
                          details={"field": "is_admin"})
    new_admin = user.is_admin if is_admin is None else is_admin
    new_projects = member.projects if projects is None else projects
    if new_admin:
        new_projects = {} if projects is None else projects
    _check_access(new_admin, new_projects)
    now = datetime.now(UTC)
    disabled_at = user.disabled_at if disabled is None else (user.disabled_at or now if disabled else None)
    rec = await conn.fetchrow(
        f"""UPDATE users SET name = $2, is_admin = $3, disabled_at = $4, updated_at = $5 WHERE id = $1
            RETURNING {User.returning()}""",
        user.id, name if name is not None else user.name, new_admin, disabled_at, now)
    if projects is not None or new_admin != user.is_admin:
        await _set_projects(conn, user.id, new_projects)
    if disabled_at is not None:
        await delete_sessions(conn, user.id)
    updated = User.from_row(rec)
    return Member(updated, (await memberships(conn, [updated.id]))[updated.id])


# 算 scrypt 約 50 ms：一律在 DB 連線**外面**做（specs/db.md：借著連線時不做慢的事）。
# 所以流程都是「借連線讀 → 還掉 → 算密碼 → 再借連線寫」。


async def new_password_hash(current: User, *, current_password: str, new_password: str) -> str:
    """自己改密碼的前半段（不碰 DB）：舊密碼要對、新密碼要合規，回新密碼的雜湊。"""
    if not await verify_password_async(current_password, current.password_hash):
        raise ZentraError(ErrorCode.VALIDATION_ERROR, "the current password is wrong", 422,
                          details={"field": "current_password"})
    check_password_rules(new_password, email=current.email)
    return await hash_password_async(new_password)


async def set_password(conn: asyncpg.Connection, user: User, password_hash: str, *, keep_session: str | None) -> None:
    """換上新密碼；其他地方的登入都刪掉，留下 keep_session（現在這個瀏覽器）。"""
    await conn.execute("UPDATE users SET password_hash = $2, updated_at = $3 WHERE id = $1",
                       user.id, password_hash, datetime.now(UTC))
    await conn.execute("DELETE FROM user_sessions WHERE user_id = $1 AND token_hash <> $2",
                       user.id, _hash(keep_session or ""))


async def find_by_email(conn: asyncpg.Connection, email: str) -> User | None:
    rec = await conn.fetchrow(f"SELECT {User.returning()} FROM users WHERE email = $1", normalize_email(email))
    return User.from_row(rec) if rec else None


async def password_ok(user: User | None, password: str) -> bool:
    """email + 密碼對了、帳號沒停用（不碰 DB）。查無此人也照樣算一次，不透露有沒有這個人。"""
    ok = await verify_password_async(password, user.password_hash if user else None)
    return ok and user is not None and user.disabled_at is None


# ── 一次性連結（邀請 / 重設密碼）───────────────────────────────────────


@dataclass(frozen=True)
class IssuedLink:
    row: UserLink
    #: 明文只在這裡出現一次。
    token: str


def link_state(row: UserLink, now: datetime | None = None) -> str:
    """`pending` / `used` / `revoked` / `expired`。"""
    if row.used_at is not None:
        return "used"
    if row.revoked_at is not None:
        return "revoked"
    if row.expires_at <= (now or datetime.now(UTC)):
        return "expired"
    return "pending"


async def _insert_link(conn: asyncpg.Connection, *, kind: str, email: str, user_id: uuid.UUID | None,
                       is_admin: bool, projects: dict[str, AccessTokenRole], created_by: str) -> IssuedLink:
    now = datetime.now(UTC)
    token = LINK_PREFIX + secrets.token_urlsafe(32)
    rec = await conn.fetchrow(
        f"""INSERT INTO user_links (id, kind, email, user_id, is_admin, projects, token_hash, created_by,
                                    created_at, expires_at)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10) RETURNING {UserLink.returning()}""",
        uuid7(), kind, email, user_id, is_admin,
        [{"project": name, "role": role.value} for name, role in sorted(projects.items())],
        _hash(token), created_by[:64], now, now + LINK_TTL)
    return IssuedLink(UserLink.from_row(rec), token)


async def invite(conn: asyncpg.Connection, *, email: str, is_admin: bool, projects: dict[str, AccessTokenRole],
                 created_by: str) -> IssuedLink:
    """邀請一個 email。已經有帳號 → 409；同一個 email 之前還沒用的邀請一起作廢（只有最新那條有效）。"""
    email = normalize_email(email)
    _check_access(is_admin, projects)
    await _project_ids(conn, projects)
    if await conn.fetchval("SELECT 1 FROM users WHERE email = $1", email):
        raise ZentraError(ErrorCode.VERSION_CONFLICT, f"{email} already has an account", 409,
                          details={"field": "email"})
    await conn.execute(
        "UPDATE user_links SET revoked_at = $2 WHERE kind = 'invite' AND email = $1 "
        "AND used_at IS NULL AND revoked_at IS NULL", email, datetime.now(UTC))
    return await _insert_link(conn, kind="invite", email=email, user_id=None, is_admin=is_admin,
                              projects=projects, created_by=created_by)


async def reset_link(conn: asyncpg.Connection, member: Member, *, created_by: str) -> IssuedLink:
    """產生重設密碼的連結。停用的帳號不行（先恢復）。之前還沒用的重設連結一起作廢。"""
    user = member.user
    if user.disabled_at is not None:
        raise ZentraError(ErrorCode.VALIDATION_ERROR, "this account is disabled; enable it first", 422,
                          details={"field": "user"})
    await conn.execute(
        "UPDATE user_links SET revoked_at = $2 WHERE kind = 'reset' AND user_id = $1 "
        "AND used_at IS NULL AND revoked_at IS NULL", user.id, datetime.now(UTC))
    return await _insert_link(conn, kind="reset", email=user.email, user_id=user.id, is_admin=False,
                              projects={}, created_by=created_by)


async def list_invites(conn: asyncpg.Connection) -> list[UserLink]:
    """邀請（不含重設密碼）：還沒用的、和最近 30 天內用過 / 作廢 / 過期的。"""
    rows = await conn.fetch(
        f"SELECT {UserLink.returning()} FROM user_links WHERE kind = 'invite' "
        "AND (used_at IS NULL AND revoked_at IS NULL OR created_at > now() - interval '30 days') "
        "ORDER BY created_at DESC LIMIT 200")
    return [UserLink.from_row(rec) for rec in rows]


async def revoke_link(conn: asyncpg.Connection, link_id: str) -> UserLink:
    try:
        lid = uuid.UUID(link_id)
    except ValueError:
        raise not_found("invite") from None
    rec = await conn.fetchrow(
        f"""UPDATE user_links SET revoked_at = COALESCE(revoked_at, $2)
            WHERE id = $1 AND used_at IS NULL RETURNING {UserLink.returning()}""", lid, datetime.now(UTC))
    if rec is None:
        exists = await conn.fetchrow(f"SELECT {UserLink.returning()} FROM user_links WHERE id = $1", lid)
        if exists is None:
            raise not_found("invite")
        return UserLink.from_row(exists)
    return UserLink.from_row(rec)


async def link_by_token(conn: asyncpg.Connection, token: str, *, for_update: bool = False) -> UserLink:
    """還能用的連結；不認得、用過、作廢、過期 → 404（不說是哪一種，連結本身就是祕密）。"""
    rec = None
    if token.startswith(LINK_PREFIX):
        rec = await conn.fetchrow(
            f"SELECT {UserLink.returning()} FROM user_links WHERE token_hash = $1"
            + (" FOR UPDATE" if for_update else ""), _hash(token))
    link = UserLink.from_row(rec) if rec else None
    if link is None or link_state(link) != "pending":
        raise ZentraError(ErrorCode.NOT_FOUND,
                          "this link is not valid: it was already used, replaced, or it expired; "
                          "ask an admin for a new one", 404)
    return link


async def link_password_hash(link: UserLink, password: str) -> str:
    """用連結設密碼的前半段（不碰 DB）。"""
    check_password_rules(password, email=link.email)
    return await hash_password_async(password)


async def use_link(conn: asyncpg.Connection, token: str, *, name: str | None, password_hash: str) -> User:
    """接受邀請（建立帳號）或重設密碼。用過就失效。鎖住連結這一列，同一條連結不會被用兩次。"""
    link = await link_by_token(conn, token, for_update=True)
    now = datetime.now(UTC)
    if link.kind == "invite":
        if not name or not name.strip():
            raise ZentraError(ErrorCode.VALIDATION_ERROR, "tell us your name", 422, details={"field": "name"})
        if await conn.fetchval("SELECT 1 FROM users WHERE email = $1", link.email):
            raise ZentraError(ErrorCode.VERSION_CONFLICT, f"{link.email} already has an account", 409)
        projects = {item["project"]: AccessTokenRole(item["role"]) for item in link.projects or []}
        # 邀請之後專案可能被刪掉了：只留還在的。
        found = {rec["name"] for rec in await conn.fetch(
            "SELECT name FROM projects WHERE name = ANY($1::text[])", sorted(projects))}
        rec = await conn.fetchrow(
            f"""INSERT INTO users (id, email, name, password_hash, is_admin, created_by, created_at, updated_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $7) RETURNING {User.returning()}""",
            uuid7(), link.email, name.strip()[:64], password_hash, link.is_admin, link.created_by, now)
        user = User.from_row(rec)
        await _set_projects(conn, user.id, {k: v for k, v in projects.items() if k in found})
    else:
        rec = await conn.fetchrow(
            f"""UPDATE users SET password_hash = $2, updated_at = $3 WHERE id = $1 AND disabled_at IS NULL
                RETURNING {User.returning()}""", link.user_id, password_hash, now)
        if rec is None:
            raise ZentraError(ErrorCode.NOT_FOUND, "this account no longer exists or is disabled", 404)
        user = User.from_row(rec)
        await delete_sessions(conn, user.id)
    await conn.execute("UPDATE user_links SET used_at = $2 WHERE id = $1", link.id, now)
    return user


# ── 登入狀態 ──────────────────────────────────────────────────────────


async def create_session(conn: asyncpg.Connection, user: User) -> str:
    """回 cookie 的值（明文只在這裡）。順手清掉這個人已過期的。"""
    now = datetime.now(UTC)
    token = SESSION_PREFIX + secrets.token_urlsafe(32)
    await conn.execute("DELETE FROM user_sessions WHERE user_id = $1 AND expires_at <= $2", user.id, now)
    await conn.execute(
        "INSERT INTO user_sessions (id, user_id, token_hash, created_at, expires_at, last_seen_at) "
        "VALUES ($1, $2, $3, $4, $5, $4)", uuid7(), user.id, _hash(token), now, now + SESSION_TTL)
    await conn.execute("UPDATE users SET last_login_at = $2 WHERE id = $1", user.id, now)
    return token


def looks_like_session(value: str) -> bool:
    return value.startswith(SESSION_PREFIX)


async def resolve_session(conn: asyncpg.Connection, token: str) -> Member | None:
    """cookie → 這個人與他現在的權限；過期、被刪、帳號停用 → None。"""
    now = datetime.now(UTC)
    rec = await conn.fetchrow(
        f"""SELECT s.id AS session_id, s.expires_at AS session_expires, s.last_seen_at AS session_seen,
                   {', '.join('u.' + c for c in User.COLUMNS)}
            FROM user_sessions s JOIN users u ON u.id = s.user_id WHERE s.token_hash = $1""", _hash(token))
    if rec is None or rec["session_expires"] <= now or rec["disabled_at"] is not None:
        return None
    if now - rec["session_seen"] >= TOUCH_INTERVAL:
        await conn.execute("UPDATE user_sessions SET last_seen_at = $2 WHERE id = $1", rec["session_id"], now)
    user = User.from_row(rec)
    return Member(user, (await memberships(conn, [user.id]))[user.id])


async def delete_session(conn: asyncpg.Connection, token: str) -> None:
    await conn.execute("DELETE FROM user_sessions WHERE token_hash = $1", _hash(token))


async def delete_sessions(conn: asyncpg.Connection, user_id: uuid.UUID) -> None:
    await conn.execute("DELETE FROM user_sessions WHERE user_id = $1", user_id)

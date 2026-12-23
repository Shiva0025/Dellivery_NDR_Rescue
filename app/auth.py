"""Console logins: scrypt password hashes, a signed session cookie, and two roles.

- agent: sees the queue, takes over and releases conversations, replies, and books outcomes by hand.
- ops_head: everything an agent can do, plus brand settings and seeding demo NDRs.

The cookie is `<payload>.<HMAC-SHA256 of payload>` keyed with SESSION_SECRET (base64url, no padding).
It is HttpOnly and SameSite=Lax (so a cross-site form or fetch cannot ride on it), Secure in
production, and expires after SESSION_HOURS. EventSource cannot send headers, so the cookie is the
only credential the console uses.

The demo users come from CONSOLE_USERS ("email:password:role,..."). The README lists the default
test logins, which is what the submission asks for; a real deployment sets its own.
"""

import base64
import hashlib
import hmac
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from sqlalchemy import select

from app.models import User
from app.services import Services

log = logging.getLogger("auth")

COOKIE = "ndr_session"
SESSION_HOURS = 12
ROLES = ("agent", "ops_head")
_SCRYPT = {"n": 2**14, "r": 8, "p": 1}


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, dklen=32, **_SCRYPT)
    return f"scrypt${_SCRYPT['n']}${_SCRYPT['r']}${_SCRYPT['p']}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, digest = stored.split("$")
        if scheme != "scrypt":
            return False
        got = hashlib.scrypt(password.encode(), salt=_unb64(salt), dklen=32, n=int(n), r=int(r), p=int(p))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(got, _unb64(digest))


@dataclass(frozen=True)
class SessionUser:
    id: str
    email: str
    role: str

    @property
    def actor(self) -> str:
        """How this user appears in the timeline: agent:<email>."""
        return f"agent:{self.email}"


def _sign(secret: str, payload: str) -> str:
    return _b64(hmac.new(f"session:{secret}".encode(), payload.encode(), hashlib.sha256).digest())


def make_session(secret: str, user: SessionUser, now: float | None = None) -> str:
    exp = int((now if now is not None else time.time()) + SESSION_HOURS * 3600)
    payload = _b64(json.dumps({"u": user.id, "e": user.email, "r": user.role, "x": exp}).encode())
    return f"{payload}.{_sign(secret, payload)}"


def read_session(secret: str, cookie: str | None, now: float | None = None) -> SessionUser | None:
    if not cookie or "." not in cookie:
        return None
    payload, sig = cookie.rsplit(".", 1)
    if not hmac.compare_digest(sig, _sign(secret, payload)):
        return None
    try:
        data = json.loads(_unb64(payload))
    except ValueError:
        return None
    if data.get("x", 0) < (now if now is not None else time.time()) or data.get("r") not in ROLES:
        return None
    return SessionUser(id=str(data["u"]), email=str(data["e"]), role=str(data["r"]))


def parse_users(spec: str) -> list[tuple[str, str, str]]:
    users = []
    for item in (spec or "").split(","):
        parts = item.strip().split(":")
        if len(parts) == 3 and parts[0] and parts[1] and parts[2] in ROLES:
            users.append((parts[0].strip().lower(), parts[1], parts[2]))
        elif item.strip():
            log.warning("ignoring a malformed CONSOLE_USERS entry")
    return users


async def ensure_users(svc: Services) -> int:
    """Create (or update) the configured console users. Runs at start-up; idempotent."""
    changed = 0
    async with svc.sessionmaker() as session:
        for email, password, role in parse_users(svc.settings.console_users):
            user = (await session.execute(select(User).where(User.email == email))).scalar_one_or_none()
            if user is None:
                session.add(User(id=uuid.uuid4(), email=email, role=role, password_hash=hash_password(password)))
                changed += 1
            elif user.role != role or not verify_password(password, user.password_hash):
                user.role, user.password_hash = role, hash_password(password)
                changed += 1
        await session.commit()
    return changed


async def authenticate(svc: Services, email: str, password: str) -> SessionUser | None:
    async with svc.sessionmaker() as session:
        user = (await session.execute(select(User).where(User.email == email.strip().lower()))).scalar_one_or_none()
    if user is None or not verify_password(password, user.password_hash):
        return None
    return SessionUser(id=str(user.id), email=user.email, role=user.role)


def session_user(request: Request) -> SessionUser:
    """FastAPI dependency: the logged-in user, or 401."""
    svc: Services = request.app.state.services
    user = read_session(svc.settings.session_secret, request.cookies.get(COOKIE))
    if user is None:
        raise HTTPException(status_code=401, detail="log in first")
    return user


CurrentUser = Annotated[SessionUser, Depends(session_user)]


def require_ops_head(user: SessionUser) -> None:
    if user.role != "ops_head":
        raise HTTPException(status_code=403, detail="ops head only")

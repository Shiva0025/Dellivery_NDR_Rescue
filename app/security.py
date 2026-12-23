"""Encryption and hashing for secrets and customer PII stored in the database.

- TMS API keys and phone numbers are encrypted (Fernet, key derived from SESSION_SECRET).
- Phones and AWBs used for opt-out lookups are stored as keyed hashes (HMAC-SHA256 with
  PII_HASH_SALT), so the opt-out table holds no readable phone numbers.
"""

import base64
import hashlib
import hmac
from functools import lru_cache

from cryptography.fernet import Fernet

from app.config import get_settings


@lru_cache(maxsize=4)
def _fernet(secret: str) -> Fernet:
    digest = hashlib.sha256(f"fernet:{secret}".encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt(value: str) -> bytes:
    return _fernet(get_settings().session_secret).encrypt(value.encode())


def decrypt(token: bytes) -> str:
    return _fernet(get_settings().session_secret).decrypt(token).decode()


def keyed_hash(value: str) -> str:
    salt = get_settings().pii_hash_salt.encode()
    return hmac.new(salt, value.strip().encode(), hashlib.sha256).hexdigest()


def chat_token(secret: str, conversation_id: object) -> str:
    """The customer's web chat link: the conversation id plus an HMAC, so it cannot be guessed or edited."""
    cid = str(conversation_id)
    sig = base64.urlsafe_b64encode(hmac.new(f"chat:{secret}".encode(), cid.encode(), hashlib.sha256).digest())
    return f"{cid}.{sig.decode().rstrip('=')[:22]}"


def parse_chat_token(secret: str, token: str) -> str | None:
    """The conversation id from a chat link, or None if the link was not made by us."""
    cid, _, _ = token.partition(".")
    return cid if cid and hmac.compare_digest(chat_token(secret, cid), token) else None


def tenant_id_for_key(api_key: str) -> str:
    """Stable id for a TMS key. A plain hash prefix: it identifies the tenant, it cannot recover the key."""
    return "t_" + hashlib.sha256(api_key.encode()).hexdigest()[:16]

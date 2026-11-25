"""Durable application revocation for already-issued Keycloak tokens."""
from datetime import datetime, timedelta, timezone
import hashlib
import logging
import math
import time

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert

from config import settings
from database import AsyncSessionLocal
from models import TokenRevocation

logger = logging.getLogger(__name__)
PRINCIPAL_REVOCATION_TTL_SECONDS = 24 * 60 * 60


def _key(kind: str, *parts: str) -> str:
    digest = hashlib.sha256("\0".join(parts).encode("utf-8")).hexdigest()
    return kind + ":" + digest


async def _revocation_states(issuer: str, subject: str, token_id: str) -> tuple[float | None, bool]:
    principal = _key("principal", issuer, subject)
    token = _key("token", issuer, subject, token_id)
    async with AsyncSessionLocal() as db:
        rows = dict((await db.execute(
            select(TokenRevocation.key, TokenRevocation.issued_before)
            .where(TokenRevocation.key.in_((principal, token, "migration")),
                   TokenRevocation.expires_at > func.now())
        )).all())
    cutoffs = [rows[key] for key in (principal, "migration") if key in rows]
    return max(cutoffs, default=None), token in rows


async def assert_token_active(claims: dict) -> None:
    """Reject a revoked token or one issued before an applicable cutoff."""
    subject, token_id = claims.get("sub"), claims.get("jti")
    issued_at, expiry = claims.get("iat"), claims.get("exp")
    if (not isinstance(subject, str) or not subject or not isinstance(token_id, str) or not token_id
            or isinstance(issued_at, bool) or not isinstance(issued_at, (int, float))
            or not math.isfinite(issued_at) or isinstance(expiry, bool)
            or not isinstance(expiry, (int, float)) or not math.isfinite(expiry)):
        raise HTTPException(401, "Invalid token", headers={"WWW-Authenticate": "Bearer"})
    try:
        cutoff, revoked = await _revocation_states(settings.KEYCLOAK_ISSUER, subject, token_id)
    except Exception as error:
        logger.error("Token revocation store unavailable", extra={"exception_type": type(error).__name__})
        raise HTTPException(503, "Authentication service unavailable", headers={"Retry-After": "5"}) from error
    if revoked or (cutoff is not None and issued_at <= cutoff):
        raise HTTPException(401, "Token has been revoked", headers={"WWW-Authenticate": "Bearer"})


async def _persist(key: str, cutoff: float, expires_at: datetime) -> None:
    try:
        async with AsyncSessionLocal() as db:
            upsert = insert(TokenRevocation).values(key=key, issued_before=cutoff, expires_at=expires_at)
            await db.execute(upsert.on_conflict_do_update(index_elements=[TokenRevocation.key], set_={
                "issued_before": func.greatest(TokenRevocation.issued_before, upsert.excluded.issued_before),
                "expires_at": func.greatest(TokenRevocation.expires_at, upsert.excluded.expires_at),
            }))
            await db.commit()
    except Exception as error:
        logger.error("Token revocation could not be recorded", extra={"exception_type": type(error).__name__})
        raise HTTPException(503, "Authentication service unavailable", headers={"Retry-After": "5"}) from error


async def revoke_token(issuer: str, subject: str, token_id: str, expiry: float) -> None:
    await _persist(_key("token", issuer, subject, token_id), 0,
                   datetime.fromtimestamp(max(time.time() + 1, expiry), timezone.utc))


async def revoke_principal_tokens(issuer: str, subject: str) -> None:
    now = datetime.now(timezone.utc)
    await _persist(_key("principal", issuer, subject), now.timestamp(),
                   now + timedelta(seconds=PRINCIPAL_REVOCATION_TTL_SECONDS))

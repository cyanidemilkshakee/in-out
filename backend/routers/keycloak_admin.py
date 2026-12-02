"""Application-scoped Keycloak user administration.

Keycloak remains the identity authority. This router exposes the user and role
operations the InOut dashboard needs. Provider calls use a server-only service
credential after InOut authorizes the signed-in administrator. Account deletion is limited to
zone-admin and operator identities.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from datetime import datetime, timezone
from typing import Annotated, Any, Literal
import time
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from auth import has_master_admin_role, verify_admin_request
from config import settings
from database import get_db
from keycloak_http import get_keycloak_admin_client
from sqlalchemy import delete, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from models import AccountProvisioning, AuditEvent, Checkpoint, TerminalCheckpointAssignment, ZoneAdminAssignment
from event_outbox import enqueue_changed
from terminal_assignments import enqueue_checkpoint_assignment, set_checkpoint_assignment
from token_revocation import revoke_principal_tokens
from user_management_step_up import verified_user_management_window
from user_management_locks import get_window_guard_db, require_unlocked_window
from user_management_policy import MASTER_ADMIN_ROLE, ZONE_ADMIN_ROLE, can_manage_user, can_update_user_fields
from zone_access import admin_zone_ids, require_checkpoint_scope

router = APIRouter(prefix="/v1/keycloak", tags=["keycloak"])
_bearer = HTTPBearer(auto_error=False)
APP_ROLES = frozenset({ZONE_ADMIN_ROLE, "operator", MASTER_ADMIN_ROLE})
ASSIGNABLE_ROLES = frozenset({ZONE_ADMIN_ROLE, "operator"})
CheckpointId = Annotated[str, StringConstraints(min_length=1, max_length=64, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")]
logger = logging.getLogger(__name__)


class UserUpdateRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")
    username: str | None = Field(None, min_length=3, max_length=254)
    first_name: str | None = Field(None, alias="firstName", max_length=100)
    last_name: str | None = Field(None, alias="lastName", max_length=100)
    email: str | None = Field(None, max_length=254)
    enabled: bool | None = None
    checkpoint_id: CheckpointId | None = Field(None, alias="checkpointId")
    roles: list[Literal["zone-admin", "operator"]] | None = None
    zone_ids: list[str] | None = Field(None, alias="zoneIds", max_length=100)

    @field_validator("username")
    @classmethod
    def valid_username(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.casefold()
        if (len(value) < 3 or len(value) > 254 or
                any(ord(char) < 33 or ord(char) == 127 or char.isspace() for char in value)):
            raise ValueError("Enter a username of 3–254 characters without spaces or control characters")
        return value

    @field_validator("roles", mode="before")
    @classmethod
    def roles_not_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("Roles must be a list when provided")
        return value

    @field_validator("zone_ids", mode="before")
    @classmethod
    def zone_ids_not_null(cls, value: Any) -> Any:
        if value is None:
            raise ValueError("Zone IDs must be a list when provided")
        return value

    @field_validator("email")
    @classmethod
    def valid_email(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return value
        value = value.casefold()
        if (len(value) > 254 or any(ord(char) < 33 or ord(char) == 127 for char in value) or
                value.count("@") != 1 or value.startswith("@") or value.endswith("@") or
                "." not in value.rsplit("@", 1)[1]):
            raise ValueError("Enter a valid email address")
        return value


class RolesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    roles: list[Literal["zone-admin", "operator"]]


class PasswordResetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: str = Field(min_length=12, max_length=128)
    temporary: bool = True

    @field_validator("password")
    @classmethod
    def valid_password(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Password must contain a non-whitespace character")
        return value


class CreateUserRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9._-]+$")
    first_name: str = Field(min_length=1, max_length=100, alias="firstName")
    last_name: str = Field(min_length=1, max_length=100, alias="lastName")
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=12, max_length=128)
    temporary_password: bool = Field(True, alias="temporaryPassword")
    roles: list[Literal["zone-admin", "operator"]] = Field(min_length=1, max_length=1)
    checkpoint_id: CheckpointId | None = Field(None, alias="checkpointId")
    zone_ids: list[str] = Field(default_factory=list, alias="zoneIds", max_length=100)

    @field_validator("email")
    @classmethod
    def valid_email(cls, value: str) -> str:
        value = value.strip().casefold()
        if (len(value) > 254 or value.count("@") != 1 or value.startswith("@") or
                value.endswith("@") or "." not in value.rsplit("@", 1)[1]):
            raise ValueError("Enter a valid email address")
        return value

    @field_validator("first_name", "last_name")
    @classmethod
    def trim_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Name is required")
        return value

    @field_validator("password")
    @classmethod
    def valid_password(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Password must contain a non-whitespace character")
        return value


async def _admin_context(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    step_up: Annotated[str | None, Header(alias="X-InOut-Step-Up")] = None,
    db: AsyncSession = Depends(get_window_guard_db),
    request: Request = None,
    claims: dict = Depends(verify_admin_request),
) -> str:
    if credentials is None:
        raise HTTPException(status_code=401, detail="Bearer token required")
    if not has_master_admin_role(claims):
        window = verified_user_management_window(credentials.credentials, claims, step_up, now=time.time())
        await require_unlocked_window(db, claims, window)
    return await _admin_service_token()


def _keycloak_base() -> str:
    if settings.KEYCLOAK_ADMIN_BASE:
        return settings.KEYCLOAK_ADMIN_BASE.rstrip("/")
    source = settings.KEYCLOAK_JWKS_BASE or settings.KEYCLOAK_ISSUER
    marker = "/realms/"
    if marker not in source:
        raise HTTPException(status_code=503, detail="Keycloak Admin API is not configured")
    return source.split(marker, 1)[0].rstrip("/")


def _realm_name() -> str:
    marker = "/realms/"
    if marker not in settings.KEYCLOAK_ISSUER:
        raise HTTPException(status_code=503, detail="Keycloak realm is not configured")
    return settings.KEYCLOAK_ISSUER.split(marker, 1)[1].split("/", 1)[0]


async def _admin_service_token() -> str:
    if not settings.KEYCLOAK_ADMIN_SERVICE_CLIENT_SECRET:
        raise HTTPException(503, "The account administration service is not configured")
    client = get_keycloak_admin_client()
    # Share refresh work within this HTTP client's event loop.
    state = getattr(client, "_inout_account_admin_credentials", None)
    if state is None:
        state = {"lock": asyncio.Lock(), "token": "", "expires": 0.0}
        client._inout_account_admin_credentials = state
    async with state["lock"]:
        if state["token"] and time.monotonic() < state["expires"]:
            return state["token"]
        try:
            response = await client.post(f"{_keycloak_base()}/realms/{_realm_name()}/protocol/openid-connect/token",
                data={"grant_type": "client_credentials", "client_id": "inout-user-admin",
                      "client_secret": settings.KEYCLOAK_ADMIN_SERVICE_CLIENT_SECRET})
            response.raise_for_status()
            document = response.json()
            token, ttl = document["access_token"], document["expires_in"]
            if not isinstance(token, str) or not token or type(ttl) is not int or ttl <= 0:
                raise ValueError("Invalid provider token response")
        except (httpx.HTTPError, KeyError, TypeError, ValueError) as error:
            raise HTTPException(503, "The account administration service is unavailable") from error
        state.update(token=token, expires=time.monotonic() + max(0, min(60, ttl - 15)))
        return token


async def _request(token: str, method: str, path: str, payload: Any = None) -> httpx.Response:
    realm_url = f"{_keycloak_base()}/admin/realms/{_realm_name()}"
    try:
        response = await get_keycloak_admin_client().request(
            method,
            f"{realm_url}/{path.lstrip('/')}" if path else realm_url,
            headers={"Authorization": f"Bearer {token}"},
            json=payload,
        )
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=503, detail="Identity service is unavailable") from exc
    if response.status_code == 403:
        raise HTTPException(status_code=403, detail="Keycloak user-management permission is required")
    if response.status_code == 404:
        raise HTTPException(status_code=404, detail="Keycloak user was not found")
    if response.status_code >= 400:
        detail = "Keycloak rejected the request"
        try:
            body = response.json()
            if isinstance(body, dict) and isinstance(body.get("errorMessage"), str):
                detail = body["errorMessage"]
        except ValueError:
            pass
        status = response.status_code if response.status_code in {401, 409, 429} else 503 if response.status_code >= 500 else 400
        raise HTTPException(status_code=status, detail=detail)
    return response


async def _require_verification_email_sender(token: str) -> None:
    realm = (await _request(token, "GET", "")).json()
    smtp = realm.get("smtpServer") if isinstance(realm, dict) else None
    if not isinstance(smtp, dict) or not all(isinstance(smtp.get(key), str) and smtp[key].strip() for key in ("host", "from")):
        raise HTTPException(503, "Configure a Keycloak email sender before changing this user's email address.")


def _user_summary(user: dict[str, Any], roles: list[str] | None = None,
    checkpoint_id: str | None = None, can_manage: bool = False,
    zone_ids: list[str] | None = None) -> dict[str, Any]:
    attributes = user.get("attributes") if isinstance(user.get("attributes"), dict) else {}
    def user_attribute(name: str) -> str:
        value = attributes.get(name)
        if isinstance(value, list) and value and isinstance(value[0], str):
            return value[0]
        return value if isinstance(value, str) else ""
    invite_status = user_attribute("invite_status") or None
    try:
        invite_expires_at = int(user_attribute("invite_expires_at")) or None
    except (TypeError, ValueError):
        invite_expires_at = None
    if invite_status == "pending" and (invite_expires_at is None or invite_expires_at < int(time.time())):
        invite_status = "expired"
    return {
        "id": user.get("id"),
        "username": user.get("username", ""),
        "firstName": user.get("firstName", ""),
        "lastName": user.get("lastName", ""),
        "email": user.get("email", ""),
        "enabled": bool(user.get("enabled", False)),
        "emailVerified": bool(user.get("emailVerified", False)),
        "createdTimestamp": user.get("createdTimestamp"),
        "checkpointId": checkpoint_id,
        "zoneIds": zone_ids or [],
        "inviteStatus": invite_status,
        "inviteExpiresAt": invite_expires_at,
        "canManage": can_manage,
        **({"roles": roles} if roles is not None else {}),
    }


async def _user_roles(token: str, user_id: str) -> list[str]:
    response = await _request(token, "GET", f"users/{quote(user_id, safe='')}/role-mappings/realm")
    mappings = response.json()
    return sorted(mapping["name"] for mapping in mappings if isinstance(mapping, dict) and mapping.get("name") in APP_ROLES)


async def _replace_roles(token: str, user_id: str, requested: list[str], mutations: list[str] | None = None) -> list[str]:
    current_response = await _request(token, "GET", f"users/{quote(user_id, safe='')}/role-mappings/realm")
    # Only normal application roles are mutable here. master-admin is
    # provisioned separately and cannot be granted or removed by this API.
    current = [role for role in current_response.json() if isinstance(role, dict) and role.get("name") in ASSIGNABLE_ROLES]
    role_models: list[dict[str, Any]] = []
    for role in sorted(set(requested)):
        role_models.append((await _request(token, "GET", f"roles/{quote(role, safe='')}")).json())
    path = f"users/{quote(user_id, safe='')}/role-mappings/realm"
    current_names = {role["name"] for role in current}
    additions = [role for role in role_models if role["name"] not in current_names]
    removals = [role for role in current if role["name"] not in requested]
    for method, roles in (("POST", additions), ("DELETE", removals)):
        if not roles:
            continue
        if mutations is not None:
            mutations.append(method)
        try:
            await _request(token, method, path, roles)
        except HTTPException as error:
            if mutations is not None and error.status_code < 500:
                mutations.pop()  # A definite rejection did not perform this write.
            raise
    saved_roles = await _user_roles(token, user_id)
    if saved_roles != sorted(set(requested)):
        raise HTTPException(502, "Keycloak did not confirm the requested account roles")
    return saved_roles


async def _lock_user(db: AsyncSession, user_id: str) -> None:
    # Serialize this application's saves while provider and assignment state are
    # being reconciled. Keycloak itself remains an external identity authority.
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))"),
        {"identity": "keycloak-user:" + user_id})


async def _replace_zone_assignments(db: AsyncSession, user_id: str, zone_ids: list[str], actor_id: str) -> None:
    current = list(await db.scalars(select(ZoneAdminAssignment).where(
        ZoneAdminAssignment.admin_subject == user_id).with_for_update()))
    for assignment in current:
        await db.delete(assignment)
    for zone_id in zone_ids:
        db.add(ZoneAdminAssignment(admin_subject=user_id, zone_id=zone_id, assigned_by=actor_id))


def _profile_body(user: dict[str, Any]) -> dict[str, Any]:
    body: dict[str, Any] = {key: user.get(key, "" if key not in {"enabled", "emailVerified"} else False)
        for key in ("username", "firstName", "lastName", "email", "enabled", "emailVerified")}
    actions = user.get("requiredActions", [])
    body["requiredActions"] = actions if isinstance(actions, list) else []
    if isinstance(user.get("attributes"), dict):
        body["attributes"] = user["attributes"]
    return body


def _recovered_failure(error: Exception, message: str) -> HTTPException:
    if isinstance(error, HTTPException):
        return HTTPException(error.status_code, f"{error.detail}. {message}")
    return HTTPException(503, message)


@router.get("/users")
async def list_users(
    search: str = Query("", max_length=100),
    first: int = Query(0, ge=0),
    max_results: int = Query(50, alias="max", ge=1, le=100),
    token: str = Depends(_admin_context),
    db: AsyncSession = Depends(get_db),
    actor: dict = Depends(verify_admin_request),
) -> dict[str, Any]:
    query = f"users?briefRepresentation=false&first={first}&max={max_results}"
    if search.strip():
        query += f"&search={quote(search.strip(), safe='')}"
    users = (await _request(token, "GET", query)).json()
    # Advance by the provider page, even when zone filtering leaves no visible
    # users. A scoped empty page is not proof that the provider is exhausted.
    has_more = len(users) == max_results
    users = [user for user in users if isinstance(user, dict)]
    identities = ["browser:" + user["id"] for user in users if isinstance(user.get("id"), str)]
    assignments = (await db.execute(select(TerminalCheckpointAssignment)
        .where(TerminalCheckpointAssignment.terminal_identity.in_(identities)))).scalars().all()
    checkpoints = {assignment.terminal_identity: assignment.checkpoint_id for assignment in assignments}
    checkpoint_rows = await db.scalars(select(Checkpoint).where(
        Checkpoint.id.in_(set(checkpoints.values()) or {"__none__"})))
    checkpoint_zones = {checkpoint.id: checkpoint.zone_id for checkpoint in checkpoint_rows}
    zone_assignments = await db.scalars(select(ZoneAdminAssignment).where(
        ZoneAdminAssignment.admin_subject.in_([user["id"] for user in users if isinstance(user.get("id"), str)] or ["__none__"])))
    zones_by_user: dict[str, list[str]] = {}
    for assignment in zone_assignments:
        zones_by_user.setdefault(assignment.admin_subject, []).append(assignment.zone_id)
    allowed_zones = await admin_zone_ids(db, actor)
    if not has_master_admin_role(actor):
        # Checkpoint assignments already establish that out-of-zone users
        # cannot be shown. Avoid remote role requests for those accounts.
        users = [user for user in users
            if checkpoint_zones.get(checkpoints.get("browser:" + user.get("id", ""), "")) in allowed_zones]
    role_limit = asyncio.Semaphore(8)

    async def user_roles(user_id: str) -> tuple[str, list[str]]:
        async with role_limit:
            return user_id, await _user_roles(token, user_id)

    user_ids = [user["id"] for user in users if isinstance(user.get("id"), str)]
    roles_by_user = dict(await asyncio.gather(*(user_roles(user_id) for user_id in user_ids)))
    if not has_master_admin_role(actor):
        users = [user for user in users
            if roles_by_user.get(user.get("id", ""), []) == ["operator"]]
    return {
        "items": [
            _user_summary(
                user,
                roles_by_user.get(user.get("id", ""), []),
                checkpoints.get("browser:" + user.get("id", "")),
                can_manage_user(has_master_admin_role(actor), roles_by_user.get(user.get("id", ""), [])),
                zones_by_user.get(user.get("id", ""), []),
            )
            for user in users
        ],
        "first": first,
        "max": max_results,
        "hasMore": has_more,
        "nextFirst": first + max_results if has_more else None,
    }


@router.get("/users/{user_id}")
async def get_user(user_id: str, token: str = Depends(_admin_context), db: AsyncSession = Depends(get_db),
    actor: dict = Depends(verify_admin_request)) -> dict[str, Any]:
    user_response, roles = await asyncio.gather(
        _request(token, "GET", f"users/{quote(user_id, safe='')}"),
        _user_roles(token, user_id),
    )
    user = user_response.json()
    assignment = await db.get(TerminalCheckpointAssignment, "browser:" + user_id)
    checkpoint_id = assignment.checkpoint_id if assignment else None
    if not can_manage_user(has_master_admin_role(actor), roles):
        raise HTTPException(404, "User not found")
    if not has_master_admin_role(actor):
        allowed_zones = await admin_zone_ids(db, actor)
        checkpoint = await db.get(Checkpoint, checkpoint_id) if checkpoint_id else None
        if roles != ["operator"] or checkpoint is None or checkpoint.zone_id not in allowed_zones:
            raise HTTPException(404, "User not found")
    zone_ids = list(await db.scalars(select(ZoneAdminAssignment.zone_id).where(
        ZoneAdminAssignment.admin_subject == user_id).order_by(ZoneAdminAssignment.zone_id)))
    return _user_summary(user, roles, checkpoint_id,
        can_manage_user(has_master_admin_role(actor), roles), zone_ids)


async def _find_exact_user(token: str, field: Literal["username", "email"], value: str) -> dict[str, Any] | None:
    response = await _request(token, "GET", f"users?{field}={quote(value, safe='')}&exact=true&first=0&max=2")
    users = response.json()
    if not isinstance(users, list):
        raise HTTPException(502, "Keycloak returned an invalid user search response")
    matches = [user for user in users if isinstance(user, dict) and isinstance(user.get("id"), str) and
               isinstance(user.get(field), str) and user[field].casefold() == value.casefold()]
    if len(matches) > 1:
        raise HTTPException(409, f"More than one Keycloak account uses this {field}. Resolve the duplicate before creating another.")
    return matches[0] if matches else None


async def _lock_identity_values(db: AsyncSession, values: list[str]) -> None:
    for value in sorted({value.strip().casefold() for value in values if value.strip()}):
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:identity, 0))"),
            {"identity": "keycloak-user-create:" + value})


async def _assert_identity_values_available(token: str, values: list[str], exclude_user_id: str | None = None) -> None:
    normalized = sorted({value.strip().casefold() for value in values if value.strip()})
    checks = await asyncio.gather(*(
        _find_exact_user(token, field, value)
        for value in normalized
        for field in ("username", "email")
    ))
    if any(match is not None and match.get("id") != exclude_user_id for match in checks):
        raise HTTPException(409, "That username or email is already used by another account")


async def _assert_no_pending_identity_reservations(db: AsyncSession, values: list[str]) -> None:
    normalized = sorted({value.strip().casefold() for value in values if value.strip()})
    if not normalized:
        return
    pending_id = await db.scalar(select(AccountProvisioning.id).where(or_(
        AccountProvisioning.username.in_(normalized), AccountProvisioning.email.in_(normalized))).limit(1))
    if pending_id is not None:
        raise HTTPException(409, "That username or email is reserved by an unfinished account creation")


async def _reserve_account(db, payload, actor_id, zone_ids) -> str:
    username = payload.username.casefold()
    profile = {**payload.model_dump(exclude={"password"}), "username": username, "zone_ids": sorted(zone_ids)}
    digest = hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).hexdigest()
    await _lock_identity_values(db, [username, payload.email])
    identifiers = sorted({username, payload.email})
    matching = (await db.scalars(select(AccountProvisioning).where(or_(
        AccountProvisioning.username.in_(identifiers), AccountProvisioning.email.in_(identifiers))))).all()
    if matching:
        job = matching[0]
        if len(matching) != 1 or job.actor_id != actor_id or job.profile_digest != digest:
            raise HTTPException(409, "An account creation with this username or email is already pending")
    else:
        job = AccountProvisioning(id=str(uuid.uuid4()), username=username, email=payload.email,
            actor_id=actor_id, profile_digest=digest)
        db.add(job)
    job_id = job.id
    await db.commit()
    return job_id


async def _prepared_provider_account(token, job, payload) -> tuple[dict[str, Any], bool]:
    username_match, email_match = await asyncio.gather(
        _find_exact_user(token, "username", payload.username),
        _find_exact_user(token, "email", payload.email),
    )
    if username_match or email_match:
        if not username_match or not email_match or username_match["id"] != email_match["id"]:
            raise HTTPException(409, "An account already exists with this username or email address")
        user_id = username_match["id"]
        await _assert_identity_values_available(token, [payload.username, payload.email], user_id)
        existing = True
    else:
        await _assert_identity_values_available(token, [payload.username, payload.email])
        creation = await _request(token, "POST", "users", {
            "username": payload.username, "firstName": payload.first_name, "lastName": payload.last_name,
            "email": payload.email, "enabled": False, "emailVerified": False,
            "attributes": {"inout_provisioning_id": [job.id]},
            "credentials": [{"type": "password", "value": payload.password, "temporary": payload.temporary_password}],
        })
        user_id = creation.headers.get("Location", "").rstrip("/").rsplit("/", 1)[-1]
        if not user_id:
            raise HTTPException(502, "The identity service did not confirm account creation. Retry with the same account details.")
        existing = False
    saved = (await _request(token, "GET", f"users/{quote(user_id, safe='')}")).json()
    attributes = saved.get("attributes", {}) if isinstance(saved, dict) else {}
    if (not isinstance(saved, dict) or saved.get("id") != user_id or not isinstance(attributes, dict)
            or attributes.get("inout_provisioning_id") != [job.id]):
        raise HTTPException(409 if existing else 502, "Could not verify this account belongs to the pending creation")
    return saved, existing


@router.post("/users", status_code=201)
async def create_user(payload: CreateUserRequest, token: str = Depends(_admin_context),
    db: AsyncSession = Depends(get_db), actor: dict = Depends(verify_admin_request)) -> dict[str, Any]:
    master_admin = has_master_admin_role(actor)
    role = payload.roles[0]
    if not master_admin and role != "operator":
        raise HTTPException(403, "Only a master-admin can create zone-admin accounts")

    if role == "operator":
        if not payload.checkpoint_id:
            raise HTTPException(422, "Assign a checkpoint before creating an operator")
        if payload.zone_ids:
            raise HTTPException(422, "Operator accounts use a checkpoint, not administrator zones")
        await require_checkpoint_scope(db, actor, payload.checkpoint_id)
        checkpoint_id = payload.checkpoint_id
        zone_ids: list[str] = []
    else:
        if payload.checkpoint_id:
            raise HTTPException(422, "Zone-admin accounts use assigned zones, not an operator checkpoint")
        if not payload.zone_ids:
            raise HTTPException(422, "Assign at least one zone before creating a zone admin")
        from access_validation import validate_registered_zones
        zone_ids = await validate_registered_zones(db, payload.zone_ids)
        checkpoint_id = None

    job_id = await _reserve_account(db, payload, actor["sub"], zone_ids)
    job_query = select(AccountProvisioning).where(AccountProvisioning.id == job_id).with_for_update()
    job = await db.scalar(job_query)
    if job is None:
        raise HTTPException(409, "Account creation already completed. Reload the directory.")

    if job.user_id is None:
        # Failed provider writes can be retried only against a disabled account
        # marked with this durable reservation. No password is stored locally.
        saved, existing = await _prepared_provider_account(token, job, payload)
        user_id = saved["id"]
        await _lock_user(db, user_id)
        if saved.get("enabled") is not False:
            raise HTTPException(409, "The pending account must be disabled before it can be prepared")
        if existing:
            await _request(token, "PUT", f"users/{quote(user_id, safe='')}/reset-password", {
                "type": "password", "value": payload.password, "temporary": payload.temporary_password,
            })
        await _replace_roles(token, user_id, [role])
        if checkpoint_id:
            await require_checkpoint_scope(db, actor, checkpoint_id)
            await set_checkpoint_assignment(db, "browser:" + user_id, checkpoint_id, actor["sub"])
            await enqueue_checkpoint_assignment(db, "browser:" + user_id)
        if zone_ids:
            await _replace_zone_assignments(db, user_id, zone_ids, actor["sub"])
        job.user_id = user_id
        now = datetime.now(timezone.utc)
        db.add(AuditEvent(id=str(uuid.uuid4()), created_at=now, data={
            "category": "account_management", "action": "created_password_account",
            "actorId": actor["sub"], "userId": user_id, "role": role,
            "checkpointId": checkpoint_id, "zoneIds": zone_ids, "createdAt": now.isoformat(),
        }))
        await enqueue_changed(db)
        await db.commit()
        job = await db.scalar(job_query)
        if job is None:
            raise HTTPException(409, "Account creation already completed. Reload the directory.")

    user_id = job.user_id
    await _lock_user(db, user_id)
    if checkpoint_id:
        await require_checkpoint_scope(db, actor, checkpoint_id)
        assignment = await db.get(TerminalCheckpointAssignment, "browser:" + user_id)
        if assignment is None or assignment.checkpoint_id != checkpoint_id:
            raise HTTPException(409, "The pending account assignment changed. Review the account before retrying.")
    else:
        saved_zones = set((await db.scalars(select(ZoneAdminAssignment.zone_id)
            .where(ZoneAdminAssignment.admin_subject == user_id))).all())
        if saved_zones != set(zone_ids):
            raise HTTPException(409, "The pending account zones changed. Review the account before retrying.")
    path = f"users/{quote(user_id, safe='')}"
    saved, roles = await asyncio.gather(_request(token, "GET", path), _user_roles(token, user_id))
    saved = saved.json()
    if (not isinstance(saved, dict) or saved.get("id") != user_id or roles != [role]
            or saved.get("username", "").casefold() != payload.username.casefold()
            or saved.get("email", "").casefold() != payload.email):
        raise HTTPException(409, "The pending account changed. Review it before retrying.")
    if saved.get("enabled") is not True:
        await _request(token, "PUT", path, {**saved, "enabled": True})
        saved = (await _request(token, "GET", path)).json()
        if not isinstance(saved, dict) or saved.get("enabled") is not True:
            raise HTTPException(502, "The identity service did not enable the account. Retry with the same details.")
    await db.delete(job)
    await enqueue_changed(db)
    await db.commit()
    return _user_summary(saved, roles, checkpoint_id,
        can_manage_user(master_admin, roles), zone_ids if role == "zone-admin" else [])

@router.patch("/users/{user_id}")
async def update_user(user_id: str, payload: UserUpdateRequest, token: str = Depends(_admin_context),
    db: AsyncSession = Depends(get_db), actor: dict = Depends(verify_admin_request)) -> dict[str, Any]:
    return await _update_user(user_id, payload, token, db, actor)


async def _update_user(user_id: str, payload: UserUpdateRequest, token: str,
    db: AsyncSession, actor: dict) -> dict[str, Any]:
    await _lock_user(db, user_id)
    current = (await _request(token, "GET", f"users/{quote(user_id, safe='')}")).json()
    invite_status = _user_summary(current).get("inviteStatus")
    if invite_status in {"pending", "expired", "revoked"}:
        raise HTTPException(409, "This account is invitation-gated. Resend or revoke its invitation instead of editing account access.")
    previous_roles = await _user_roles(token, user_id)
    if not previous_roles and payload.roles:
        raise HTTPException(409, "Assigning access to a new identity requires sending an invitation first.")
    if not previous_roles and payload.enabled is True and invite_status != "accepted":
        raise HTTPException(409, "An identity without an accepted invitation cannot be enabled.")
    master_admin = has_master_admin_role(actor)
    if not can_manage_user(master_admin, previous_roles):
        raise HTTPException(403, "This account can only be managed by a master-admin")
    if not can_update_user_fields(master_admin, previous_roles, payload.model_fields_set):
        raise HTTPException(403, "Admins may change only an operator's enabled state and checkpoint")
    assignment = await db.get(TerminalCheckpointAssignment, "browser:" + user_id, with_for_update=True)
    previous_checkpoint = assignment.checkpoint_id if assignment else None
    previous_zones = list(await db.scalars(select(ZoneAdminAssignment.zone_id).where(
        ZoneAdminAssignment.admin_subject == user_id).order_by(ZoneAdminAssignment.zone_id)))
    checkpoint = payload.checkpoint_id if "checkpoint_id" in payload.model_fields_set else previous_checkpoint
    requested_roles = sorted(set(payload.roles)) if payload.roles is not None else previous_roles
    if "operator" in requested_roles and not checkpoint:
        raise HTTPException(422, "Assign a checkpoint when granting or retaining the operator role")
    if not master_admin:
        allowed_zones = await admin_zone_ids(db, actor)
        assigned_checkpoint = await db.get(Checkpoint, previous_checkpoint) if previous_checkpoint else None
        if previous_roles != ["operator"] or assigned_checkpoint is None or assigned_checkpoint.zone_id not in allowed_zones:
            raise HTTPException(404, "User not found")
    if checkpoint:
        await require_checkpoint_scope(db, actor, checkpoint)
    if ZONE_ADMIN_ROLE in requested_roles:
        target_zones = payload.zone_ids if payload.zone_ids is not None else previous_zones
        if not target_zones:
            raise HTTPException(422, "Assign at least one zone to every admin account")
        from access_validation import validate_registered_zones
        target_zones = await validate_registered_zones(db, target_zones)
    else:
        target_zones = []
    updates = payload.model_dump(exclude_none=True)
    current_username = current.get("username") or ""
    current_email = current.get("email") or ""
    requested_username = updates.get("username", current_username)
    requested_email = updates.get("email", current_email)
    # Avoid an email-style username retaining the old email when only the
    # email field was changed by an API client.
    if (requested_email.casefold() != current_email.casefold() and
            current_username.casefold() == current_email.casefold() and
            requested_username.casefold() == current_username.casefold()):
        if not requested_email:
            raise HTTPException(422, "Choose a new username before removing an email used as the username")
        requested_username = requested_email
    # Treat case-only submissions as unchanged and preserve the provider's
    # stored spelling rather than turning a profile edit into an identity edit.
    if requested_username.casefold() == current_username.casefold():
        requested_username = current_username
    if requested_email.casefold() == current_email.casefold():
        requested_email = current_email
    identity_changed = (requested_username.casefold() != current_username.casefold() or
        requested_email.casefold() != current_email.casefold())
    email_changed = requested_email.casefold() != current_email.casefold()
    if master_admin:
        if email_changed and requested_email:
            await _require_verification_email_sender(token)
        required_actions = current.get("requiredActions", [])
        required_actions = list(required_actions) if isinstance(required_actions, list) else []
        if email_changed and requested_email and "VERIFY_EMAIL" not in required_actions:
            required_actions.append("VERIFY_EMAIL")
        body = {
            "username": requested_username,
            "firstName": updates.get("first_name", current.get("firstName", "")),
            "lastName": updates.get("last_name", current.get("lastName", "")),
            "email": requested_email,
            "enabled": updates.get("enabled", current.get("enabled", False)),
            "emailVerified": current.get("emailVerified", False) if not email_changed else False,
            "requiredActions": required_actions,
            "attributes": current.get("attributes", {}),
        }
    else:
        # Keep ordinary-admin provider writes limited to the one permitted
        # Keycloak access flag. Checkpoint-only changes stay in PostgreSQL.
        body = {"enabled": updates["enabled"]} if "enabled" in updates else {}
    checkpoint_changed = checkpoint != previous_checkpoint
    zones_changed = target_zones != previous_zones
    profile_attempted = False
    role_mutations: list[str] = []
    try:
        if identity_changed:
            # Share the creation locks so a new account cannot claim an
            # identifier while this provider update is in flight (or vice versa).
            await _lock_identity_values(db, [current_username, current_email, requested_username, requested_email])

            attributes = current.get("attributes", {})
            marker = attributes.get("inout_provisioning_id") if isinstance(attributes, dict) else None
            marker_ids = [marker] if isinstance(marker, str) else (
                [value for value in marker if isinstance(value, str)] if isinstance(marker, list) else [])
            linked_job = await db.scalar(select(AccountProvisioning.id).where(or_(
                AccountProvisioning.user_id == user_id,
                AccountProvisioning.id.in_(marker_ids or ["__none__"]),
            )).limit(1))
            if linked_job is not None:
                raise HTTPException(409,
                    "Finish or recover this account creation before changing its username or email")
            await _assert_no_pending_identity_reservations(db, [requested_username, requested_email])
            await _assert_identity_values_available(token, [requested_username, requested_email], user_id)

        if checkpoint_changed:
            await set_checkpoint_assignment(db, "browser:" + user_id, checkpoint, actor["sub"])
        if zones_changed:
            if not master_admin:
                raise HTTPException(403, "Only a master-admin can assign administrator zones")
            await _replace_zone_assignments(db, user_id, target_zones, actor["sub"])
        if body:
            profile_attempted = True
            try:
                await _request(token, "PUT", f"users/{quote(user_id, safe='')}", body)
            except HTTPException as error:
                if error.status_code < 500:
                    profile_attempted = False
                raise
        if requested_roles != previous_roles:
            await _replace_roles(token, user_id, requested_roles, role_mutations)
        saved = (await _request(token, "GET", f"users/{quote(user_id, safe='')}")).json()
        saved_roles = await _user_roles(token, user_id)
        if identity_changed and (
            not isinstance(saved, dict) or
            str(saved.get("username", "")).casefold() != requested_username.casefold() or
            (saved.get("email") or "").casefold() != requested_email.casefold() or
            (email_changed and (saved.get("emailVerified") is True or
                (requested_email and "VERIFY_EMAIL" not in (saved.get("requiredActions") or []))))
        ):
            raise HTTPException(502, "Keycloak did not save the requested username and email")
        if checkpoint_changed or zones_changed:
            if checkpoint_changed:
                await enqueue_checkpoint_assignment(db, "browser:" + user_id)
            else:
                await enqueue_changed(db)
        if checkpoint_changed or zones_changed or identity_changed:
            await db.commit()
    except Exception as error:
        recovery_failed = False
        if role_mutations:
            try:
                await _replace_roles(token, user_id, previous_roles)
            except Exception:
                recovery_failed = True
                logger.exception("Failed to restore Keycloak roles for %s", user_id)
        if profile_attempted:
            try:
                await _request(token, "PUT", f"users/{quote(user_id, safe='')}", _profile_body(current))
            except Exception:
                recovery_failed = True
                logger.exception("Failed to restore Keycloak profile for %s", user_id)
        # Retain the advisory lock until provider compensation finishes so a
        # second application save cannot race the restoration.
        await db.rollback()
        if recovery_failed:
            protection = ""
            if role_mutations or (profile_attempted and "enabled" in payload.model_fields_set):
                logout_error, cutoff_error = await _invalidate_user_sessions(token, user_id)
                protection = (" Existing sessions and application tokens were revoked."
                    if logout_error is None and cutoff_error is None else
                    " Session revocation is incomplete; use End sessions after service recovery.")
            raise HTTPException(503, f"Save incomplete. Recovery is required for Keycloak account {user_id}; reload its current state and inspect it in Keycloak before retrying.{protection}") from error
        raise _recovered_failure(error, "Save was rolled back; the previous account settings were restored.") from error
    if identity_changed or zones_changed:
        logout_error, cutoff_error = await _invalidate_user_sessions(token, user_id)
        if logout_error is not None or cutoff_error is not None:
            raise HTTPException(503,
                "Account identity or zone access was saved, but existing sessions could not be fully invalidated. Retry session revocation after authentication service recovery.")
    elif (("enabled" in payload.model_fields_set and payload.enabled is False)
            or payload.roles is not None):
        try:
            await revoke_principal_tokens(settings.KEYCLOAK_ISSUER, user_id)
        except HTTPException as error:
            raise HTTPException(503,
                "Account changes were saved, but active application tokens could not be revoked. Retry after authentication service recovery.") from error
    return _user_summary(saved, saved_roles, checkpoint,
        can_manage_user(master_admin, saved_roles), target_zones)


@router.put("/users/{user_id}/roles")
async def replace_user_roles(user_id: str, payload: RolesRequest, token: str = Depends(_admin_context),
    db: AsyncSession = Depends(get_db), actor: dict = Depends(verify_admin_request)) -> dict[str, Any]:
    saved = await update_user(user_id, UserUpdateRequest(roles=payload.roles), token, db, actor)
    return {"roles": saved["roles"]}


async def _invalidate_user_sessions(token: str, user_id: str) -> tuple[Exception | None, Exception | None]:
    """Attempt both protections; order the access-token cutoff after logout."""
    logout_error = None
    try:
        await _request(token, "POST", f"users/{quote(user_id, safe='')}/logout")
    except (HTTPException, httpx.HTTPError) as error:
        logout_error = error
    revocation_error = None
    try:
        await revoke_principal_tokens(settings.KEYCLOAK_ISSUER, user_id)
    except HTTPException as error:
        revocation_error = error
    return logout_error, revocation_error


@router.put("/users/{user_id}/password")
async def reset_password(user_id: str, payload: PasswordResetRequest, token: str = Depends(_admin_context),
    db: AsyncSession = Depends(get_db), actor: dict = Depends(verify_admin_request)) -> dict[str, bool]:
    if not has_master_admin_role(actor):
        raise HTTPException(403, "Only a master-admin can reset account passwords")
    await _lock_user(db, user_id)
    profile = (await _request(token, "GET", f"users/{quote(user_id, safe='')}")).json()
    if _user_summary(profile).get("inviteStatus") in {"pending", "expired", "revoked"}:
        raise HTTPException(409, "This account is invitation-gated. Resend or revoke its invitation instead of changing its password.")
    if not can_manage_user(True, await _user_roles(token, user_id)):
        raise HTTPException(403, "This account can only be managed through the master-admin bootstrap")
    reset_error = None
    try:
        await _request(token, "PUT", f"users/{quote(user_id, safe='')}/reset-password", {
            "type": "password", "value": payload.password, "temporary": payload.temporary,
        })
    except HTTPException as error:
        if error.status_code < 500:
            # A definitive provider rejection has not changed the credential.
            raise
        reset_error = error
    except httpx.HTTPError as error:
        reset_error = error
    # Credential changes alone do not invalidate locally verified access JWTs.
    # Attempt both protections even if one store is unavailable. Write the
    # cutoff after logout so tokens minted while logout is in flight are covered.
    logout_error, revocation_error = await _invalidate_user_sessions(token, user_id)
    if reset_error is not None:
        # A dropped response may follow a committed password write. Never
        # automatically retry that write or leave prior sessions untouched.
        detail = "Password reset could not be confirmed. Try signing in with the new password before deciding whether another reset is needed. "
        if logout_error is not None or revocation_error is not None:
            failures = []
            if logout_error is not None:
                failures.append("Keycloak sessions could not be ended")
            if revocation_error is not None:
                failures.append("active application tokens could not be revoked")
            detail += " and ".join(failures) + ". Use End sessions after service recovery."
        else:
            detail += "Existing Keycloak sessions and application tokens were revoked."
        raise HTTPException(503, detail) from reset_error
    if revocation_error is not None:
        detail = ("Password changed, but Keycloak sessions could not be ended and active application tokens could not be revoked. "
                  if logout_error is not None else "Password changed, but active application tokens could not be revoked. ")
        raise HTTPException(503, detail + "Use End sessions after service recovery.") from revocation_error
    if logout_error is not None:
        raise HTTPException(503,
            "Password changed and existing application tokens were revoked, but Keycloak sessions could not be ended. Use End sessions after identity service recovery.") from logout_error
    return {"updated": True}


@router.post("/users/{user_id}/logout")
async def end_user_sessions(user_id: str, token: str = Depends(_admin_context),
    actor: dict = Depends(verify_admin_request)) -> dict[str, bool]:
    if not has_master_admin_role(actor):
        raise HTTPException(403, "Only a master-admin can end account sessions")
    if not can_manage_user(True, await _user_roles(token, user_id)):
        raise HTTPException(403, "This account can only be managed through the master-admin bootstrap")
    logout_error, revocation_error = await _invalidate_user_sessions(token, user_id)
    if revocation_error is not None:
        detail = ("Keycloak sessions could not be ended and active application tokens could not be revoked. "
                  if logout_error is not None else "Keycloak sessions ended, but active application tokens could not be revoked. ")
        raise HTTPException(503, detail + "Retry End sessions after service recovery.") from revocation_error
    if logout_error is not None:
        raise HTTPException(503,
            "Existing application tokens were revoked, but Keycloak sessions could not be ended. Retry End sessions after identity service recovery.") from logout_error
    return {"updated": True}


@router.delete("/users/{user_id}", status_code=204)
async def delete_user(user_id: str, token: str = Depends(_admin_context),
    db: AsyncSession = Depends(get_db), actor: dict = Depends(verify_admin_request)) -> None:
    if not has_master_admin_role(actor):
        raise HTTPException(403, "Only a master-admin can delete application accounts")
    if not user_id or user_id == actor.get("sub"):
        raise HTTPException(409, "You cannot delete your own account")

    await _lock_user(db, user_id)
    roles = await _user_roles(token, user_id)
    if not roles or "master-admin" in roles or not set(roles).issubset(ASSIGNABLE_ROLES):
        raise HTTPException(403, "Only zone-admin and operator accounts can be deleted")

    identity = "browser:" + user_id
    assignment = await db.get(TerminalCheckpointAssignment, identity, with_for_update=True)
    try:
        await _request(token, "DELETE", f"users/{quote(user_id, safe='')}")
    except (HTTPException, httpx.HTTPError) as error:
        await db.rollback()
        if isinstance(error, HTTPException) and error.status_code < 500:
            raise
        try:
            await revoke_principal_tokens(settings.KEYCLOAK_ISSUER, user_id)
            protection = " Existing application tokens were revoked."
        except HTTPException:
            protection = " Active application tokens could not be revoked; use End sessions after service recovery."
        raise HTTPException(503, "Account deletion could not be confirmed. Inspect the account before retrying." + protection) from error

    # Revoke before local cleanup: a failed database commit cannot leave a
    # deleted account's signed access tokens active.
    revocation_error = None
    try:
        await revoke_principal_tokens(settings.KEYCLOAK_ISSUER, user_id)
    except HTTPException as error:
        revocation_error = error

    try:
        if assignment is not None:
            await db.delete(assignment)
            await enqueue_checkpoint_assignment(db, identity)
        await db.execute(delete(ZoneAdminAssignment).where(ZoneAdminAssignment.admin_subject == user_id))
        await enqueue_changed(db)
        await db.commit()
    except Exception as error:
        await db.rollback()
        logger.exception("Keycloak account %s was deleted but local assignment cleanup failed", user_id)
        protection = (" Active application tokens could not be revoked; use End sessions after service recovery."
            if revocation_error is not None else " Existing application tokens were revoked.")
        raise HTTPException(503,
            "The identity account was deleted, but its application assignments could not be cleared. Contact an administrator." + protection) from error

    if revocation_error is not None:
        raise HTTPException(503,
            "The account was deleted, but active application tokens could not be revoked. Use End sessions after authentication service recovery.") from revocation_error

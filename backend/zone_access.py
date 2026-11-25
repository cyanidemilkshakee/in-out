"""Authorization helpers for branch-scoped administrator operations."""
from fastapi import HTTPException
from sqlalchemy import String, and_, false, func, or_, select, true
from sqlalchemy.dialects.postgresql import array

from auth import has_admin_role, has_master_admin_role
from models import (
    AccessPermission, Checkpoint, HardwareAsset, OrganizationZone,
    PermissionRequestModel, Person, Subject, ZoneAdminAssignment,
)


async def active_zone_ids(db) -> tuple[str, ...]:
    result = await db.scalars(
        select(OrganizationZone.id).where(OrganizationZone.active.is_(True)).order_by(OrganizationZone.name)
    )
    return tuple(result.all())


async def admin_zone_ids(db, actor: dict) -> tuple[str, ...]:
    """Return an administrator's active branches; master-admin spans all."""
    if has_master_admin_role(actor):
        return await active_zone_ids(db)
    if not has_admin_role(actor):
        raise HTTPException(status_code=403, detail="Administrator access is required")
    subject = actor.get("sub")
    if not isinstance(subject, str) or not subject:
        raise HTTPException(status_code=403, detail="Administrator identity is not available")
    result = await db.scalars(
        select(ZoneAdminAssignment.zone_id)
        .join(OrganizationZone, OrganizationZone.id == ZoneAdminAssignment.zone_id)
        .where(ZoneAdminAssignment.admin_subject == subject, OrganizationZone.active.is_(True))
        .order_by(ZoneAdminAssignment.zone_id)
    )
    zones = tuple(result.all())
    if not zones:
        raise HTTPException(status_code=403, detail="No active organization zone is assigned to this administrator")
    return zones


async def require_zone_scope(db, actor: dict, zone_id: str) -> OrganizationZone:
    # Share-lock the zone until the caller commits. Retirement takes an
    # exclusive lock, so checkpoint/admin assignment cannot race with it.
    zone = await db.scalar(select(OrganizationZone).where(
        OrganizationZone.id == zone_id).with_for_update(read=True))
    if zone is None or getattr(zone, "active", True) is False:
        raise HTTPException(status_code=404, detail="Organization zone not found")
    if zone_id not in await admin_zone_ids(db, actor):
        raise HTTPException(status_code=403, detail="This organization zone is outside your assigned scope")
    return zone


async def require_checkpoint_scope(db, actor: dict, checkpoint_id: str) -> Checkpoint:
    checkpoint = await db.get(Checkpoint, checkpoint_id)
    if checkpoint is None or getattr(checkpoint, "active", True) is False:
        raise HTTPException(status_code=404, detail="Checkpoint not found")
    await require_zone_scope(db, actor, checkpoint.zone_id)
    return checkpoint


def subject_zone_condition(zone_ids: tuple[str, ...] | list[str]):
    """SQL predicate for registered subjects visible within the given zones.

    Pending visitors may not yet have a granted permission, so their request's
    zone snapshot is included as a fallback. Historical audit/movement data is
    scoped separately by its checkpoint reference.
    """
    zones = tuple(zone_ids)
    if not zones:
        return false()
    any_zone = list(zones)
    zone_array = array(any_zone, type_=String)
    requested_subjects = select(PermissionRequestModel.subject_id).where(
        PermissionRequestModel.subject_id.is_not(None),
        PermissionRequestModel.data["status"].astext == "pending",
        PermissionRequestModel.data["requestedZones"].has_any(zone_array),
    ).correlate(None)
    return or_(
        select(Person.subject_id).where(Person.subject_id == Subject.id,
            or_(Person.data["allowedZones"].has_any(zone_array),
                Person.data["allowedZone"].astext.in_(zones))).correlate(Subject).exists(),
        select(HardwareAsset.subject_id).where(HardwareAsset.subject_id == Subject.id,
            or_(HardwareAsset.data["allowedZones"].has_any(zone_array),
                HardwareAsset.data["allowedZone"].astext.in_(zones))).correlate(Subject).exists(),
        select(AccessPermission.subject_id).where(AccessPermission.subject_id == Subject.id,
            AccessPermission.data["zones"].has_any(zone_array)).correlate(Subject).exists(),
        Subject.id.in_(requested_subjects),
    )


def checkpoint_zone_condition(model, zone_ids: tuple[str, ...] | list[str]):
    """SQL predicate scoping a movement/history row by its checkpoint zone."""
    zones = tuple(zone_ids)
    if not zones:
        return false()
    return model.checkpoint_id.in_(select(Checkpoint.id).where(Checkpoint.zone_id.in_(zones)))


def alert_zone_condition(data, zone_ids: tuple[str, ...] | list[str], visible_subject_ids,
                         *, include_unbound: bool = False):
    """Scope alert records by their explicit location before falling back to subject scope.

    A location-bound alert must not become visible merely because its subject
    also has access in the requesting administrator's zone. Unbound global
    alerts are visible only to master-admins.
    """
    zones = tuple(zone_ids)
    zone_id = data["zoneId"].astext
    checkpoint_id = data["checkpointId"].astext
    subject_id = data["subjectId"].astext
    allowed_checkpoints = select(Checkpoint.id).where(Checkpoint.zone_id.in_(zones))
    has_location = or_(zone_id.is_not(None), checkpoint_id.is_not(None))
    location_is_allowed = and_(
        has_location,
        or_(zone_id.is_(None), zone_id.in_(zones)),
        or_(checkpoint_id.is_(None), checkpoint_id.in_(allowed_checkpoints)),
    )
    subject_is_allowed = and_(zone_id.is_(None), checkpoint_id.is_(None),
        subject_id.in_(visible_subject_ids))
    scopes = [location_is_allowed, subject_is_allowed]
    if include_unbound:
        scopes.append(and_(zone_id.is_(None), checkpoint_id.is_(None), subject_id.is_(None)))
    return or_(*scopes)


def audit_zone_condition(data, zone_ids, visible_subject_ids, *, master_admin=False):
    if master_admin:
        return true()
    zone_list = data["zoneIds"]
    has_zone_list = and_(zone_list.astext.is_not(None), zone_list != [])
    # Permission decisions recorded before checkpoint metadata was added
    # must still respect the location of their linked request.
    related_request = select(PermissionRequestModel.id).where(
        PermissionRequestModel.id == data["relatedId"].astext
    ).correlate_except(PermissionRequestModel)
    permission_event = func.coalesce(data["category"].astext, "") == "permission"
    related_scope = related_request.where(permission_request_zone_condition(zone_ids, visible_subject_ids)).exists()
    return and_(
        or_(~permission_event, ~related_request.exists(), related_scope),
        or_(~has_zone_list, zone_list.has_any(array(list(zone_ids), type_=String))),
        or_(
            alert_zone_condition(data, zone_ids, visible_subject_ids),
            and_(or_(has_zone_list, and_(permission_event, related_scope)),
                data["zoneId"].astext.is_(None), data["checkpointId"].astext.is_(None)),
        ),
    )


def audit_event_document(event, *, master_admin):
    data = dict(event.data or {})
    if not master_admin and data.get("category") == "account_management":
        for field in ("email", "username", "temporaryPassword", "zoneIds"):
            data.pop(field, None)
    return {**data, "id": event.id,
        "createdAt": data.get("createdAt") or (event.created_at.isoformat() if event.created_at else None)}


def permission_request_zone_condition(zone_ids, visible_subject_ids):
    data = PermissionRequestModel.data
    checkpoint = data["checkpointId"].astext
    requested_zones = data["requestedZones"]
    has_requested_zones = and_(requested_zones.astext.is_not(None), requested_zones != [])
    is_cross_zone = func.coalesce(data["origin"].astext, "") == "cross_zone_request"
    return or_(
        and_(is_cross_zone, data["targetZoneId"].astext.in_(zone_ids)),
        and_(~is_cross_zone, or_(
            checkpoint.in_(select(Checkpoint.id).where(Checkpoint.zone_id.in_(zone_ids))),
            and_(checkpoint.is_(None), or_(
                requested_zones.has_any(array(list(zone_ids), type_=String)),
                and_(~has_requested_zones, PermissionRequestModel.subject_id.in_(visible_subject_ids)),
            )),
        )),
    )


async def require_subject_scope(db, actor: dict, subject_id: str) -> Subject:
    """Fetch a subject only when at least one of its zones is in actor scope."""
    from fastapi import HTTPException
    from sqlalchemy.orm import selectinload

    if has_master_admin_role(actor):
        subject = await db.scalar(
            select(Subject)
            .where(Subject.id == subject_id)
            .options(selectinload(Subject.person), selectinload(Subject.hardware))
        )
        if subject is None:
            raise HTTPException(status_code=404, detail="Subject not found")
        return subject

    zones = await admin_zone_ids(db, actor)
    subject = await db.scalar(
        select(Subject)
        .where(Subject.id == subject_id, subject_zone_condition(zones))
        .options(selectinload(Subject.person), selectinload(Subject.hardware))
    )
    if subject is None:
        raise HTTPException(status_code=404, detail="Subject not found")
    return subject


async def require_subject_grant_scope(db, actor: dict, subject_id: str) -> Subject:
    """Authorize subject-global grants against every effective access zone.

    Reads may use an overlapping zone. Custody and entry-hold changes affect
    the entire subject, so overlap alone cannot authorize these mutations.
    Hold the subject lock through the caller's business transaction.
    """
    from sqlalchemy.orm import selectinload

    await require_subject_scope(db, actor, subject_id)
    subject = await db.scalar(select(Subject).where(Subject.id == subject_id)
        .options(selectinload(Subject.person), selectinload(Subject.hardware))
        .with_for_update().execution_options(populate_existing=True))
    if subject is None:
        raise HTTPException(404, "Subject not found")
    if has_master_admin_role(actor):
        return subject
    allowed = set(await admin_zone_ids(db, actor))
    permission = await db.scalar(select(AccessPermission).where(AccessPermission.subject_id == subject_id)
        .order_by(AccessPermission.id).limit(1).with_for_update()
        .execution_options(populate_existing=True))
    metadata = subject.hardware if subject.kind == "hardware" else subject.person
    data = (metadata.data if metadata else {}) or {}
    grant = (permission.data if permission else {}) or {}
    zones = grant.get("zones") if "zones" in grant else data.get("allowedZones")
    if zones is None and isinstance(data.get("allowedZone"), str):
        zones = [data["allowedZone"]]
    if not isinstance(zones, list) or len(zones) > 100 or any(not isinstance(zone, str) or not zone for zone in zones):
        raise HTTPException(409, "Subject access scope is unavailable; refresh before changing global access")
    zones = set(zones)
    if "All Zones" in zones:
        zones.remove("All Zones")
        zones.update(await active_zone_ids(db))
    checkpoints = grant.get("checkpoints") if "checkpoints" in grant else data.get("allowedCheckpoints")
    if checkpoints is not None and (not isinstance(checkpoints, list) or len(checkpoints) > 16 or
            any(not isinstance(value, str) or not value for value in checkpoints)):
        raise HTTPException(409, "Subject checkpoint scope is unavailable; refresh before changing global access")
    if checkpoints:
        effective = set()
        for checkpoint_id in sorted(set(checkpoints)):
            checkpoint = await db.get(Checkpoint, checkpoint_id)
            if checkpoint is None:
                raise HTTPException(409, "Subject checkpoint scope is unavailable; refresh before changing global access")
            if checkpoint.active and checkpoint.zone_id in zones:
                effective.add(checkpoint.zone_id)
        zones = effective
    if not zones <= allowed:
        raise HTTPException(403, "This change affects access outside your assigned zones; a master-admin or an admin assigned to all affected zones is required")
    return subject


async def require_alert_scope(db, actor: dict, alert_id: str) -> dict:
    """Resolve a live or retained alert and enforce its branch boundary."""
    from fastapi import HTTPException
    from models import Alert, AlertReview

    alert = await db.get(Alert, alert_id)
    if alert is not None:
        data = alert.data or {}
    else:
        review = await db.scalar(select(AlertReview).where(AlertReview.alert_id == alert_id))
        if review is None:
            raise HTTPException(status_code=404, detail="Alert not found")
        data = review.alert_data or {}
        data = {**data, "subjectId": review.subject_id}
    checkpoint_id = data.get("checkpointId")
    if isinstance(checkpoint_id, str) and checkpoint_id:
        await require_checkpoint_scope(db, actor, checkpoint_id)
        return data
    zone_id = data.get("zoneId")
    if isinstance(zone_id, str) and zone_id:
        await require_zone_scope(db, actor, zone_id)
        return data
    subject_id = data.get("subjectId")
    if isinstance(subject_id, str) and subject_id:
        await require_subject_scope(db, actor, subject_id)
        return data
    raise HTTPException(status_code=404, detail="Alert not found")


def validate_zone_subset(zone_ids: list[str] | tuple[str, ...], allowed_zone_ids: tuple[str, ...]) -> list[str]:
    """Reject attempts to grant or move records outside the actor's branches."""
    from fastapi import HTTPException

    normalized = list(dict.fromkeys(zone_ids))
    if not normalized:
        raise HTTPException(status_code=422, detail="Choose at least one organization zone")
    if any(zone_id not in allowed_zone_ids for zone_id in normalized):
        raise HTTPException(status_code=403, detail="One or more zones are outside your assigned scope")
    return normalized

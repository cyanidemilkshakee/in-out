from sqlalchemy import Column, String, ForeignKey, DateTime, Float, Integer, BigInteger, Boolean, CheckConstraint, Index, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import relationship, synonym
import uuid

from database import Base


class Subject(Base):
    __tablename__ = "subjects"

    id: str = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    kind: str = Column(String, nullable=False)
    barcode: str = Column(String, nullable=False, unique=True)
    # Migration/review ledger owns this gate; editable metadata cannot disable it.
    warning_hold_materialized: bool = Column(Boolean, nullable=False, default=True, server_default=text("true"))

    presence_state = relationship("PresenceState", back_populates="subject", uselist=False)
    permissions = relationship("AccessPermission", back_populates="subject", uselist=False)
    person = relationship("Person", back_populates="subject", uselist=False, cascade="all, delete-orphan")
    hardware = relationship("HardwareAsset", back_populates="subject", uselist=False, cascade="all, delete-orphan")


class Person(Base):
    __tablename__ = "people"

    subject_id: str = Column(
        String, ForeignKey("subjects.id", ondelete="CASCADE"), primary_key=True
    )
    data = Column(JSONB, nullable=False)

    subject = relationship("Subject", back_populates="person")


class HardwareAsset(Base):
    __tablename__ = "hardware_assets"

    subject_id: str = Column(
        String, ForeignKey("subjects.id", ondelete="CASCADE"), primary_key=True
    )
    data = Column(JSONB, nullable=False)

    subject = relationship("Subject", back_populates="hardware")


class OrganizationZone(Base):
    """A branch of the organization; inactive zones retain their history."""
    __tablename__ = "organization_zones"

    id: str = Column(String, primary_key=True)
    name: str = Column(String(80), nullable=False, unique=True)
    active: bool = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_by: str | None = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class ZoneAdminAssignment(Base):
    """Database-owned zone scope for Keycloak administrator identities."""
    __tablename__ = "zone_admin_assignments"

    admin_subject: str = Column(String, primary_key=True)
    zone_id: str = Column(String, ForeignKey("organization_zones.id", ondelete="RESTRICT"), primary_key=True)
    assigned_by: str = Column(String, nullable=False)
    assigned_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (
        Index("idx_zone_admin_assignments_zone", "zone_id", "admin_subject"),
    )



class Checkpoint(Base):
    __tablename__ = "checkpoints"

    id: str = Column(String, primary_key=True)
    zone_id: str = Column(String, ForeignKey("organization_zones.id", ondelete="RESTRICT"), nullable=False)
    number: int = Column(Integer, nullable=False)
    gate_type: str = Column(String, nullable=False, default="custom", server_default="custom")
    required: bool = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    active: bool = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    data = Column(JSONB, nullable=False)
    __table_args__ = (
        UniqueConstraint("zone_id", "number", name="uq_checkpoint_zone_number"),
        CheckConstraint("number > 0", name="ck_checkpoint_number_positive"),
        CheckConstraint("gate_type IN ('front_gate', 'back_gate', 'custom')", name="ck_checkpoint_gate_type"),
        Index("idx_checkpoints_zone_active", "zone_id", "active", "number"),
        Index("uq_checkpoint_required_per_zone", "zone_id", unique=True, postgresql_where=text("required")),
    )

class TerminalCheckpointAssignment(Base):
    __tablename__ = "terminal_checkpoint_assignments"

    # Namespaces distinguish a verified Keycloak subject from a certificate CN.
    terminal_identity: str = Column(String, primary_key=True)
    checkpoint_id: str = Column(String, ForeignKey("checkpoints.id"), nullable=False)
    last_heartbeat_at = Column(DateTime(timezone=True), nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class PresenceState(Base):
    __tablename__ = "presence_state"

    subject_id: str = Column(
        String, ForeignKey("subjects.id", ondelete="CASCADE"), primary_key=True
    )
    state: str = Column(String, nullable=False)  # 'inside' | 'outside'
    entry_building_id: str | None = Column(String, nullable=True)
    last_scan_timestamp = Column(DateTime(timezone=True), nullable=True)
    # Continuous visit time survives repeated approved scans while still inside.
    entry_started_at = Column(DateTime(timezone=True), nullable=True)
    # Highest six-hour no-break interval already emitted for this visit.
    no_break_alerted_interval = Column(Integer, nullable=False, default=0, server_default=text("0"))
    # Reuse the legacy SQL column so existing databases need no migration.
    # It now stores the visitor permission expiry already alerted for this visit.
    visitor_permission_overstay_alerted_valid_to = Column(
        "visitor_overstay_alerted_entry_at", DateTime(timezone=True), nullable=True
    )
    # Compatibility aliases for code and stored schema created by the retired
    # continuous-presence rule.
    continuous_presence_alerted_entry_at = synonym("visitor_permission_overstay_alerted_valid_to")
    visitor_overstay_alerted_entry_at = synonym("visitor_permission_overstay_alerted_valid_to")
    # One admitted visit, consumed by the matching exit. Never grants re-entry.
    entry_override = Column(JSONB, nullable=True)
    updated_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )

    subject = relationship("Subject", back_populates="presence_state")


class ScanRequest(Base):
    __tablename__ = "scan_requests"

    idempotency_key = Column(UUID(as_uuid=True), primary_key=True)
    subject_id: str | None = Column(String, ForeignKey("subjects.id"), nullable=True)
    terminal_id: str = Column(String, nullable=False)
    response_body = Column(JSONB, nullable=False)
    request_fingerprint: str | None = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class OfflineScanReconciliation(Base):
    """Offline submissions without a durable scan receipt are held out of presence."""
    __tablename__ = "offline_scan_reconciliations"
    id: str = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    subject_id: str | None = Column(String, ForeignKey("subjects.id", ondelete="SET NULL"), nullable=True)
    # Preserve the subject identity as captured even if its registry row is deleted.
    subject_identity_at_capture: str | None = Column(String, nullable=True)
    checkpoint_id: str = Column(String, ForeignKey("checkpoints.id", ondelete="RESTRICT"), nullable=False)
    terminal_id: str = Column(String, nullable=False)
    barcode: str = Column(String(64), nullable=False)
    captured_at = Column(DateTime(timezone=True), nullable=True)
    received_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    direction: str = Column(String, nullable=False)
    payload = Column(JSONB, nullable=False)
    status: str = Column(String, nullable=False, default="pending", server_default="pending")
    resolution_state: str | None = Column(String, nullable=True)
    resolution_reason: str | None = Column(String, nullable=True)
    resolved_by: str | None = Column(String, nullable=True)
    resolved_at = Column(DateTime(timezone=True), nullable=True)
    __table_args__ = (
        CheckConstraint("status IN ('pending', 'resolved', 'dismissed')", name="ck_offline_reconciliation_status"),
        CheckConstraint("resolution_state IS NULL OR resolution_state IN ('inside', 'outside')", name="ck_offline_reconciliation_state"),
        CheckConstraint("direction IN ('entry', 'exit', 'unknown')", name="ck_offline_reconciliation_direction"),
        Index("idx_offline_reconciliation_pending", "status", "received_at"),
    )


class CheckpointEvaluationStatus(Base):
    """Latest durable health and capacity result for the independent checkpoint monitor."""
    __tablename__ = "checkpoint_evaluation_status"
    id: str = Column(String, primary_key=True)
    last_completed_at = Column(DateTime(timezone=True), nullable=True)
    last_failed_at = Column(DateTime(timezone=True), nullable=True)
    last_error_code: str | None = Column(String(128), nullable=True)
    checkpoints_evaluated: int = Column(Integer, nullable=False, default=0, server_default=text("0"))
    alerts_created: int = Column(Integer, nullable=False, default=0, server_default=text("0"))
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class AccessPermission(Base):
    __tablename__ = "access_permissions"

    id: str = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    subject_id: str = Column(String, ForeignKey("subjects.id"), nullable=False)
    data = Column(JSONB, nullable=False)

    subject = relationship("Subject", back_populates="permissions")


class Movement(Base):
    __tablename__ = "movements"

    id: str = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    subject_id: str | None = Column(String, ForeignKey("subjects.id"), nullable=True)
    checkpoint_id: str = Column(String, nullable=False)
    occurred_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    denial_code: str | None = Column(String, nullable=True)
    result: str = Column(String, nullable=False)       # 'approved' | 'denied'
    direction: str = Column(String, nullable=False)    # 'entry' | 'exit'
    scan_type: str = Column(String, nullable=False)    # 'auto' | 'manual'
    subject_type: str = Column(String, nullable=False) # 'employee' | 'visitor' | 'hardware'
    sync_state: str = Column(String, nullable=False, default="queued")
    data = Column(JSONB, nullable=False)


class PermissionRequestModel(Base):
    __tablename__ = "permission_requests"

    id: str = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    # A manual review may be raised for an unregistered barcode, so it does
    # not always have a subject row yet. Known-subject requests still carry
    # the foreign key when one is available.
    subject_id: str | None = Column(String, ForeignKey("subjects.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    data = Column(JSONB, nullable=False)


class Alert(Base):
    __tablename__ = "alerts"
    id: str = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    source_event_id: str | None = Column(String, ForeignKey("movements.id"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    data = Column(JSONB, nullable=False, default=dict)


class AlertRule(Base):
    __tablename__ = "alert_rules"
    id: str = Column(String, primary_key=True)
    data = Column(JSONB, nullable=False, default=dict)


class CriticalEntryRestriction(Base):
    """Server-owned entry hold, independent of normal permissions and alert status."""
    __tablename__ = "critical_entry_restrictions"
    subject_id = Column(String, ForeignKey("subjects.id", ondelete="RESTRICT"), primary_key=True)
    active = Column(Boolean, nullable=False, default=True)
    triggered_at = Column(DateTime(timezone=True), nullable=False)
    # Alert retention must not implicitly release a subject's restriction.
    trigger_alert_id = Column(String, nullable=False)
    released_at = Column(DateTime(timezone=True), nullable=True)
    released_by = Column(String, nullable=True)
    release_reason = Column(String, nullable=True)


class CriticalAlertTrigger(Base):
    """Remember processed alert IDs, including releases and unbound legacy alerts."""
    __tablename__ = "critical_alert_triggers"
    alert_id = Column(String, primary_key=True)
    subject_id = Column(String, ForeignKey("subjects.id", ondelete="SET NULL"), nullable=True)
    zone_ids = Column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))


class AlertReview(Base):
    """Final alert decisions survive alert retention and preserve warning identity."""
    __tablename__ = "alert_reviews"
    # Deliberately no alerts FK: retention must not reduce confirmed warnings.
    alert_id = Column(String, primary_key=True)
    subject_id = Column(String, ForeignKey("subjects.id", ondelete="RESTRICT"), nullable=True)
    decision = Column(String, nullable=False)
    reason = Column(String, nullable=False, default="")
    reviewed_at = Column(DateTime(timezone=True), nullable=False)
    reviewed_by = Column(String, nullable=False)
    alert_created_at = Column(DateTime(timezone=True), nullable=False)
    alert_data = Column(JSONB, nullable=False)
    __table_args__ = (
        CheckConstraint("decision IN ('confirmed', 'excused')", name="ck_alert_reviews_decision"),
        CheckConstraint("decision <> 'confirmed' OR subject_id IS NOT NULL", name="ck_confirmed_alert_subject"),
        Index("idx_alert_reviews_subject_reviewed", "subject_id", "reviewed_at"),
    )


class WarningReset(Base):
    """The latest subject warning epoch; audit events retain earlier resets."""
    __tablename__ = "warning_resets"
    subject_id = Column(String, ForeignKey("subjects.id", ondelete="RESTRICT"), primary_key=True)
    reset_at = Column(DateTime(timezone=True), nullable=False)
    reset_by = Column(String, nullable=False)
    reason = Column(String, nullable=False)


class AuditEvent(Base):
    __tablename__ = "audit_events"
    id: str = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    data = Column(JSONB, nullable=False, default=dict)


class MovementNote(Base):
    __tablename__ = "movement_notes"
    id = Column(Integer, primary_key=True, autoincrement=True)
    event_id: str = Column(String, ForeignKey("movements.id", ondelete="CASCADE"), nullable=False)
    note: str = Column(String, nullable=False)


class AdminAccount(Base):
    __tablename__ = "admin_accounts"
    id: str = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    keycloak_subject: str | None = Column(String, nullable=True, unique=True)
    name: str = Column(String, nullable=False)
    nickname: str = Column(String, nullable=False)
    email: str = Column(String, nullable=False)
    avatar_data_url: str = Column(String, nullable=False, default="")
    offline_until = Column(DateTime(timezone=True), nullable=True)
    settings = Column(JSONB, nullable=False, default=dict)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class AccountProvisioning(Base):
    __tablename__ = "account_provisioning"

    id = Column(String(36), primary_key=True)
    username = Column(String(64), nullable=False, unique=True)
    email = Column(String(254), nullable=False, unique=True)
    actor_id = Column(String, nullable=False)
    profile_digest = Column(String(64), nullable=False)
    user_id = Column(String, nullable=True)


class TokenRevocation(Base):
    __tablename__ = "token_revocations"

    key = Column(String(80), primary_key=True)
    issued_before = Column(Float, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    __table_args__ = (Index("idx_token_revocations_expiry", "expires_at"),)


class UserManagementWindowLock(Base):
    """Revocations survive cookie removal, token refresh and service restarts."""
    __tablename__ = "user_management_window_locks"
    keycloak_subject = Column(String, primary_key=True)
    window_id = Column(String(36), primary_key=True)
    locked_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=False)
    __table_args__ = (Index("idx_user_management_locks_expiry", "expires_at"),)


class AlertRuleAssignment(Base):
    """Per-subject rule overrides and dates that skip irregularity alerts."""
    __tablename__ = "alert_rule_assignments"
    subject_id = Column(String, ForeignKey("subjects.id", ondelete="CASCADE"), primary_key=True)
    rule_ids = Column(JSONB, nullable=False, default=list)
    rules_customized = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    irregularity_skip_dates = Column(JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb"))
    revision = Column(Integer, nullable=False, default=1)
    updated_by = Column(String, nullable=False)
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (
        CheckConstraint("jsonb_typeof(rule_ids) = 'array'", name="ck_alert_rule_assignments_array"),
        CheckConstraint("jsonb_typeof(irregularity_skip_dates) = 'array'", name="ck_alert_rule_assignments_skip_dates_array"),
        CheckConstraint("revision > 0", name="ck_alert_rule_assignments_revision"),
    )


class EventStreamState(Base):
    """A transactionally ordered revision, independent of delivery latency."""
    __tablename__ = "event_stream_state"
    id = Column(Integer, primary_key=True)
    revision = Column(BigInteger, nullable=False, default=0)
    presence_revision = Column(BigInteger, nullable=False, default=0)
    previous_presence_revision = Column(BigInteger, nullable=False, default=0)


class EventOutbox(Base):
    __tablename__ = "event_outbox"
    id = Column(BigInteger, primary_key=True, autoincrement=False)
    event_key = Column(String(36), nullable=False, unique=True)
    kind = Column(String, nullable=False)
    payload = Column(JSONB, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    available_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    lease_owner = Column(String(36), nullable=True)
    lease_until = Column(DateTime(timezone=True), nullable=True)
    delivered_at = Column(DateTime(timezone=True), nullable=True)
    __table_args__ = (
        CheckConstraint("kind IN ('presence', 'workflow_start', 'workflow_signal')", name="ck_event_outbox_kind"),
        Index("idx_event_outbox_pending", "available_at", "id", postgresql_where=text("delivered_at IS NULL")),
        Index("idx_event_outbox_replay", "id", postgresql_where=text("kind = 'presence'")),
    )

from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, JSON, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class AutoMode(StrEnum):
    OFF = "OFF"
    PILOT = "PILOT"
    ON = "ON"
    SAFETY_STOP = "SAFETY_STOP"
    PAUSED = "PAUSED"


class QuestionState(StrEnum):
    NEW = "NEW"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    ANSWERED = "ANSWERED"
    UNANSWERABLE = "UNANSWERABLE"
    ERROR = "ERROR"
    DISMISSED = "DISMISSED"


class AnswerOrigin(StrEnum):
    APP_AUTO = "APP_AUTO"
    APP_MANUAL = "APP_MANUAL"
    TRENDYOL_EXTERNAL = "TRENDYOL_EXTERNAL"
    UNKNOWN = "UNKNOWN"


class Category(StrEnum):
    STOCK = "STOCK"
    ORIGINALITY = "ORIGINALITY"
    PACKAGE_CONTENT = "PACKAGE_CONTENT"
    PRODUCT_FEATURE = "PRODUCT_FEATURE"
    CONDITION = "CONDITION"
    RESTOCK = "RESTOCK"
    SHIPPING = "SHIPPING"
    SECURITY = "SECURITY"
    OTHER = "OTHER"


class ReasonCode(StrEnum):
    NO_INFORMATION = "NO_INFORMATION"
    SOURCE_CONFLICT = "SOURCE_CONFLICT"
    STOCK_UNVERIFIED = "STOCK_UNVERIFIED"
    PRODUCT_NOT_MATCHED = "PRODUCT_NOT_MATCHED"
    PRODUCT_AUTO_OFF = "PRODUCT_AUTO_OFF"
    AI_OUTPUT_REJECTED = "AI_OUTPUT_REJECTED"
    TRENDYOL_REJECTED = "TRENDYOL_REJECTED"
    AI_UNAVAILABLE = "AI_UNAVAILABLE"
    SYSTEM_ERROR = "SYSTEM_ERROR"
    PRODUCT_AMBIGUOUS = "PRODUCT_AMBIGUOUS"
    VARIANT_AMBIGUOUS = "VARIANT_AMBIGUOUS"
    OTHER_PRODUCT_SUSPECTED = "OTHER_PRODUCT_SUSPECTED"
    LANGUAGE_AMBIGUOUS = "LANGUAGE_AMBIGUOUS"
    TARGET_NOT_CONFIRMED = "TARGET_NOT_CONFIRMED"
    SHADOW_MODE = "SHADOW_MODE"
    AUTO_RATE_LIMIT = "AUTO_RATE_LIMIT"


class ResolutionStatus(StrEnum):
    UNRESOLVED = "UNRESOLVED"
    SOURCE_MATCHED = "SOURCE_MATCHED"
    VERIFIED_ALIAS = "VERIFIED_ALIAS"
    USER_CONFIRMED = "USER_CONFIRMED"
    PRODUCT_AMBIGUOUS = "PRODUCT_AMBIGUOUS"
    VARIANT_AMBIGUOUS = "VARIANT_AMBIGUOUS"
    OTHER_PRODUCT_SUSPECTED = "OTHER_PRODUCT_SUSPECTED"
    FUTURE_PLAN_MATCHED = "FUTURE_PLAN_MATCHED"
    LEGACY_REVIEW_REQUIRED = "LEGACY_REVIEW_REQUIRED"


class KnowledgeKind(StrEnum):
    NOTE = "NOTE"
    EXAMPLE = "EXAMPLE"
    TEMPLATE = "TEMPLATE"


class KnowledgeSource(StrEnum):
    MANUAL = "MANUAL"
    ANSWERED_QUESTION = "ANSWERED_QUESTION"


class RestockPlanSource(StrEnum):
    PRODUCT_PICKER = "PRODUCT_PICKER"
    BULK_TEXT = "BULK_TEXT"


class FutureProductPlanSource(StrEnum):
    MANUAL = "MANUAL"


class RestockDurationUnit(StrEnum):
    DAY = "DAY"
    WEEK = "WEEK"


class Scope(StrEnum):
    GLOBAL = "GLOBAL"
    PRODUCT = "PRODUCT"


class NotificationType(StrEnum):
    TEST = "TEST"
    UNANSWERABLE_QUESTION = "UNANSWERABLE_QUESTION"
    PENDING_APPROVAL = "PENDING_APPROVAL"
    SAFETY_STOP = "SAFETY_STOP"
    CONNECTION_ERROR = "CONNECTION_ERROR"
    DAILY_LIMIT_WARNING = "DAILY_LIMIT_WARNING"
    RESTOCK_EXPIRY_WARNING = "RESTOCK_EXPIRY_WARNING"
    # A data-only FCM message used to refresh another paired phone. It is never
    # rendered as a user-visible notification.
    STATE_CHANGED = "STATE_CHANGED"


class NotificationStatus(StrEnum):
    PENDING = "PENDING"
    SENT = "SENT"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class ServiceIncidentStatus(StrEnum):
    OPEN = "OPEN"
    RESOLVED = "RESOLVED"


class DevicePairing(Base):
    __tablename__ = "device_pairings"

    id: Mapped[int] = mapped_column(primary_key=True)
    device_name: Mapped[str] = mapped_column(String(100), default="Demo Store Phone")
    token_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    pairing_code_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    pairing_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    fcm_fid_encrypted: Mapped[str | None] = mapped_column(Text)
    fcm_fid_fingerprint: Mapped[str | None] = mapped_column(String(64), index=True)
    fcm_registered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    notification_permission_granted: Mapped[bool] = mapped_column(Boolean, default=True)
    notification_preferences: Mapped[dict[str, bool]] = mapped_column(JSON, default=dict)
    platform: Mapped[str | None] = mapped_column(String(32))
    app_version_name: Mapped[str | None] = mapped_column(String(32))
    app_version_code: Mapped[int | None] = mapped_column(Integer)

    notifications: Mapped[list[NotificationOutbox]] = relationship(
        back_populates="device", cascade="all, delete-orphan"
    )


class AutoReplyPolicy(Base):
    __tablename__ = "auto_reply_policy"

    id: Mapped[int] = mapped_column(primary_key=True, default=1)
    mode: Mapped[str] = mapped_column(String(32), default=AutoMode.OFF.value)
    allowed_categories: Mapped[list[str]] = mapped_column(JSON, default=list)
    stop_reason: Mapped[str | None] = mapped_column(Text)
    consecutive_errors: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class Product(Base):
    __tablename__ = "products"

    id: Mapped[int] = mapped_column(primary_key=True)
    content_id: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    product_main_id: Mapped[str] = mapped_column(String(120), index=True)
    title: Mapped[str] = mapped_column(String(500))
    normalized_title: Mapped[str | None] = mapped_column(String(500), index=True)
    description: Mapped[str | None] = mapped_column(Text)
    attributes: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    image_url: Mapped[str | None] = mapped_column(Text)
    auto_reply_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    variants: Mapped[list[ProductVariant]] = relationship(
        back_populates="product", cascade="all, delete-orphan"
    )


class ProductVariant(Base):
    __tablename__ = "product_variants"

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    # Trendyol Product V2 can return the same variantId for more than one
    # barcode inside a content. Barcode is the documented unique and stable
    # seller-side identifier; variantId is therefore searchable, not unique.
    variant_id: Mapped[str] = mapped_column(String(80), index=True)
    barcode: Mapped[str] = mapped_column(String(120), unique=True, index=True)
    stock_code: Mapped[str | None] = mapped_column(String(120))
    display_name: Mapped[str | None] = mapped_column(String(300))
    attributes: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)
    quantity: Mapped[int | None] = mapped_column(Integer)
    stock_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    product: Mapped[Product] = relationship(back_populates="variants")


class ProductAlias(Base):
    __tablename__ = "product_aliases"
    __table_args__ = (
        UniqueConstraint(
            "normalized_alias",
            "product_id",
            "variant_id",
            name="uq_product_alias_target",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    alias: Mapped[str] = mapped_column(String(300))
    normalized_alias: Mapped[str] = mapped_column(String(300), index=True)
    product_id: Mapped[int] = mapped_column(ForeignKey("products.id", ondelete="CASCADE"), index=True)
    variant_id: Mapped[int | None] = mapped_column(
        ForeignKey("product_variants.id", ondelete="CASCADE"), index=True
    )
    source: Mapped[str] = mapped_column(String(40), default="USER")
    verified_by_user: Mapped[bool] = mapped_column(Boolean, default=False)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    product: Mapped[Product] = relationship(foreign_keys=[product_id])
    variant: Mapped[ProductVariant | None] = relationship(foreign_keys=[variant_id])


class StockSnapshot(Base):
    __tablename__ = "stock_snapshots"

    id: Mapped[int] = mapped_column(primary_key=True)
    variant_id: Mapped[int] = mapped_column(ForeignKey("product_variants.id", ondelete="CASCADE"), index=True)
    quantity: Mapped[int] = mapped_column(Integer)
    available: Mapped[bool] = mapped_column(Boolean)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    source: Mapped[str] = mapped_column(String(80), default="TRENDYOL_PRODUCT_V2")


class CustomerQuestion(Base):
    __tablename__ = "customer_questions"

    id: Mapped[int] = mapped_column(primary_key=True)
    external_id: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    raw_text: Mapped[str | None] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text)
    normalized_text: Mapped[str | None] = mapped_column(Text)
    trendyol_status: Mapped[str] = mapped_column(String(64), default="WAITING_FOR_ANSWER")
    state: Mapped[str] = mapped_column(String(32), default=QuestionState.NEW.value, index=True)
    category: Mapped[str] = mapped_column(String(32), default=Category.OTHER.value)
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), index=True)
    barcode: Mapped[str | None] = mapped_column(String(120), index=True)
    target_product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), index=True)
    target_variant_id: Mapped[int | None] = mapped_column(
        ForeignKey("product_variants.id"), index=True
    )
    resolution_status: Mapped[str] = mapped_column(
        String(48), default=ResolutionStatus.UNRESOLVED.value, index=True
    )
    resolution_method: Mapped[str | None] = mapped_column(String(48))
    resolution_confidence: Mapped[int] = mapped_column(Integer, default=0)
    resolution_confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    analysis: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    review_outcome: Mapped[str | None] = mapped_column(String(24), index=True)
    review_note: Mapped[str | None] = mapped_column(Text)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reason_code: Mapped[str | None] = mapped_column(String(64))
    draft_text: Mapped[str | None] = mapped_column(Text)
    evidence: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    answer_mode: Mapped[str | None] = mapped_column(String(32))
    answer_origin: Mapped[str | None] = mapped_column(String(32), index=True)
    trendyol_answer_id: Mapped[str | None] = mapped_column(String(120))
    trendyol_answer_text: Mapped[str | None] = mapped_column(Text)
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    status_synced_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), index=True
    )
    last_error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    product: Mapped[Product | None] = relationship(foreign_keys=[product_id])
    target_product: Mapped[Product | None] = relationship(foreign_keys=[target_product_id])
    target_variant: Mapped[ProductVariant | None] = relationship(foreign_keys=[target_variant_id])
    events: Mapped[list[ProcessingEvent]] = relationship(
        back_populates="question", cascade="all, delete-orphan", order_by="ProcessingEvent.created_at"
    )
    sent_answer: Mapped[SentAnswer | None] = relationship(back_populates="question", uselist=False)


class KnowledgeEntry(Base):
    __tablename__ = "knowledge_entries"
    __table_args__ = (
        UniqueConstraint("source_question_id", name="uq_knowledge_source_question"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(24), default=KnowledgeKind.NOTE.value)
    title: Mapped[str] = mapped_column(String(200))
    category: Mapped[str] = mapped_column(String(32), default=Category.OTHER.value)
    scope: Mapped[str] = mapped_column(String(24), default=Scope.GLOBAL.value)
    product_id: Mapped[int | None] = mapped_column(ForeignKey("products.id"), index=True)
    question_example: Mapped[str | None] = mapped_column(Text)
    answer_text: Mapped[str | None] = mapped_column(Text)
    fact_text: Mapped[str | None] = mapped_column(Text)
    evidence_requirement: Mapped[str | None] = mapped_column(String(80))
    priority: Mapped[int] = mapped_column(Integer, default=0)
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    verified_by_user: Mapped[bool] = mapped_column(Boolean, default=False)
    source: Mapped[str] = mapped_column(
        String(32), default=KnowledgeSource.MANUAL.value, index=True
    )
    source_question_id: Mapped[int | None] = mapped_column(
        ForeignKey("customer_questions.id", ondelete="SET NULL"), index=True
    )
    source_answer_origin: Mapped[str | None] = mapped_column(String(32), index=True)
    source_answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    valid_from: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    valid_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    product: Mapped[Product | None] = relationship()


class RestockPlan(Base):
    """User-approved, expiring restock information for one catalog product."""

    __tablename__ = "restock_plans"

    id: Mapped[int] = mapped_column(primary_key=True)
    product_id: Mapped[int] = mapped_column(
        ForeignKey("products.id", ondelete="CASCADE"), index=True
    )
    display_name: Mapped[str] = mapped_column(String(300))
    duration_value: Mapped[int] = mapped_column(Integer)
    duration_unit: Mapped[str] = mapped_column(
        String(16), default=RestockDurationUnit.WEEK.value
    )
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    source: Mapped[str] = mapped_column(
        String(32), default=RestockPlanSource.PRODUCT_PICKER.value, index=True
    )
    source_text: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    product: Mapped[Product] = relationship()


class FutureProductPlan(Base):
    """User-approved, expiring arrival information for a product outside the catalog."""

    __tablename__ = "future_product_plans"

    id: Mapped[int] = mapped_column(primary_key=True)
    display_name: Mapped[str] = mapped_column(String(300))
    normalized_name: Mapped[str] = mapped_column(String(300), unique=True, index=True)
    duration_value: Mapped[int] = mapped_column(Integer)
    duration_unit: Mapped[str] = mapped_column(
        String(16), default=RestockDurationUnit.WEEK.value
    )
    starts_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    active: Mapped[bool] = mapped_column(Boolean, default=True, index=True)
    source: Mapped[str] = mapped_column(
        String(32), default=FutureProductPlanSource.MANUAL.value, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )

    aliases: Mapped[list[FutureProductAlias]] = relationship(
        back_populates="plan", cascade="all, delete-orphan"
    )


class FutureProductAlias(Base):
    """An exact, user-approved phrase for one catalog-external future product."""

    __tablename__ = "future_product_aliases"

    id: Mapped[int] = mapped_column(primary_key=True)
    plan_id: Mapped[int] = mapped_column(
        ForeignKey("future_product_plans.id", ondelete="CASCADE"), index=True
    )
    alias: Mapped[str] = mapped_column(String(300))
    normalized_alias: Mapped[str] = mapped_column(String(300), unique=True, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    plan: Mapped[FutureProductPlan] = relationship(back_populates="aliases")


class SentAnswer(Base):
    __tablename__ = "sent_answers"
    __table_args__ = (UniqueConstraint("question_id", name="uq_sent_answer_question"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    question_id: Mapped[int] = mapped_column(ForeignKey("customer_questions.id", ondelete="CASCADE"))
    text: Mapped[str] = mapped_column(Text)
    answer_id: Mapped[str | None] = mapped_column(String(120))
    mode: Mapped[str] = mapped_column(String(32))
    trendyol_status: Mapped[str] = mapped_column(String(64), default="SUBMITTED")
    status_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sent_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    question: Mapped[CustomerQuestion] = relationship(back_populates="sent_answer")


class ProcessingEvent(Base):
    __tablename__ = "processing_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    question_id: Mapped[int | None] = mapped_column(
        ForeignKey("customer_questions.id", ondelete="CASCADE"), index=True
    )
    event_type: Mapped[str] = mapped_column(String(80))
    message: Mapped[str] = mapped_column(Text)
    details: Mapped[dict[str, Any] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)

    question: Mapped[CustomerQuestion | None] = relationship(back_populates="events")


class SystemState(Base):
    __tablename__ = "system_state"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class ServiceIncident(Base):
    """A safe, durable record of a confirmed external-service interruption."""

    __tablename__ = "service_incidents"

    id: Mapped[int] = mapped_column(primary_key=True)
    service: Mapped[str] = mapped_column(String(32), index=True)
    status: Mapped[str] = mapped_column(
        String(24), default=ServiceIncidentStatus.OPEN.value, index=True
    )
    error_code: Mapped[str] = mapped_column(String(64))
    summary: Mapped[str] = mapped_column(String(300))
    occurrence_count: Mapped[int] = mapped_column(Integer, default=1)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)


class AiUsageEvent(Base):
    """Provider-call telemetry without prompts, answers, API keys, or customer text."""

    __tablename__ = "ai_usage_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(String(32), index=True)
    model: Mapped[str] = mapped_column(String(120), index=True)
    operation: Mapped[str] = mapped_column(String(48), index=True)
    successful: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    attempt_count: Mapped[int] = mapped_column(Integer, default=1)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    latency_ms: Mapped[int] = mapped_column(Integer)
    input_tokens: Mapped[int | None] = mapped_column(Integer)
    output_tokens: Mapped[int | None] = mapped_column(Integer)
    total_tokens: Mapped[int | None] = mapped_column(Integer)
    estimated_cost_microusd: Mapped[int | None] = mapped_column(Integer)
    error_code: Mapped[str | None] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)


class NotificationOutbox(Base):
    __tablename__ = "notification_outbox"
    __table_args__ = (
        UniqueConstraint("device_id", "dedupe_key", name="uq_notification_device_dedupe"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    device_id: Mapped[int] = mapped_column(
        ForeignKey("device_pairings.id", ondelete="CASCADE"), index=True
    )
    notification_type: Mapped[str] = mapped_column(String(48), index=True)
    dedupe_key: Mapped[str] = mapped_column(String(180))
    title: Mapped[str] = mapped_column(String(120))
    body: Mapped[str] = mapped_column(String(300))
    data: Mapped[dict[str, str]] = mapped_column(JSON, default=dict)
    status: Mapped[str] = mapped_column(
        String(24), default=NotificationStatus.PENDING.value, index=True
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    last_error: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    device: Mapped[DevicePairing] = relationship(back_populates="notifications")

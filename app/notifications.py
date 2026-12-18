from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import Settings, get_settings
from .models import (
    CustomerQuestion,
    DevicePairing,
    FutureProductPlan,
    NotificationOutbox,
    NotificationStatus,
    NotificationType,
    QuestionState,
    RestockPlan,
    SentAnswer,
    SystemState,
    utcnow,
)
from .service_health import record_service_state
from .security import MIN_SILENT_SYNC_VERSION_CODE


logger = logging.getLogger(__name__)

DEFAULT_NOTIFICATION_PREFERENCES: dict[str, bool] = {
    "unanswerable_question": True,
    "pending_approval": True,
    "safety_stop": True,
    "connection_error": True,
    "daily_limit_warning": True,
    "restock_expiry_warning": True,
}

_PREFERENCE_BY_TYPE = {
    NotificationType.UNANSWERABLE_QUESTION.value: "unanswerable_question",
    NotificationType.PENDING_APPROVAL.value: "pending_approval",
    NotificationType.SAFETY_STOP.value: "safety_stop",
    NotificationType.CONNECTION_ERROR.value: "connection_error",
    NotificationType.DAILY_LIMIT_WARNING.value: "daily_limit_warning",
    NotificationType.RESTOCK_EXPIRY_WARNING.value: "restock_expiry_warning",
}


def normalized_preferences(value: dict[str, bool] | None) -> dict[str, bool]:
    raw = value or {}
    return {key: bool(raw.get(key, default)) for key, default in DEFAULT_NOTIFICATION_PREFERENCES.items()}


def _cipher(settings: Settings | None = None) -> Fernet:
    configured = settings or get_settings()
    source = configured.fcm_fid_encryption_key or configured.token_pepper
    digest = hashlib.sha256(source.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_fcm_fid(fid: str, settings: Settings | None = None) -> str:
    return _cipher(settings).encrypt(fid.encode("utf-8")).decode("ascii")


def decrypt_fcm_fid(value: str, settings: Settings | None = None) -> str:
    return _cipher(settings).decrypt(value.encode("ascii")).decode("utf-8")


def register_device(
    db: Session,
    device: DevicePairing,
    fid: str,
    permission_granted: bool,
    settings: Settings | None = None,
) -> None:
    clean = fid.strip()
    device.fcm_fid_encrypted = encrypt_fcm_fid(clean, settings)
    device.fcm_fid_fingerprint = hashlib.sha256(clean.encode("utf-8")).hexdigest()
    device.fcm_registered_at = utcnow()
    device.notification_permission_granted = permission_granted
    device.notification_preferences = normalized_preferences(device.notification_preferences)
    db.add(device)
    db.commit()


def unregister_device(db: Session, device: DevicePairing) -> None:
    device.fcm_fid_encrypted = None
    device.fcm_fid_fingerprint = None
    device.fcm_registered_at = None
    device.notification_permission_granted = False
    db.add(device)
    db.commit()


def _enabled(device: DevicePairing, notification_type: str) -> bool:
    if notification_type in {
        NotificationType.TEST.value,
        NotificationType.STATE_CHANGED.value,
    }:
        return True
    preference = _PREFERENCE_BY_TYPE[notification_type]
    return normalized_preferences(device.notification_preferences)[preference]


def enqueue_notification(
    db: Session,
    notification_type: NotificationType,
    dedupe_key: str,
    title: str,
    body: str,
    data: dict[str, str] | None = None,
    target_device_id: int | None = None,
) -> int:
    """Create one safe outbox item per eligible device.

    Callers must only pass generic text. Customer question text is never accepted by
    this module and the data allow-list intentionally contains only internal routing data.
    """
    safe_data = {
        key: str(value)
        for key, value in (data or {}).items()
        if key in {"type", "question_id", "restock_plan_id", "future_product_plan_id", "expires_at", "screen"}
    }
    safe_data["type"] = notification_type.value
    created = 0
    device_query = select(DevicePairing).where(
        DevicePairing.active.is_(True),
        DevicePairing.fcm_fid_encrypted.is_not(None),
        DevicePairing.notification_permission_granted.is_(True),
    )
    if target_device_id is not None:
        device_query = device_query.where(DevicePairing.id == target_device_id)
    devices = list(db.scalars(device_query))
    for device in devices:
        if not _enabled(device, notification_type.value):
            continue
        exists = db.scalar(
            select(NotificationOutbox.id).where(
                NotificationOutbox.device_id == device.id,
                NotificationOutbox.dedupe_key == dedupe_key,
            )
        )
        if exists:
            continue
        db.add(
            NotificationOutbox(
                device_id=device.id,
                notification_type=notification_type.value,
                dedupe_key=dedupe_key[:180],
                title=title[:120],
                body=body[:300],
                data=safe_data,
            )
        )
        created += 1
    if created:
        db.flush()
    return created


def enqueue_state_changed(db: Session, source_device_id: int) -> int:
    """Queue an invisible refresh signal for other compatible paired phones.

    Version 1.13 and older rendered unknown FCM types as a generic visible
    notification, so only clients that explicitly advertise v16+ receive this
    new data-only message. Older clients remain supported through their normal
    foreground/manual refresh path.
    """
    devices = list(
        db.scalars(
            select(DevicePairing).where(
                DevicePairing.active.is_(True),
                DevicePairing.token_hash.is_not(None),
                DevicePairing.fcm_fid_encrypted.is_not(None),
                DevicePairing.id != source_device_id,
                DevicePairing.app_version_code >= MIN_SILENT_SYNC_VERSION_CODE,
            )
        )
    )
    mutation_id = f"{source_device_id}:{utcnow().timestamp()}"
    created = 0
    for device in devices:
        db.add(
            NotificationOutbox(
                device_id=device.id,
                notification_type=NotificationType.STATE_CHANGED.value,
                dedupe_key=f"state-sync:{mutation_id}"[:180],
                title="",
                body="",
                data={"type": NotificationType.STATE_CHANGED.value, "screen": "HOME"},
            )
        )
        created += 1
    if created:
        db.flush()
    return created


def enqueue_question_result(db: Session, question: CustomerQuestion) -> int:
    if question.state == QuestionState.UNANSWERABLE.value:
        return enqueue_notification(
            db,
            NotificationType.UNANSWERABLE_QUESTION,
            f"question:{question.id}:unanswerable",
            "Cevaplanamayan yeni soru",
            "Doğrulanmış bilgi bekleyen bir soru var.",
            {"question_id": str(question.id), "screen": "QUESTIONS"},
        )
    if question.state == QuestionState.PENDING_APPROVAL.value:
        return enqueue_notification(
            db,
            NotificationType.PENDING_APPROVAL,
            f"question:{question.id}:pending-approval",
            "Manuel onay bekleyen cevap",
            "Kontrol edip gönderebileceğiniz bir cevap taslağı hazır.",
            {"question_id": str(question.id), "screen": "QUESTIONS"},
        )
    return 0


def cancel_question_notifications(db: Session, question_id: int) -> int:
    """Cancel queued question-result alerts after the question leaves that state."""
    items = list(
        db.scalars(
            select(NotificationOutbox).where(
                NotificationOutbox.status == NotificationStatus.PENDING.value,
                NotificationOutbox.notification_type.in_(
                    {
                        NotificationType.UNANSWERABLE_QUESTION.value,
                        NotificationType.PENDING_APPROVAL.value,
                    }
                ),
            )
        )
    )
    cancelled = 0
    for item in items:
        if str((item.data or {}).get("question_id") or "") != str(question_id):
            continue
        item.status = NotificationStatus.CANCELLED.value
        item.last_error = "QUESTION_STATE_CHANGED"
        cancelled += 1
    return cancelled


def _question_notification_is_stale(db: Session, item: NotificationOutbox) -> bool:
    expected_state = {
        NotificationType.UNANSWERABLE_QUESTION.value: QuestionState.UNANSWERABLE.value,
        NotificationType.PENDING_APPROVAL.value: QuestionState.PENDING_APPROVAL.value,
    }.get(item.notification_type)
    if not expected_state:
        return False
    raw_question_id = (item.data or {}).get("question_id")
    if raw_question_id is None:
        return True
    try:
        question_id = int(raw_question_id)
    except (TypeError, ValueError):
        return True
    question = db.get(CustomerQuestion, question_id)
    return not question or question.state != expected_state


def _restock_notification_is_stale(db: Session, item: NotificationOutbox) -> bool:
    if item.notification_type != NotificationType.RESTOCK_EXPIRY_WARNING.value:
        return False
    data = item.data or {}
    raw_plan_id = data.get("restock_plan_id")
    raw_future_plan_id = data.get("future_product_plan_id")
    raw_id = raw_plan_id if raw_plan_id is not None else raw_future_plan_id
    if raw_id is None:
        return True
    try:
        plan_id = int(raw_id)
        expected_expiry = datetime.fromisoformat(str(data.get("expires_at")))
    except (TypeError, ValueError):
        return True
    plan = (
        db.get(RestockPlan, plan_id)
        if raw_plan_id is not None
        else db.get(FutureProductPlan, plan_id)
    )
    if not plan or not plan.active:
        return True
    current = utcnow()
    expiry = _utc(plan.expires_at)
    expected = _utc(expected_expiry)
    return expiry != expected or not (current < expiry <= current + timedelta(hours=24))


def notify_connection_state(
    db: Session,
    source: str,
    status: str,
    *,
    error_code: str | None = None,
    detail: str | None = None,
    settings: Settings | None = None,
) -> int:
    key = f"notification.connection.{source.casefold()}"
    state = db.get(SystemState, key)
    # SQLAlchemy's plain JSON type does not track in-place dict mutation. Always
    # copy before assigning so incident and notification state survives commits.
    previous = dict(state.value or {}) if state else {}
    now = utcnow()
    transition = record_service_state(
        db,
        source,
        status,
        error_code=error_code,
        detail=detail,
        at=now,
    )
    if status == "OK":
        value = {
            "status": "OK",
            "updated_at": now.isoformat(),
            "last_notified_at": previous.get("last_notified_at"),
            "active_incident_id": None,
        }
        if state:
            state.value = value
        else:
            db.add(SystemState(key=key, value=value))
        return 0

    created = 0
    # One notification per incident. Repeated failed requests update the same
    # archive record and do not wake the user again until an OK transition.
    if transition.opened and transition.incident:
        created = enqueue_notification(
            db,
            NotificationType.CONNECTION_ERROR,
            f"connection:{source.casefold()}:incident:{transition.incident.id}",
            "Bağlantı kontrolü gerekli",
            f"{source} bağlantısında bir sorun algılandı.",
            {"screen": "HOME"},
        )
        previous["last_notified_at"] = now.isoformat()
    previous.update(
        {
            "status": status,
            "updated_at": now.isoformat(),
            "active_incident_id": transition.incident.id if transition.incident else None,
        }
    )
    if state:
        state.value = previous
    else:
        db.add(SystemState(key=key, value=previous))
    return created


def notify_safety_stop(db: Session, reason_code: str) -> int:
    key = "notification.safety_stop"
    state = db.get(SystemState, key)
    previous = (state.value or {}) if state else {}
    created = 0
    if previous.get("active") is not True or previous.get("reason") != reason_code:
        created = enqueue_notification(
            db,
            NotificationType.SAFETY_STOP,
            f"safety-stop:{reason_code}:{int(utcnow().timestamp())}",
            "Otomatik cevaplar güvenlik nedeniyle durdu",
            "Uygulamadaki bağlantı ve güvenlik durumunu kontrol edin.",
            {"screen": "HOME"},
        )
    value = {"active": True, "reason": reason_code, "updated_at": utcnow().isoformat()}
    if state:
        state.value = value
    else:
        db.add(SystemState(key=key, value=value))
    return created


def clear_safety_stop_incident(db: Session) -> None:
    state = db.get(SystemState, "notification.safety_stop")
    if state:
        state.value = {"active": False, "updated_at": utcnow().isoformat()}


def enqueue_daily_limit_warning(db: Session, settings: Settings | None = None) -> int:
    configured = settings or get_settings()
    today = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    count = db.scalar(
        select(func.count())
        .select_from(SentAnswer)
        .where(SentAnswer.mode == "AUTO", SentAnswer.sent_at >= today)
    ) or 0
    threshold = math.ceil(
        configured.auto_reply_daily_limit * configured.notification_daily_warning_percent / 100
    )
    if count < threshold:
        return 0
    return enqueue_notification(
        db,
        NotificationType.DAILY_LIMIT_WARNING,
        f"daily-limit-warning:{today.date().isoformat()}",
        "Günlük otomatik cevap sınırına yaklaşıldı",
        f"Bugün {count}/{configured.auto_reply_daily_limit} otomatik cevap kullanıldı.",
        {"screen": "HOME"},
    )


def enqueue_restock_expiry_warnings(
    db: Session,
    *,
    now: datetime | None = None,
) -> int:
    """Queue exactly one warning for each active plan entering its final 24 hours."""
    current = _utc(now or utcnow())
    deadline = current + timedelta(hours=24)
    plans = list(
        db.scalars(
            select(RestockPlan).where(
                RestockPlan.active.is_(True),
                RestockPlan.expires_at > current,
                RestockPlan.expires_at <= deadline,
            )
        )
    )
    future_plans = list(
        db.scalars(
            select(FutureProductPlan).where(
                FutureProductPlan.active.is_(True),
                FutureProductPlan.expires_at > current,
                FutureProductPlan.expires_at <= deadline,
            )
        )
    )
    created = 0
    for plan in plans:
        expiry = _utc(plan.expires_at)
        created += enqueue_notification(
            db,
            NotificationType.RESTOCK_EXPIRY_WARNING,
            f"restock-plan:{plan.id}:expires:{int(expiry.timestamp())}:24h",
            "Geliş bilgisi yakında sona erecek",
            f"{plan.display_name} geliş bilgisinin süresi 24 saat içinde dolacak.",
            {
                "restock_plan_id": str(plan.id),
                "expires_at": expiry.isoformat(),
                "screen": "RESTOCK",
            },
        )
    for future_plan in future_plans:
        expiry = _utc(future_plan.expires_at)
        created += enqueue_notification(
            db,
            NotificationType.RESTOCK_EXPIRY_WARNING,
            f"future-product-plan:{future_plan.id}:expires:{int(expiry.timestamp())}:24h",
            "Gelecek ürün bilgisi yakında sona erecek",
            f"{future_plan.display_name} geliş bilgisinin süresi 24 saat içinde dolacak.",
            {
                "future_product_plan_id": str(future_plan.id),
                "expires_at": expiry.isoformat(),
                "screen": "RESTOCK",
            },
        )
    return created


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class FcmOutboxSender:
    def __init__(
        self,
        settings: Settings | None = None,
        send_override: Callable[[str, NotificationOutbox], str] | None = None,
    ):
        self.settings = settings or get_settings()
        self.send_override = send_override

    def initialize(self) -> bool:
        if not self.settings.fcm_enabled:
            return False
        if self.send_override:
            return True
        from firebase_admin import credentials, get_app, initialize_app  # type: ignore[import-untyped]

        try:
            get_app()
        except ValueError:
            path = Path(self.settings.firebase_credentials_file)
            if not path.is_file():
                raise RuntimeError("Firebase servis hesabı dosyası bulunamadı")
            initialize_app(
                credentials.Certificate(str(path)),
                {"projectId": self.settings.firebase_project_id},
            )
        return True

    def _send(self, fid: str, item: NotificationOutbox) -> str:
        if self.send_override:
            return self.send_override(fid, item)
        from firebase_admin import messaging

        silent = item.notification_type == NotificationType.STATE_CHANGED.value
        critical = item.notification_type in {
            NotificationType.SAFETY_STOP.value,
            NotificationType.CONNECTION_ERROR.value,
        }
        message = messaging.Message(
            fid=fid,
            notification=None if silent else messaging.Notification(title=item.title, body=item.body),
            data={key: str(value) for key, value in (item.data or {}).items()},
            android=messaging.AndroidConfig(
                priority="high" if critical else "normal",
                ttl=timedelta(minutes=10) if silent else timedelta(hours=6),
                notification=None if silent else messaging.AndroidNotification(
                    channel_id="store_critical_alerts" if critical else "store_question_alerts",
                    visibility="private",
                ),
            ),
        )
        return messaging.send(message)

    async def drain(self, db: Session, limit: int = 20) -> int:
        try:
            initialized = self.initialize()
        except Exception as exc:  # noqa: BLE001 -- provider initialization errors vary by SDK.
            logger.error("FCM başlatılamadı; bildirim kuyruğu bekletiliyor: %s", type(exc).__name__)
            return 0
        if not initialized:
            return 0
        items = list(
            db.scalars(
                select(NotificationOutbox)
                .where(
                    NotificationOutbox.status == NotificationStatus.PENDING.value,
                    NotificationOutbox.next_attempt_at <= utcnow(),
                )
                .order_by(NotificationOutbox.created_at)
                .limit(limit)
            )
        )
        sent = 0
        for item in items:
            device = db.get(DevicePairing, item.device_id)
            if (
                _question_notification_is_stale(db, item)
                or _restock_notification_is_stale(db, item)
                or
                not device
                or not device.active
                or (
                    item.notification_type != NotificationType.STATE_CHANGED.value
                    and not device.notification_permission_granted
                )
                or not device.fcm_fid_encrypted
                or not _enabled(device, item.notification_type)
            ):
                item.status = NotificationStatus.CANCELLED.value
                db.commit()
                continue
            try:
                fid = decrypt_fcm_fid(device.fcm_fid_encrypted, self.settings)
                await asyncio.to_thread(self._send, fid, item)
            except (InvalidToken, UnicodeError):
                unregister_device(db, device)
                item.status = NotificationStatus.FAILED.value
                item.last_error = "FCM hedefi çözülemedi"
            except Exception as exc:  # noqa: BLE001 -- Firebase SDK exception classes vary.
                name = type(exc).__name__
                item.attempts += 1
                item.last_error = name[:300]
                if name in {"UnregisteredError", "SenderIdMismatchError", "InvalidArgumentError"}:
                    unregister_device(db, device)
                    item.status = NotificationStatus.FAILED.value
                elif item.attempts >= self.settings.notification_max_attempts:
                    item.status = NotificationStatus.FAILED.value
                else:
                    delay = min(3600, 60 * (2 ** max(0, item.attempts - 1)))
                    item.next_attempt_at = utcnow() + timedelta(seconds=delay)
                logger.warning("FCM outbox delivery failed: %s", name)
            else:
                item.attempts += 1
                item.status = NotificationStatus.SENT.value
                item.sent_at = utcnow()
                item.last_error = None
                sent += 1
            db.commit()
        return sent

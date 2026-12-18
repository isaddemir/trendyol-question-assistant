from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .database import get_db
from .models import DevicePairing, utcnow


bearer = HTTPBearer(auto_error=False)
MAX_ACTIVE_DEVICES = 2
MIN_SILENT_SYNC_VERSION_CODE = 16


class PairingCapacityError(RuntimeError):
    pass


@dataclass(frozen=True)
class PairingCodeResult:
    code: str
    pairing_id: int
    expires_at: datetime


def secret_hash(value: str) -> str:
    pepper = get_settings().token_pepper.encode("utf-8")
    return hmac.new(pepper, value.encode("utf-8"), hashlib.sha256).hexdigest()


def new_device_token() -> str:
    return secrets.token_urlsafe(32)


def new_pairing_code() -> str:
    return f"{secrets.randbelow(1_000_000):06d}"


def _active_records_for_update(db: Session) -> list[DevicePairing]:
    return list(
        db.scalars(
            select(DevicePairing)
            .where(DevicePairing.active.is_(True))
            .order_by(DevicePairing.id)
            .with_for_update()
        )
    )


def _active_paired(records: list[DevicePairing]) -> list[DevicePairing]:
    return [record for record in records if record.token_hash]


def create_pairing_code(
    db: Session,
    device_name: str = "Yeni Demo Store telefonu",
) -> PairingCodeResult:
    records = _active_records_for_update(db)
    if len(_active_paired(records)) >= MAX_ACTIVE_DEVICES:
        raise PairingCapacityError("En fazla iki aktif telefon kullanılabilir")

    # Keep paired phones active, but invalidate an older unused invitation so
    # only one six-digit code can be guessed/used at a time.
    for record in records:
        if not record.token_hash:
            record.active = False
            record.pairing_code_hash = None
            record.pairing_expires_at = None
    code = new_pairing_code()
    expires_at = utcnow() + timedelta(seconds=get_settings().pairing_code_ttl_seconds)
    record = DevicePairing(
        device_name=device_name.strip()[:100] or "Yeni Demo Store telefonu",
        pairing_code_hash=secret_hash(code),
        pairing_expires_at=expires_at,
        active=True,
    )
    db.add(record)
    db.commit()
    db.refresh(record)
    return PairingCodeResult(code=code, pairing_id=record.id, expires_at=expires_at)


def exchange_pairing_code(
    db: Session,
    code: str,
    device_name: str,
    *,
    platform: str | None = None,
    app_version_name: str | None = None,
    app_version_code: int | None = None,
) -> tuple[str, DevicePairing] | None:
    hashed = secret_hash(code.strip())
    record = db.scalar(
        select(DevicePairing)
        .where(
            DevicePairing.pairing_code_hash == hashed,
            DevicePairing.active.is_(True),
        )
        .with_for_update()
    )
    if not record or not record.pairing_expires_at:
        return None
    expires_at = record.pairing_expires_at
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=utcnow().tzinfo)
    if expires_at < utcnow():
        record.active = False
        record.pairing_code_hash = None
        record.pairing_expires_at = None
        db.commit()
        return None
    active = _active_records_for_update(db)
    if len(_active_paired(active)) >= MAX_ACTIVE_DEVICES:
        raise PairingCapacityError("En fazla iki aktif telefon kullanılabilir")
    token = new_device_token()
    record.device_name = device_name.strip()[:100] or "Demo Store Android"
    record.token_hash = secret_hash(token)
    record.pairing_code_hash = None
    record.pairing_expires_at = None
    record.last_seen_at = utcnow()
    record.platform = (platform or "ANDROID").strip().upper()[:32]
    record.app_version_name = (app_version_name or "").strip()[:32] or None
    record.app_version_code = app_version_code if app_version_code and app_version_code > 0 else None
    db.commit()
    db.refresh(record)
    return token, record


def require_device(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer),
    db: Session = Depends(get_db),
) -> DevicePairing:
    if not credentials or credentials.scheme.lower() != "bearer":
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Cihaz doğrulanamadı")
    token_hash = secret_hash(credentials.credentials)
    record = db.scalar(
        select(DevicePairing).where(
            DevicePairing.token_hash == token_hash,
            DevicePairing.active.is_(True),
        )
    )
    if not record:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Cihaz doğrulanamadı")
    record.last_seen_at = utcnow()
    platform = request.headers.get("X-Store-Platform")
    version_name = request.headers.get("X-Store-App-Version")
    version_code = request.headers.get("X-Store-App-Version-Code")
    if platform:
        record.platform = platform.strip().upper()[:32]
    if version_name:
        record.app_version_name = version_name.strip()[:32]
    if version_code and version_code.isdigit() and int(version_code) > 0:
        record.app_version_code = int(version_code)
    db.commit()
    request.state.device_id = record.id
    return record

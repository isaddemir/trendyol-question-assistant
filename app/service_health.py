from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import ServiceIncident, ServiceIncidentStatus, utcnow


@dataclass(frozen=True)
class ServiceTransition:
    incident: ServiceIncident | None
    opened: bool = False
    resolved: bool = False


def _service_name(source: str) -> str:
    normalized = source.strip().casefold()
    return {
        "gemini": "Gemini",
        "trendyol": "Trendyol",
        "sunucu": "Sunucu",
    }.get(normalized, "Sunucu")


def safe_incident_summary(source: str, error_code: str, detail: str | None = None) -> str:
    """Return a user-facing explanation without storing provider payloads or secrets."""
    service = _service_name(source)
    code = (error_code or "ERROR").upper()
    hint = (detail or "").upper()
    if service == "Gemini":
        if code == "HTTP_503" or "HTTP 503" in hint:
            return "Gemini geçici olarak hizmet veremedi (HTTP 503)."
        if code == "HTTP_429" or "HTTP 429" in hint:
            return "Gemini istek hızı veya kullanım sınırı nedeniyle isteği reddetti (HTTP 429)."
        if code == "TIMEOUT" or "ZAMAN AŞ" in hint:
            return "Gemini isteği zaman aşımına uğradı."
        if code == "NETWORK_ERROR":
            return "Gemini ağına geçici olarak ulaşılamadı."
        if code == "INVALID_RESPONSE":
            return "Gemini beklenen güvenli yanıt biçimini döndürmedi."
        return "Gemini bağlantısında geçici bir hata oluştu."
    if service == "Trendyol":
        if code == "AUTH_ERROR":
            return "Trendyol yetkilendirmeyi reddetti."
        if code in {"TRANSIENT_ERROR", "HTTP_500", "HTTP_502", "HTTP_503", "HTTP_504"}:
            return "Trendyol geçici bir servis hatası verdi."
        return "Trendyol bağlantısında hata oluştu."
    return "Sunucu arka plan işlemi beklenmeyen bir hata verdi."


def record_service_state(
    db: Session,
    source: str,
    status: str,
    *,
    error_code: str | None = None,
    detail: str | None = None,
    at: datetime | None = None,
) -> ServiceTransition:
    """Open, update or resolve one incident per service.

    Repeated failures are folded into the same incident. This makes notifications
    event-based rather than request-based and keeps the archive compact.
    """
    now = at or utcnow()
    service = _service_name(source)
    incident = db.scalars(
        select(ServiceIncident)
        .where(
            ServiceIncident.service == service,
            ServiceIncident.status == ServiceIncidentStatus.OPEN.value,
        )
        .order_by(ServiceIncident.started_at.desc(), ServiceIncident.id.desc())
        .limit(1)
    ).first()
    if status.upper() == "OK":
        if not incident:
            return ServiceTransition(None)
        incident.status = ServiceIncidentStatus.RESOLVED.value
        incident.last_seen_at = now
        incident.resolved_at = now
        db.add(incident)
        return ServiceTransition(incident, resolved=True)

    code = (error_code or status or "ERROR").upper()[:64]
    summary = safe_incident_summary(service, code, detail)
    if incident:
        incident.error_code = code
        incident.summary = summary
        incident.occurrence_count += 1
        incident.last_seen_at = now
        db.add(incident)
        return ServiceTransition(incident)

    incident = ServiceIncident(
        service=service,
        status=ServiceIncidentStatus.OPEN.value,
        error_code=code,
        summary=summary,
        occurrence_count=1,
        started_at=now,
        last_seen_at=now,
    )
    db.add(incident)
    db.flush()
    return ServiceTransition(incident, opened=True)

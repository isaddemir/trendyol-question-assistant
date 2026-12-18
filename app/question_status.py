from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy.orm import Session

from .models import (
    AnswerOrigin,
    CustomerQuestion,
    ProcessingEvent,
    QuestionState,
    ReasonCode,
    utcnow,
)
from .notifications import cancel_question_notifications


ANSWERED_STATUSES = {"ANSWERED", "APPROVED", "PUBLISHED"}
REJECTED_STATUSES = {"REJECTED", "DENIED", "FAILED", "UNPUBLISHED"}
WAITING_STATUS = "WAITING_FOR_ANSWER"


def _content(payload: dict[str, Any]) -> dict[str, Any]:
    value = payload.get("content")
    return value if isinstance(value, dict) else payload


def extract_question_status(payload: dict[str, Any]) -> str:
    content = _content(payload)
    value = (
        content.get("status")
        or content.get("questionStatus")
        or payload.get("status")
        or payload.get("questionStatus")
        or "UNKNOWN"
    )
    return str(value).strip().upper() or "UNKNOWN"


def extract_answer(payload: dict[str, Any]) -> dict[str, Any]:
    content = _content(payload)
    value = content.get("answer") or payload.get("answer")
    return value if isinstance(value, dict) else {}


def extract_answer_status(payload: dict[str, Any]) -> str:
    content = _content(payload)
    answer = extract_answer(payload)
    value = (
        answer.get("status")
        or answer.get("answerStatus")
        or content.get("answerStatus")
        or payload.get("answerStatus")
        or "UNKNOWN"
    )
    return str(value).strip().upper() or "UNKNOWN"


def _optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if value in (None, ""):
        return None
    try:
        number = int(value)
        if number > 10_000_000_000:
            number //= 1000
        return datetime.fromtimestamp(number, tz=timezone.utc)
    except (TypeError, ValueError, OSError):
        pass
    try:
        text = str(value).replace("Z", "+00:00")
        parsed = datetime.fromisoformat(text)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _app_origin(mode: str | None) -> str:
    if str(mode or "").upper() == "AUTO":
        return AnswerOrigin.APP_AUTO.value
    if str(mode or "").upper() == "MANUAL":
        return AnswerOrigin.APP_MANUAL.value
    return AnswerOrigin.UNKNOWN.value


def _answer_origin(question: CustomerQuestion, published_text: str | None) -> str:
    if question.answer_origin in {
        AnswerOrigin.APP_AUTO.value,
        AnswerOrigin.APP_MANUAL.value,
        AnswerOrigin.TRENDYOL_EXTERNAL.value,
    }:
        return question.answer_origin
    sent = question.sent_answer
    if not sent:
        return AnswerOrigin.TRENDYOL_EXTERNAL.value
    sent_status = str(sent.trendyol_status or "").upper()
    if sent_status in REJECTED_STATUSES | {"NOT_SENT_ALREADY_ANSWERED"}:
        return AnswerOrigin.TRENDYOL_EXTERNAL.value
    if published_text and published_text.strip().casefold() == sent.text.strip().casefold():
        return _app_origin(sent.mode)
    if sent_status in ANSWERED_STATUSES | {"SENDING", "SUBMITTED"}:
        return _app_origin(sent.mode)
    return AnswerOrigin.UNKNOWN.value


def _record_event(
    db: Session,
    question: CustomerQuestion,
    event_type: str,
    message: str,
    details: dict[str, Any] | None = None,
) -> None:
    db.add(
        ProcessingEvent(
            question_id=question.id,
            event_type=event_type,
            message=message,
            details=details,
        )
    )


def reconcile_question_status(
    db: Session,
    question: CustomerQuestion,
    payload: dict[str, Any],
    *,
    checked_at: datetime | None = None,
) -> bool:
    """Apply Trendyol's authoritative lifecycle without ever submitting an answer."""
    now = checked_at or utcnow()
    status = extract_question_status(payload)
    answer_status = extract_answer_status(payload)
    answer = extract_answer(payload)
    answer_id = _optional_text(answer.get("id") or answer.get("answerId"))
    answer_text = _optional_text(answer.get("text") or answer.get("answerText"))
    before = (question.state, question.trendyol_status, question.answer_origin)

    question.status_synced_at = now
    if status != "UNKNOWN":
        question.trendyol_status = status

    if status in ANSWERED_STATUSES:
        origin = _answer_origin(question, answer_text)
        question.state = QuestionState.ANSWERED.value
        question.answer_origin = origin
        question.trendyol_answer_id = answer_id or question.trendyol_answer_id
        question.trendyol_answer_text = answer_text or question.trendyol_answer_text
        question.answered_at = (
            _parse_time(answer.get("creationDate") or answer.get("createdDate"))
            or _parse_time(_content(payload).get("lastModifiedDate"))
            or question.answered_at
            or now
        )
        question.reason_code = None
        question.last_error = None
        if question.sent_answer and origin in {
            AnswerOrigin.APP_AUTO.value,
            AnswerOrigin.APP_MANUAL.value,
        }:
            question.sent_answer.trendyol_status = (
                answer_status if answer_status in ANSWERED_STATUSES else status
            )
            question.sent_answer.status_checked_at = now
        cancel_question_notifications(db, question.id)
        if before[0] != QuestionState.ANSWERED.value or before[2] != origin:
            external = origin == AnswerOrigin.TRENDYOL_EXTERNAL.value
            _record_event(
                db,
                question,
                "EXTERNAL_ANSWER_DETECTED" if external else "ANSWER_STATUS_CONFIRMED",
                "Soru Trendyol üzerinden cevaplanmış olarak eşitlendi"
                if external
                else "Uygulamadan gönderilen cevabın Trendyol durumu doğrulandı",
                {"status": status, "answer_origin": origin},
            )
    elif status == WAITING_STATUS:
        # A rejected answer can return the question to WAITING_FOR_ANSWER. Do not retry
        # automatically when a local send record already exists.
        if question.sent_answer and answer_status in REJECTED_STATUSES:
            question.sent_answer.trendyol_status = answer_status
            question.sent_answer.status_checked_at = now
            question.state = QuestionState.ERROR.value
            question.reason_code = ReasonCode.TRENDYOL_REJECTED.value
            question.answer_origin = _app_origin(question.sent_answer.mode)
            cancel_question_notifications(db, question.id)
            if before[0] != QuestionState.ERROR.value or before[1] != status:
                _record_event(
                    db,
                    question,
                    "ANSWER_REJECTED_CONFIRMED",
                    "Cevap Trendyol tarafından reddedildi; otomatik tekrar engellendi",
                    {"status": status, "answer_status": answer_status},
                )
    elif status in REJECTED_STATUSES:
        question.state = QuestionState.ERROR.value
        question.reason_code = ReasonCode.TRENDYOL_REJECTED.value
        if question.sent_answer:
            question.sent_answer.trendyol_status = status
            question.sent_answer.status_checked_at = now
            question.answer_origin = _app_origin(question.sent_answer.mode)
        cancel_question_notifications(db, question.id)
        if before[0] != QuestionState.ERROR.value or before[1] != status:
            _record_event(
                db,
                question,
                "QUESTION_REJECTED_RECONCILED",
                "Soru veya gönderilen cevap Trendyol tarafından reddedildi",
                {"status": status},
            )
    elif status in {"REPORTED", "UNANSWERED"}:
        question.state = QuestionState.DISMISSED.value
        cancel_question_notifications(db, question.id)
        if before[0] != QuestionState.DISMISSED.value or before[1] != status:
            _record_event(
                db,
                question,
                "QUESTION_CLOSED_RECONCILED",
                "Soru Trendyol'daki güncel durumuna göre kapatıldı",
                {"status": status},
            )

    after = (question.state, question.trendyol_status, question.answer_origin)
    return before != after

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import TypedDict

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .models import (
    Product,
    ProductAlias,
    RestockDurationUnit,
    RestockPlan,
)
from .question_understanding import search_key


class RestockCandidate(TypedDict):
    product_id: int
    title: str
    score: int


def utc_value(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def duration_days(value: int, unit: str) -> int:
    return value * (7 if unit == RestockDurationUnit.WEEK.value else 1)


def expiry_from(now: datetime, value: int, unit: str) -> datetime:
    return utc_value(now) + timedelta(days=duration_days(value, unit))


def remaining_days(plan: RestockPlan, now: datetime | None = None) -> int:
    current = utc_value(now or datetime.now(timezone.utc))
    seconds = max(0.0, (utc_value(plan.expires_at) - current).total_seconds())
    return int(math.ceil(seconds / 86_400.0))


def remaining_value(plan: RestockPlan, now: datetime | None = None) -> int:
    days = remaining_days(plan, now)
    if plan.duration_unit == RestockDurationUnit.WEEK.value:
        return int(math.ceil(days / 7.0))
    return days


def active_now(plan: RestockPlan, now: datetime | None = None) -> bool:
    current = utc_value(now or datetime.now(timezone.utc))
    return bool(
        plan.active
        and utc_value(plan.starts_at) <= current
        and utc_value(plan.expires_at) > current
    )


def status_for(plan: RestockPlan, now: datetime | None = None) -> str:
    current = utc_value(now or datetime.now(timezone.utc))
    if utc_value(plan.expires_at) <= current:
        return "EXPIRED"
    if not plan.active:
        return "INACTIVE"
    if utc_value(plan.starts_at) > current:
        return "SCHEDULED"
    if remaining_days(plan, current) <= 7:
        return "EXPIRING"
    return "ACTIVE"


def remaining_label(plan: RestockPlan, now: datetime | None = None) -> str:
    value = remaining_value(plan, now)
    if value <= 0:
        return "Süresi doldu"
    unit = "hafta" if plan.duration_unit == RestockDurationUnit.WEEK.value else "gün"
    return f"{value} {unit} kaldı"


def active_plan_for_product(
    db: Session,
    product_id: int,
    now: datetime | None = None,
    *,
    exclude_id: int | None = None,
) -> RestockPlan | None:
    current = utc_value(now or datetime.now(timezone.utc))
    filters = [
        RestockPlan.product_id == product_id,
        RestockPlan.active.is_(True),
        RestockPlan.starts_at <= current,
        RestockPlan.expires_at > current,
    ]
    if exclude_id is not None:
        filters.append(RestockPlan.id != exclude_id)
    return db.scalar(
        select(RestockPlan)
        .where(*filters)
        .order_by(RestockPlan.updated_at.desc(), RestockPlan.id.desc())
        .limit(1)
    )


def restock_answer(plan: RestockPlan, *, other_product: bool = False) -> str:
    value = remaining_value(plan)
    unit = "hafta" if plan.duration_unit == RestockDurationUnit.WEEK.value else "gün"
    subject = "bahsettiğiniz ürün" if other_product else "ürünümüz"
    return (
        f"Merhaba, planlamamıza göre {subject} önümüzdeki {value} {unit} içinde "
        "yeniden stoklara eklenecektir. İlginiz için teşekkür ederiz."
    )


def product_candidates(
    db: Session,
    reference: str,
    *,
    limit: int = 5,
) -> tuple[list[RestockCandidate], int | None]:
    """Return deterministic catalog suggestions; never activates a plan."""
    key = search_key(reference)
    if len(key) < 3:
        return [], None

    exact_aliases = list(
        db.scalars(
            select(ProductAlias).where(
                ProductAlias.active.is_(True),
                ProductAlias.verified_by_user.is_(True),
                ProductAlias.normalized_alias == key,
            )
        )
    )
    exact_product_ids = {alias.product_id for alias in exact_aliases}

    key_tokens = set(key.split())
    scored: list[tuple[int, Product]] = []
    for product in db.scalars(select(Product)):
        title_key = product.normalized_title or search_key(product.title)
        title_tokens = set(title_key.split())
        overlap = len(key_tokens & title_tokens) / max(1, len(key_tokens))
        sequence = SequenceMatcher(None, key, title_key).ratio()
        contains = 1.0 if key in title_key else 0.0
        exact = 1.0 if key == title_key else 0.0
        score = round(max(exact, contains * 0.92, overlap * 0.9, sequence) * 100)
        if product.id in exact_product_ids:
            score = 100
        if score >= 28:
            scored.append((score, product))
    scored.sort(key=lambda item: (-item[0], item[1].title, item[1].id))
    candidates: list[RestockCandidate] = [
        {"product_id": product.id, "title": product.title, "score": score}
        for score, product in scored[:limit]
    ]

    suggested: int | None = None
    if len(exact_product_ids) == 1:
        suggested = next(iter(exact_product_ids))
    elif candidates:
        top = candidates[0]["score"]
        second = candidates[1]["score"] if len(candidates) > 1 else 0
        if top >= 92 and top - second >= 10:
            suggested = candidates[0]["product_id"]
    return candidates, suggested


def plan_filters_for_status(status: str | None, now: datetime | None = None):
    current = utc_value(now or datetime.now(timezone.utc))
    if status == "ACTIVE":
        return (
            RestockPlan.active.is_(True),
            RestockPlan.starts_at <= current,
            RestockPlan.expires_at > current,
        )
    if status == "EXPIRING":
        return (
            RestockPlan.active.is_(True),
            RestockPlan.starts_at <= current,
            RestockPlan.expires_at > current,
            RestockPlan.expires_at <= current + timedelta(days=7),
        )
    if status == "EXPIRED":
        return (RestockPlan.expires_at <= current,)
    if status == "INACTIVE":
        return (RestockPlan.active.is_(False), RestockPlan.expires_at > current)
    if status == "SCHEDULED":
        return (RestockPlan.active.is_(True), RestockPlan.starts_at > current)
    return ()


def plan_search_filter(search: str):
    key = search_key(search)
    return or_(
        RestockPlan.display_name.ilike(f"%{search.strip()}%"),
        Product.normalized_title.contains(key),
    )
